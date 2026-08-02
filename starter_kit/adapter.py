#!/usr/bin/env python3
"""LoomQ submission adapter contract v1.0.

This file intentionally contains no scoring implementation. Teams may implement
the functions directly or delegate to another language/runtime with subprocess.
"""

from typing import Any, Dict, List, Tuple

try:
    from .loomq import hybrid as _hybrid
except ImportError:  # 允许把 starter_kit 直接加进 sys.path 使用
    from loomq import hybrid as _hybrid


SUPPORTED_TARGETS = ("spinq", "originq", "braket")


def transpile(qasm_str: str, target: str) -> str:
    """Translate OpenQASM 2.0 into the target backend's native representation."""
    raise NotImplementedError("Implement transpile(qasm_str, target)")


def run(qasm_str: str, target: str, shots: int) -> Dict[str, Any]:
    """Execute a circuit and return the unified result schema from the rules."""
    raise NotImplementedError("Implement run(qasm_str, target, shots)")


def agent_chat(prompt: str) -> str:
    """Optional L2 entry point using the documented LOOMQ_LLM_* environment."""
    raise NotImplementedError("L2 is optional; implement agent_chat(prompt) to enter")


def compile_hybrid(hybrid_qasm_str: str) -> Tuple[List[str], str]:
    """Optional L3 entry point. Return quantum operations and RISC-V assembly.

    实现在 loomq/hybrid.py，本函数只做转发，保持提交契约文件的干净。
    流水线：拆分源码 -> 分词 -> 语法分析 -> 生成 RISC-V 汇编。
    """
    return _hybrid.compile_hybrid(hybrid_qasm_str)
