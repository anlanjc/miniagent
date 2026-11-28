"""MCP 最小客户端测试：协议形态（FakeTransport，无子进程）+ 真实 stdio 往返。

协议断言点（对应 mcp_client.py 的"协议即知识"定位）：
- initialize 请求三件套（protocolVersion/capabilities/clientInfo）+ initialized 通知无 id
- tools/call 的 params 形态（name + arguments）与文本结果抽取
- isError / JSON-RPC error → McpError → ToolError → [工具错误] 观察值的链路
- 通知跳过 / 迟到响应跳过 / 服务端反向请求回 -32601 后继续等目标响应
"""
import json
import queue
import sys
import threading
from pathlib import Path

import pytest

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.mcp_client import (
    McpClient,
    McpError,
    StdioMcpTransport,
    register_mcp_tools,
)
from tests.conftest import react_final

FIXTURE = str(Path(__file__).resolve().parent / "fixtures" / "echo_mcp_server.py")


# --------------------------------------------------------------------------- #
# FakeTransport：handler(req) -> dict | None，send 即自动应答（无子进程）

class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.sent: list[dict] = []
        self._q: "queue.Queue[dict]" = queue.Queue()
        self.closed = False

    def send(self, obj: dict) -> None:
        self.sent.append(obj)
        resp = self.handler(obj)
        if resp is not None:
            self._q.put(resp)

    def recv(self, timeout: float | None = None) -> dict:
        try:
            return self._q.get(timeout=timeout if timeout else 5.0)
        except queue.Empty as e:
            raise McpError("FakeTransport 超时") from e

    def close(self) -> None:
        self.closed = True


def fixture_handler(req: dict) -> dict | None:
    """FakeTransport 用的同款协议应答逻辑（与 fixtures/echo_mcp_server.py 一致）。"""
    method, rid = req.get("method"), req.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0.0.1"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": "echo", "description": "原样返回",
             "inputSchema": {"type": "object",
                             "properties": {"text": {"type": "string"}},
                             "required": ["text"]}},
            {"name": "broken", "description": "isError 路径",
             "inputSchema": {"type": "object", "properties": {}}},
        ]}}
    if method == "tools/call":
        params = req.get("params") or {}
        if params.get("name") == "broken":
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "远端炸了"}],
                "isError": True}}
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text",
                         "text": params.get("arguments", {}).get("text", "")}]}}
    return None


def make_client(**kw) -> tuple[McpClient, FakeTransport]:
    t = FakeTransport(fixture_handler)
    c = McpClient(t, **kw)
    c.initialize()
    return c, t


# --------------------------------------------------------------------------- #
# 协议形态断言

def test_initialize_handshake_shape():
    client, t = make_client()
    assert client.server_info == {"name": "fake", "version": "0.0.1"}
    init_req = t.sent[0]
    assert init_req["method"] == "initialize"
    assert init_req["params"]["protocolVersion"] == "2025-06-18"
    assert init_req["params"]["clientInfo"]["name"] == "miniagent"
    assert init_req["id"] == 1
    initialized = t.sent[1]
    assert initialized["method"] == "notifications/initialized"
    assert "id" not in initialized, "通知无 id（有 id 就成了等待响应的请求）"


def test_tools_call_params_shape_and_text_join():
    client, t = make_client()
    names = [x["name"] for x in client.list_tools()]
    assert names == ["echo", "broken"]
    out = client.call_tool("echo", {"text": "你好"})
    assert out == "你好"
    call_req = t.sent[-1]
    assert call_req["method"] == "tools/call"
    assert call_req["params"] == {"name": "echo", "arguments": {"text": "你好"}}


def test_tool_is_error_raises_mcp_error():
    client, _ = make_client()
    with pytest.raises(McpError, match="远端炸了"):
        client.call_tool("broken", {})


