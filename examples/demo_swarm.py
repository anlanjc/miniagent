"""Demo 3：父 Agent 委派子 Agent（独立上下文 + 独立 token 预算）。

python examples/demo_swarm.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.swarm import make_subagent_tool
from tests.conftest import react_final, react_step


def main() -> None:
    # 子 Agent 有自己的 MockLLM 脚本与工具
    @tool
    def lookup(keyword: str) -> str:
        """子 Agent 的查询工具"""
        return "Python 由 Guido van Rossum 于 1991 年发布"

    child_llm = MockLLM([
        react_step("查询", "lookup", {"keyword": "python"}),
        react_final("Python 于 1991 年发布"),
    ])
    subagent_tool = make_subagent_tool(child_llm, tools=ToolRegistry([lookup]), budget_tokens=1200)

    # 父 Agent 把子任务委派出去，只拿回摘要
    parent_llm = MockLLM([
        react_step("委派给子 Agent", "delegate_subtask", {"subtask": "查 Python 的发布年份"}),
        react_final("子 Agent 查到：Python 发布于 1991 年"),
    ])
    parent = Agent(parent_llm, ToolRegistry([subagent_tool]), AgentConfig(mode="react"))
    result = parent.run("查一下 Python 的发布年份")

    for ev in result.events:
        print(f"[{ev.type}] {ev.payload[:130]}")
    print("\n说明：子过程的事件与上下文留在子 Agent 内部，父窗口只收到摘要报告。")


if __name__ == "__main__":
    main()
