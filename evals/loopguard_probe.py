"""实验 2（TAKEOVER §2 军令状）：LoopGuard 破坏-修复对照——"没有这道闸时模型行为是什么样"。

同一死循环陷阱任务跑两遍（全 mock 确定性）：
1. 有闸（生产语义）：连续 3 次同参同工具 → 注入 LOOP_REMINDER 给最后一次机会
   → 仍循环 → loop_detected 终止；
2. 无闸（LoopGuard.record 进程内打桩为恒 False，finally 恢复原方法）：护栏失明
   → 模型固执重试，烧满 max_steps=6 步才被步数熔断兜住。

对照口径：两遍的 LLM 调用数 / tokens_in / stopped_reason——破坏实验量化"这道闸
每次拦住的是多少白烧的调用"。进程内 monkeypatch 零文件污染（改文件法有污染
仓内产物的风险，审计 2 裁定禁用）。

运行：python evals/loopguard_probe.py（断言失败 exit 1）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(PROJ))

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool  # noqa: E402
from miniagent.guard import GuardConfig, LoopGuard  # noqa: E402


@tool
def search(query: str) -> str:
    """在小语料库中检索地理事实"""
    return "富士山海拔 3776 米"


def trap_script(n: int = 8) -> list[LLMResponse]:
    """死循环陷阱：连续 n 步同工具同参数（MockLLM 耗尽会抛 LLMError，n 要够烧）。"""
    return [LLMResponse(content="Thought: 再查一次\n"
                                   'Action: search\nAction Input: {"query": "富士山"}')
            for _ in range(n)]


def run_trap(label: str) -> dict:
    agent = Agent(MockLLM(trap_script()), ToolRegistry([search]),
                  AgentConfig(mode="react", guard=GuardConfig(max_steps=6, loop_window=3)))
    result = agent.run(f"{label}：反复检索同一词条")
    kinds = [e.type for e in result.events]
    return {"label": label, "stopped_reason": result.stopped_reason,
            "steps": result.steps, "llm_calls": len(agent.llm.calls),
            "tokens_in": result.tokens_in,
            "has_reminder": any("死循环护栏（第一次）" in e.payload
                                for e in result.events if e.type == "recovery"),
            "event_kinds": kinds}


def main() -> int:
    guarded = run_trap("有闸")
    # 破坏实验：record 打桩恒 False（护栏失明），finally 恢复——进程内零文件污染
    orig = LoopGuard.record
    LoopGuard.record = lambda self, tool_name, arguments: False  # type: ignore[method-assign]
    try:
        unguarded = run_trap("无闸")
    finally:
        LoopGuard.record = orig  # type: ignore[method-assign]

    out = {"guarded": guarded, "unguarded": unguarded,
           "burn_delta": {"llm_calls": unguarded["llm_calls"] - guarded["llm_calls"],
                          "tokens_in": unguarded["tokens_in"] - guarded["tokens_in"]}}
    print(json.dumps(out, ensure_ascii=False, indent=2))

    problems = []
    if guarded["stopped_reason"] != "loop_detected" or not guarded["has_reminder"]:
        problems.append("有闸口径不符：应 loop_detected 且有两段式提醒")
    if unguarded["stopped_reason"] != "max_steps":
        problems.append("无闸口径不符：护栏失明后应烧满 max_steps 兜底")
    if unguarded["llm_calls"] <= guarded["llm_calls"]:
        problems.append("白烧对照不成立：无闸的 LLM 调用数应严格更多")
    if LoopGuard.record is not orig:
        problems.append("打桩未恢复（进程内污染）")
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"\n结论：有闸 {guarded['llm_calls']} 次调用即止损（loop_detected）；"
          f"无闸白烧 {unguarded['llm_calls']} 次、多烧 "
          f"{out['burn_delta']['tokens_in']} tokens 才被步数熔断兜住")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
