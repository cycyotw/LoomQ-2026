#!/usr/bin/env python3
"""L2 智能体：把人话变成能跑的量子电路

对外只有一个入口 `agent_chat(prompt) -> str`，评测系统直接调它。

**这个文件的核心主张：模型只负责听懂人话，不负责给出答案。**

    用户的话 ──[模型]──> 结构化的意图 ──[确定性代码]──> 答案

为什么这么切：

- 选后端这类问题**有唯一正确答案**（查官方能力表）。让模型背表，它迟早背错一行；
  让代码查表，就不可能错。
- 生成电路这类问题没有唯一写法，但**有唯一验收标准**——跑出来的分布对不对。
  所以模型写完之后，我们**真的把它跑一遍**，不对就带着具体错误让它重写。

赛题推荐的正是这个闭环："生成 QASM → 用自己的 L1 跑一遍自验 → 不对就重试"。
我们的 L1 已经写好了，所以自验是现成的。

配置全部从环境变量读（`LOOMQ_LLM_BASE_URL` / `LOOMQ_LLM_API_KEY` / `LOOMQ_LLM_MODEL`），
**不硬编码任何服务地址、密钥或模型名**——这是赛题的硬性要求，
也顺带带来一个好处：换成任何 OpenAI 协议的服务都不用改代码。
"""

import json
import re
import time

try:
    from .. import llm_client
except (ImportError, ValueError):  # 允许把 starter_kit 直接加进 sys.path 使用
    import llm_client

try:
    from . import backend_selector, qasm_parser
    from .backends import execute
    from .target_states import describe, ideal_distribution
except ImportError:
    import backend_selector
    import qasm_parser
    from backends import execute
    from target_states import describe, ideal_distribution


# 自验用的后端与采样次数。originq 最快，跑不了就退到 braket。
SELF_CHECK_TARGETS = ("originq", "braket")

# ★ 这两个数字必须和评委的判据**完全一致**，不能自作主张调严。
#
# 一开始写的是 2048 次采样、阈值 0.99（想着"比评测的 0.97 更严，留余量"），
# 结果测出来正确的 GHZ-3 电路会拿到 0.9893 —— 被自己打回去了。
# 原因是采样本身就有涨落：2 个结果、2048 次采样时，完美电路的保真度
# 期望值也只有 0.992 左右，压根碰不到 0.99 这条线。
#
# 后果不只是多跑一轮：重试次数用完后，一个**本来正确**的电路会以
# "没有通过自验"的名义交出去，白白丢分。
#
# 所以自验的职责是**复刻评委的判据**，不是自创一个更难的。
# 8192 次采样下，2 个结果的噪声底是 0.994、16 个结果是 0.985，都远高于 0.97；
# 而真正写错的电路（比如 GHZ 写成均匀叠加）保真度只有 0.29 —— 中间隔着鸿沟，
# 不存在"放宽阈值就漏判"的风险。
SELF_CHECK_SHOTS = 8192
SELF_CHECK_FIDELITY = 0.97
# 首次生成之外，最多再让模型改几轮。
# 实测一轮往返约 1.5–2.5 秒，而正式评测每 case 限时 120 秒——时间根本不是瓶颈，
# 所以轮数按"多试几次总比交白卷好"来定，真正的刹车是下面那个 deadline，不是这个计数。
# （这里刻意不写具体模型名：源码里不出现任何模型名/服务地址/密钥，
#   由 tools/verify_l2.py 第六节做静态检查，注释也不放行。）
MAX_FIX_ROUNDS = 4
TIME_BUDGET_SECONDS = 100.0  # 正式评测每 case 限时 120 秒，留 20 秒余量


