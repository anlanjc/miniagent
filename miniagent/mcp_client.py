"""MCP 最小客户端（Host 侧）——零依赖手写 JSON-RPC，接入同一套受控工具链。

为什么手写（与 llm.py httpx 直连同一论证）：MCP stdio 传输本质是
**newline-delimited JSON-RPC 2.0**，协议面只有 4 个方法（initialize /
notifications/initialized / tools/list / tools/call）。拉 SDK 学不到协议，
30 行手写才看得到"请求-响应按 id 配对、通知无 id、服务端反向请求要应答"
这三个协议核心。本模块与 askbi 的 FastMCP server（生态侧）互为端到端：
自研 Harness ↔ 真实 MCP server 的闭环 demo 见 examples/demo_mcp.py。

架构（与权限闸/护栏的协同是卖点，不是"又能调工具了"）：
- `McpTransport` 协议 + `StdioMcpTransport`（子进程 stdio，读线程+队列）
- `McpClient`：握手 → 列工具 → 调工具；通知跳过、迟到响应跳过、
  服务端反向请求按协议回 -32601（保持对话可继续，不假装是完整 Host）
- `register_mcp_tools`：远端工具包装成 miniagent `Tool` 进同一 `ToolRegistry`
  ——**外部工具走与本地工具完全相同的受控链路**：权限闸判级（MCP 工具默认
  只读级，危险判级交 DynamicRule）、超时（内层 recv 超时 + 外层线程池超时
  双层）、cap_tool_result 限长、事件流留痕、死循环护栏。
"""
from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Protocol

from .tools import Tool, ToolError, ToolRegistry

# MCP 规范版本（2025-06-18）；服务端可能在 initialize 响应里回它支持的版本，
# 客户端记录但不对版本号做硬校验（协议面向"能力协商"而非版本锁死）。
MCP_PROTOCOL_VERSION = "2025-06-18"

# JSON-RPC 标准错误码里本客户端用到的两个
_METHOD_NOT_FOUND = -32601


class McpError(RuntimeError):
    """MCP 协议层统一异常（握手失败/超时/远端错误/isError）。"""


class McpTransport(Protocol):
    """传输抽象：send 一条 JSON 消息、recv 一条消息（阻塞，带超时）。"""

    def send(self, obj: dict) -> None: ...

    def recv(self, timeout: float | None = None) -> dict: ...

    def close(self) -> None: ...


