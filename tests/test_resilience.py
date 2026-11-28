"""provider 韧性组合子测试（MINI-22）：重试退避 / 故障切换 / 错误分类。

分类语义是本设计的核心：retryable=None（未分类）按可重试、False 立即上抛、
True 进退避——三档都必须有确定性测试钉住（对齐"假门禁"教训：韧性没测过
就等于没有）。
"""
import httpx
import pytest

from miniagent.llm import (
    FallbackLLM,
    LLMError,
    LLMResponse,
    MockLLM,
    OpenAICompatibleLLM,
    RetryingLLM,
)


class FlakyLLM:
    """故障注入 provider：前 N 次抛指定错误，之后返回成功响应。"""

    def __init__(self, errors: list[LLMError]):
        self._errors = list(errors)
        self.calls = 0

    def complete(self, messages, tools=None) -> LLMResponse:
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return LLMResponse(content="恢复成功")

    def stream(self, messages):
        yield "ok"


def _retryable(msg="网络抖动") -> LLMError:
    return LLMError(msg, retryable=True)


def _fatal(msg="协议坏了") -> LLMError:
    return LLMError(msg, retryable=False)


def test_retrying_llm_absorbs_transient_failure():
    flaky = FlakyLLM([_retryable(), _retryable()])
    llm = RetryingLLM(flaky, max_attempts=3, backoff_seconds=0.0)
    resp = llm.complete([{"role": "user", "content": "hi"}])
    assert resp.content == "恢复成功"
    assert flaky.calls == 3 and llm.attempts_used == 3


def test_retrying_llm_fatal_error_fails_fast():
    """retryable=False（协议/鉴权类）确定性失败——重试无收益立即上抛。"""
    flaky = FlakyLLM([_fatal(), _fatal(), _fatal()])
    llm = RetryingLLM(flaky, max_attempts=3, backoff_seconds=0.0)
    with pytest.raises(LLMError, match="协议坏了"):
        llm.complete([{"role": "user", "content": "hi"}])
    assert flaky.calls == 1, "不可重试错误必须第一次就上抛"


def test_retrying_llm_exhausted_raises_last_error():
    flaky = FlakyLLM([_retryable() for _ in range(5)])
    llm = RetryingLLM(flaky, max_attempts=3, backoff_seconds=0.0)
    with pytest.raises(LLMError, match="网络抖动"):
        llm.complete([{"role": "user", "content": "hi"}])
    assert flaky.calls == 3


def test_retrying_llm_unclassified_defaults_to_retry():
    """retryable=None（自定义 provider 未标注）按可重试对待——语义默认值钉死。"""
    flaky = FlakyLLM([LLMError("未分类错误")])
    llm = RetryingLLM(flaky, max_attempts=2, backoff_seconds=0.0)
    resp = llm.complete([{"role": "user", "content": "hi"}])
    assert resp.content == "恢复成功" and flaky.calls == 2


def test_fallback_llm_switches_and_counts():
    primary = FlakyLLM([_fatal(), _fatal()])   # 持续故障：每次调用都切
    fallback = FlakyLLM([])
    llm = FallbackLLM(primary, fallback)
    resp = llm.complete([{"role": "user", "content": "hi"}])
    assert resp.content == "恢复成功"
    assert llm.switches == 1 and llm.last_provider == "fallback"
    llm.complete([{"role": "user", "content": "hi"}])
    assert llm.switches == 2


def test_fallback_llm_healthy_primary_no_switch():
    llm = FallbackLLM(FlakyLLM([]), FlakyLLM([_fatal()]))
    resp = llm.complete([{"role": "user", "content": "hi"}])
    assert resp.content == "恢复成功"
    assert llm.switches == 0 and llm.last_provider == "primary"
    assert llm.fallback.calls == 0, "primary 健康时 fallback 不应被触碰"


def test_fallback_llm_both_down_raises_primary_error():
    llm = FallbackLLM(FlakyLLM([_fatal()]), FlakyLLM([_fatal("备用也挂")]))
    with pytest.raises(LLMError, match="备用也挂"):
        llm.complete([{"role": "user", "content": "hi"}])


def test_combinator_stack_with_agent():
    """端到端：组合栈（重试+切换）直接当 Agent 的 provider——主循环零感知。"""
    from miniagent import Agent, AgentConfig, ToolRegistry, tool

    @tool
    def echo(text: str) -> str:
        """原样返回"""
        return text

    primary = FlakyLLM([_retryable(), _fatal()])
    stack = FallbackLLM(RetryingLLM(primary, max_attempts=2, backoff_seconds=0.0),
                        MockLLM([LLMResponse(content="Thought: 完成\nFinal Answer: 备用接住了")]))
    result = Agent(stack, ToolRegistry([echo]), AgentConfig(mode="react")).run("韧性测试")
    assert "备用接住了" in (result.final or "")
    assert stack.switches == 1 and stack.last_provider == "fallback"


# ---- OpenAICompatibleLLM 错误分类（MockTransport 无网络） ----

def _provider(transport: httpx.MockTransport) -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(client=httpx.Client(transport=transport),
                               base_url="http://mock", api_key="k", model="m")


def test_http_429_classified_retryable():
    llm = _provider(httpx.MockTransport(lambda req: httpx.Response(429, text="限流")))
    with pytest.raises(LLMError) as ei:
        llm.complete([{"role": "user", "content": "hi"}])
    assert ei.value.retryable is True and ei.value.status_code == 429


def test_http_401_classified_fatal():
    llm = _provider(httpx.MockTransport(lambda req: httpx.Response(401, text="bad key")))
    with pytest.raises(LLMError) as ei:
        llm.complete([{"role": "user", "content": "hi"}])
    assert ei.value.retryable is False and ei.value.status_code == 401


def test_network_error_classified_retryable():
    def handler(req):
        raise httpx.ConnectError("连接拒绝")

    llm = _provider(httpx.MockTransport(handler))
    with pytest.raises(LLMError) as ei:
        llm.complete([{"role": "user", "content": "hi"}])
    assert ei.value.retryable is True and ei.value.status_code is None


def test_non_json_body_classified_retryable():
    """200 包 HTML（网关错误页形态）按可重试——换一次请求可能就正常。"""
    llm = _provider(httpx.MockTransport(lambda req: httpx.Response(200, text="<html>gateway</html>")))
    with pytest.raises(LLMError) as ei:
        llm.complete([{"role": "user", "content": "hi"}])
    assert ei.value.retryable is True


def test_protocol_parse_error_classified_fatal():
    """200 + 结构损坏 JSON（finish_reason=length 截断形态）确定性失败不重试。"""
    llm = _provider(httpx.MockTransport(lambda req: httpx.Response(200, json={"weird": 1})))
    with pytest.raises(LLMError) as ei:
        llm.complete([{"role": "user", "content": "hi"}])
    assert ei.value.retryable is False
