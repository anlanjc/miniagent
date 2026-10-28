"""Demo：跨会话长期记忆（miniagent × memomind 集成）。

第一轮会话自我介绍 → 换第二轮全新会话提问 → Agent 通过 recall 从长期记忆作答。
零网络（memomind 确定性组件 + MockLLM）。

运行：.venv/Scripts/python examples/demo_memory.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry
from miniagent.memory_tool import make_memory_tools
from tests.conftest import react_final, react_step


def run_session(tools, llm_script, task: str, label: str) -> str:
    agent = Agent(MockLLM(llm_script), ToolRegistry(tools), AgentConfig(mode="react"))
    result = agent.run(task)
    print(f"\n=== {label} ===")
    for ev in result.events:
        print(f"[{ev.type}] {ev.payload[:100]}")
    print(f"最终答案: {result.final}")
    return result.final or ""


def main() -> None:
    import tempfile

    db = Path(tempfile.gettempdir()) / "demo_memory.db"
    if db.exists():
        db.unlink()  # demo 从零开始

    tools = make_memory_tools(db_path=db, session_id="demo")

    run_session(
        tools,
        [react_step("记录用户信息", "remember",
                    {"fact": "我叫李雷，我主要投 Agent 开发方向的实习"})],
        "自我介绍一下你自己吧：我叫李雷，主要想投 Agent 开发方向的实习。",
        "第一轮会话：用户自我介绍（remember 落库）",
    )

    run_session(
        tools,
        [react_step("回忆用户是谁", "recall", {"query": "我叫什么名字，目标岗位是什么"}),
         react_final("根据长期记忆：你叫李雷，目标岗位是 Agent 开发方向的实习。")],
        "你还记得我是谁、我在准备什么吗？",
        "第二轮会话（全新会话）：Agent 从长期记忆召回",
    )

    print("\n说明：两轮之间没有任何对话历史传递——第二轮靠 recall 从 memomind 的")
    print("长期记忆（三元组+时序图）里召回了第一轮写入的事实。这就是跨会话记忆。")


if __name__ == "__main__":
    main()
