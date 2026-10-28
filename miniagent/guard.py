"""护栏（guardrails）：死循环检测、步数熔断、注入内容限长。

面试真题"工具调用死循环怎么办"的直接答案在这里。
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .llm import estimate_tokens


class MaxStepsExceeded(RuntimeError):
    """步数熔断：Agent 在 max_steps 内没有给出最终答案。"""


@dataclass
class GuardConfig:
    max_steps: int = 10
    loop_window: int = 3          # 连续 N 次相同 (tool, args) 判定死循环
    single_result_token_cap: int = 1200   # 单条工具结果注入上下文的 token 上限
    max_total_tokens: int | None = None   # 单任务 token 总预算（in+out）；None=不限。
    # 语义：预算耗尽后不再发起新的 LLM 调用——已收到的 Final Answer 不受影响，
    # 未完成的任务以 stopped_reason="token_budget" 终止（批量评测的花费护栏）。


class LoopGuard:
    """滑动窗口内的死循环检测。

    模型卡死时典型表现是连续用相同参数调相同工具。连续 loop_window 次
    即判定死循环，Agent 层会注入提醒再给最后一次机会，仍循环则终止。
    """

    def __init__(self, window: int = 3):
        self.window = window
        self._history: list[tuple[str, str]] = []

    def record(self, tool_name: str, arguments: dict) -> bool:
        """记录一次调用并返回是否已构成死循环。"""
        key = (tool_name, json.dumps(arguments, sort_keys=True, ensure_ascii=False))
        self._history.append(key)
        if len(self._history) < self.window:
            return False
        return len(set(self._history[-self.window:])) == 1

    def reset(self) -> None:
        self._history.clear()


def cap_tool_result(text: str, token_cap: int) -> tuple[str, bool]:
    """把工具结果限长到 token 上限，返回 (文本, 是否被截断)。

    按 token 而不是字符截断，因为注入成本以 token 计。
    """
    if estimate_tokens(text) <= token_cap:
        return text, False
    # 二分找最大可保留前缀（粗略：按比例切再微调）
    ratio = token_cap / estimate_tokens(text)
    cut = max(int(len(text) * ratio * 0.95), 1)
    return text[:cut] + "\n…[因超出单条结果 token 上限被截断]", True
