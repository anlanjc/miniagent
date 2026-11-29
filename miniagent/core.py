"""Agent 循环（Agent Loop）——本框架的心脏。

双模式实现同一条循环：
- react 模式：文本协议（Thought/Action/Action Input/Final Answer），任何模型都能跑
- fc 模式：原生 function calling（模型吐结构化 tool_calls），更可靠但依赖模型能力

每一步产出结构化 AgentEvent，供 SSE 流式、trace 与测试断言。
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from itertools import islice
from typing import Literal

from .context import ContextConfig, compress_messages
from .guard import GuardConfig, LoopGuard, cap_tool_result
from .llm import LLMError, LLMProvider, ToolCallReq
from .parallel import ParallelToolConfig, ToolOutcome, execute_tools_async
from .tools import ToolError, ToolRegistry

REACT_SYSTEM = """你是通过工具解决问题的 Agent。严格按以下格式之一回复：

Thought: <一步推理>
Action: <工具名>
Action Input: <JSON 对象，如 {"q": "身高"}>

或任务完成时：

Thought: <总结推理>
Final Answer: <最终答案>

规则：Action Input 必须是合法 JSON；一次只调一个工具；Observation 只由系统在真实
执行工具后提供——绝不自己生成 Observation，也绝不在未调用工具的情况下声称已完成
写入等操作。"""

FC_SYSTEM = "你是通过工具解决问题的 Agent。需要外部信息或计算时调用工具；完成后直接给出最终回答。"

LOOP_REMINDER = (
    "检测到你连续 {n} 次用相同参数调用相同工具。请换一种方法，或直接给出 Final Answer。"
)

PARSE_RETRY_HINT = (
    "你的上一条回复不符合协议格式（需要 Thought/Action/Action Input 或 Final Answer）。"
    "请严格按格式重新回复。"
)

# 协议恢复提示（回注 Observation 时附带，一次性纠正模型的协议漂移）
FC_RECOVERY_NOTE = (
    "\n[系统] 你上一条回复输出了 function calling JSON（tool_calls）。本任务使用 "
    "Thought/Action 文本协议，系统已兼容解析并真实执行；请继续用文本协议回复，"
    "不要再直接输出 JSON。"
)

HALLUC_OBS_NOTE = (
    "\n[系统] 检测到你在回复中自行生成了 Observation——Observation 只能由系统在真实执行"
    "工具后提供。系统已真实执行你的 Action，以上是真实结果，请基于它继续，"
    "不要再编造观察结果。"
)

CLAIM_VERIFY_HINT = (
    "写后校验未通过：你的最终回答声称已写入 {paths}，但本任务的事件流中没有对应的成功"
    "工具调用记录。Observation 不能由模型自行生成。请真正调用写文件工具完成写入，"
    "或如实修改最终回答。"
)

# 幻觉写入防御（第二层）：final 声称写入的文件必须能在事件流中找到成功工具调用凭证
CLAIM_WRITE_RE = re.compile(
    r"(?:已写入|写入|保存到|保存至|写进)(?:到|至)?\s*(?:文件)?\s*[「“\"']?"
    r"([\w./\\-]+\.(?:txt|md|json|jsonl|csv|log|html|xml|ya?ml))"
)
CLAIM_VERIFY_MAX_RETRIES = 2
FC_JSON_MAX_CALLS = 10  # 单条串扰 JSON 解析出的工具请求数上限（防幻觉批调用）

# MINI-40（委派子过程可观测）：委派执行窗口对子 Agent 事件开放的转发缝。
# swarm.make_subagent_tool 在子 Agent 上追加的转发 tracer 从这里取回调，把子事件
# 以 "delegation" 类型转发进父 run 的事件流（经 _emit → tracers → SSE/记录/trace
# 全链免费获得）。关键语义：**只进事件流，不进父模型窗口**（events≠messages，
# swarm 设计原则 3 不破）；幻觉写入防御不受污染（_unbacked_write_claims 只认
# type=="tool_call"，子 Agent 的写文件凭证不会被误用作父 final 的背书）。
# 作用域：仅在父工具执行窗口内可见（_execute_tool 串行窗 / fc 并行批窗，
# asyncio.run_in_executor 拷贝上下文 → 池线程内同样可读）；窗口外为 None =
# 零委派零行为变化。delegation 事件不计入父 token 账目（记账走 LLMResponse usage）。
_DELEGATION_SINK: "contextvars.ContextVar[Callable | None]" = contextvars.ContextVar(
    "miniagent_delegation_sink", default=None)


@dataclass
class AgentEvent:
    """循环的每一步动作都变成事件：SSE 流式与 trace 的统一货币。"""
    type: str          # thought / tool_call / observation / permission_denied / compression / final / error / recovery / delegation（MINI-40 委派子过程转发）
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
    # completed / max_steps / loop_detected / llm_error / token_budget / cancelled
    stopped_reason: str = "completed"
    # MINI-18：每次 LLM 迭代一张耗时记录（compress/llm/tools 三段毫秒数 + outcome）
    # ——长程任务变慢的归因（LLM 慢还是工具慢还是压缩频繁）从"事件时间线人肉推"
    # 变成结构化数据，api 层 /runs/{id}/trace 直接消费
    timings: list[dict] = field(default_factory=list)


@dataclass
class AgentConfig:
    # MINI-10（评审4.0）：mode 白名单收敛 Literal["react","fc"]（dataclass 注解仅作
    # 文档，运行时校验在 Agent.__init__——此前接受任意字符串，拼写变体静默落入
    # 『FC 提示词却无 tools schema』的混合降级分支）
    mode: Literal["react", "fc"] = "react"
    guard: GuardConfig = field(default_factory=GuardConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    compress_keywords: list[str] = field(default_factory=list)  # 压缩保留检查的关键词
    parallel_tools: ParallelToolConfig | None = None  # fc 多工具批并行执行；None=串行（默认，零行为变化）
    # MINI-1（评审4.0）：串行路径（react 单工具 / fc 单调用 / 默认串行）此前被
    # Tool.invoke 硬编码缺省 30s 卡死——delegate_subtask 一次调用 = 子 Agent 完整
    # 多步 LLM 往返，真模型下几乎必然超时（孤儿线程继续烧 token）。超时改为可配：
    # tool_timeout 为全局缺省（30.0 与 Tool.invoke 旧默认一致，零漂移），
    # tool_timeouts 按工具名覆盖（长任务放行通道，swarm 侧推荐值见
    # swarm.delegate_tool_timeouts()）。并行批路径不受影响（仍走 MA-1 的
    # ParallelToolConfig.timeout 透传）。
    tool_timeout: float = 30.0
    tool_timeouts: dict[str, float] = field(default_factory=dict)


_REACT_ACTION = re.compile(
    r"Action:\s*(?P<name>[\w.-]+)\s*\nAction Input:\s*", re.DOTALL
)


def _action_from_match(m: re.Match) -> ToolCallReq | None:
    """Action 头匹配 → 工具请求（参数必须是合法 JSON dict，否则 None）。

    MINI-16（demo_mcp 驱动）：参数体用 raw_decode 平衡匹配取代旧的
    `\\{.*?\\}` 非贪婪正则——嵌套对象（time: {"mode": "all"}）会被截到
    第一个 '}'，合法 JSON 沦为解析失败 → 格式重试 → 白白多烧两轮。
    raw_decode 从 '{' 起解析第一个完整 JSON 值，尾部多余文本（如模型自造的
    Observation 行）天然忽略。
    """
    rest = m.string[m.end():]
    stripped = rest.lstrip()
    if not stripped.startswith("{"):
        return None
    start = m.end() + (len(rest) - len(stripped))
    try:
        args, _ = json.JSONDecoder().raw_decode(m.string[start:])
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict):
        return None
    return ToolCallReq(name=m.group("name"), arguments=args)


def _extract_fc_json_calls(text: str) -> list[ToolCallReq] | None:
    """协议串扰容错：react 输出里混入原生 function calling JSON 时直接解析为工具请求。

    背景（2026-10-29 真模型评测，5/30 失败）：react 模式的消息史里 assistant 侧被镜像成
    {"tool_calls": ...}，模型步数一多会反过来以 FC JSON 回复——参数全对，旧机制只会
    报"格式不合法"并重试，模型固执重发同一 JSON 直到熔断。改为检测到 tool_calls
    JSON 直接解析执行：扫描文本左起最多 20 个 '{'，raw_decode 取平衡 JSON 中第一个
    带 tool_calls 键的 dict；兼容 OpenAI 形态（function.name / arguments 为 JSON 字符串）。
    返回 None 表示不是 FC 串扰，走原有格式重试路径。
    """
    if '"tool_calls"' not in text:
        return None
    decoder = json.JSONDecoder()
    for start in islice((i for i, ch in enumerate(text) if ch == "{"), 20):
        try:
            obj, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if not (isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list)):
            continue
        reqs: list[ToolCallReq] = []
        for item in obj["tool_calls"][:FC_JSON_MAX_CALLS]:
            if not isinstance(item, dict):
                continue
            fn = item["function"] if isinstance(item.get("function"), dict) else item
            name, raw_args = fn.get("name"), fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    raw_args = None
            if isinstance(name, str) and name and isinstance(raw_args, dict):
                reqs.append(ToolCallReq(name=name, arguments=raw_args))
        return reqs or None
    return None


def _parse_react(text: str) -> tuple[str | None, ToolCallReq | None]:
    """解析 react 文本协议。返回 (final_answer 或 None, tool_call 或 None)。

    都为 None 表示格式不合法，由调用方回灌纠错提示（或先走串扰/幻觉防御）。
    """
    if "Final Answer:" in text:
        return text.split("Final Answer:", 1)[1].strip(), None
    m = _REACT_ACTION.search(text)
    if m:
        req = _action_from_match(m)
        if req is not None:
            return None, req
    return None, None


def _call_ids(reqs: list[ToolCallReq], run_id: str, step: int) -> list[str]:
    """严格协议的 tool_call id：优先用模型自带的 id（tool 响应必须原样带回
    tool_call_id，严格端点按 id 配对）；MockLLM 等无 id 来源时合成确定性 id
    （call_<run_id>_<step>_<序号>），测试断言可复现。"""
    return [r.id or f"call_{run_id}_{step:03d}_{i}" for i, r in enumerate(reqs)]


def _assistant_tool_calls_msg(reqs: list[ToolCallReq], ids: list[str],
                              content: str | None = None) -> dict:
    """OpenAI 规范的 assistant.tool_calls 消息（MINI-14 严格 fc 协议）。"""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {"id": cid, "type": "function",
             "function": {"name": r.name,
                          "arguments": json.dumps(r.arguments, ensure_ascii=False)}}
            for cid, r in zip(ids, reqs, strict=True)
        ],
    }


def _normalize_outcome(oc: ToolOutcome) -> tuple[str, str]:
    """MA-5（评审 2.0）：失败观察值（工具错误/并行超时）在发射前归一为 [工具错误] 前缀。

    写后校验（_unbacked_write_claims）的成功凭证判据只认前缀表——并行路径的超时
    占位若以「[工具超时] …」原样发射且 event_type 仍为 observation，会被误判为
    成功凭证，final 的幻觉写入被静默放行（串行同场景是「[工具错误]…执行超时」，
    串/并行结论分叉）。归一后串/并行凭证判据一致。
    """
    if oc.event_type == "observation" and (oc.timed_out or oc.error is not None):
        body = oc.observation
        for prefix in ("[工具超时]", "[工具错误]"):
            if body.startswith(prefix):
                body = body[len(prefix):].lstrip()
                break
        return (f"[工具错误] {body}" if body else "[工具错误]"), "observation"
    return oc.observation, oc.event_type


def _unbacked_write_claims(final: str, events: list[AgentEvent]) -> list[str]:
    """幻觉写入防御（第二层）：final 声称写入的文件，必须能在本 run 的事件流里找到
    一次成功的工具调用（tool_call 参数中出现该文件名）作为凭证。

    成功 = 紧随其后的观察事件是 observation 且不是工具错误/权限拒绝。
    返回无凭证的文件名列表（空列表 = 全部有凭证或无写入声明）。
    """
    backed: list[str] = []
    for i, ev in enumerate(events):
        if ev.type != "tool_call":
            continue
        for nxt in events[i + 1:]:
            if nxt.type in ("observation", "permission_denied"):
                if (nxt.type == "observation"
                        and not nxt.payload.startswith(("[工具错误]", "[权限拒绝]"))):
                    backed.append(ev.payload)
                break
    unbacked: list[str] = []
    for path in dict.fromkeys(CLAIM_WRITE_RE.findall(final)):
        if not any(path in p for p in backed):
            unbacked.append(path)
    return unbacked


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
        cancel_event: threading.Event | None = None,
    ):
        self.llm = llm
        self.registry = registry
        self.config = config or AgentConfig()
        # MINI-10（评审4.0）：mode 白名单校验——cfg.mode=="react"（文本协议提示词）
        # 与 =="fc"（tools schema）两处精确比较，任意拼写变体（"React"/"fcreact"）
        # 会拼出『FC 提示词却无 tools schema』的混合降级分支，构造时即拒绝。
        if self.config.mode not in ("react", "fc"):
            raise ValueError(
                f"未知 mode: {self.config.mode!r}（仅支持 'react' / 'fc'）")
        self.tracers = tracers or []
        self.checkpoint = checkpoint
        self.gate = gate
        # MINI-23（TAKEOVER N2 续）：协作式取消上收到 Agent 本体——循环顶与
        # 工具执行前两个检查点（此前只在 API 层用 CancellableLLM 拦 LLM 调用
        # 入口）。语义：线程不可强杀（ADR-4），在飞的调用自然完成；取消保证
        # 的是"不再发起新调用/不再执行新工具"，stopped_reason=cancelled，
        # checkpoint 留现场可续跑。完整子进程强杀仍是 N3（投递后）。
        self.cancel_event = cancel_event
        # 摘要器独立于主循环 provider：压缩调用不与主循环的消息序列竞争
        self.summarizer = summarizer or llm

    # ------------------------------------------------------------------ #

    def _emit(self, events: list[AgentEvent], etype: str, payload: str, step: int,
              messages: list[dict]) -> None:
        ev = AgentEvent(type=etype, payload=payload, step=step)
        events.append(ev)
        for t in self.tracers:
            t(ev, messages)

    def _invoke_tool(self, req: ToolCallReq, timeout: float | None = None) -> tuple[str, str]:
        """工具调用的纯执行部分（无事件）：权限闸 + 受控执行 + 限长。

        返回 (观察值, 事件类型)——权限拒绝用独立事件类型留痕（test_permissions 断言）。
        并行路径也复用它——并发线程里不能直接操作事件列表。
        timeout 非空时透传给内层 tool.invoke（MA-1：内外超时一致，被困线程的寿命
        由内层超时兜住，而不是固定 30s）；timeout 缺省（串行路径）时按 AgentConfig
        解析（MINI-1）：全局 tool_timeout + 按工具名 tool_timeouts 覆盖——delegate
        类长任务不再被硬编码 30s 卡死，缺省 30.0 与旧路径一致（零漂移）。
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
            if timeout is None:
                timeout = (self.config.tool_timeouts or {}).get(
                    req.name, self.config.tool_timeout)
            observation = tool.invoke(req.arguments, timeout=timeout)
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
        # MINI-40：串行路径的委派转发窗口——子 Agent（在 tool.invoke 内同步运行）
        # 的事件经 sink 以 "delegation" 类型进本 run 事件流；finally 保证异常路径
        # 也不泄漏（ContextVar.set 会留在当前上下文，必须显式 reset）
        token = _DELEGATION_SINK.set(
            lambda ev: self._emit(events, "delegation",
                                  f"[子Agent] {ev.type}: {ev.payload}", ev.step, messages))
        try:
            observation, etype = self._invoke_tool(req)
        finally:
            _DELEGATION_SINK.reset(token)
        self._emit(events, etype, observation, step, messages)
        return observation

    def _hallucinated_obs_guard(self, text: str, events: list[AgentEvent],
                                step: int, messages: list[dict]) -> list[ToolCallReq]:
        """幻觉 Observation 防御（第一层）：模型回复里自行生成 Observation 且其后夹带
        未执行的 Action——真实执行该 Action 并回注结果，不接受被污染的 Final Answer。

        触发条件收紧为 Observation 出现在 Action 块之后（Thought 里叙述式引用上一步
        观察不触发）；Action 不可解析时不拦截（交给写后校验层或格式重试）。
        """
        act = _REACT_ACTION.search(text)
        if act is None or text.find("Observation:") <= act.end():
            return []
        req = _action_from_match(act)
        if req is None:
            return []
        self._emit(events, "recovery",
                   f"幻觉 Observation 防御：模型自行生成 Observation 且夹带未执行的 "
                   f"Action（{req.name}），已真实执行并回注真实结果，不接受被污染的 final",
                   step, messages)
        return [req]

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
        claim_retries = 0
        loop_reminder_given = False   # MINI-7：两段式护栏——提醒每 run 只发一次
        # MINI-18：步级耗时归因——每次 LLM 迭代一张记录（压缩/LLM/工具三段 + outcome）
        timings: list[dict] = []
        rec: dict | None = None

        def _open_rec(step_no: int, compress_ms: float) -> None:
            nonlocal rec
            rec = {"step": step_no, "compress_ms": round(compress_ms, 2),
                   "llm_ms": None, "tools_ms": None, "outcome": "in_flight",
                   # MINI-29：步级 token 归因——LLM 主调用与压缩摘要两笔账分开记
                   "tokens": {"llm_in": 0, "llm_out": 0, "comp_in": 0, "comp_out": 0}}

        def _close_rec(outcome: str) -> None:
            nonlocal rec
            if rec is None:
                rec = {"step": step, "compress_ms": 0.0,
                       "llm_ms": None, "tools_ms": None,
                       "tokens": {"llm_in": 0, "llm_out": 0, "comp_in": 0, "comp_out": 0}}
            rec["outcome"] = outcome
            timings.append(rec)
            rec = None

        while True:
            # MINI-23：协作式取消检查点①（循环顶，LLM 调用发起前）——
            # 线程不可强杀（ADR-4），取消保证的是不再发起新调用
            if self.cancel_event is not None and self.cancel_event.is_set():
                _close_rec("cancelled")
                self._emit(events, "error",
                           "协作式取消：收到取消信号，不再发起新调用"
                           "（在飞调用自然完成，现场已落 checkpoint 可续跑）",
                           step, messages)
                if self.checkpoint:
                    self.checkpoint.save(run_id, step, {"messages": messages, "step": step})
                stop_reason = "cancelled"
                break
            # token 预算熔断：预算耗尽且尚未拿到 Final Answer 时，不再发起新的 LLM 调用
            if (cfg.guard.max_total_tokens is not None
                    and tokens_in + tokens_out >= cfg.guard.max_total_tokens):
                _close_rec("token_budget")
                self._emit(events, "error",
                           f"token 预算熔断：已用 {tokens_in + tokens_out}（上限 "
                           f"{cfg.guard.max_total_tokens}），尚未得到 Final Answer，停止调用",
                           step, messages)
                stop_reason = "token_budget"
                break
            # 上下文预算：超了就压缩（压缩事件进事件流，账目可见）
            _t0 = time.perf_counter()
            messages, comp = compress_messages(
                messages, self.summarizer, cfg.context, cfg.compress_keywords
            )
            compress_ms = (time.perf_counter() - _t0) * 1000
            _open_rec(step, compress_ms)
            if comp is not None:
                # MA-7：摘要调用的 token 开销并入预算总账——max_total_tokens 熔断
                # 覆盖压缩开销（否则压缩调用绕过熔断，真模型下成本失控）
                tokens_in += comp.summary_tokens_in
                tokens_out += comp.summary_tokens_out
                # MINI-29：摘要开销同时记进本步 rec（与 LLM 主调用分开归因）
                rec["tokens"]["comp_in"] += comp.summary_tokens_in
                rec["tokens"]["comp_out"] += comp.summary_tokens_out
                self._emit(events, "compression",
                           f"压缩 {comp.summarized_count} 条历史，"
                           f"{comp.before_tokens}→{comp.after_tokens} tokens，"
                           f"丢失关键词: {comp.dropped_keys or '无'}",
                           step, messages)

            _t0 = time.perf_counter()
            try:
                schemas = (ToolRegistry(self.gate.visible_tools(self.registry)).openai_schemas()
                           if self.gate is not None else self.registry.openai_schemas())
                resp = self.llm.complete(
                    messages,
                    tools=schemas if cfg.mode == "fc" else None,
                )
            except LLMError as e:
                rec["llm_ms"] = round((time.perf_counter() - _t0) * 1000, 2)
                _close_rec("llm_error")
                self._emit(events, "error", str(e), step, messages)
                stop_reason = "llm_error"
                break
            rec["llm_ms"] = round((time.perf_counter() - _t0) * 1000, 2)

            tokens_in += resp.tokens_in
            tokens_out += resp.tokens_out
            # MINI-29：主 LLM 调用的两笔账记进本步 rec（步级 token 归因）
            rec["tokens"]["llm_in"] += resp.tokens_in
            rec["tokens"]["llm_out"] += resp.tokens_out

            # ---- 规范化本步模型输出：final 或 一组工具请求 ----
            recovery_note: str | None = None
            mirror_text: str | None = None
            if cfg.mode == "fc":
                if resp.tool_calls:
                    reqs = resp.tool_calls
                    # MINI-6（评审4.0）：fc 主路径此前对原生 tool_calls 无批大小上限
                    # ——模型一条响应可携带任意多工具请求，串行路径单步无界次执行
                    # （每条最长 tool_timeout 秒，单步墙钟无界）。串扰路径同场景早有
                    # FC_JSON_MAX_CALLS=10『防幻觉批调用』（_extract_fc_json_calls），
                    # 主路径语义对齐：超限截断到前 N 个 + error 事件留痕（可观察）。
                    if len(reqs) > FC_JSON_MAX_CALLS:
                        self._emit(events, "error",
                                   f"fc 单步 tool_calls {len(reqs)} 个，超批上限 "
                                   f"{FC_JSON_MAX_CALLS}（防幻觉批调用），"
                                   f"已截断执行前 {FC_JSON_MAX_CALLS} 个",
                                   step, messages)
                        reqs = reqs[:FC_JSON_MAX_CALLS]
                    final, ok = None, True
                else:
                    final, reqs, ok = (resp.content or "").strip() or None, [], True
            else:
                text = resp.content or ""
                self._emit(events, "thought", text, step, messages)
                final, single_req = _parse_react(text)
                reqs: list[ToolCallReq] = []
                mirror_text = text
                if final is not None:
                    # 幻觉 Observation 防御（第一层）：模型在回复里自行生成 Observation，
                    # 且其后夹带一个被 "Final Answer:" 截断吞掉的 Action——真实执行它，
                    # 不接受被污染的 final（真模型评测 m4 的失败模式）
                    if "Observation:" in text:
                        reqs = self._hallucinated_obs_guard(text, events, step, messages)
                        if reqs:
                            final, recovery_note = None, HALLUC_OBS_NOTE
                            # 幻觉文本不回灌历史：镜像截断到自造 Observation 之前，
                            # 只保留干净的 Thought/Action 区段
                            mirror_text = text[:text.find("Observation:")].rstrip()
                if not reqs and single_req is not None:
                    reqs = [single_req]
                if not reqs and final is None:
                    # 协议串扰容错：FC JSON 直接解析执行，而不是报错重试（评测 c4/c7/m3/m5/m6）
                    fc_calls = _extract_fc_json_calls(text)
                    if fc_calls:
                        reqs = fc_calls
                        recovery_note = FC_RECOVERY_NOTE
                        self._emit(events, "recovery",
                                   f"协议串扰容错：react 输出为 function calling JSON，"
                                   f"已直接解析为 {len(fc_calls)} 个工具调用执行",
                                   step, messages)
                ok = final is not None or bool(reqs)

            if not ok:  # react 模式格式不合法 → 回灌纠错，最多 2 次
                parse_retries += 1
                if parse_retries > 2:
                    _close_rec("parse_exhausted")
                    stop_reason = "llm_error"
                    self._emit(events, "error", "连续 3 次格式不合法，终止", step, messages)
                    break
                _close_rec("parse_retry")
                messages.append({"role": "user", "content": PARSE_RETRY_HINT})
                continue
            parse_retries = 0

            if final is not None:
                # 幻觉写入防御（第二层）：final 声称写入的文件要有事件流凭证，
                # 无凭证先拦截回灌（重试超限则如实放行，交由结果文件判分）
                unbacked = _unbacked_write_claims(final, events)
                if unbacked and claim_retries < CLAIM_VERIFY_MAX_RETRIES:
                    claim_retries += 1
                    _close_rec("claim_verify")
                    self._emit(events, "recovery",
                               f"写后校验拦截：final 声称已写入 {unbacked}，"
                               "但事件流中无对应的成功工具调用，回灌纠错",
                               step, messages)
                    messages.append({"role": "assistant", "content": final})
                    messages.append({"role": "user",
                                     "content": CLAIM_VERIFY_HINT.format(paths="、".join(unbacked))})
                    final = None
                    continue
                if unbacked:
                    self._emit(events, "error",
                               f"写后校验重试超限仍未通过（声称写入 {unbacked}），"
                               "按原样接受 final，交由结果文件判分", step, messages)
                _close_rec("final")
                self._emit(events, "final", final, step, messages)
                break

            # ---- 执行本步全部工具请求（死循环护栏两段式，MINI-7）----
            # 契约（guard.LoopGuard docstring / README 面试六连答）：连续 loop_window 次
            # 相同 (tool, args) 判定为死循环 → 首次判环把 LOOP_REMINDER 回灌进 messages
            # 再给最后一次机会 → 仍循环才终止（stopped_reason=loop_detected）。
            looped = False
            batch: list[ToolCallReq] = []
            for req in reqs:
                if guard.record(req.name, req.arguments):
                    looped = True
                    break
                batch.append(req)
            if looped:
                if not loop_reminder_given:
                    # 两段式第一阶段：提醒回灌，本步工具调用不执行（窗口内的重复调用
                    # 无新信息且有副作用风险）。窗口不清零（guard.record 语义不动）：
                    # 提醒后模型再重复哪怕一次，下一轮 record 立即再判环 → 下方终止。
                    loop_reminder_given = True
                    self._emit(events, "recovery",
                               "死循环护栏（第一次）："
                               + LOOP_REMINDER.format(n=cfg.guard.loop_window),
                               step, messages)
                    if cfg.mode == "react":
                        messages.append({"role": "assistant", "content": mirror_text})
                    else:
                        # MINI-14 严格协议：本步请求未执行，但裸 assistant.tool_calls
                        # 后接 user 消息会被严格端点 400——为每个请求补一条说明
                        # "未执行"的 tool 响应，保持配对完整后再回灌提醒
                        ids = _call_ids(reqs, run_id, step)
                        messages.append(_assistant_tool_calls_msg(reqs, ids))
                        for cid in ids:
                            messages.append({
                                "role": "tool", "tool_call_id": cid,
                                "content": "[死循环护栏] 本次调用未执行：检测到连续"
                                           "重复调用，结果已丢弃。请更换方法或给出"
                                           "Final Answer。",
                            })
                    messages.append({"role": "user",
                                     "content": LOOP_REMINDER.format(n=cfg.guard.loop_window)})
                    # 提醒步计入步数账：max_steps 仍兜底总 LLM 轮数（预算不被提醒绕过）
                    step += 1
                    if self.checkpoint:
                        self.checkpoint.save(run_id, step, {"messages": messages, "step": step})
                    if step >= cfg.guard.max_steps:
                        self._emit(events, "error",
                                   f"步数熔断：已 {step} 步未完成"
                                   f"（max_steps={cfg.guard.max_steps}）", step, messages)
                        _close_rec("max_steps")
                        stop_reason = "max_steps"
                        break
                    _close_rec("loop_reminder")
                    continue
                # 两段式第二阶段：提醒后仍判环 → 终止
                self._emit(events, "error",
                           LOOP_REMINDER.format(n=cfg.guard.loop_window), step, messages)
                _close_rec("loop_detected")
                stop_reason = "loop_detected"
                break

            # MINI-23：协作式取消检查点②（工具执行前）——LLM 已响应但工具
            # 尚未执行：跳过整批工具（副作用不落），按取消收尾
            if self.cancel_event is not None and self.cancel_event.is_set():
                _close_rec("cancelled")
                self._emit(events, "error",
                           "协作式取消：工具执行前收到取消信号，本批调用未执行",
                           step, messages)
                if self.checkpoint:
                    self.checkpoint.save(run_id, step, {"messages": messages, "step": step})
                stop_reason = "cancelled"
                break
            _t0 = time.perf_counter()
            if cfg.parallel_tools is not None and len(batch) > 1:
                # 并行批（ADR-8）：tool_call 事件先成组发出，观察值按请求顺序成组回灌；
                # 事件序与串行的交错序不同，但消息序列的 (assistant, observation) 配对不变
                for req in batch:
                    self._emit(events, "tool_call",
                               f"{req.name} {json.dumps(req.arguments, ensure_ascii=False)}",
                               step, messages)
                # MINI-40：并行批的委派转发窗口——ContextVar 经 run_in_executor
                # 的上下文拷贝传播进池线程（_invoke_tool 在池线程内运行），池内
                # 子 Agent 事件同样可转发；messages/step 以默认参绑定批启动时刻
                # 的快照（批内不再演进，语义等价且过 B023 晚绑定告警）
                sink = lambda ev, _m=messages: self._emit(    # noqa: E731
                    events, "delegation",
                    f"[子Agent] {ev.type}: {ev.payload}", ev.step, _m)
                token = _DELEGATION_SINK.set(sink)
                try:
                    outcomes = asyncio.run(
                        execute_tools_async(
                            batch,
                            partial(self._invoke_tool, timeout=cfg.parallel_tools.timeout),
                            cfg.parallel_tools,
                        )
                    )
                finally:
                    _DELEGATION_SINK.reset(token)
                if cfg.mode == "react":
                    # react 消息镜像（ADR-9 补记）：回灌模型的真实文本而非合成的 FC JSON——
                    # 消息史不再"教"模型 FC 格式（串扰的深层根因）
                    messages.append({"role": "assistant", "content": mirror_text})
                    for _req, oc in zip(batch, outcomes, strict=True):
                        obs, etype = _normalize_outcome(oc)
                        self._emit(events, etype, obs, step, messages)
                        messages.append({"role": "user",
                                         "content": f"Observation: {obs}{recovery_note or ''}"})
                else:
                    # MINI-14 严格协议：单条 assistant.tool_calls + 按序 N 条 tool 响应
                    ids = _call_ids(batch, run_id, step)
                    messages.append(_assistant_tool_calls_msg(batch, ids))
                    for (_req, oc), cid in zip(zip(batch, outcomes, strict=True), ids, strict=True):
                        obs, etype = _normalize_outcome(oc)
                        self._emit(events, etype, obs, step, messages)
                        messages.append({"role": "tool", "tool_call_id": cid,
                                         "content": obs})
            elif cfg.mode == "react":
                messages.append({"role": "assistant", "content": mirror_text})
                for req in batch:
                    observation = self._execute_tool(req, step, events, messages)
                    messages.append({"role": "user",
                                     "content": f"Observation: {observation}{recovery_note or ''}"})
            else:
                # MINI-14 严格 role:"tool" 协议（TAKEOVER N1，PROJECT_BOOK §6 唯一
                # 遗留项）：单条 assistant.tool_calls + 每请求一条 tool 响应（OpenAI
                # 规范），替代旧的"逐步回填合成 JSON 文本"简化约定——旧约定下多请求
                # 批会产生重复 assistant 消息且无 tool_call_id 配对，严格端点拒绝。
                # react 文本镜像不动（ADR-9 结论保持）。
                ids = _call_ids(batch, run_id, step)
                messages.append(_assistant_tool_calls_msg(batch, ids, content=resp.content))
                for req, cid in zip(batch, ids, strict=True):
                    observation = self._execute_tool(req, step, events, messages)
                    messages.append({"role": "tool", "tool_call_id": cid,
                                     "content": observation})
            rec["tools_ms"] = round((time.perf_counter() - _t0) * 1000, 2)

            step += 1
            if self.checkpoint:
                self.checkpoint.save(run_id, step, {"messages": messages, "step": step})
            if step >= cfg.guard.max_steps:
                self._emit(events, "error",
                           f"步数熔断：已 {step} 步未完成（max_steps={cfg.guard.max_steps}）",
                           step, messages)
                _close_rec("max_steps")
                stop_reason = "max_steps"
                break
            _close_rec("tools")

        return AgentResult(
            final=final, events=events, steps=step, tokens_in=tokens_in,
            tokens_out=tokens_out, run_id=run_id, stopped_reason=stop_reason,
            timings=timings,
        )
