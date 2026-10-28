"""上下文管理（Context Engineering 的作品化模块）。

策略：system 消息与最近 keep_recent 条消息原文保留，更早的历史滚动摘要压缩。
对应面试真题："上下文压缩丢信息怎么最小化"——摘要后保留检查是关键差异点。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .llm import LLMProvider, estimate_tokens


@dataclass
class ContextConfig:
    max_tokens: int = 4000        # 整个消息列表的 token 预算
    keep_recent: int = 4          # 压缩时原文保留的最近消息条数
    summary_max_tokens: int = 300 # 摘要自身的长度约束（写入 prompt）
    allow_compression: bool = True  # False 时超预算直接硬截断（评测对照用）


@dataclass
class CompressionEvent:
    """一次压缩的完整账目：压缩了多少、保了什么、丢了什么信息。"""
    before_tokens: int
    after_tokens: int
    summarized_count: int
    kept_keys: list[str] = field(default_factory=list)   # 保留检查发现的关键信息
    dropped_keys: list[str] = field(default_factory=list) # 保留检查发现丢失的关键信息

    @property
    def saved_tokens(self) -> int:
        return self.before_tokens - self.after_tokens


SUMMARY_PROMPT = (
    "把以下 Agent 执行历史压缩成不超过 {limit} token 的摘要。"
    "必须保留：任务目标、已确认的关键事实（数字/路径/结论）、尚未完成的步骤、"
    "已失败过的尝试（避免重复）。直接输出摘要正文：\n\n{history}"
)


def summarize_history(llm: LLMProvider, history: list[dict], cfg: ContextConfig) -> str:
    """调用 provider 生成执行历史摘要。MockLLM 下由脚本提供确定性摘要。"""
    transcript = "\n".join(
        f"[{m.get('role')}] {(m.get('content') or '')[:500]}" for m in history
    )
    prompt = SUMMARY_PROMPT.format(limit=cfg.summary_max_tokens, history=transcript)
    resp = llm.complete([{"role": "user", "content": prompt}])
    return (resp.content or "").strip()


def check_preserved(summary: str, dropped: list[dict], keywords: list[str]) -> tuple[list[str], list[str]]:
    """信息保留检查：压缩后检查 dropped 消息里的关键词是否还在摘要中。

    这是"压缩不丢关键信息"的机械化保障——丢失的关键词会列进
    CompressionEvent.dropped_keys，由上层决定是否重试压缩或降级保留原文。
    """
    kept = [k for k in keywords if k in summary]
    lost = [k for k in keywords if k not in summary]
    return kept, lost


def compress_messages(
    messages: list[dict],
    llm: LLMProvider,
    cfg: ContextConfig,
    keywords: list[str] | None = None,
) -> tuple[list[dict], CompressionEvent | None]:
    """把消息列表压进预算：不超预算原样返回；超了就 system+摘要+近 N 条。

    返回 (新消息列表, CompressionEvent 或 None)。
    """
    total = sum(estimate_tokens(m.get("content") or "") for m in messages)
    if total <= cfg.max_tokens:
        return messages, None

    if len(messages) <= 2:  # 只有 system+task，压无可压
        return messages, None

    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    to_summarize = rest[:-cfg.keep_recent] if len(rest) > cfg.keep_recent else []
    kept_recent = rest[-cfg.keep_recent:] if len(rest) > cfg.keep_recent else rest

    # 硬截断模式（评测对照组）：丢掉中段历史，不做摘要，信息直接丢失
    if not cfg.allow_compression:
        new_messages = system + kept_recent
        event = CompressionEvent(
            before_tokens=total, after_tokens=0, summarized_count=0,
            dropped_keys=list(keywords or []),
        )
        event.after_tokens = sum(estimate_tokens(m.get("content") or "") for m in new_messages)
        return new_messages, event

    summary = summarize_history(llm, to_summarize, cfg) if to_summarize else ""

    event = CompressionEvent(
        before_tokens=total,
        after_tokens=0,
        summarized_count=len(to_summarize),
    )
    if to_summarize:
        if keywords:
            event.kept_keys, event.dropped_keys = check_preserved(summary, to_summarize, keywords)

        summary_msg = {
            "role": "user",
            "content": "[历史摘要]\n" + summary,
        }
        new_messages = system + [summary_msg] + kept_recent
    else:
        new_messages = system + kept_recent

    event.after_tokens = sum(estimate_tokens(m.get("content") or "") for m in new_messages)
    return new_messages, event
