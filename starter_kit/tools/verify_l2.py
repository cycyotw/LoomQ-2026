#!/usr/bin/env python3
"""L2 智能体 · 验收测试（全程使用本地假模型，不需要 API Key，不需要联网）

测的不是"模型聪明不聪明"——那不归我们管，评测时跑的是组委会指定的模型。
测的是**我们的代码在模型各种表现下是否都拿得住**：

  模型答对了      -> 我们要认得出，并如实交付
  模型语法写错了  -> 我们要自验抓到，并带着具体错误让它重写
  模型态写错了    -> 只有真跑一遍才看得出来，必须抓到
  模型用了禁用门  -> 要抓到
  模型吐了一堆垃圾 -> 不能崩
  模型连不上      -> 不能崩，还要说清楚缺什么配置
  两轮都改不对    -> 老实说没通过，不把没验过的东西交出去

这些情况用真模型没法稳定复现，所以用 `fake_llm_server.py` 按剧本演。

用法：python3 starter_kit/tools/verify_l2.py
"""

import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from starter_kit import adapter  # noqa: E402
from starter_kit.loomq import agent  # noqa: E402
from starter_kit.evaluator import extract_qasm  # noqa: E402
from starter_kit.tools.fake_llm_server import FakeLLM, NoConfig, NoServer  # noqa: E402

failures = []


def check(condition, message):
    if condition:
        print("  ✅ %s" % message)
    else:
        failures.append(message)
        print("  ❌ %s" % message)


def header(text):
    print("\n" + "=" * 70)
    print(text)
    print("=" * 70)


def plan(**fields):
    return json.dumps(fields, ensure_ascii=False)


GHZ3_GOOD = """OPENQASM 2.0;
include "qelib1.inc";
qreg q[3];
creg c[3];
h q[0];
cx q[0],q[1];
cx q[1],q[2];
measure q -> c;
"""

GHZ3_SYNTAX_BROKEN = """OPENQASM 2.0;
include "qelib1.inc";
qreg q[3];
creg c[3];
H q[0]
CX q[0] q[1];
measure q -> c;
"""

# 语法完全正确，但少了纠缠——测出来是均匀分布，不是 GHZ。
# 这种错**只有真的跑一遍才看得出来**。
GHZ3_WRONG_STATE = """OPENQASM 2.0;
include "qelib1.inc";
qreg q[3];
creg c[3];
h q[0];
h q[1];
h q[2];
measure q -> c;
"""

# 用了白名单以外的门
GHZ3_BAD_GATE = """OPENQASM 2.0;
include "qelib1.inc";
qreg q[3];
creg c[3];
h q[0];
cy q[0],q[1];
cx q[1],q[2];
measure q -> c;
"""

# 忘了测量
GHZ3_NO_MEASURE = """OPENQASM 2.0;
include "qelib1.inc";
qreg q[3];
creg c[3];
h q[0];
cx q[0],q[1];
cx q[1],q[2];
"""


def section_backend():
    header("一 · 选后端：官方三个示例，答案是唯一确定的")

    cases = [
        ("15 比特 + 零排队", {"min_qubits": 15, "queue": "none"},
         ["spinq_taurus_simulator", "originq_local_simulator", "braket_local_simulator"], []),
        ("真机 + 5 比特 + 不花钱", {"kind": "qpu", "min_qubits": 5, "cost": "no_paid"},
         ["spinq_cloud_qpu", "originq_wukong"], ["braket_cloud"]),
        ("50 比特模拟器 + 零排队（无解）", {"min_qubits": 50, "kind": "simulator", "queue": "none"},
         [], []),
    ]

    for label, constraints, must_have, must_not in cases:
        with FakeLLM([plan(task="select_backend", constraints=constraints)]) as fake:
            reply = adapter.agent_chat("（测试）%s" % label)
        check(len(fake.calls) >= 1, "%s：确实调用了模型服务（评分资格的硬性前提）" % label)
        for backend_id in must_have:
            check(backend_id in reply, "%s：回复含规范标识 %s" % (label, backend_id))
        for backend_id in must_not:
            check(backend_id not in reply, "%s：回复不含错误答案 %s" % (label, backend_id))
        if not must_have:
            check("没有任何后端" in reply, "%s：如实说明无解" % label)
            check("originq_local_simulator" in reply,
                  "%s：无解时仍给出最接近替代的规范标识" % label)


