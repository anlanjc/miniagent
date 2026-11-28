"""异步人工审批测试（MINI-27）：ApprovalHub 挂起-决议-恢复全链路。

语义核心：审批不改 ToolGate.check 二态签名、不改 Agent 主循环——confirmer
出口扩为 bool | str，ApprovalHub.confirm 以 str 透传拒绝理由。三种唤醒源
（决议 > 取消 > 超时）各钉一钉；并行批的"审批等待计入工具超时窗口"诚实
边界也钉死（工具超时先到 → 占位观察值，审批随后自行超时，迟到决议丢弃）。

测试无固定 sleep：决议方轮询 hub.pending() 出现即 resolve，断言方用
_wait_for 死线轮询。
"""
import threading
import time

from miniagent import Agent, AgentConfig, ApprovalHub, LLMResponse, MockLLM, ToolCallReq, ToolRegistry, tool
from miniagent.parallel import ParallelToolConfig
from miniagent.permissions import Permission, PermissionConfig, ToolGate
from tests.conftest import react_final, react_step


def make_registry():
    """带副作用记账的工具册：purge 危险（进 calls），lookup 只读。"""
    calls: list[str] = []

    @tool
    def purge(table: str) -> str:
        """危险：清空表"""
        calls.append(table)
        return f"已清空 {table}"

    @tool
    def lookup(query: str) -> str:
        """只读查询"""
        return f"命中:{query}"

    return ToolRegistry([purge, lookup]), calls


def dangerous_gate(confirmer) -> ToolGate:
    return ToolGate(PermissionConfig(classifications={"purge": Permission.DANGEROUS}),
                    confirmer=confirmer)


