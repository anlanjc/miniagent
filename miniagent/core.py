"""Agent 循环（Agent Loop）——本框架的心脏。

双模式实现同一条循环：
- react 模式：文本协议（Thought/Action/Action Input/Final Answer），任何模型都能跑
- fc 模式：原生 function calling（模型吐结构化 tool_calls），更可靠但依赖模型能力

每一步产出结构化 AgentEvent，供 SSE 流式、trace 与测试断言。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from .context import ContextConfig, compress_messages
from .guard import GuardConfig, LoopGuard, MaxStepsExceeded, cap_tool_result
from .llm import LLMError, LLMProvider, ToolCallReq
from .parallel import ParallelToolConfig, execute_tools_async
from .tools import ToolError, ToolRegistry

REACT_SYSTEM = """你是通过工具解决问题的 Agent。严格按以下格式之一回复：

Thought: <一步推理>
Action: <工具名>
Action Input: <JSON 对象，如 {"q": "身高"}>

或任务完成时：

Thought: <总结推理>
Final Answer: <最终答案>

规则：Action Input 必须是合法 JSON；一次只调一个工具；不要编造观察结果。"""

FC_SYSTEM = "你是通过工具解决问题的 Agent。需要外部信息或计算时调用工具；完成后直接给出最终回答。"

LOOP_REMINDER = (
    "检测到你连续 {n} 次用相同参数调用相同工具。请换一种方法，或直接给出 Final Answer。"
)

PARSE_RETRY_HINT = (
    "你的上一条回复不符合协议格式（需要 Thought/Action/Action Input 或 Final Answer）。"
    "请严格按格式重新回复。"
)


@dataclass
class AgentEvent:
    """循环的每一步动作都变成事件：SSE 流式与 trace 的统一货币。"""
    type: str          # thought / tool_call / observation / compression / final / error
    payload: str
    step: int
    ts: float = field(default_factory=time.time)

    def to_json(self) -> str:
        return json.dumps(
            {"type": self.type, "payload": self.payload, "step": self.step, "ts": self.ts},
            ensure_ascii=False,
        )


@dataclass
class AgentResult:
    final: str | None
    events: list[AgentEvent]
    steps: int
    tokens_in: int
    tokens_out: int
    run_id: str
    stopped_reason: str = "completed"   # completed / max_steps / loop_detected / llm_error


@dataclass
class AgentConfig:
    mode: str = "react"              # react / fc
    guard: GuardConfig = field(default_factory=GuardConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    compress_keywords: list[str] = field(default_factory=list)  # 压缩保留检查的关键词
    parallel_tools: ParallelToolConfig | None = None  # fc 多工具批并行执行；None=串行（默认，零行为变化）


_REACT_ACTION = re.compile(
    r"Action:\s*(?P<name>[\w.-]+)\s*\nAction Input:\s*(?P<input>\{.*?\})", re.DOTALL
)


def _parse_react(text: str) -> tuple[str | None, ToolCallReq | None]:
    """解析 react 文本协议。返回 (final_answer 或 None, tool_call 或 None)。

    都为 None 表示格式不合法，由调用方回灌纠错提示。
    """
    if "Final Answer:" in text:
        return text.split("Final Answer:", 1)[1].strip(), None
    m = _REACT_ACTION.search(text)
    if m:
        try:
            args = json.loads(m.group("input"))
        except json.JSONDecodeError:
            return None, None
        if not isinstance(args, dict):
            return None, None
        return None, ToolCallReq(name=m.group("name"), arguments=args)
    return None, None


class Agent:
    """Agent 执行器：task 进，AgentResult 出，中间全是事件。

    tracer 钩子会在每个事件后收到 (event, messages)——API 层用它做 SSE，
    测试用它断言事件序列，未来接 AgentEval 只需挂一个 tracer。
    """

    def __init__(
        self,
        llm: LLMProvider,
        registry: ToolRegistry,
        config: AgentConfig | None = None,
        tracers: list[Callable[[AgentEvent, list[dict]], None]] | None = None,
        checkpoint=None,
        summarizer: LLMProvider | None = None,
        gate=None,
    ):
        self.llm = llm
        self.registry = registry
        self.config = config or AgentConfig()
        self.tracers = tracers or []
        self.checkpoint = checkpoint
        self.gate = gate
        # 摘要器独立于主循环 provider：压缩调用不与主循环的消息序列竞争
        self.summarizer = summarizer or llm

    # ------------------------------------------------------------------ #

    def _emit(self, events: list[AgentEvent], etype: str, payload: str, step: int,
              messages: list[dict]) -> None:
        ev = AgentEvent(type=etype, payload=payload, step=step)
        events.append(ev)
        for t in self.tracers:
            t(ev, messages)

    def _invoke_tool(self, req: ToolCallReq) -> tuple[str, str]:
        """工具调用的纯执行部分（无事件）：权限闸 + 受控执行 + 限长。

        返回 (观察值, 事件类型)——权限拒绝用独立事件类型留痕（test_permissions 断言）。
        并行路径也复用它——并发线程里不能直接操作事件列表。
        """
        try:
            tool = self.registry.get(req.name)
        except ToolError as e:
            return f"[工具错误] {e}", "observation"
        if self.gate is not None:
            allowed, reason, level = self.gate.check(tool, req.arguments)
            if not allowed:
                return f"[权限拒绝] {tool.name}: {reason}", "permission_denied"
        try:
            observation = tool.invoke(req.arguments)
        except ToolError as e:
            observation = f"[工具错误] {e}"
        observation, _ = cap_tool_result(observation, self.config.guard.single_result_token_cap)
        return observation, "observation"

    def _execute_tool(self, req: ToolCallReq, step: int, events: list[AgentEvent],
                      messages: list[dict]) -> str:
        """执行一次工具调用：护栏限长 + 事件留痕。ToolError 也作为观察值回灌
        （让模型看到错误并自行纠正，而不是整个循环崩掉）。"""
        self._emit(events, "tool_call",
                   f"{req.name} {json.dumps(req.arguments, ensure_ascii=False)}", step, messages)
        observation, etype = self._invoke_tool(req)
        self._emit(events, etype, observation, step, messages)
        return observation

    # ------------------------------------------------------------------ #

    def run(self, task: str, run_id: str | None = None) -> AgentResult:
        """跑完一个任务。run_id 相同且存在 checkpoint 时从断点续跑。"""
        run_id = run_id or uuid.uuid4().hex[:12]
        cfg = self.config
        tool_menu = self.registry.render_prompt_menu()
        system_content = (
            f"{REACT_SYSTEM}\n\n可用工具：\n{tool_menu}"
            if cfg.mode == "react" else FC_SYSTEM
        )

        step = 0
        messages: list[dict] = []
        if self.checkpoint and (snap := self.checkpoint.load_latest(run_id)):
            messages = snap["messages"]
            step = snap["step"]
        if not messages:
            messages = [
                {"role": "system", "content": system_content},
                {"role": "user", "content": task},
            ]

        events: list[AgentEvent] = []
        guard = LoopGuard(cfg.guard.loop_window)
        tokens_in = tokens_out = 0
        stop_reason = "completed"
        final: str | None = None
        parse_retries = 0

        while True:
            # token 预算熔断：预算耗尽且尚未拿到 Final Answer 时，不再发起新的 LLM 调用
            if (cfg.guard.max_total_tokens is not None
                    and tokens_in + tokens_out >= cfg.guard.max_total_tokens):
                self._emit(events, "error",
                           f"token 预算熔断：已用 {tokens_in + tokens_out}（上限 "
                           f"{cfg.guard.max_total_tokens}），尚未得到 Final Answer，停止调用",
                           step, messages)
                stop_reason = "token_budget"
                break
            # 上下文预算：超了就压缩（压缩事件进事件流，账目可见）
            messages, comp = compress_messages(
                messages, self.summarizer, cfg.context, cfg.compress_keywords
            )
            if comp is not None:
                self._emit(events, "compression",
                           f"压缩 {comp.summarized_count} 条历史，"
                           f"{comp.before_tokens}→{comp.after_tokens} tokens，"
                           f"丢失关键词: {comp.dropped_keys or '无'}",
                           step, messages)

            try:
                schemas = (ToolRegistry(self.gate.visible_tools(self.registry)).openai_schemas()
                           if self.gate is not None else self.registry.openai_schemas())
                resp = self.llm.complete(
                    messages,
                    tools=schemas if cfg.mode == "fc" else None,
                )
            except LLMError as e:
                self._emit(events, "error", str(e), step, messages)
                stop_reason = "llm_error"
                break

            tokens_in += resp.tokens_in
            tokens_out += resp.tokens_out

            # ---- 规范化本步模型输出：final 或 一组工具请求 ----
            if cfg.mode == "fc":
                if resp.tool_calls:
                    final, reqs, ok = None, resp.tool_calls, True
                else:
                    final, reqs, ok = (resp.content or "").strip() or None, [], True
            else:
                text = resp.content or ""
                self._emit(events, "thought", text, step, messages)
                final, single_req = _parse_react(text)
                reqs, ok = ([single_req] if single_req else []), (final is not None or single_req is not None)

            if not ok:  # react 模式格式不合法 → 回灌纠错，最多 2 次
                parse_retries += 1
                if parse_retries > 2:
                    stop_reason = "llm_error"
                    self._emit(events, "error", "连续 3 次格式不合法，终止", step, messages)
                    break
                messages.append({"role": "user", "content": PARSE_RETRY_HINT})
                continue
            parse_retries = 0

            if final is not None:
                self._emit(events, "final", final, step, messages)
                break

            # ---- 执行本步全部工具请求（死循环护栏对每个请求生效）----
            looped = False
            batch: list[ToolCallReq] = []
            for req in reqs:
                if guard.record(req.name, req.arguments):
                    self._emit(events, "error",
                               LOOP_REMINDER.format(n=cfg.guard.loop_window), step, messages)
                    stop_reason = "loop_detected"
                    looped = True
                    break
                batch.append(req)
            if looped:
                break

            if cfg.parallel_tools is not None and len(batch) > 1:
                # 并行批（ADR-8）：tool_call 事件先成组发出，观察值按请求顺序成组回灌；
                # 事件序与串行的交错序不同，但消息序列的 (assistant, observation) 配对不变
                for req in batch:
                    self._emit(events, "tool_call",
                               f"{req.name} {json.dumps(req.arguments, ensure_ascii=False)}",
                               step, messages)
                outcomes = asyncio.run(
                    execute_tools_async(batch, self._invoke_tool, cfg.parallel_tools)
                )
                for req, oc in zip(batch, outcomes):
                    self._emit(events, oc.event_type, oc.observation, step, messages)
                    messages.append({
                        "role": "assistant",
                        "content": json.dumps(
                            {"tool_calls": [{"name": r.name, "arguments": r.arguments}
                                            for r in batch]},
                            ensure_ascii=False),
                    })
                    messages.append({"role": "user", "content": f"Observation: {oc.observation}"})
            else:
                assistant_calls = []
                for req in batch:
                    observation = self._execute_tool(req, step, events, messages)
                    assistant_calls.append({"name": req.name, "arguments": req.arguments})
                    messages.append({
                        "role": "assistant",
                        "content": json.dumps({"tool_calls": assistant_calls}, ensure_ascii=False),
                    })
                    messages.append({"role": "user", "content": f"Observation: {observation}"})

            step += 1
            if self.checkpoint:
                self.checkpoint.save(run_id, step, {"messages": messages, "step": step})
            if step >= cfg.guard.max_steps:
                self._emit(events, "error",
                           f"步数熔断：已 {step} 步未完成（max_steps={cfg.guard.max_steps}）",
                           step, messages)
                stop_reason = "max_steps"
                break

        return AgentResult(
            final=final, events=events, steps=step, tokens_in=tokens_in,
            tokens_out=tokens_out, run_id=run_id, stopped_reason=stop_reason,
        )
