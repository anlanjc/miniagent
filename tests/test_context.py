"""上下文管理测试：预算判断、压缩触发、信息保留检查、压缩事件账目。"""
from miniagent.context import (
    CompressionEvent,
    ContextConfig,
    check_preserved,
    compress_messages,
)
from miniagent.llm import LLMResponse, MockLLM, estimate_tokens


def test_under_budget_no_compression():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "短"}]
    llm = MockLLM([])
    out, event = compress_messages(messages, llm, ContextConfig(max_tokens=1000))
    assert out == messages and event is None and llm.calls == []


def test_compression_triggers_and_shape():
    big = "字" * 300
    messages = (
        [{"role": "system", "content": "你是助手"}]
        + [{"role": "user", "content": big}] * 6
        + [{"role": "user", "content": "最新问题"}]
    )
    llm = MockLLM([LLMResponse(content="历史摘要：做过 6 件大事")])
    cfg = ContextConfig(max_tokens=500, keep_recent=2)
    out, event = compress_messages(messages, llm, cfg)

    assert event is not None and event.saved_tokens > 0
    assert out[0]["role"] == "system"
    assert "历史摘要" in out[1]["content"]
    assert out[-1]["content"] == "最新问题"          # 最近消息原文保留
    assert len(out) == 2 + cfg.keep_recent           # system+摘要+近2条（最新含在其中）


def test_compression_preserve_check():
    dropped = [{"role": "user", "content": "预算是 2000 元，路径 /tmp/a.txt"}]
    summary_good = "预算 2000 元已知，路径 /tmp/a.txt 已确认"
    kept, lost = check_preserved(summary_good, dropped, ["2000", "/tmp/a.txt"])
    assert kept == ["2000", "/tmp/a.txt"] and lost == []

    summary_bad = "预算已确认"
    kept, lost = check_preserved(summary_bad, dropped, ["2000", "/tmp/a.txt"])
    assert kept == [] and lost == ["2000", "/tmp/a.txt"]


def test_compression_event_records_dropped_keys():
    messages = (
        [{"role": "system", "content": "s"}]
        + [{"role": "user", "content": "关键数字 42 与 件数 7"}] * 5
        + [{"role": "user", "content": "新问题"}]
    )
    llm = MockLLM([LLMResponse(content="摘要：处理过一些数字")])
    out, event = compress_messages(
        messages, llm, ContextConfig(max_tokens=40, keep_recent=1), keywords=["42", "7"]
    )
    assert isinstance(event, CompressionEvent)
    assert event.dropped_keys == ["42", "7"]


def test_compression_never_drops_system():
    messages = (
        [{"role": "system", "content": "系统提示词必须保留"}]
        + [{"role": "user", "content": "字" * 400}] * 5
    )
    llm = MockLLM([LLMResponse(content="摘要")])
    out, event = compress_messages(messages, llm, ContextConfig(max_tokens=300, keep_recent=1))
    assert out[0]["content"] == "系统提示词必须保留"


# ---------- 评审 2.0 MA-7：压缩收敛保证 + 摘要指纹 memo ----------

def test_compression_converges_within_budget():
    """收敛保证：kept_recent 单条就超预算的恶意配置下，一次压缩后必须 total ≤ max_tokens。

    修复前：压缩后仍超预算 → 下一步再压缩 → 再超……每步重复摘要且永不收敛。
    """
    big = "字" * 600
    messages = [{"role": "system", "content": "s"}] + [{"role": "user", "content": big}] * 4
    llm = MockLLM([LLMResponse(content="短摘要")] * 10)
    cfg = ContextConfig(max_tokens=500, keep_recent=4)
    out, event = compress_messages(messages, llm, cfg)
    total = sum(estimate_tokens(m["content"]) for m in out)
    assert total <= cfg.max_tokens, f"压缩后仍超预算：{total} > {cfg.max_tokens}"
    assert event is not None
    assert llm.calls == [] or len(llm.calls) == 1   # 一次压缩只做一次摘要


def test_compression_fit_drops_are_recorded():
    """兜底硬丢必须留痕（写进 dropped_keys），不是静默丢。"""
    big = "字" * 600
    messages = [{"role": "system", "content": "s"}] + [{"role": "user", "content": big}] * 4
    llm = MockLLM([LLMResponse(content="短摘要")])
    out, event = compress_messages(messages, llm, ContextConfig(max_tokens=500, keep_recent=4))
    assert any("压缩兜底硬丢" in k or "压缩兜底截断" in k for k in event.dropped_keys)


def test_summary_memoized_by_fingerprint():
    """to_summarize 不变时（格式重试/写后校验重试步）不得重复调用摘要 LLM。"""
    big = "字" * 300
    messages = (
        [{"role": "system", "content": "你是助手"}]
        + [{"role": "user", "content": big}] * 6
        + [{"role": "user", "content": "最新问题"}]
    )
    llm = MockLLM([LLMResponse(content="历史摘要：做过 6 件大事")])
    cfg = ContextConfig(max_tokens=500, keep_recent=2)
    out1, _ = compress_messages(messages, llm, cfg)
    out2, _ = compress_messages(messages, llm, cfg)   # 同一历史再压一次（重试步场景）
    assert len(llm.calls) == 1, f"摘要被重复调用 {len(llm.calls)} 次（指纹 memo 未生效）"
    assert out1 == out2
