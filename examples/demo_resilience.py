"""Demo 8：provider 韧性组合子（MINI-22）——重试/切换两层各管一个时间尺度。

三场景（零网络：stub provider 抛 LLMError(status_code=..., retryable=...)）：
① 抖动吸收——429×2 后第三次成功：RetryingLLM 指数退避（retryable=True 的错误
   才值得重试）；
② 快速失败——401：retryable=False，重试无收益，第一次即上抛（对比 ① 的调用数
   ——错误分类决定重试策略，不是无脑 N 次）；
③ 供应商故障切换——primary 恒 503：FallbackLLM 切到 fallback 成功，switches
   计数可观测（"这次谁在回答"排障面）。

推荐栈语义：FallbackLLM(RetryingLLM(primary), RetryingLLM(fallback))——
重试解决抖动（同供应商内退避），切换解决故障（跨供应商）；stream 不静默切换
（首块已发无法重来——诚实边界，见 llm.py FallbackLLM docstring）。

python examples/demo_resilience.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import LLMResponse
from miniagent.llm import FallbackLLM, LLMError, LLMProvider, RetryingLLM


class StubProvider(LLMProvider):
    """脚本化 stub：按预设序列抛 LLMError 或返回响应；记录调用数与收到的错误码。"""

    def __init__(self, name: str, script: list):
        self.name = name
        self.script = list(script)     # 元素：LLMResponse 或 LLMError 实例
        self.calls = 0
        self.saw = []                  # 每次 complete 弹出的元素类型（观测面）

    def complete(self, messages, tools=None):
        self.calls += 1
        item = self.script.pop(0) if self.script else LLMError("脚本耗尽", retryable=False)
        self.saw.append(type(item).__name__)
        if isinstance(item, LLMError):
            raise item
        return item

    def stream(self, messages):
        yield "stub-stream"


def main() -> None:
    print("=== 场景 ①：抖动吸收——429×2 → 退避后第三次成功 ===")
    flaky = StubProvider("flaky", [LLMError("HTTP 429", status_code=429, retryable=True),
                                   LLMError("HTTP 429", status_code=429, retryable=True),
                                   LLMResponse(content="抖动后的正常回答")])
    retrying = RetryingLLM(flaky, max_attempts=3, backoff_seconds=0.05, backoff_factor=2.0)
    t0 = time.perf_counter()
    resp = retrying.complete([{"role": "user", "content": "hi"}])
    wall = time.perf_counter() - t0
    print(f"  回答: {resp.content}")
    print(f"  实际尝试 {retrying.attempts_used} 次（stub 弹出序列 {flaky.saw}），"
          f"指数退避 0.05s→0.1s，墙钟 {wall:.2f}s")

    print("\n=== 场景 ②：快速失败——401（retryable=False）第一次即上抛 ===")
    auth = StubProvider("auth", [LLMError("HTTP 401", status_code=401, retryable=False),
                                 LLMResponse(content="不会到这里")])
    retrying2 = RetryingLLM(auth, max_attempts=3)
    try:
        retrying2.complete([{"role": "user", "content": "hi"}])
    except LLMError as e:
        print(f"  如实上抛: {e}（retryable={e.retryable}）")
        print(f"  实际尝试 {retrying2.attempts_used} 次（stub 弹出序列 {auth.saw}）"
              "——确定性失败重试无收益，不烧第二次")

    print("\n=== 场景 ③：供应商故障切换——primary 恒 503 → FallbackLLM 切换 ===")
    dead = StubProvider("primary(503)", [LLMError("HTTP 503", status_code=503, retryable=True)])
    healthy = StubProvider("fallback", [LLMResponse(content="备用供应商的回答")])
    fallback = FallbackLLM(dead, healthy)
    resp = fallback.complete([{"role": "user", "content": "hi"}])
    print(f"  回答: {resp.content}")
    print(f"  switches={fallback.switches}，last_provider={fallback.last_provider}"
          f"（primary calls={dead.calls}，fallback calls={healthy.calls}）")
    print("  推荐栈 = FallbackLLM(RetryingLLM(主), RetryingLLM(备))：重试管抖动，切换管故障")

    print("\n说明：三层韧性全部在 provider 组合子层实现——Agent 主循环零感知"
          "（组合语义见 docs/adr.md ADR-12，13 项测试 tests/test_resilience.py）。")


if __name__ == "__main__":
    main()