class StdioMcpTransport:
    """stdio 传输：子进程 stdin/stdout 逐行 JSON-RPC。

    读线程把 stdout 行解析后入队（recv 带超时从队列取）；stderr 由独立线程
    持续排空（只留尾部若干行用于错误归因）——不排空会在 server 大量打日志
    时把管道写满、反压把 server 卡死，这是 stdio 集成的经典死锁。
    """

    def __init__(self, command: list[str], cwd: str | None = None,
                 env: dict | None = None):
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,   # 行缓冲（text 模式）
            cwd=cwd,
            env=env,
        )
        self._send_lock = threading.Lock()
        self._queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True,
                                        name="mcp-stdout")
        self._drainer = threading.Thread(target=self._pump_stderr, daemon=True,
                                         name="mcp-stderr")
        self._reader.start()
        self._drainer.start()

    def _pump_stdout(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._queue.put(("ok", json.loads(line)))
            except ValueError:
                self._queue.put(("bad", line))
        self._queue.put(("eof", None))

    def _pump_stderr(self) -> None:
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            self._stderr_tail.append(line.rstrip())

    def _tail(self) -> str:
        return " | ".join(list(self._stderr_tail)[-3:])

    def send(self, obj: dict) -> None:
        if self._proc.poll() is not None:
            raise McpError(f"MCP server 进程已退出（exit={self._proc.returncode}）"
                           f" stderr: {self._tail()}")
        try:
            with self._send_lock:
                assert self._proc.stdin is not None
                self._proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as e:
            raise McpError(f"MCP stdio 写入失败: {e} stderr: {self._tail()}") from e

    def recv(self, timeout: float | None = None) -> dict:
        try:
            kind, obj = self._queue.get(timeout=timeout if timeout else 60.0)
        except queue.Empty as e:
            raise McpError(f"MCP 响应超时（>{timeout}s）") from e
        if kind == "ok":
            return obj
        if kind == "bad":
            raise McpError(f"MCP 返回非 JSON 行: {obj!r}")
        raise McpError(f"MCP server 已关闭输出流 stderr: {self._tail()}")

    def close(self) -> None:
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self._proc.kill()
        # 读/排空线程是 daemon，随主进程收尾；这里只短暂 join 防资源悬挂
        self._reader.join(timeout=2)
        self._drainer.join(timeout=2)

    def __enter__(self) -> "StdioMcpTransport":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class McpClient:
    """MCP 客户端：initialize → tools/list → tools/call 三步协议面。

    单请求锁串行化（stdio 半双工：一次只有一个在飞请求）；响应按 id 配对，
    通知跳过、迟到响应跳过、服务端反向请求回 -32601 后继续等目标响应。
    """

    def __init__(self, transport: McpTransport,
                 client_name: str = "miniagent",
                 client_version: str = "0.1.0",
                 protocol_version: str = MCP_PROTOCOL_VERSION,
                 default_timeout: float = 30.0):
        self.transport = transport
        self.default_timeout = default_timeout
        self.protocol_version = protocol_version
        self.server_info: dict | None = None
        self.negotiated_version: str | None = None
        self._id = 0
        self._lock = threading.Lock()

    # -- 协议核心 ------------------------------------------------------- #

    def _request(self, method: str, params: dict | None,
                 timeout: float | None = None) -> dict:
        """发出请求并等 id 匹配的响应。通知/迟到响应跳过，服务端反向请求
        按协议回错（不假装实现了 sampling/roots 等能力）。"""
        with self._lock:
            self._id += 1
            rid = self._id
            self.transport.send({
                "jsonrpc": "2.0", "id": rid, "method": method,
                "params": params or {},
            })
            deadline = time.monotonic() + (timeout or self.default_timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise McpError(f"MCP 响应超时（{method}，>{timeout or self.default_timeout}s）")
                msg = self.transport.recv(timeout=remaining)
                if not isinstance(msg, dict):
                    raise McpError(f"MCP 消息非对象: {msg!r}")
                if "method" in msg:
                    if "id" in msg:
                        # 服务端反向请求（sampling/createMessage 等）：本客户端
                        # 未声明这些能力，按 JSON-RPC 规范回 method not found，
                        # 让 server 继续正常收尾，而不是装死等超时
                        self.transport.send({
                            "jsonrpc": "2.0", "id": msg["id"],
                            "error": {"code": _METHOD_NOT_FOUND,
                                      "message": f"miniagent 未实现 {msg['method']}"},
                        })
                    continue   # 通知（无 id）或已应答的反向请求：都不是目标响应
                if msg.get("id") != rid:
                    continue   # 迟到/无关响应：跳过（半双工下只可能是历史残留）
                if "error" in msg:
                    raise McpError(f"MCP {method} 失败: {msg['error']}")
                return msg.get("result") or {}

    def initialize(self) -> dict:
        """握手：initialize 请求 → 记录 server 信息 → 回 initialized 通知。"""
        result = self._request("initialize", {
            "protocolVersion": self.protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "miniagent", "version": "0.1.0"},
        })
        self.server_info = result.get("serverInfo")
        self.negotiated_version = result.get("protocolVersion")
        # initialized 是通知：无 id、无响应
        self.transport.send({"jsonrpc": "2.0",
                             "method": "notifications/initialized"})
        return result

    def list_tools(self, timeout: float | None = None) -> list[dict]:
        """tools/list：返回 [{name, description, inputSchema}]（畸形条目跳过）。"""
        result = self._request("tools/list", {}, timeout=timeout)
        tools = []
        for t in result.get("tools") or []:
            if isinstance(t, dict) and isinstance(t.get("name"), str) \
                    and isinstance(t.get("inputSchema", {}), dict):
                tools.append(t)
        return tools

    def call_tool(self, name: str, arguments: dict,
                  timeout: float | None = None) -> str:
        """tools/call：返回文本内容（多段 text 以 \n 连接）。

        isError=True 或 JSON-RPC error → McpError（由 Tool.invoke 包装成
        [工具错误] 观察值回灌，循环不崩）。"""
        result = self._request("tools/call",
                               {"name": name, "arguments": arguments},
                               timeout=timeout)
        content = result.get("content") or []
        parts = [c.get("text") for c in content
                 if isinstance(c, dict) and c.get("type") == "text"]
        text = "\n".join(p for p in parts if p)
        if result.get("isError"):
            raise McpError(f"MCP 工具 {name} 报告错误: {text or '(无文本)'}")
        return text

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "McpClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def register_mcp_tools(client: McpClient, registry: ToolRegistry,
                       timeout: float | None = None,
                       name_prefix: str | None = None) -> list[str]:
    """把 MCP server 的工具桥接进 miniagent ToolRegistry（同一受控链路）。

    - schema：直接用远端 inputSchema（MCP 与 OpenAI tools 同为 JSON Schema，
      `_build_parameters` 的手写生成器在这里让位给远端权威 schema）；
    - 默认只读级：ToolGate 对未声明工具的 default=READ 自动覆盖——远端能力
      若涉及写入/危险操作，调用方应配 DynamicRule 按参数升级判级；
    - 超时双层：内层 client.call_tool 的 recv 超时（timeout 参数），外层
      Tool.invoke 的线程池超时（AgentConfig.tool_timeouts 按工具名覆盖）；
    - 远端工具与本地工具重名 → ToolError（注册表唯一性契约，不静默改名）。
    返回注册成功的工具名列表。
    """
    registered: list[str] = []
    for t in client.list_tools():
        name = (name_prefix or "") + t["name"]
        schema = t.get("inputSchema") or {"type": "object", "properties": {},
                                          "required": []}
        if not isinstance(schema, dict):
            raise McpError(f"MCP 工具 {t['name']} inputSchema 非对象: {schema!r}")

        def make_fn(tool_name: str) -> Callable[..., str]:
            def fn(**kwargs) -> str:
                try:
                    text = client.call_tool(tool_name, kwargs, timeout=timeout)
                except McpError as e:
                    raise ToolError(str(e)) from e
                return text or "[MCP] 工具无文本返回"
            fn.__name__ = tool_name
            return fn

        registry.register(Tool(
            name=name,
            description=t.get("description") or "",
            fn=make_fn(t["name"]),
            parameters=schema,
        ))
        registered.append(name)
    return registered


def connect_stdio(command: list[str], cwd: str | None = None,
                  env: dict | None = None, **client_kwargs) -> McpClient:
    """一步式连接：StdioMcpTransport + initialize 握手。"""
    client = McpClient(StdioMcpTransport(command, cwd=cwd, env=env),
                       **client_kwargs)
    client.initialize()
    return client