PLANNER_SYSTEM_PROMPT = """你是量子计算平台的意图解析器。你的唯一职责是把用户的话解析成结构化 JSON。

只输出一个 JSON 对象，不要输出任何别的文字，不要用代码块包裹。

字段：
{
  "task": "generate" | "fix" | "select_backend",
  "target": {"kind": "ghz"|"bell"|"w"|"uniform"|"basis"|"unknown", "qubits": 整数, "bits": "仅 basis 时填，如 101"},
  "constraints": {"min_qubits": 整数, "kind": "simulator"|"qpu"|"cloud", "queue": "none", "cost": "free"|"no_paid", "allow_account": true|false, "platform": "spinq"|"originq"|"braket"},
  "qasm": "完整的 OpenQASM 2.0 程序",
  "note": "一句话说明你的理解"
}

规则：
- task 判断：用户要求推荐/选择运行平台或后端 -> select_backend；用户给了一段有问题的代码要求修复 -> fix；否则 -> generate。
- select_backend 时只填 constraints，不填 target 和 qasm。用户没提到的约束项一律省略，不要臆造。
- generate / fix 时必须填 target 和 qasm，不填 constraints。
- fix 时必须保持用户声明的目标态不变，只改正错误。
- target.kind 只有在你确信时才填具体值，否则填 "unknown"。
- qasm 必须是完整可执行的 OpenQASM 2.0：以 OPENQASM 2.0; 开头，包含 include "qelib1.inc";、qreg、creg、门操作和 measure。
- 只允许使用这 12 个门：h, x, s, sdg, t, tdg, rz(θ), ry(θ), cx, cu1(θ), swap, ccx。
- 用户说"全测量"时，每个量子比特都要测量到对应的经典比特。

平台限制与对应写法（重要，白名单之外的门一律不可用，必须按下面改写）：
- 没有受控旋转门。controlled-RY(θ) 控制位 a、目标位 b，写成：
    ry(θ/2) q[b]; cx q[a],q[b]; ry(-θ/2) q[b]; cx q[a],q[b];
  controlled-RZ(θ) 同理，把 ry 换成 rz。
- 没有 z / y / cz / cy / u1 / u2 / u3 / p。z 用 rz(pi) 代替；cz 用 h q[b]; cx q[a],q[b]; h q[b]; 代替。
- 需要把振幅按不等比例分给多个基态时，用 ry 配合上面的受控旋转分解逐级传递。
"""

FIXER_SYSTEM_PROMPT = """你是 OpenQASM 2.0 修复器。用户给你一段电路和它的实测问题，你要改正它。

只输出一个 JSON 对象，不要输出别的文字，不要用代码块包裹：
{"qasm": "修正后的完整 OpenQASM 2.0 程序", "note": "一句话说明你改了什么"}

规则：
- 必须保持原本要达成的目标态不变。
- 只允许使用这 12 个门：h, x, s, sdg, t, tdg, rz(θ), ry(θ), cx, cu1(θ), swap, ccx。
- 必须是完整程序：OPENQASM 2.0; / include "qelib1.inc"; / qreg / creg / 门 / measure。
- 问题描述里如果写了实测分布，请据此判断哪一步错了，不要重复同样的错误。
  特别注意"实测里多出来的基态"和"应该出现却没出现的基态"，它们直接指出哪一步的纠缠或旋转接错了。

平台限制与对应写法（白名单之外的门一律不可用）：
- 没有受控旋转门。controlled-RY(θ) 控制位 a、目标位 b，写成：
    ry(θ/2) q[b]; cx q[a],q[b]; ry(-θ/2) q[b]; cx q[a],q[b];
  controlled-RZ(θ) 同理，把 ry 换成 rz。
- 没有 z / y / cz / cy / u1 / u2 / u3 / p。z 用 rz(pi) 代替；cz 用 h q[b]; cx q[a],q[b]; h q[b]; 代替。
"""


def agent_chat(prompt):
    """L2 对外入口。任何情况下都返回一段文本，不向调用方抛异常。"""
    deadline = time.monotonic() + TIME_BUDGET_SECONDS
    try:
        plan = _make_plan(prompt)
    except Exception as exc:  # noqa: BLE001
        return _model_unavailable_reply(exc)

    task = str(plan.get("task", "")).strip().lower()
    if task == "select_backend":
        return _reply_backend(plan)
    return _reply_circuit(prompt, plan, deadline)


# --------------------------------------------------------------------------
# 第一步：让模型把人话解析成结构
# --------------------------------------------------------------------------


