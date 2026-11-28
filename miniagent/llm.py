"""LLM provider 抽象层。

MockLLM 用脚本化响应队列保证测试与 demo 的确定性；
OpenAICompatibleLLM 走 OpenAI 兼容接口（DashScope 等），密钥只从环境变量读取。
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Protocol

import httpx


class LLMError(RuntimeError):
    """LLM 调用失败的统一异常（网络/配置/协议解析）。"""


@dataclass
class ToolCallReq:
    """模型发起的一次工具调用请求。

    id：OpenAI 协议里模型为每次 tool_calls 分配的标识（严格 role:"tool" 回填时
    tool 响应必须以 tool_call_id 原样带回）。MockLLM 脚本不携带 id——主循环对
    id 为空的请求合成确定性 id（call_<run_id>_<step>_<序号>），测试断言可复现。
    """
    name: str
    arguments: dict
    id: str | None = None


@dataclass
class LLMResponse:
    """一次补全的规范化结果。

    react 模式看 thought/content，function calling 模式看 tool_calls，
    final 非空表示模型给出最终答案。token 数优先取服务端 usage，缺失时粗估。
    """
    content: str | None = None
    tool_calls: list[ToolCallReq] = field(default_factory=list)
    finish_reason: str = "stop"
    tokens_in: int = 0
    tokens_out: int = 0


def estimate_tokens(text: str) -> int:
    """粗估 token 数：CJK 按字算、ASCII 按 4 字符一个 token。

    预算控制只需要量级正确，不追求精确分词（误差与说明见 context.py）。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + max(other // 4, 1 if other else 0)


class LLMProvider(Protocol):
    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse: ...
    def stream(self, messages: list[dict]) -> Iterator[str]: ...


class MockLLM:
    """脚本化 provider：按调用次序弹出预设响应，队列耗尽抛 LLMError。

    calls 记录每次收到的 messages，供测试断言"上下文里到底有什么"。
    """

    def __init__(self, script: list[LLMResponse]):
        self._script = list(script)
        self.calls: list[list[dict]] = []

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        self.calls.append([dict(m) for m in messages])
        if not self._script:
            raise LLMError("MockLLM 脚本已耗尽：测试预设的响应次数少于实际调用次数")
        resp = self._script.pop(0)
        if not resp.tokens_in:
            resp.tokens_in = sum(estimate_tokens(m.get("content") or "") for m in messages)
        if not resp.tokens_out:
            resp.tokens_out = estimate_tokens(resp.content or "") + 10 * len(resp.tool_calls)
        return resp

    def stream(self, messages: list[dict]) -> Iterator[str]:
        resp = self.complete(messages)
        text = resp.content or ""
        for i in range(0, len(text), 8):
            yield text[i:i + 8]


def _require_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise LLMError(
            f"缺少环境变量 {name}。请设置 MINIAGENT_LLM_BASE_URL / "
            "MINIAGENT_LLM_API_KEY / MINIAGENT_LLM_MODEL 后使用真实模型"
        )
    return val


class OpenAICompatibleLLM:
    """OpenAI 兼容接口 provider（DashScope/DeepSeek/GLM 等）。

    网络层可注入 httpx.Client 便于测试（MockTransport），生产用默认客户端。
    """

    def __init__(self, client: httpx.Client | None = None,
                 base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None):
        self.base_url = base_url or _require_env("MINIAGENT_LLM_BASE_URL")
        self.api_key = api_key or _require_env("MINIAGENT_LLM_API_KEY")
        self.model = model or _require_env("MINIAGENT_LLM_MODEL")
        self._client = client or httpx.Client(timeout=120)

    def _payload(self, messages: list[dict], tools: list[dict] | None, stream: bool) -> dict:
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "stream": stream,
        }
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
        return payload

    @staticmethod
    def _parse(data: dict) -> LLMResponse:
        # MA-6（评审 2.0）：协议解析全程包进 try——docstring 声明 LLMError 是
        # "网络/配置/协议解析"的统一异常，KeyError/JSONDecodeError 等裸抛会穿透
        # Agent.run（core.py 只 except LLMError）。真模型 finish_reason=length
        # 截断长参数（arguments 为坏 JSON）即此形态。
        try:
            msg = data["choices"][0]["message"]
            finish = data["choices"][0].get("finish_reason", "stop")
            calls = [
                ToolCallReq(
                    name=c["function"]["name"],
                    arguments=json.loads(c["function"]["arguments"] or "{}"),
                    id=c.get("id"),
                )
                for c in msg.get("tool_calls") or []
            ]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as e:
            raise LLMError(f"响应协议不符合 OpenAI 格式: {data!r}") from e
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            # MA-13（评审 3.0）：非 dict 真值（"usage": "n/a"/[1]/42）在两段 try
            # 之间裸抛 AttributeError——统一异常契约（docstring 承诺）的漏网口。
            raise LLMError(f"响应 usage 字段非法: {usage!r}")
        try:
            tokens_in = int(usage.get("prompt_tokens") or 0)
            tokens_out = int(usage.get("completion_tokens") or 0)
        except (TypeError, ValueError) as e:
            raise LLMError(f"响应 usage 字段非法: {usage!r}") from e
        return LLMResponse(
            content=msg.get("content"),
            tool_calls=calls,
            finish_reason=finish or "stop",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        try:
            resp = self._client.post(
                f"{self.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=self._payload(messages, tools, stream=False),
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise LLMError(f"LLM 接口返回 {e.response.status_code}: {e.response.text[:200]}") from e
        except httpx.HTTPError as e:
            raise LLMError(f"LLM 网络错误: {e}") from e
        try:
            data = resp.json()
        except ValueError as e:  # json.JSONDecodeError：200 + HTML/截断响应体
            raise LLMError(f"LLM 返回了非 JSON 响应体: {resp.text[:200]!r}") from e
        return self._parse(data)

    def stream(self, messages: list[dict]) -> Iterator[str]:
        """SSE 流式：逐块产出 content 增量，tool_calls 场景不适用流式。"""
        with self._client.stream(
            "POST",
            f"{self.base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json=self._payload(messages, None, stream=True),
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                    delta = chunk["choices"][0].get("delta") or {}
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue
                if delta.get("content"):
                    yield delta["content"]