def _wait_for(fn, timeout: float = 2.0, poll: float = 0.02):
    """死线轮询：fn() 非空即返回，超时返回最后一次值（不裸 sleep）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(poll)
    return fn()


def _spawn_resolver(hub: ApprovalHub, approved: bool, reason: str = "",
                    take: int = 1) -> threading.Thread:
    """决议线程：pending 出现即逐条 resolve（take 条为止）。"""
    seen: set[str] = set()

    def _run():
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(seen) < take:
            for p in hub.pending():
                if p["key"] not in seen:
                    seen.add(p["key"])
                    hub.resolve(p["key"], approved, reason)
            time.sleep(0.01)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


# ---- confirm 三种出口 ----

def test_confirm_approved_returns_true():
    hub = ApprovalHub(timeout=5.0)
    registry, _ = make_registry()
    t = _spawn_resolver(hub, True)
    verdict = hub.confirm(registry.get("purge"), {"table": "users"})
    t.join()
    assert verdict is True
    assert hub.log[0]["approved"] is True and hub.log[0]["key"] == "a1"
    assert isinstance(hub.log[0]["waited_ms"], float)


def test_confirm_deny_reason_passthrough():
    """str 出口：拒绝理由从 confirm 原样返回（gate 层语义另见下一用例）。"""
    hub = ApprovalHub(timeout=5.0)
    registry, _ = make_registry()
    t = _spawn_resolver(hub, False, reason="生产库禁止清空")
    verdict = hub.confirm(registry.get("purge"), {"table": "users"})
    t.join()
    assert verdict == "生产库禁止清空"
    assert hub.log[0]["approved"] is False
    assert hub.log[0]["reason"] == "生产库禁止清空"


def test_gate_str_verdict_flows_to_audit_and_denial():
    """gate 层：confirmer 返回 str → check 拒绝并让理由进返回值与审计。"""
    registry, _ = make_registry()
    gate = ToolGate(PermissionConfig(classifications={"purge": Permission.DANGEROUS}),
                    confirmer=lambda t, a: "生产库禁止清空")
    ok, reason, level = gate.check(registry.get("purge"), {"table": "users"})
    assert ok is False and reason == "生产库禁止清空"
    assert level is Permission.DANGEROUS
    assert gate.audit[-1]["granted"] is False
    assert gate.audit[-1]["reason"] == "生产库禁止清空"


def test_confirmer_false_keeps_legacy_message():
    """旧契约回归：confirmer 返回 False（bool）走原通用文案，逐字不变。"""
    gate = ToolGate(PermissionConfig(classifications={"purge": Permission.DANGEROUS}),
                    confirmer=lambda t, a: False)
    ok, reason, _ = gate.check(type("T", (), {"name": "purge"})(), {})
    assert ok is False and reason == "人工确认未通过，已拒绝"


def test_confirmer_empty_string_falls_back():
    """verdict 空字符串视为无效理由 → 兜底通用文案（不透传空串）。"""
    gate = ToolGate(PermissionConfig(classifications={"purge": Permission.DANGEROUS}),
                    confirmer=lambda t, a: "")
    ok, reason, _ = gate.check(type("T", (), {"name": "purge"})(), {})
    assert ok is False and reason == "人工确认未通过，已拒绝"


def test_timeout_auto_deny():
    """超时即默认拒绝：无人决议时 confirm 不得无限挂起。"""
    hub = ApprovalHub(timeout=0.05)
    registry, _ = make_registry()
    verdict = hub.confirm(registry.get("purge"), {"table": "users"})
    assert isinstance(verdict, str) and "审批超时" in verdict
    assert hub.log[0]["approved"] is False
    assert hub.pending() == [], "出表后不得残留未决条目"


def test_late_resolve_after_timeout_rejected():
    """迟到决议丢弃：条目已出表，resolve 命中不了（返回 False）。"""
    hub = ApprovalHub(timeout=0.05)
    registry, _ = make_registry()
    hub.confirm(registry.get("purge"), {"table": "users"})
    key = hub.log[0]["key"]
    assert hub.resolve(key, True) is False


def test_cancel_wakes_pending():
    """取消唤醒：cancel_event 置位时挂起的 confirm 以取消理由拒绝收场。"""
    cancel_ev = threading.Event()
    hub = ApprovalHub(timeout=30.0, cancel_event=cancel_ev)
    registry, _ = make_registry()

    def _cancel_when_pending():
        _wait_for(lambda: hub.pending())
        cancel_ev.set()

    threading.Thread(target=_cancel_when_pending, daemon=True).start()
    verdict = hub.confirm(registry.get("purge"), {"table": "users"})
    assert verdict == "运行已取消，待审批自动拒绝"
    assert hub.resolve(hub.log[0]["key"], True) is False


def test_pending_snapshot_and_resolve_roundtrip():
    """pending 快照 + 决议往返：confirm 挂起在子线程，主线程探到条目后放行。"""
    hub = ApprovalHub(timeout=5.0)
    registry, _ = make_registry()
    out: dict = {}

    def _confirm():
        out["verdict"] = hub.confirm(registry.get("purge"), {"table": "users"})

    t = threading.Thread(target=_confirm, daemon=True)
    t.start()
    pend = _wait_for(lambda: hub.pending())
    assert pend and pend[0]["tool"] == "purge"
    assert hub.resolve(pend[0]["key"], True, reason="放行") is True
    t.join(timeout=2.0)
    assert out["verdict"] is True


# ---- Agent 端到端 ----

def test_agent_e2e_approved_executes_tool():
    registry, calls = make_registry()
    hub = ApprovalHub(timeout=5.0)
    llm = MockLLM([react_step("清理", "purge", {"table": "users"}), react_final("清完了")])
    agent = Agent(llm, registry, AgentConfig(mode="react"), gate=dangerous_gate(hub.confirm))
    t = _spawn_resolver(hub, True)
    result = agent.run("清空 users 表")
    t.join()
    assert result.stopped_reason == "completed"
    assert calls == ["users"], "批准后工具必须真执行"
    assert any("已清空 users" in e.payload for e in result.events if e.type == "observation")


def test_agent_e2e_denied_model_adapts():
    """拒绝不是终止：理由作为 permission_denied 回灌，模型改道安全工具收尾。"""
    registry, calls = make_registry()
    hub = ApprovalHub(timeout=5.0)
    llm = MockLLM([
        react_step("清理", "purge", {"table": "users"}),
        react_step("改查", "lookup", {"query": "users"}),
        react_final("已改为只读查询"),
    ])
    agent = Agent(llm, registry, AgentConfig(mode="react"), gate=dangerous_gate(hub.confirm))
    t = _spawn_resolver(hub, False, reason="生产表禁止清空")
    result = agent.run("清空 users 表")
    t.join()
    assert result.stopped_reason == "completed"
    assert calls == [], "拒绝的工具副作用不得落地"
    denied = [e for e in result.events if e.type == "permission_denied"]
    assert any("生产表禁止清空" in e.payload for e in denied), "拒绝理由必须回灌到模型"
    assert any("命中:users" in e.payload for e in result.events if e.type == "observation")


def _fc_batch_response(tables: list[str]) -> LLMResponse:
    return LLMResponse(
        content=None,
        tool_calls=[ToolCallReq(name="purge", arguments={"table": t}) for t in tables],
        finish_reason="tool_calls",
    )


def test_fc_parallel_batch_each_decided():
    """并行批 × 审批：批内两个危险调用各发各决，全部放行后执行。"""
    registry, calls = make_registry()
    hub = ApprovalHub(timeout=5.0)
    llm = MockLLM([_fc_batch_response(["t1", "t2"]), react_final("都清了")])
    cfg = AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(max_concurrency=2, timeout=30.0))
    agent = Agent(llm, registry, cfg, gate=dangerous_gate(hub.confirm))
    t = _spawn_resolver(hub, True, take=2)
    result = agent.run("清空 t1 和 t2")
    t.join()
    assert result.stopped_reason == "completed"
    # 并行批的执行顺序取决于线程调度，顺序无关断言（先前 == ["t1","t2"] 是真 flake）
    assert sorted(calls) == ["t1", "t2"]
    assert len([e for e in hub.log if e["approved"]]) == 2


def test_parallel_tool_timeout_wins_over_approval():
    """诚实边界：并行批中审批等待计入工具超时窗口——工具超时先到给占位
    观察值，审批随后自行超时关闭，迟到决议丢弃。"""
    registry, calls = make_registry()
    hub = ApprovalHub(timeout=0.3)   # > 工具超时 0.1：wait_for 先赢
    llm = MockLLM([_fc_batch_response(["t1", "t2"]), react_final("收到超时")])
    cfg = AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(max_concurrency=2, timeout=0.1))
    agent = Agent(llm, registry, cfg, gate=dangerous_gate(hub.confirm))
    result = agent.run("清空 t1 和 t2")
    assert result.stopped_reason == "completed"
    assert calls == []
    timeouts = [e for e in result.events
                if "[工具错误]" in e.payload and "执行超时" in e.payload]
    assert len(timeouts) == 2, "两个调用都应以超时占位收场（MA-5 归一为 [工具错误] 前缀）"
    entries = _wait_for(lambda: hub.log if len(hub.log) >= 2 else None, timeout=2.0)
    assert entries and all("审批超时" in e["reason"] for e in entries)
    assert hub.resolve("a1", True) is False, "审批超时出表后决议必须被丢弃"
