"""上下文管理测试：预算判断、压缩触发、信息保留检查、压缩事件账目。"""
import re

from miniagent.context import (
    CompressionEvent,
    ContextConfig,
    _transcript,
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


# ---------- 评审 4.0 MINI-9：共享 ContextConfig 上的 summary_cache 并发淘汰竞态 ----------

def test_summary_cache_concurrent_eviction_no_crash():
    """并发 Agent 共享同一 config（serve.py/api.py 即如此）时缓存淘汰不得崩。

    修复前：淘汰分支 pop(next(iter(cache))) 是跨字节码的 check-then-act，两个线程
    同时进入抛 StopIteration/KeyError，异常冒泡出 compress_messages 使整个 run 记
    error。修复后：淘汰+写入持锁串行。

    确定性复现手段：Barrier 把 8 线程同步到插入分支入口；SlowPopDict 在 pop 内延迟
    10ms 拉大「next(iter) 评估 → 实际删除」窗口——等价于真实调度下线程在任意两条
    字节码间被抢占（GIL 切片 5ms 下自然碰撞概率过低），把概率竞态转成确定性复现。
    """
    import threading
    import time as _time

    n_threads, rounds = 8, 20
    barrier = threading.Barrier(n_threads)

    class SlowPopDict(dict):
        """pop 前延迟：拉大 check-then-act 竞态窗口（模拟线程被调度暂停）。"""

        def pop(self, key, *args):
            _time.sleep(0.01)
            return super().pop(key, *args)

    class BarrierLLM:
        """所有线程同步到插入分支入口（摘要在锁外），最大化淘汰竞态碰撞。"""

        def complete(self, messages, tools=None):
            barrier.wait(timeout=10)
            return LLMResponse(content="历史摘要：并发压测", tokens_in=1, tokens_out=1)

        def stream(self, messages):
            yield ""

    cfg = ContextConfig(max_tokens=200, keep_recent=2, summary_memo_size=4,
                        summary_cache=SlowPopDict())
    llm = BarrierLLM()
    errors = []

    def worker(i: int):
        try:
            for k in range(rounds):
                big = "字" * 120   # 每条 120 token，6 条 + system 远超预算 200
                messages = (
                    [{"role": "system", "content": "s"}]
                    + [{"role": "user", "content": f"{i}-{k}-{big}"}] * 6
                )
                compress_messages(messages, llm, cfg)
        except Exception as e:  # noqa: BLE001 - 竞态异常捕获留痕
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, f"并发淘汰竞态异常: {errors[0]!r}"
    assert len(cfg.summary_cache) <= cfg.summary_memo_size, "缓存条数不得超上限"


# ---------- [1B4-SM] MINI-12：压缩保真度评测驱动的两处真缺陷修复 ----------

class _SalientMockLLM:
    """评测同款抽取式摘要模拟器（最小版）：只回显转录中含事实标志的句子。

    摘要在"它看得见的转录"内工作——转录可见性由被测代码决定，
    用于钉住 compress_messages 的保真度链条（docs/compress_fidelity.md 口径）。
    """

    _TRIG = re.compile(r"[0-9]|[A-Za-z]{2,}-|状态|失败|错误|结论|金额|路径")

    def complete(self, messages, tools=None):
        prompt = messages[0]["content"]
        marker = "直接输出摘要正文：\n\n"
        hist = prompt.split(marker, 1)[1] if marker in prompt else prompt
        sents = [s for s in re.split(r"(?<=[。！？；])", hist) if s.strip()]
        salient = [s.strip() for s in sents if self._TRIG.search(s)]
        return LLMResponse(content="；".join(salient) or hist[:300])

    def stream(self, messages):
        yield ""


def test_transcript_window_keeps_tail_fact_of_long_message():
    """MINI-12 缺陷①回归：长消息（>截断窗）尾部的关键事实必须进入摘要器可见转录。

    修复前：_transcript 对每条消息无条件 [:500] 截断——长工具结果尾部内容（真实
    工具输出里关键数字恰恰常在末尾：最终错误码/差额/延迟）对摘要器永久不可见，
    该类事实压缩保留率恒 0（评测 tail 桶 0/20，docs/compress_fidelity.md 归因①）。
    """
    filler = "流程推进无异常。" * 90                    # ~630 字符纯填充
    tail_fact = "链路末端回报：最终错误码 E-8839 已登记。"
    content = filler + tail_fact                        # 金标位于消息尾部
    cfg = ContextConfig(max_tokens=800, keep_recent=1, summary_max_tokens=300)
    transcript = _transcript([{"role": "user", "content": content}], cfg)
    assert "E-8839" in transcript, "尾部事实被 [:500] 截断，摘要器不可见"
    assert "流程推进无异常" in transcript               # 头部仍可见
    assert "[中段截断]" in transcript                   # 中段确实被窗口化（prompt 体量不失控）
    assert len(transcript) < len(content) + 100         # 窗口化后转录仍受控


def test_compress_preserves_tail_fact_of_long_tool_result():
    """MINI-12 缺陷①端到端回归：长工具结果尾部的关键事实在压缩后仍可答、不进丢失清单。"""
    filler = "链路巡检流程本轮无异常，各节点依次推进完毕。" * 18
    long_obs = (
        "Observation: " + filler
        + "网关侧记录：本笔支付金额 1,298.50，对账一致。\n" + filler
        + "链路末端回报：最终错误码 E-4471，状态为失败待复核。"
    )
    messages = [
        {"role": "system", "content": "你是订单系统运维助手。"},
        {"role": "user", "content": "查订单 A-20394 的支付链路日志。"},
        {"role": "assistant", "content": "收到任务，开始拉取链路日志。"},
        {"role": "user", "content": long_obs},
        {"role": "assistant", "content": "已读取工具返回。"},
        {"role": "user", "content": "把结论整理给我。"},
    ]
    cfg = ContextConfig(max_tokens=500, keep_recent=1, summary_max_tokens=380)
    out, event = compress_messages(messages, _SalientMockLLM(), cfg, keywords=["E-4471"])
    ctx = "\n".join(m["content"] for m in out if m["role"] != "system")
    assert "E-4471" in ctx, "尾部事实在压缩后不可答（保真度缺陷未修）"
    assert "E-4471" not in event.dropped_keys


def test_transcript_short_message_unchanged():
    """短消息（<头尾窗阈值）必须原样进入转录，不引入截断标记（守卫，两侧皆绿）。"""
    content = "短消息内容，预算是 2000 元，路径 /tmp/a.txt。"
    transcript = _transcript([{"role": "user", "content": content}], ContextConfig())
    assert content in transcript
    assert "[中段截断]" not in transcript


def test_preserve_check_rescues_recent_zone_keywords():
    """MINI-12 缺陷②回归：近窗原文保留的关键词不得误报进 dropped_keys。

    修复前：check_preserved 只对照摘要文本——近窗（keep_recent）事实不进摘要、
    以原文保留，却被判"丢失"（评测 20/20 误报，docs/compress_fidelity.md 归因②），
    上层据此会对根本没丢的信息做无谓重试/降级。
    """
    messages = (
        [{"role": "system", "content": "s"}]
        + [{"role": "user", "content": "字" * 300}] * 6
        + [{"role": "user", "content": "最新问题：物流单号 SF-88231 到哪了？"}]
    )
    llm = MockLLM([LLMResponse(content="摘要：处理过一些物流查询")])
    cfg = ContextConfig(max_tokens=300, keep_recent=2, summary_memo_size=0)
    out, event = compress_messages(messages, llm, cfg, keywords=["SF-88231"])
    assert out[-1]["content"].endswith("到哪了？")          # 近窗原文确实保留
    assert "SF-88231" not in event.dropped_keys, "近窗已保事实被误报丢失"
    assert "SF-88231" in event.kept_keys
