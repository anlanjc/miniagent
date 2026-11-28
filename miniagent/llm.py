"""LLM provider 抽象层。

MockLLM 用脚本化响应队列保证测试与 demo 的确定性；
OpenAICompatibleLLM 走 OpenAI 兼容接口（DashScope 等），密钥只从环境变量读取。
MINI-22：错误分类（status_code/retryable）+ 两个组合子（RetryingLLM 重试退避 /
FallbackLLM 故障切换）——provider 层的可组合韧性，Agent 主循环零感知。
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Protocol

import httpx

# 可重试的 HTTP 状态（限流与网关临时故障；4xx 参数/鉴权类不可重试）
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    """LLM 调用失败的统一异常（网络/配置/协议解析）。

    MINI-22：status_code/retryable 供 RetryingLLM/FallbackLLM 分类——
    retryable=None 表示未分类（自定义 provider 未标注），按可重试对待
    （网络类错误是重试的主对象；确定不可重试的必须显式标 False）。
    """

    def __init__(self, message: str, *, status_code: int | None = None,
                 retryable: bool | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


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
            # 协议解析失败（含 finish_reason=length 截断坏 JSON）是确定性输出
            # 问题——重试同样的请求无收益，显式标不可重试
            raise LLMError(f"响应协议不符合 OpenAI 格式: {data!r}",
                           retryable=False) from e
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            # MA-13（评审 3.0）：非 dict 真值（"usage": "n/a"/[1]/42）在两段 try
            # 之间裸抛 AttributeError——统一异常契约（docstring 承诺）的漏网口。
            raise LLMError(f"响应 usage 字段非法: {usage!r}", retryable=False)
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
            code = e.response.status_code
            raise LLMError(
                f"LLM 接口返回 {code}: {e.response.text[:200]}",
                status_code=code,
                retryable=code in _RETRYABLE_STATUS,
            ) from e
        except httpx.HTTPError as e:
            # 网络层（连接/读写/超时）：可重试的主对象
            raise LLMError(f"LLM 网络错误: {e}", retryable=True) from e
        try:
            data = resp.json()
        except ValueError as e:  # json.JSONDecodeError：200 + HTML/截断响应体
            # 多为网关错误页/代理劫持形态（200 包着 HTML）——按可重试对待
            raise LLMError(f"LLM 返回了非 JSON 响应体: {resp.text[:200]!r}",
                           retryable=True) from e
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


class RetryingLLM:
    """重试组合子：对可重试错误做指数退避，非可重试错误立即上抛。

    MINI-22。retryable 分类语义见 LLMError——None（未分类，自定义 provider）
    按可重试对待；False（协议解析/鉴权/参数类）确定性失败，重试无收益直接抛。
    推荐与 FallbackLLM 组合：FallbackLLM(RetryingLLM(primary), RetryingLLM(fallback))
    ——重试解决抖动，切换解决供应商故障，两层各管一个时间尺度。
    """

    def __init__(self, provider: LLMProvider, max_attempts: int = 3,
                 backoff_seconds: float = 0.5, backoff_factor: float = 2.0):
        if max_attempts < 1:
            raise ValueError(f"max_attempts 至少为 1: {max_attempts}")
        self.provider = provider
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.backoff_factor = backoff_factor
        self.attempts_used = 0   # 最近一次 complete 的实际尝试次数（观测用）

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        last: LLMError | None = None
        self.attempts_used = 0
        for attempt in range(self.max_attempts):
            self.attempts_used = attempt + 1
            try:
                return self.provider.complete(messages, tools)
            except LLMError as e:
                last = e
                if e.retryable is False or attempt == self.max_attempts - 1:
                    raise
                time.sleep(self.backoff_seconds * (self.backoff_factor ** attempt))
        raise last  # pragma: no cover — 循环内必 return 或 raise

    def stream(self, messages: list[dict]) -> Iterator[str]:
        return self.provider.stream(messages)


class FallbackLLM:
    """故障切换组合子：primary 失败后切换 fallback（不重试——重试是 RetryingLLM 的事）。

    MINI-22。切换是可观测事件：switches 计数 + last_provider 记录当前生效
    provider（评测/排障时回答"这次谁在回答"）。两层组合语义：
    - 单 provider 抖动 → RetryingLLM 吸收（同供应商内退避）
    - 供应商故障 → FallbackLLM 切换（跨供应商）
    stream 沿 primary（流式场景不支持静默切换——首块已发给客户端后无法重来，
    诚实边界：fallback 只保证 complete 语义）。
    """

    def __init__(self, primary: LLMProvider, fallback: LLMProvider):
        self.primary = primary
        self.fallback = fallback
        self.switches = 0          # 累计切换次数（0 = primary 一直健康）
        self.last_provider = "primary"

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        try:
            resp = self.primary.complete(messages, tools)
            self.last_provider = "primary"
            return resp
        except LLMError:
            self.switches += 1
            self.last_provider = "fallback"
            return self.fallback.complete(messages, tools)

    def stream(self, messages: list[dict]) -> Iterator[str]:
        return self.primary.stream(messages)
