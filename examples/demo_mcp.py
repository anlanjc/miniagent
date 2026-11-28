"""跨仓生态闭环 demo：miniagent（自研 Harness，零依赖 MCP 客户端）
↔ askbi 的 FastMCP server（真实 stdio MCP 服务，DuckDB 沙箱数据服务）。

演示三层事实：
1. 协议层：initialize 握手 / tools/list / tools/call——协议面只有 4 个方法，
   手写 30 行 JSON-RPC 就能接入任何 stdio MCP server；
2. 受控链路层：远端工具注册进同一 ToolRegistry，走与本地工具**完全相同**的
   权限闸（判级+审计）、超时、cap 限长、事件流与死循环护栏；
3. Agent 层：react 模式的完整循环里，MCP 工具与本地工具无差别地被调用。

确定性：LLM 用 MockLLM 脚本（零 token 成本）；MCP server 是本地子进程（零网络）。
前置：同工作区的 askbi 仓及其 .venv（server 侧需要 mcp SDK；miniagent 侧零依赖）。
缺前置时打印指引退出（不误红，与 demo_memory 的姊妹仓守卫同款）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolCallReq, ToolRegistry, tool  # noqa: E402
from miniagent.mcp_client import connect_stdio, register_mcp_tools  # noqa: E402
from miniagent.permissions import PermissionConfig, ToolGate  # noqa: E402

ASKBI_DIR = Path(__file__).resolve().parents[2] / "askbi"
ASKBI_PY = ASKBI_DIR / ".venv" / "Scripts" / "python.exe"


def main() -> None:
    if not ASKBI_DIR.exists() or not ASKBI_PY.exists():
        print("[demo_mcp] 未找到 askbi 姊妹仓或其 venv（需要 askbi/.venv 提供 mcp SDK）。")
        print("  跳过演示。miniagent 自身的 MCP 能力用零依赖夹具验证：")
        print("  python -m pytest tests/test_mcp.py -v")
        return

    print("=" * 72)
    print("① 协议层：miniagent（零依赖 JSON-RPC 客户端）↔ askbi FastMCP server")
    print("=" * 72)
    client = connect_stdio([str(ASKBI_PY), "-m", "app.mcp.server"], cwd=str(ASKBI_DIR))
    print(f"serverInfo: {client.server_info}")
    print(f"协商协议版本: {client.negotiated_version}")
    remote_tools = client.list_tools()
    for t in remote_tools:
        print(f"  - {t['name']}: {(t.get('description') or '')[:40]}…")

    print()
    print("=" * 72)
    print("② 受控链路层：远端工具与本地工具进同一注册表 + 同一权限闸")
    print("=" * 72)
    registry = ToolRegistry()

    @tool
    def local_note(text: str) -> str:
        """本地工具：把一句话记到分析纪要（对照 MCP 远端工具）"""
        return f"[纪要] {text}"

    mcp_names = register_mcp_tools(client, registry)
    registry.register(local_note)
    audit: list[dict] = []
    gate = ToolGate(PermissionConfig(), audit=audit)
    print(f"本地工具: local_note | MCP 桥接: {mcp_names}")
    print(f"权限审计（默认 READ 放行）: "
          f"{[(a['tool'], a['level']) for a in audit] or '（尚未有调用）'}")

    print()
    print("=" * 72)
    print("③ Agent 层：react 循环里 MCP 工具被无差别调用（MockLLM 确定性脚本）")
    print("=" * 72)
    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 先查指标字典，确认销售额的权威口径\n"
            "Action: list_metrics\nAction Input: {}")),
        LLMResponse(content=(
            "Thought: 口径是折后销售额；按渠道拉销售额明细\n"
            "Action: query_metric\n"
            "Action Input: {\"metric\": \"revenue\", \"dimensions\": [\"channel\"], "
            "\"time\": {\"mode\": \"all\"}, \"limit\": 3}")),
        LLMResponse(content=(
            "Thought: 数据到手\nFinal Answer: 已从 askbi MCP 拉到按渠道销售额"
            "（折后口径，见上方 Observation 的 SQL 与结果）。")),
    ])
    agent = Agent(llm, registry, AgentConfig(mode="react"), gate=gate)
    result = agent.run("查一下按渠道的销售额")
    for ev in result.events:
        mark = {"tool_call": "→调用", "observation": "←观察", "final": "✔最终"}.get(
            ev.type, f" {ev.type}")
        payload = ev.payload.replace("\n", " ")
        print(f"  step{ev.step} {mark}: {payload[:110]}")
    print(f"\n stopped_reason={result.stopped_reason} "
          f"tokens_in={result.tokens_in} tokens_out={result.tokens_out}")
    print("权限审计（MCP 工具与本地工具同链路）:")
    for a in audit:
        print(f"  {a['tool']} level={a['level']} granted={a['granted']} ({a['reason']})")

    client.close()
    print("\n闭环成立：自研 Harness 未加任何依赖，接入了真实 MCP 数据服务并走完全链路。")


if __name__ == "__main__":
    main()