def _make_plan(prompt):
    response = llm_client.chat_completion(
        [
            {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
    )
    return _extract_json(_message_text(response))


def _message_text(response):
    try:
        return response["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("模型返回的结构不符合 OpenAI 协议：%r" % (response,)) from exc


def _extract_json(text):
    """从模型回复里挖出 JSON。模型经常会加代码块围栏或前后废话，都要能扛住。"""
    text = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass

    # 退而求其次：找第一个花括号配对的片段
    start = text.find("{")
    while start >= 0:
        depth = 0
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[start : index + 1])
                        if isinstance(parsed, dict):
                            return parsed
                    except ValueError:
                        break
        start = text.find("{", start + 1)

    raise RuntimeError("模型没有返回可解析的 JSON，原文开头：%r" % text[:200])


# --------------------------------------------------------------------------
# 选后端：交给确定性的筛选逻辑
# --------------------------------------------------------------------------


def _reply_backend(plan):
    constraints = plan.get("constraints")
    if not isinstance(constraints, dict):
        constraints = {}
    result = backend_selector.select(constraints)
    reply = backend_selector.format_reply(result)
    return reply + (
        "\n\n---\n这个结论不是模型"
        "「记得」的，是直接查官方《后端能力表》比对出来的——"
        "模型只负责把你的话翻译成条件，查表由代码完成，所以不会背错。"
    )


# --------------------------------------------------------------------------
# 生成 / 纠错：写完真的跑一遍，不对就重写
# --------------------------------------------------------------------------


def _reply_circuit(prompt, plan, deadline):
    target = plan.get("target") if isinstance(plan.get("target"), dict) else {}
    qasm = plan.get("qasm")
    history = []

    for attempt in range(MAX_FIX_ROUNDS + 1):
        if not isinstance(qasm, str) or "OPENQASM" not in qasm.upper():
            problems = ["模型没有给出 OpenQASM 2.0 程序"]
            evidence = None
        else:
            problems, evidence = _self_check(qasm, target)

        if not problems:
            return _success_reply(qasm, target, evidence, attempt, plan.get("note"))

        history.append(problems)
        if attempt >= MAX_FIX_ROUNDS or time.monotonic() > deadline:
            break
        try:
            qasm = _ask_fix(prompt, qasm, problems)
        except Exception:  # noqa: BLE001
            break

    return _failure_reply(qasm, target, history)


def _self_check(qasm, target):
    """把电路真的跑一遍。返回 (问题列表, 实测证据)。问题列表为空即通过。"""
    try:
        circuit = qasm_parser.parse(qasm)
    except Exception as exc:  # noqa: BLE001
        return ["解析失败：%s" % exc], None

    if circuit.num_qubits == 0:
        return ["电路里没有声明任何量子比特"], None
    if not circuit.measurements:
        return ["电路里没有任何 measure 语句，跑出来不会有结果"], None

    measured = {op.qubit for op in circuit.measurements}
    if len(measured) < circuit.num_qubits:
        missing = sorted(set(range(circuit.num_qubits)) - measured)
        return ["这些量子比特没有被测量：%s" % ", ".join("q[%d]" % q for q in missing)], None

    last_error = None
    for backend in SELF_CHECK_TARGETS:
        try:
            payload = execute(circuit, backend, SELF_CHECK_SHOTS)
            break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    else:
        return ["电路无法执行：%s" % last_error], None

    observed = {key: value / SELF_CHECK_SHOTS for key, value in payload["counts"].items()}
    evidence = {"backend": payload["backend"], "counts": payload["counts"], "shots": SELF_CHECK_SHOTS}

    ideal = ideal_distribution(target)
    if ideal is None:
        # 认不出目标态时不做分布比对——宁可少判，不要判错
        evidence["fidelity"] = None
        return [], evidence

    fidelity = _hellinger_fidelity(observed, ideal)
    evidence["fidelity"] = fidelity
    if fidelity < SELF_CHECK_FIDELITY:
        return [
            "实测分布与目标态不符（保真度 %.4f，需要 ≥ %.2f，与评测阈值一致）。实测：%s；应为：%s"
            % (
                fidelity,
                SELF_CHECK_FIDELITY,
                _short(observed),
                _short(ideal),
            )
        ], evidence
    return [], evidence


def _ask_fix(prompt, qasm, problems):
    response = llm_client.chat_completion(
        [
            {"role": "system", "content": FIXER_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "用户最初的要求：\n%s\n\n当前电路：\n%s\n\n实测发现的问题：\n%s"
                % (prompt, qasm, "\n".join("- " + item for item in problems)),
            },
        ]
    )
    return _extract_json(_message_text(response)).get("qasm")


def _hellinger_fidelity(observed, expected):
    import math

    states = set(observed) | set(expected)
    distance = math.sqrt(
        sum(
            (math.sqrt(observed.get(state, 0.0)) - math.sqrt(expected.get(state, 0.0))) ** 2
            for state in states
        )
    ) / math.sqrt(2.0)
    return max(0.0, min(1.0, 1.0 - distance))


def _short(distribution, limit=6):
    items = sorted(distribution.items(), key=lambda item: -item[1])[:limit]
    text = "，".join("%s 占 %.0f%%" % (key, value * 100) for key, value in items)
    return text + ("……" if len(distribution) > limit else "")


# --------------------------------------------------------------------------
# 回复文本
# --------------------------------------------------------------------------


def _success_reply(qasm, target, evidence, attempts, note):
    lines = ["好了。下面这段程序我**已经真的跑过**，不是写完就交给你。", ""]

    what = describe(target)
    lines.append("**你要的是**：%s" % what)
    if note:
        lines.append("")
        lines.append("**我的理解**：%s" % note)

    lines.append("")
    lines.append("```qasm")
    lines.append(qasm.strip())
    lines.append("```")
    lines.append("")

    if evidence:
        lines.append("**实测结果**（在 `%s` 上采样 %d 次）：" % (evidence["backend"], evidence["shots"]))
        counts = evidence["counts"]
        total = sum(counts.values())
        for key, value in sorted(counts.items(), key=lambda item: -item[1])[:8]:
            lines.append("  - `%s` 出现 %d 次（%.1f%%）" % (key, value, 100.0 * value / total))
        if evidence.get("fidelity") is not None:
            lines.append("")
            lines.append("与目标态的保真度 **%.4f**（评测阈值是 0.97）。" % evidence["fidelity"])
    if attempts:
        lines.append("")
        lines.append("（第一版没通过自验，改了 %d 轮才对。改的过程你不用管，交给你的是过了的那版。）" % attempts)

    lines.append("")
    lines.append("---")
    lines.append("**为什么要测量这一步**：量子比特在被看之前没有确定的值，")
    lines.append("看一次只会得到一个结果。所以要知道它的「分布」，只能把同一段程序")
    lines.append("重复跑几千次再数数——上面那些百分比就是这么来的。")
    return "\n".join(lines)


def _failure_reply(qasm, target, history):
    lines = ["我没能给出一个**通过自验**的电路，所以不打算把没验过的东西交给你。", ""]
    lines.append("**想达成的目标**：%s" % describe(target))
    lines.append("")
    lines.append("**卡在哪里**：")
    for round_index, problems in enumerate(history, start=1):
        for item in problems:
            lines.append("  - 第 %d 轮：%s" % (round_index, item))
    if isinstance(qasm, str) and "OPENQASM" in qasm.upper():
        lines.append("")
        lines.append("这是最后一版的样子，供你参考（**它没有通过自验**）：")
        lines.append("")
        lines.append("```qasm")
        lines.append(qasm.strip())
        lines.append("```")
    lines.append("")
    lines.append("把你的目标说得更具体一点（比如要几个比特、想看到什么结果），我再试一次。")
    return "\n".join(lines)


def _model_unavailable_reply(exc):
    return (
        "我现在连不上模型服务，所以没法把你的话翻译成电路。\n\n"
        "原因：%s\n\n"
        "本程序按赛题要求从环境变量读取配置，需要设置好这三个：\n"
        "  - `LOOMQ_LLM_BASE_URL`\n"
        "  - `LOOMQ_LLM_API_KEY`\n"
        "  - `LOOMQ_LLM_MODEL`\n\n"
        "（不硬编码服务地址与密钥是赛题的硬性要求，也意味着换任何 OpenAI 协议的服务都不用改代码。）"
        % exc
    )
