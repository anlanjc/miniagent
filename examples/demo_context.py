"""Demo 2：长任务触发上下文压缩（观察 compression 事件与 token 账目）。

python examples/demo_context.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.context import ContextConfig
from tests.conftest import react_final, react_step


class FixedSummarizer:
    """确定性摘要器：带出关键事实，模拟合格摘要模型。"""

    def complete(self, messages, tools=None):
        return LLMResponse(content="摘要：已检索到富士山海拔 3776 米；换算进行中")

    def stream(self, messages):
        yield "摘要"


def main() -> None:
    @tool
    def search(query: str) -> str:
        """检索事实"""
        return "富士山海拔 3776 米"

    @tool
    def calc(expression: str) -> str:
        """四则运算"""
        return str(eval(expression))  # demo 用途

    script = [
        react_step("查海拔", "search", {"query": "富士山"}),
        react_step("换算成英尺", "calc", {"expression": "3776*3.2808"}),
        react_step("再除以二", "calc", {"expression": "12388.8591/2"}),
        react_final("富士山海拔的一半约 6194.4 英尺"),
    ]
    # 把第一步思考拉长，确保小预算下触发压缩
    script[0] = LLMResponse(content=script[0].content + "\n（" + "需要先取得权威数据。" * 40 + "）")

    agent = Agent(
        MockLLM(script), ToolRegistry([search, calc]),
        AgentConfig(mode="react", context=ContextConfig(max_tokens=260, keep_recent=2)),
        summarizer=FixedSummarizer(),
    )
    result = agent.run("富士山海拔的一半是多少英尺？")

    for ev in result.events:
        print(f"[{ev.type}] {ev.payload[:100]}")
    print(f"\n最终答案: {result.final}")


if __name__ == "__main__":
    main()