def section_generate():
    header("二 · 生成电路：一次写对")

    with FakeLLM([plan(task="generate", target={"kind": "ghz", "qubits": 3},
                       qasm=GHZ3_GOOD, note="三比特 GHZ")]) as fake:
        reply = adapter.agent_chat("生成一个 3 比特的最大纠缠态并进行全测量")

    check(len(fake.calls) == 1, "一次写对时只调用一次模型（省时间也省额度）")
    extracted = extract_qasm(reply)
    check(extracted is not None, "官方 evaluator 的提取函数能从回复里取出 QASM")
    if extracted:
        check(extracted.strip().startswith("OPENQASM 2.0;"), "提取出来的确实是完整程序")
        check("measure" in extracted, "提取出来的程序含测量语句")
    # 保真度是 2048 次采样算出来的，必然带统计涨落，不会正好是 1.0000
    matched = re.search(r"保真度 \*\*([0-9.]+)\*\*", reply)
    check(matched is not None, "回复里带上了实测保真度")
    if matched:
        check(float(matched.group(1)) >= 0.97,
              "实测保真度 %s ≥ 0.97（与评测阈值一致）" % matched.group(1))
    check("实测结果" in reply, "回复里带上了真实采样数据，不是空口说白话")


def section_retry():
    header("三 · 重试：模型第一版不对，带着具体错误让它重写")

    scenarios = [
        ("语法写错（大写门名、缺分号）", GHZ3_SYNTAX_BROKEN, "解析失败"),
        ("态写错了（少了纠缠，语法却完全正确）", GHZ3_WRONG_STATE, "保真度"),
        ("用了白名单以外的门 cy", GHZ3_BAD_GATE, "不认识的门"),
        ("忘了写测量", GHZ3_NO_MEASURE, "measure"),
    ]

    for label, broken, expect_in_complaint in scenarios:
        script = [
            plan(task="generate", target={"kind": "ghz", "qubits": 3}, qasm=broken, note="第一版"),
            json.dumps({"qasm": GHZ3_GOOD, "note": "改好了"}, ensure_ascii=False),
        ]
        with FakeLLM(script) as fake:
            reply = adapter.agent_chat("生成一个 3 比特 GHZ 态并全测量")

        check(len(fake.calls) == 2, "%s：触发了一轮重写" % label)
        if len(fake.calls) == 2:
            complaint = fake.calls[1]["messages"][-1]["content"]
            check(expect_in_complaint in complaint,
                  "%s：把具体错误告诉了模型（含 %r）" % (label, expect_in_complaint))
        extracted = extract_qasm(reply)
        check(extracted is not None and "cx" in extracted,
              "%s：最终交付的是改好的那版" % label)


def section_giveup():
    header("四 · 改到次数用尽仍不对：老实说没通过，不交没验过的东西")

    # 期望的调用次数直接从代码里取，不写死数字——否则调整重试轮数时测试会假失败
    expected_calls = agent.MAX_FIX_ROUNDS + 1
    script = [plan(task="generate", target={"kind": "ghz", "qubits": 3}, qasm=GHZ3_WRONG_STATE)]
    script += [json.dumps({"qasm": GHZ3_WRONG_STATE}, ensure_ascii=False)] * agent.MAX_FIX_ROUNDS
    with FakeLLM(script) as fake:
        reply = adapter.agent_chat("生成一个 3 比特 GHZ 态并全测量")

    check(len(fake.calls) == expected_calls,
          "用满了重试次数（1 次生成 + %d 次重写）" % agent.MAX_FIX_ROUNDS)
    check("没能给出" in reply and "自验" in reply, "如实说明没有通过自验")
    check("没有通过自验" in reply, "即使附上最后一版，也明确标注它没通过")


