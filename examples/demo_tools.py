"""Demo 1：多工具确定性任务（MockLLM，零依赖直接跑）。

python examples/demo_tools.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from tests.conftest import react_final, react_step


def main() -> None:
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    @tool
    def greet(name: str) -> str:
        """生成问候语"""
        return f"你好，{name}！"

    script = [
        react_step("先做加法", "add", {"a": 2, "b": 40}),
        react_step("再生成问候", "greet", {"name": "Agent 学习者"}),
        react_final("计算完成：2+40=42；问候语：你好，Agent 学习者！"),
    ]
    agent = Agent(MockLLM(script), ToolRegistry([add, greet]), AgentConfig(mode="react"))
    result = agent.run("把 2 和 40 相加，然后向 Agent 学习者问好")

    for ev in result.events:
        print(f"[{ev.type}] {ev.payload}")
    print(f"\n最终答案: {result.final} ｜ 步数: {result.steps} ｜ "
          f"tokens: {result.tokens_in}in/{result.tokens_out}out")


if __name__ == "__main__":
    main()
