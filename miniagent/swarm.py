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

MINI-33（权限闸覆盖面审计）：委派路径补齐权限闸继承——`gate=` 传入的必须是
**父 Agent 的同一个 gate 对象**（共享审计表与 confirmer/hub，子层审批请求天然
路由进父的 SSE/审批端点，可被决议）。禁止给子 Agent 新建独立 hub：独立 confirmer
没有外部决议通道，其挂起的审批永不可决（fail-safe 超时默认拒绝）。缺省 gate=None
零行为变化（兼容既有调用点）。子层拒绝凭证此前只留在子事件流里（父事件流看不到
子 permission_denied），现摘要头带"权限拒绝 N 次"计数——审计链在委派层不断链。

MINI-40（委派子过程可观测）：父工具执行窗口内，子事件经 core._DELEGATION_SINK
缝以 "delegation" 类型转发进父 run 的事件流（SSE/记录/trace 全链可见）——
"看得见但不进父窗口"：子过程可观测与上下文不污染并存，本模块原则 3 不破。
"""
from __future__ import annotations

from .context import ContextConfig
from .core import _DELEGATION_SINK, Agent, AgentConfig, AgentEvent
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
    gate=None,
) -> Tool:
    """构造一个 `delegate_subtask` 工具。

    budget_tokens 是子 Agent 全程的硬预算：GuardConfig.max_total_tokens 在循环顶
    熔断（预算耗尽不再发起新 LLM 调用，stopped_reason="token_budget"），
    ContextConfig(max_tokens=budget_tokens) 在上下文层强制压缩；tracer 累计的
    事件负载口径照常写进报告头。

    gate（MINI-33）：子 Agent 的权限闸。应传**父 Agent 的同一个 gate 对象**——
    共享审计表（audit）与 confirmer/hub（子层的审批请求由父侧端点决议）；
    None = 子 Agent 无权限闸（与历史行为一致，工具全放行）。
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

        # MINI-40：委派子过程可观测——父工具执行窗口内（core._DELEGATION_SINK）
        # 有转发缝时，子事件以 "delegation" 类型转发进父 run 的事件流
        # （SSE/记录/trace 免费获得）。只进事件流不进父模型窗口；sink 为 None
        # （缺省/窗口外）时不追加，零行为变化。
        child_tracers = [budget_tracer]
        sink = _DELEGATION_SINK.get()
        if sink is not None:
            child_tracers.append(lambda event, messages: sink(event))

        child = Agent(
            llm=llm,
            registry=child_registry,
            config=AgentConfig(
                context=ContextConfig(max_tokens=budget_tokens),
                guard=GuardConfig(max_total_tokens=budget_tokens, max_steps=max_steps),
            ),
            tracers=child_tracers,
            gate=gate,
        )

        # MINI-33：审计链不断链——快照共享审计表的长度，本次委派结束后统计新增的
        # 拒绝数写进摘要头（父事件流看不到子层 permission_denied 事件，这是子层
        # 拦截对父可见的唯一通道）。并发委派下其他线程可能同时追加审计（GIL 下
        # append 原子、计数不丢，但跨线程的边界归属是近似口径——如实声明）。
        audit_before = len(gate.audit) if gate is not None else 0
        result = child.run(f"{task_hint}\n\n子任务：{subtask}")
        denied = 0
        if gate is not None:
            denied = sum(1 for e in gate.audit[audit_before:] if not e.get("granted"))

        # MINI-43：子 token 真实账目终局事件——摘要头的"实耗"是事件负载估算口径
        # （budget_tracer），真实 usage（result.tokens_in/out）经 delegation 转发
        # 缝发一条 tokens 终局事件，服务层聚合进 run 记录 sub_tokens（多 Agent
        # 成本观测闭环："这次 run 一共烧了多少，其中子 Agent 占多少"）。窗口外
        # sink=None 时静默跳过（零行为变化）。
        if sink is not None:
            sink(AgentEvent(type="tokens",
                            payload=f"in={result.tokens_in} out={result.tokens_out}",
                            step=result.steps))

        summary = result.final or (
            f"[子任务未完成] 已推进 {result.steps} 步，最后事件: "
            f"{result.events[-1].payload[:200] if result.events else '无'}"
        )
        used = spent["tokens"]
        header = (f"[子Agent报告] 预算 {budget_tokens} tokens，实耗 {used}，"
                  f"状态 {result.stopped_reason}")
        if denied:
            header += f"，权限拒绝 {denied} 次（详见共享审计表）"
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
