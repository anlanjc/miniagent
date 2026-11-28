"""单机控制台演示服务：uvicorn 起 API + 控制台页（含 trace 归因面板）。

运行：.venv/Scripts/python examples/serve.py → 浏览器打开 http://127.0.0.1:8000
LLM 是循环脚本 MockLLM（thought → add 工具 → final，任意任务同轨迹），全 mock
零 token 零网络——演示 SSE 真流式与 /runs/{id}/trace 归因面板的最短路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn  # noqa: E402

from miniagent import AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool  # noqa: E402
from miniagent.api import create_app  # noqa: E402


@tool
def add(a: int, b: int) -> str:
    """两数相加"""
    return str(a + b)


class LoopingMockLLM(MockLLM):
    """脚本弹完后按序重填（演示服务循环响应任意任务）。"""

    def __init__(self, script: list[LLMResponse]):
        super().__init__(script)
        self._source = list(script)

    def complete(self, messages, tools=None) -> LLMResponse:
        if not self._script:
            self._script = [LLMResponse(content=r.content, tool_calls=list(r.tool_calls))
                            for r in self._source]
        return super().complete(messages, tools)


def main() -> None:
    llm = LoopingMockLLM([
        LLMResponse(content="Thought: 我来把两个数相加\n"
                            "Action: add\nAction Input: {\"a\": 2, \"b\": 40}"),
        LLMResponse(content="Thought: 已算完\nFinal Answer: 2 + 40 = 42"),
    ])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    print("控制台: http://127.0.0.1:8000  （Ctrl+C 退出）")
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")


if __name__ == "__main__":
    main()