def test_jsonrpc_error_object_raises():
    def err_handler(req):
        if req.get("method") == "tools/list":
            return {"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32000, "message": "server 内部错误"}}
        return fixture_handler(req)

    c = McpClient(FakeTransport(err_handler))
    c.initialize()
    with pytest.raises(McpError, match="server 内部错误"):
        c.list_tools()


def test_notification_and_stale_response_skipped():
    """recv 侧来的是通知（无 id）/迟到响应（id 不匹配）→ 跳过，继续等目标响应。"""
    class NoisyTransport(FakeTransport):
        def send(self, obj):
            super().send(obj)
            # 每次请求后塞一条通知 + 一条迟到响应，目标响应最后到
            if obj.get("method") == "tools/list":
                self._q.put({"jsonrpc": "2.0", "method": "notifications/message",
                             "params": {"level": "info"}})
                self._q.put({"jsonrpc": "2.0", "id": 999, "result": {"tools": []}})

    c = McpClient(NoisyTransport(fixture_handler))
    c.initialize()
    tools = c.list_tools()
    assert [x["name"] for x in tools] == ["echo", "broken"]


def test_server_request_replied_method_not_found():
    """服务端反向请求（带 id 的 method）：按协议回 -32601，再继续等目标响应。"""
    class SamplingTransport(FakeTransport):
        def send(self, obj):
            self.sent.append(obj)
            if obj.get("method") == "tools/list":
                # 反向请求必须排在目标响应之前进队（半双工按序消费）——
                # 否则客户端拿到响应就返回，反向请求永远不被读
                self._q.put({"jsonrpc": "2.0", "id": 77,
                             "method": "sampling/createMessage", "params": {}})
            resp = self.handler(obj)
            if resp is not None:
                self._q.put(resp)

    t = SamplingTransport(fixture_handler)
    c = McpClient(t)
    c.initialize()
    tools = c.list_tools()
    assert [x["name"] for x in tools] == ["echo", "broken"]
    replies = [m for m in t.sent
               if m.get("id") == 77 and "error" in m]
    assert replies and replies[0]["error"]["code"] == -32601


def test_recv_timeout_raises():
    c = McpClient(FakeTransport(lambda req: None))   # 永不应答
    with pytest.raises(McpError, match="超时"):
        c.list_tools(timeout=0.05)


# --------------------------------------------------------------------------- #
# 工具桥接（与权限闸/事件流同一链路）

def test_register_mcp_tools_and_invoke_via_registry():
    client, _ = make_client()
    registry = ToolRegistry()
    names = register_mcp_tools(client, registry)
    assert names == ["echo", "broken"]
    echo = registry.get("echo")
    assert echo.parameters["properties"] == {"text": {"type": "string"}}
    assert "原样返回" in echo.description
    assert registry.get("echo").invoke({"text": "经 Tool.invoke"}) == "经 Tool.invoke"


def test_mcp_tool_error_becomes_tool_error():
    client, _ = make_client()
    registry = ToolRegistry()
    register_mcp_tools(client, registry)
    from miniagent.tools import ToolError
    with pytest.raises(ToolError, match="远端炸了"):
        registry.get("broken").invoke({})


def test_agent_full_loop_with_mcp_tool():
    """端到端：MCP 桥接工具进注册表 → Agent（react 模式）调用 → 观察值回灌 → final。"""
    client, _ = make_client()
    registry = ToolRegistry()

    @tool
    def local_square(x: int) -> str:
        """本地工具：平方"""
        return str(x * x)

    register_mcp_tools(client, registry)
    registry.register(local_square)

    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 需要 MCP 工具\nAction: echo\n"
            "Action Input: {\"text\": \"来自 MCP\"}")),
        LLMResponse(content=(
            "Thought: 汇总\nFinal Answer: MCP 返回=来自 MCP")),
    ])
    result = Agent(llm, registry, AgentConfig(mode="react")).run("测 MCP 工具")
    assert "MCP 返回=来自 MCP" in (result.final or "")
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("来自 MCP" in o for o in obs)


def test_mcp_tool_through_permission_gate():
    """MCP 远端工具走与本地工具同一权限闸：默认 READ 放行 + 审计留痕；
    DynamicRule 在 check() 时按参数升级——参数含危险词 → 危险级且无确认
    通道 → 拒绝（visible_tools 是静态判级，参数级升级发生在调用时）。"""
    from miniagent.permissions import PermissionConfig, Permission, ToolGate, param_contains_rule

    client, _ = make_client()
    registry = ToolRegistry()
    register_mcp_tools(client, registry)

    audit: list[dict] = []
    gate = ToolGate(
        PermissionConfig(
            default=Permission.READ,
            dynamic_rules=(param_contains_rule(
                "rule_drop", "text", ("drop",), Permission.DANGEROUS),),
        ),
        audit=audit,
    )
    # 静态判级下远端工具可见（MCP 工具默认只读级）
    visible = sorted(x.name for x in gate.visible_tools(registry))
    assert visible == ["broken", "echo"]
    # 正常参数：READ 放行 + 审计
    allowed, _, level = gate.check(registry.get("echo"), {"text": "正常"})
    assert allowed and level is Permission.READ
    # 危险参数（text 含 drop）：升级 DANGEROUS，无确认通道 → 拒绝
    allowed, reason, level = gate.check(registry.get("echo"), {"text": "drop table"})
    assert not allowed and level is Permission.DANGEROUS
    assert "危险" in reason
    kinds = {(a["tool"], a["granted"]) for a in audit}
    assert ("echo", True) in kinds and ("echo", False) in kinds


# --------------------------------------------------------------------------- #
# 真实 stdio 往返（子进程夹具，无网络）

def test_stdio_roundtrip_real_subprocess():
    with StdioMcpTransport([sys.executable, FIXTURE]) as t:
        c = McpClient(t)
        info = c.initialize()
        assert info["serverInfo"]["name"] == "echo-fixture"
        assert c.negotiated_version == "2025-06-18"
        tools = {x["name"] for x in c.list_tools()}
        assert {"echo", "fail_always", "slow"} <= tools
        assert c.call_tool("echo", {"text": "真子进程"}) == "真子进程"
        with pytest.raises(McpError, match="夹具故意失败"):
            c.call_tool("fail_always", {})


def test_stdio_tool_timeout():
    """内层 recv 超时：slow（1.5s）在 0.3s 预算内必须抛 McpError——
    外层线程池超时（Tool.invoke）之外，客户端自带的第二层保险。"""
    with StdioMcpTransport([sys.executable, FIXTURE]) as t:
        c = McpClient(t)
        c.initialize()
        with pytest.raises(McpError, match="超时"):
            c.call_tool("slow", {}, timeout=0.3)


def test_stdio_deadlock_guard_stderr_drained(tmp_path):
    """stderr 大量输出不排空会把管道写满、反压卡死 server——排空线程的
    存在性验证：夹具正常收尾即通过（卡死会超时）。"""
    import subprocess as sp

    noisy = tmp_path / "noisy_server.py"
    noisy.write_text(
        "import json, sys\n"
        "for _ in range(20000):\n"
        "    sys.stderr.write('x' * 200 + '\\n')\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req['id'],"
        " 'result': {'protocolVersion': '2025-06-18', 'capabilities': {},"
        " 'serverInfo': {'name': 'noisy', 'version': '0'}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif req.get('method') == 'notifications/initialized':\n"
        "        pass\n"
        "    else:\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'),"
        " 'result': {}}) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    t = StdioMcpTransport([sys.executable, str(noisy)])
    try:
        c = McpClient(t)
        c.initialize()
        assert c.server_info["name"] == "noisy"
    finally:
        t.close()