def section_robust():
    header("五 · 模型不配合时不能崩")

    cases = [
        ("模型吐了一堆非 JSON 的废话", FakeLLM(["嗨！我很乐意帮忙 :) 不过我不太确定你要什么。"])),
        ("模型返回空字符串", FakeLLM([""])),
        ("模型返回 HTTP 500", FakeLLM([500])),
        ("模型服务连不上", NoServer()),
        ("三个环境变量根本没配", NoConfig()),
    ]
    for label, context in cases:
        try:
            with context:
                reply = adapter.agent_chat("生成一个贝尔态")
            crashed = False
        except Exception as exc:  # noqa: BLE001
            crashed = True
            reply = "%s: %s" % (type(exc).__name__, exc)
        check(not crashed, "%s：没有抛异常" % label)
        check(isinstance(reply, str) and len(reply) > 20, "%s：仍然返回了可读的文本" % label)

    with NoConfig():
        reply = adapter.agent_chat("生成一个贝尔态")
    check("LOOMQ_LLM_BASE_URL" in reply, "没配环境变量时，明确告诉用户缺哪三个")


def section_contract():
    header("六 · 契约合规：不得硬编码服务地址、密钥、模型名")

    source_files = []
    loomq_dir = os.path.join(_REPO_ROOT, "starter_kit", "loomq")
    for name in sorted(os.listdir(loomq_dir)):
        if name.endswith(".py"):
            with open(os.path.join(loomq_dir, name), encoding="utf-8") as handle:
                source_files.append((name, handle.read()))

    banned = ["api.deepseek.com", "deepseek-v4-flash", "sk-", "https://api.openai.com"]
    for name, text in source_files:
        for token in banned:
            check(token not in text, "%s 里没有硬编码 %r" % (name, token))

    check(
        all("LOOMQ_LLM_API_KEY" not in text or name == "agent.py" for name, text in source_files),
        "只有 agent.py 提到环境变量名（且仅用于给用户的提示文字）",
    )


UNIFORM3_GOOD = """OPENQASM 2.0;
include "qelib1.inc";
qreg q[3];
creg c[3];
h q[0];
h q[1];
h q[2];
measure q -> c;
"""


def section_no_false_reject(rounds=30):
    header("七 · 回归：自验绝不能把「正确的电路」判成错的")
    print("   这一节是为一个真实踩过的坑加的：自验阈值曾设成 0.99（想着比评测的 0.97 更严），")
    print("   结果正确的 GHZ-3 会拿到 0.9893 被自己打回去——那只是采样涨落。")
    print("   后果不只是多跑一轮：重试用完后，本来正确的电路会以「没通过自验」交付，白丢分。")

    for label, qasm, target in [
        ("GHZ-3（2 个结果，涨落最大）", GHZ3_GOOD, {"kind": "ghz", "qubits": 3}),
        ("均匀叠加 3 比特（8 个结果）", UNIFORM3_GOOD, {"kind": "uniform", "qubits": 3}),
    ]:
        extra_calls = 0
        for _ in range(rounds):
            with FakeLLM([plan(task="generate", target=target, qasm=qasm)]) as fake:
                adapter.agent_chat("（回归）生成 %s" % label)
            if len(fake.calls) != 1:
                extra_calls += 1
        check(extra_calls == 0,
              "%s：连跑 %d 次，一次都没有被误判（误判 %d 次）" % (label, rounds, extra_calls))


def section_official_case():
    header("八 · 官方公开 L2 用例：接上任何一个能用的模型就必须 PASS")
    print("   没有 API Key 时，`evaluator.py --level declared` 里 l2 那条必然 FAIL——")
    print("   那是缺配置，不是代码不行。这里把假模型接上去，跑官方原样的判定逻辑。")

    from starter_kit import evaluator

    with FakeLLM([plan(task="generate", target={"kind": "ghz", "qubits": 3},
                       qasm=GHZ3_GOOD, note="三比特 GHZ 态")]):
        cases = evaluator.evaluate_l2()

    for case in cases:
        check(case["status"] == "PASS",
              "官方用例 %s：%s（%s）" % (case["case_id"], case["status"], case["reason"]))


def main():
    section_backend()
    section_generate()
    section_retry()
    section_giveup()
    section_robust()
    section_contract()
    section_no_false_reject()
    section_official_case()

    print("\n" + "=" * 70)
    if failures:
        print("失败 %d 项：" % len(failures))
        for item in failures:
            print("  - " + item)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
