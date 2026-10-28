"""LLM provider 测试：MockLLM 确定性 + OpenAI 兼容协议解析（MockTransport 无网络）。"""
import json

import httpx
import pytest

from miniagent.llm import (
    LLMError,
    LLMResponse,
    MockLLM,
    OpenAICompatibleLLM,
    ToolCallReq,
    estimate_tokens,
)


def test_mock_llm_returns_script_in_order():
    script = [LLMResponse(content="a"), LLMResponse(content="b")]
    llm = MockLLM(script)
    assert llm.complete([{"role": "user", "content": "1"}]).content == "a"
    assert llm.complete([{"role": "user", "content": "2"}]).content == "b"


def test_mock_llm_exhausted_raises():
    llm = MockLLM([LLMResponse(content="a")])
    llm.complete([{"role": "user", "content": "1"}])
    with pytest.raises(LLMError, match="耗尽"):
        llm.complete([{"role": "user", "content": "2"}])


def test_mock_llm_records_calls():
    llm = MockLLM([LLMResponse(content="x")])
    llm.complete([{"role": "user", "content": "hello"}])
    assert llm.calls[0][0]["content"] == "hello"


def test_estimate_tokens_cjk_vs_ascii():
    assert estimate_tokens("你好世界") == 4          # CJK 每字 1 token
    assert estimate_tokens("abcdefgh") == 2          # ASCII 每 4 字符 1 token
    assert estimate_tokens("") == 0


def _openai_response(content="ok", tool_calls=None, usage=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = [
            {"type": "function",
             "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)}}
            for n, a in tool_calls
        ]
    body = {"choices": [{"message": msg, "finish_reason": "stop"}]}
    if usage:
        body["usage"] = usage
    return body


def test_openai_provider_requires_env(monkeypatch):
    for var in ("MINIAGENT_LLM_BASE_URL", "MINIAGENT_LLM_API_KEY", "MINIAGENT_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(LLMError, match="MINIAGENT_LLM_BASE_URL"):
        OpenAICompatibleLLM()


def test_openai_provider_parses_content():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=_openai_response(content="你好"))
    )
    llm = OpenAICompatibleLLM(
        client=httpx.Client(transport=transport),
        base_url="http://mock", api_key="k", model="m",
    )
    resp = llm.complete([{"role": "user", "content": "hi"}])
    assert resp.content == "你好"
    assert resp.tool_calls == []


def test_openai_provider_parses_tool_calls():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200, json=_openai_response(tool_calls=[("add", {"a": 1, "b": 2})])
        )
    )
    llm = OpenAICompatibleLLM(
        client=httpx.Client(transport=transport),
        base_url="http://mock", api_key="k", model="m",
    )
    resp = llm.complete([{"role": "user", "content": "hi"}], tools=[{"name": "add"}])
    assert resp.tool_calls == [ToolCallReq(name="add", arguments={"a": 1, "b": 2})]


def test_openai_provider_http_error_wrapped():
    transport = httpx.MockTransport(lambda req: httpx.Response(500, text="boom"))
    llm = OpenAICompatibleLLM(
        client=httpx.Client(transport=transport),
        base_url="http://mock", api_key="k", model="m",
    )
    with pytest.raises(LLMError, match="500"):
        llm.complete([{"role": "user", "content": "hi"}])


def test_openai_provider_bad_protocol_wrapped():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"weird": 1}))
    llm = OpenAICompatibleLLM(
        client=httpx.Client(transport=transport),
        base_url="http://mock", api_key="k", model="m",
    )
    with pytest.raises(LLMError, match="协议"):
        llm.complete([{"role": "user", "content": "hi"}])


def test_openai_provider_stream_sse():
    sse = (
        'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
        "data: [DONE]\n\n"
    ).encode()

    def handler(req):
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    llm = OpenAICompatibleLLM(
        client=httpx.Client(transport=transport),
        base_url="http://mock", api_key="k", model="m",
    )
    assert "".join(llm.stream([{"role": "user", "content": "hi"}])) == "你好"
