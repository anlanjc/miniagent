"""最小 stdio MCP server（测试夹具，零依赖，仅标准库）。

实现协议面最小闭环：initialize 握手 → tools/list（echo / fail_always /
延迟 1.5s 的 slow）→ tools/call。供 test_mcp.py 的真实子进程集成测试与
examples/demo_mcp.py 的协议演示使用——它同时是"协议长什么样"的可读文档。
"""
from __future__ import annotations

import json
import sys
import time

TOOLS = [
    {
        "name": "echo",
        "description": "原样返回参数文本（模拟查询类工具）",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "fail_always",
        "description": "永远返回 isError（测 [工具错误] 观察值路径）",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "slow",
        "description": "延迟 1.5s 后返回（测超时路径）",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
]


def handle(req: dict) -> dict | None:
    method = req.get("method")
    rid = req.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "protocolVersion": (req.get("params") or {}).get(
                    "protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "echo-fixture", "version": "0.1.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = (req.get("params") or {}).get("name")
        args = (req.get("params") or {}).get("arguments") or {}
        if name == "fail_always":
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "夹具故意失败"}],
                "isError": True}}
        if name == "slow":
            time.sleep(1.5)
        text = " ".join(str(v) for v in args.values()) or "empty"
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": text}]}}
    if rid is not None:
        return {"jsonrpc": "2.0", "id": rid, "error": {
            "code": -32601, "message": f"method not found: {method}"}}
    return None   # 通知：不回


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
