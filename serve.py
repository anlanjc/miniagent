"""一键启动 miniagent 控制台（mock 模式，零配置）。

用法：.venv/Scripts/python serve.py [--port 8780]
打开 http://127.0.0.1:8780/ 在输入框里给 Agent 下任务即可。
演示任务示例：「把 2 和 40 相加，然后向 Agent 学习者问好」
"""
import sys

import uvicorn

from miniagent import AgentConfig, MockLLM, ToolRegistry, tool
from miniagent.api import create_app
from miniagent.llm import LLMResponse, ToolCallReq

HOST = "127.0.0.1"


def build_demo_app():
    """演示用 app：MockLLM 脚本化三步任务（加法→问候→总结）。"""

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    @tool
    def greet(name: str) -> str:
        """生成问候语"""
        return f"你好，{name}！"

    script = [
        LLMResponse(content="Thought: 先算加法\nAction: add\nAction Input: "
                     '{"a": 2, "b": 40}'),
        LLMResponse(content="Thought: 再问候\nAction: greet\nAction Input: "
                     '{"name": "Agent 学习者"}'),
        LLMResponse(content="Thought: 完成\nFinal Answer: 2+40=42；问候语已生成：你好，Agent 学习者！"),
    ]
    return create_app(
        MockLLM(script),
        ToolRegistry([add, greet]),
        AgentConfig(mode="react"),
    )


app = build_demo_app()

if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8780
    print(f"miniagent 控制台: http://{HOST}:{port}/  （Ctrl+C 停止）")
    uvicorn.run(app, host=HOST, port=port, log_level="warning")
