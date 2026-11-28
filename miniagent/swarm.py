"""子 Agent 委派：父 Agent 可把子任务派给带独立上下文与独立 token 预算的子 Agent。

回答面试真题"子 Agent 递归如何不挤爆 token"：
1. 子 Agent 的上下文从子任务描述重新开始，不继承父循环的冗长历史；
2. 子 Agent 有自己的 token 预算（从父预算中切分），预算耗尽**熔断**返回部分结果
   而不是溢出（评审 2.0 MA-8：GuardConfig.max_total_tokens 接线，事后打标升级为
   循环顶硬熔断；上下文层 ContextConfig(max_tokens) 继续负责压缩）；
3. 只有摘要化的最终结果回传父上下文，子过程细节不进父窗口；
4. 委派树最多一层：子 Agent 的工具集中**剔除 delegate_subtask**——宿主即使把
   delegate 工具注册进子层可见的 registry，子 Agent 也无法自委派（防逐层树状
   膨胀到费用失控）。

MINI-1（评审 4.0）：delegate_subtask 一次调用 = 子 Agent 完整多步循环，串行路径
若用缺省 30s 工具超时则真模型下必然超时。宿主注册 delegate 工具时应用推荐覆盖：
`AgentConfig(tool_timeouts=delegate_tool_timeouts())`（DEFAULT_DELEGATE_TIMEOUT=300s，
容纳 max_steps=6 子循环；按需可调）。注意：超时被放弃的子 Agent 线程无法强杀、
会自然跑完（无协作式取消钩子，结果被丢弃）——烧钱幅度由 budget_tokens 熔断兜底，
见 tools.py invoke 注记与 README「边界与已知限制」。
"""
from __future__ import annotations

from .context import ContextConfig
from .core import Agent, AgentConfig
from .guard import GuardConfig
from .llm import LLMProvider, estimate_tokens
from .tools import Tool, ToolRegistry
from .tools import tool as tool_decorator

DELEGATE_TOOL_NAME = "delegate_subtask"

# MINI-1：delegate 的推荐工具超时缺省。子 Agent 默认 max_steps=6，每次 LLM 往返
# 在真实 provider 下可达数十秒（httpx 超时 120s），30s 串行缺省几乎必然超时；
# 300s 足够子循环正常完成，宿主可经 delegate_tool_timeouts(timeout=...) 调整。
DEFAULT_DELEGATE_TIMEOUT = 300.0


def delegate_tool_timeouts(timeout: float = DEFAULT_DELEGATE_TIMEOUT) -> dict[str, float]:
    """构造 AgentConfig.tool_timeouts 的推荐覆盖项（MINI-1）。

    用法：`Agent(tool_llm, ToolRegistry([subagent_tool]),
    AgentConfig(tool_timeouts=delegate_tool_timeouts()))`——delegate_subtask
    拿到 300s 工具超时，其余工具保持 AgentConfig.tool_timeout 缺省 30s。
    """
    return {DELEGATE_TOOL_NAME: timeout}


def make_subagent_tool(
    llm: LLMProvider,
    tools: ToolRegistry | list[Tool],
    task_hint: str = "完成父 Agent 交代的子任务",
    budget_tokens: int = 1500,
    max_steps: int = 6,
) -> Tool:
    """构造一个 `delegate_subtask` 工具。

    budget_tokens 是子 Agent 全程的硬预算：GuardConfig.max_total_tokens 在循环顶
    熔断（预算耗尽不再发起新 LLM 调用，stopped_reason="token_budget"），
    ContextConfig(max_tokens=budget_tokens) 在上下文层强制压缩；tracer 累计的
    事件负载口径照常写进报告头。
    """

    registry = tools if isinstance(tools, ToolRegistry) else ToolRegistry(tools)
    # MA-8：从子注册表剔除 delegate_subtask——防自委派（委派树深度上限=1）
    child_registry = ToolRegistry(
        [registry.get(n) for n in registry.names() if n != DELEGATE_TOOL_NAME]
    )

    def delegate_subtask(subtask: str) -> str:
        spent = {"tokens": 0}

        def budget_tracer(event, messages):
            spent["tokens"] += estimate_tokens(event.payload)

        child = Agent(
            llm=llm,
            registry=child_registry,
            config=AgentConfig(
                context=ContextConfig(max_tokens=budget_tokens),
                guard=GuardConfig(max_total_tokens=budget_tokens, max_steps=max_steps),
            ),
            tracers=[budget_tracer],
        )

        result = child.run(f"{task_hint}\n\n子任务：{subtask}")

        summary = result.final or (
            f"[子任务未完成] 已推进 {result.steps} 步，最后事件: "
            f"{result.events[-1].payload[:200] if result.events else '无'}"
        )
        used = spent["tokens"]
        header = (f"[子Agent报告] 预算 {budget_tokens} tokens，实耗 {used}，"
                  f"状态 {result.stopped_reason}")
        if used > budget_tokens:
            header += "（超预算，结果按部分结果处理）"
        return f"{header}\n{summary}"

    return tool_decorator(
        delegate_subtask,
        name=DELEGATE_TOOL_NAME,
        description=(
            "把一个独立的子任务委派给子 Agent 执行。子 Agent 有独立上下文和"
            f"独立 token 预算（{budget_tokens}，超支熔断），适合可自包含的查询/计算"
            "子问题。返回子 Agent 的摘要报告。"
        ),
    )
