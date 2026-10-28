"""子 Agent 委派：父 Agent 可把子任务派给带独立上下文与独立 token 预算的子 Agent。

回答面试真题"子 Agent 递归如何不挤爆 token"：
1. 子 Agent 的上下文从子任务描述重新开始，不继承父循环的冗长历史；
2. 子 Agent 有自己的 token 预算（从父预算中切分），预算耗尽返回部分结果而不是溢出；
3. 只有摘要化的最终结果回传父上下文，子过程细节不进父窗口。
"""
from __future__ import annotations

from .core import Agent, AgentConfig
from .context import ContextConfig
from .llm import LLMProvider, estimate_tokens
from .tools import Tool, ToolRegistry, tool as tool_decorator


def make_subagent_tool(
    llm: LLMProvider,
    tools: ToolRegistry | list[Tool],
    task_hint: str = "完成父 Agent 交代的子任务",
    budget_tokens: int = 1500,
    max_steps: int = 6,
) -> Tool:
    """构造一个 `delegate_subtask` 工具。

    budget_tokens 是子 Agent 全程（事件负载）的软预算：用 tracer 累计，
    结果头部始终报告预算与实耗；预算约束通过子 Agent 独立的
    ContextConfig（max_tokens=budget_tokens）在上下文层强制生效。
    """

    registry = tools if isinstance(tools, ToolRegistry) else ToolRegistry(tools)

    def delegate_subtask(subtask: str) -> str:
        spent = {"tokens": 0}

        def budget_tracer(event, messages):
            spent["tokens"] += estimate_tokens(event.payload)

        child = Agent(
            llm=llm,
            registry=registry,
            config=AgentConfig(context=ContextConfig(max_tokens=budget_tokens)),
            tracers=[budget_tracer],
        )
        child.config.guard.max_steps = max_steps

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
        name="delegate_subtask",
        description=(
            "把一个独立的子任务委派给子 Agent 执行。子 Agent 有独立上下文和"
            f"独立 token 预算（{budget_tokens}），适合可自包含的查询/计算子问题。"
            "返回子 Agent 的摘要报告。"
        ),
    )
