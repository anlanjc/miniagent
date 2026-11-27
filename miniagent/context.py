"""上下文管理（Context Engineering 的作品化模块）。

策略：system 消息与最近 keep_recent 条消息原文保留，更早的历史滚动摘要压缩。
对应面试真题："上下文压缩丢信息怎么最小化"——摘要后保留检查是关键差异点。

收敛保证与开销入账（评审 2.0 MA-7）：
- 一次压缩后 total ≤ max_tokens（fit 兜底：丢最旧留痕 → 单条硬截断），
  消灭"压缩后仍超 → 每步重复摘要"的不收敛循环；
- 摘要按内容指纹 memo——to_summarize 不变的重试步不再重复调用摘要 LLM；
- 摘要调用的 token 开销记入 CompressionEvent.summary_tokens_*，由主循环并入
  预算总账，max_total_tokens 熔断覆盖压缩开销（ADR-7 语义补全）。
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field

from .llm import LLMProvider, estimate_tokens

# MINI-9（评审4.0）：摘要 memo 缓存挂在 ContextConfig 上，而 serve.py / api.py 把
# 同一 config 传给所有并发 Agent——淘汰分支 pop(next(iter(cache))) 是跨字节码的
# check-then-act，两个线程同时进入会抛 StopIteration/KeyError，异常冒泡使整个 run
# 记 error。模块级锁只串行化「淘汰+写入」临界区（纯 dict 微操作，不含 LLM 调用，
# 无争用风险）；缓存读取借助 GIL 原子性单条安全，无需加锁。
_SUMMARY_CACHE_LOCK = threading.Lock()


@dataclass
class ContextConfig:
    max_tokens: int = 4000        # 整个消息列表的 token 预算
    keep_recent: int = 4          # 压缩时原文保留的最近消息条数
    summary_max_tokens: int = 300 # 摘要自身的长度约束（写入 prompt）
    allow_compression: bool = True  # False 时超预算直接硬截断（评测对照用）
    summary_memo_size: int = 32   # 摘要指纹缓存条数上限（0=关闭 memo）
    # MINI-12：摘要转录的头/尾窗——长消息保留头尾、中段省略（替代旧 [:500] 截断，
    # 让长工具结果尾部的关键事实对摘要器可见），见 _transcript 与 compress_fidelity.md
    transcript_head: int = 420
    transcript_tail: int = 140
    summary_cache: dict = field(default_factory=dict, compare=False, repr=False)


@dataclass
class CompressionEvent:
    """一次压缩的完整账目：压缩了多少、保了什么、丢了什么信息。"""
    before_tokens: int
    after_tokens: int
    summarized_count: int
    kept_keys: list[str] = field(default_factory=list)   # 保留检查发现的关键信息
    dropped_keys: list[str] = field(default_factory=list) # 保留检查发现丢失的关键信息
    summary_tokens_in: int = 0   # MA-7：摘要调用的 token 开销（并入主循环预算总账）
    summary_tokens_out: int = 0

    @property
    def saved_tokens(self) -> int:
        return self.before_tokens - self.after_tokens


SUMMARY_PROMPT = (
    "把以下 Agent 执行历史压缩成不超过 {limit} token 的摘要。"
    "必须保留：任务目标、已确认的关键事实（数字/路径/结论）、尚未完成的步骤、"
    "已失败过的尝试（避免重复）。直接输出摘要正文：\n\n{history}"
)


def estimate_message_tokens(m: dict) -> int:
    """消息级 token 估算：content + tool_calls 结构都计入。

    严格 fc 协议（MINI-14）后，assistant 的动作以 tool_calls 结构承载（content
    可为 None）——只按 content 估算会把动作消息当"免费"，预算账目失真（压缩
    触发时机/兜底截断的判断都基于这套估算）。
    """
    est = estimate_tokens(m.get("content") or "")
    calls = m.get("tool_calls")
    if calls:
        est += estimate_tokens(json.dumps(calls, ensure_ascii=False, default=str))
    return est


def _transcript(history: list[dict], cfg: ContextConfig) -> str:
    """摘要输入的规范文本（transcript 既是 prompt 也是 memo 指纹的输入）。

    MINI-12（评测驱动，docs/compress_fidelity.md 归因①）：此前对每条消息无条件
    [:500] 截断——长工具结果的尾部内容（真实工具输出里关键数字恰恰常在末尾：
    最终错误码/差额/延迟）对摘要器永久不可见，该类事实压缩保留率恒 0（评测
    tail 桶 0/20）。改为头尾开窗：超长消息保留 head+tail、中段以标记省略，
    尾部事实进入可见窗；短消息原样保留；同输入仍同指纹，memo 语义不变。
    MINI-14：严格 fc 协议的 assistant 动作在 tool_calls 结构里（content 为
    None）——transcript 渲染调用清单，摘要器才能看到"做过什么动作"。
    """
    head, tail = cfg.transcript_head, cfg.transcript_tail
    parts = []
    for m in history:
        content = m.get("content") or ""
        calls = m.get("tool_calls")
        if calls:
            rendered = "; ".join(
                f"{c.get('function', {}).get('name')}({c.get('function', {}).get('arguments')})"
                for c in calls if isinstance(c, dict)
            )
            content = (content + " " if content else "") + f"[调用工具 {rendered}]"
        if len(content) > head + tail + 30:
            content = content[:head] + "\n…[中段截断]…" + content[-tail:]
        parts.append(f"[{m.get('role')}] {content}")
    return "\n".join(parts)


def _group_spans(msgs: list[dict]) -> list[tuple[int, int]]:
    """fc 原子组区间：assistant.tool_calls 与其后连续的 role:"tool" 响应。

    严格协议要求每个 tool_calls 都有匹配的 tool 响应且顺序紧邻——压缩（切分
    近窗/兜底丢弃）不得拆开组内成员，否则严格端点直接 400。返回 [s, e) 区间
    列表（只含组，散消息不产生区间）。
    """
    spans: list[tuple[int, int]] = []
    i, n = 0, len(msgs)
    while i < n:
        if msgs[i].get("role") == "assistant" and msgs[i].get("tool_calls"):
            j = i + 1
            while j < n and msgs[j].get("role") == "tool":
                j += 1
            spans.append((i, j))
            i = j
        else:
            i += 1
    return spans


def _split_keep_recent(rest: list[dict], keep_recent: int) -> tuple[list[dict], list[dict]]:
    """近窗切分：从尾部保留 ≥ keep_recent 条，但切点不得落入 fc 原子组内部。

    切点落在组内时扩到组头之前（整组进近窗）——保证 to_summarize 与
    kept_recent 两段的 fc 配对各自完整。
    """
    if len(rest) <= keep_recent:
        return [], list(rest)
    cut = len(rest) - keep_recent
    for s, e in _group_spans(rest):
        if s < cut < e:
            cut = s
            break
    return rest[:cut], rest[cut:]


def summarize_history(llm: LLMProvider, history: list[dict], cfg: ContextConfig) -> tuple[str, int, int]:
    """调用 provider 生成执行历史摘要，返回 (摘要, tokens_in, tokens_out)。

    MockLLM 下由脚本提供确定性摘要；token 数用于把压缩开销并入预算总账（MA-7）。
    """
    prompt = SUMMARY_PROMPT.format(limit=cfg.summary_max_tokens, history=_transcript(history, cfg))
    resp = llm.complete([{"role": "user", "content": prompt}])
    return (resp.content or "").strip(), resp.tokens_in, resp.tokens_out


def check_preserved(summary: str, dropped: list[dict], keywords: list[str]) -> tuple[list[str], list[str]]:
    """信息保留检查：压缩后检查 dropped 消息里的关键词是否还在摘要中。

    这是"压缩不丢关键信息"的机械化保障——丢失的关键词会列进
    CompressionEvent.dropped_keys，由上层决定是否重试压缩或降级保留原文。
    """
    kept = [k for k in keywords if k in summary]
    lost = [k for k in keywords if k not in summary]
    return kept, lost


def _fit_to_budget(new_messages: list[dict], cfg: ContextConfig,
                   event: CompressionEvent) -> list[dict]:
    """MA-7 收敛保证：压缩产物仍超预算时，按信息价值优先级强制收敛到 ≤ max_tokens。

    顺序：①丢最旧的非摘要原文（「[历史摘要]」是已压缩产物、信息密度最高，
    最后动它——先丢它会让保留检查保住的关键事实随摘要一起蒸发）；
    ②只剩一条原文（或无摘要）仍超 → 该条按剩余份额截断（保留头部）；
    ③仍超（只剩摘要或截断标记开销）→ 对最后一条按预算截断。
    system 永不动；system 本身超预算属配置错误，原样返回（诚实边界）。
    不修改入参 dict（截断生成新 dict），丢失全部留痕进 event.dropped_keys。
    """

    def est(msgs: list[dict]) -> int:
        return sum(estimate_message_tokens(m) for m in msgs)

    def is_summary(m: dict) -> bool:
        return (m.get("content") or "").startswith("[历史摘要]")

    sys_msgs = [m for m in new_messages if m.get("role") == "system"]
    body = [m for m in new_messages if m.get("role") != "system"]
    if est(sys_msgs) > cfg.max_tokens:
        return new_messages
    # ① 丢最旧的非摘要原文（至少给最近原文留一条，不丢光）。
    # MINI-14：丢的若是 fc 原子组成员（assistant.tool_calls / role:"tool"），整组丢
    # ——拆组会产生"有 tool 响应无调用头"或反向的孤儿消息，严格端点 400。
    while (len([m for m in body if not is_summary(m)]) > 1
           and est(sys_msgs) + est(body) > cfg.max_tokens):
        idx = next(i for i, m in enumerate(body) if not is_summary(m))
        span = next(((s, e) for s, e in _group_spans(body) if s <= idx < e), None)
        if span is None:
            victims = [(idx, body[idx])]
            del body[idx]
        else:
            s, e = span
            victims = list(enumerate(body[s:e]))
            del body[s:e]
        for _, dropped in victims:
            head = (dropped.get("content") or "")[:20]
            event.dropped_keys.append(f"[压缩兜底硬丢] {dropped.get('role')}: {head}…")
    # ② 只剩一条原文仍超：摘要让出份额，原文截断到剩余预算
    if (est(sys_msgs) + est(body) > cfg.max_tokens
            and any(not is_summary(m) for m in body)):
        summary_tok = est([m for m in body if is_summary(m)])
        avail = (cfg.max_tokens - est(sys_msgs) - summary_tok) or (cfg.max_tokens - est(sys_msgs))
        m = [m for m in body if not is_summary(m)][-1]
        content = m.get("content") or ""
        ratio = avail / max(est([m]), 1)
        cut = max(int(len(content) * ratio * 0.95), 1)
        body[body.index(m)] = {**m, "content": content[:cut] + "\n…[压缩兜底截断]"}
        event.dropped_keys.append("[压缩兜底截断] 最近 1 条按剩余预算限长")
    # ③ 兜底：对最后一条按预算截断（覆盖只剩摘要/标记开销的残余），最多 3 轮
    for _ in range(3):
        if not body or est(sys_msgs) + est(body) <= cfg.max_tokens:
            break
        m = body[-1]
        content = m.get("content") or ""
        budget = cfg.max_tokens - est(sys_msgs)
        ratio = budget / max(est([m]), 1)
        cut = max(int(len(content) * ratio * 0.92), 1)
        body[-1] = {**m, "content": content[:cut] + "\n…[压缩兜底截断]"}
        event.dropped_keys.append("[压缩兜底截断] 按剩余预算限长")
    return sys_msgs + body


def compress_messages(
    messages: list[dict],
    llm: LLMProvider,
    cfg: ContextConfig,
    keywords: list[str] | None = None,
) -> tuple[list[dict], CompressionEvent | None]:
    """把消息列表压进预算：不超预算原样返回；超了就 system+摘要+近 N 条。

    返回 (新消息列表, CompressionEvent 或 None)。事件携带摘要调用的 token 开销
    （summary_tokens_in/out，MA-7），由主循环并入预算总账。
    """
    total = sum(estimate_message_tokens(m) for m in messages)
    if total <= cfg.max_tokens:
        return messages, None

    if len(messages) <= 2:  # 只有 system+task，压无可压
        return messages, None

    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    # MINI-14：近窗切分避开 fc 原子组（严格协议配对完整性，见 _split_keep_recent）
    to_summarize, kept_recent = _split_keep_recent(rest, cfg.keep_recent)

    # 硬截断模式（评测对照组）：丢掉中段历史，不做摘要，信息直接丢失
    if not cfg.allow_compression:
        event = CompressionEvent(
            before_tokens=total, after_tokens=0, summarized_count=0,
            dropped_keys=list(keywords or []),
        )
        new_messages = _fit_to_budget(system + kept_recent, cfg, event)
        event.after_tokens = sum(estimate_message_tokens(m) for m in new_messages)
        return new_messages, event

    event = CompressionEvent(
        before_tokens=total,
        after_tokens=0,
        summarized_count=len(to_summarize),
    )
    summary, s_in, s_out = "", 0, 0
    if to_summarize:
        # MA-7：按内容指纹 memo——to_summarize 不变（格式重试/写后校验重试步）
        # 不再重复调用摘要 LLM；缓存挂在 cfg 上（同一配置跨步复用），FIFO 淘汰
        if cfg.summary_memo_size > 0:
            fingerprint = hashlib.sha1(_transcript(to_summarize, cfg).encode("utf-8")).hexdigest()
            cached = cfg.summary_cache.get(fingerprint)
        else:
            fingerprint, cached = None, None
        if cached is not None:
            summary = cached[0]
            s_in, s_out = 0, 0   # memo 命中：本次无新 LLM 调用，无新增开销
        else:
            summary, s_in, s_out = summarize_history(llm, to_summarize, cfg)
            if fingerprint is not None:
                # MINI-9（评审4.0）：淘汰+写入持锁——共享 config 下的并发 Agent
                # 同时进入淘汰分支时 check-then-act 竞态（见模块头注释）
                with _SUMMARY_CACHE_LOCK:
                    cache = cfg.summary_cache
                    while len(cache) >= cfg.summary_memo_size:
                        cache.pop(next(iter(cache)))
                    cache[fingerprint] = (summary, s_in, s_out)

        if keywords:
            event.kept_keys, event.dropped_keys = check_preserved(summary, to_summarize, keywords)
            # MINI-12（评测驱动，docs/compress_fidelity.md 归因②）：保留检查此前只对照
            # 摘要文本——近窗（keep_recent）事实不进摘要、以原文保留，却被误报进
            # dropped_keys（评测 20/20 误报），上层据此会对根本没丢的信息做无谓重试/
            # 降级。近窗原文已含的关键词从丢失清单剔除并计入 kept_keys。
            recent_text = "\n".join((m.get("content") or "") for m in kept_recent)
            rescued = [k for k in event.dropped_keys if k in recent_text]
            if rescued:
                event.dropped_keys = [k for k in event.dropped_keys if k not in rescued]
                event.kept_keys = event.kept_keys + rescued

        summary_msg = {
            "role": "user",
            "content": "[历史摘要]\n" + summary,
        }
        new_messages = system + [summary_msg] + kept_recent
    else:
        new_messages = system + kept_recent

    event.summary_tokens_in, event.summary_tokens_out = s_in, s_out
    new_messages = _fit_to_budget(new_messages, cfg, event)
    event.after_tokens = sum(estimate_message_tokens(m) for m in new_messages)
    return new_messages, event
