"""真实模型冒烟：配好环境变量后跑一个 react 任务，观察格式违反率与工具调用。

set MINIAGENT_LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
set MINIAGENT_LLM_API_KEY=sk-xxx
set MINIAGENT_LLM_MODEL=deepseek-v4-flash-0731
python examples/real_smoke.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, OpenAICompatibleLLM, ToolRegistry, tool


def main() -> None:
    @tool
    def calc(expression: str) -> str:
        """计算四则运算，输入如 3776*3.2808"""
        allowed = set("0123456789+-*/(). ")
        if not set(expression) <= allowed:
            return "[拒绝] 非法字符"
        return str(round(eval(expression), 4))  # noqa: S307

    llm = OpenAICompatibleLLM()   # 缺环境变量会抛带指引的 LLMError
    agent = Agent(llm, ToolRegistry([calc]), AgentConfig(mode="react"))
    result = agent.run("富士山海拔 3776 米，换算成英尺是多少？（1 米 = 3.2808 英尺）")

    parse_retries = sum(1 for e in result.events if e.type == "thought") - result.steps - (
        1 if result.final else 0
    )
    _ = parse_retries   # 展示值：真模型协议格式违反率的粗估（评审口径）
    print(f"stopped_reason: {result.stopped_reason}")
    print(f"steps: {result.steps}  tokens: {result.tokens_in}in/{result.tokens_out}out")
    for ev in result.events:
        print(f"[{ev.type}] {ev.payload[:150]}")
    print(f"\n最终答案: {result.final}")
    print(f"\n（格式违反率观察：thought 事件 {sum(1 for e in result.events if e.type == 'thought')} 次，"
          f"其中因不合法被回灌纠错的重试可对比 steps 判断）")


if __name__ == "__main__":
    main()
