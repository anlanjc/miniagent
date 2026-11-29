"""MINI-33：委派路径的权限闸继承——工具进入执行的三条入口（本地注册 / MCP 桥接 /
子 Agent 委派）中最后一条的覆盖面测试。

审计裁决钉死的四点：
1. 唯一正确接线 = 子 Agent **共享父 gate 对象**（同一审计表 + 同一 confirmer/hub，
   子层审批请求由父侧端点决议）；给子新建独立 hub 会产生永不可决的审批
   （fail-safe 超时默认拒绝）——test_swarm_shared_hub_* 是这条的反模式守卫。
2. 缺省 gate=None 零行为变化（既有调用点位置兼容）。
3. supervisor 工厂产物 `agent.gate = agent.gate or self.gate`——不覆盖工厂显式 gate。
4. 子层拦截凭证对父可见的三通道（MINI-33 起两点，MINI-40 增第三点）：
   摘要头"权限拒绝 N 次"计数 + 共享审计表 + delegation 事件转发（子层
   permission_denied 事件以 type="delegation" 进父事件流——可观测但不进父
   模型窗口，父流内不存在裸 type="permission_denied" 的子层事件）。
"""
import threading
import time

from miniagent import Agent, AgentConfig, ApprovalHub, MockLLM, ToolRegistry, tool
from miniagent.permissions import Permission, PermissionConfig, ToolGate
from miniagent.supervisor import SupervisorRuntime, Worker
from miniagent.swarm import delegate_tool_timeouts, make_subagent_tool
from tests.conftest import react_final, react_step


def make_reg(calls: list) -> ToolRegistry:
    @tool
    def search(query: str) -> str:
        """检索"""
        return "8848 米"

    @tool
    def purge(table: str) -> str:
        """危险：清空数据库表"""
        calls.append(table)
        return f"已清空 {table}"

    return ToolRegistry([search, purge])


def strict_gate(confirmer=None) -> ToolGate:
    return ToolGate(PermissionConfig(default=Permission.READ,
                                     classifications={"purge": Permission.DANGEROUS}),
                    confirmer=confirmer)


def delegate_script() -> list:
    return [react_step("委派子任务", "delegate_subtask", {"subtask": "清空 demo 表"}),
            react_final("委派完成")]


def child_purge_script() -> list:
    return [react_step("清库", "purge", {"table": "demo"}), react_final("子任务完成")]


def resolve_when_pending(hub: ApprovalHub, approved: bool) -> None:
    """人工决议替身：pending 出现即决议（死线 5s，fail-safe 超时默认拒绝）。"""
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pend = hub.pending()
        if pend:
            hub.resolve(pend[0]["key"], approved, "" if approved else "演示库禁止清空")
            return
        time.sleep(0.01)


# ---------------- swarm：委派闸继承 ----------------


def test_swarm_gate_blocks_dangerous_in_child():
    """子 Agent 经共享 gate 拦截危险工具：副作用不落地，摘要头带拒绝计数。"""
    calls: list = []
    reg = make_reg(calls)
    gate = strict_gate()
    subagent_tool = make_subagent_tool(MockLLM(child_purge_script()), tools=reg, gate=gate)
    parent = Agent(MockLLM(delegate_script()), ToolRegistry([subagent_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
                   gate=gate)
    result = parent.run("委派清库")
    assert calls == []                       # 子层的 purge 被拒，副作用零落地
    obs = [e for e in result.events if e.type == "observation"]
    assert any("权限拒绝" in e.payload for e in obs)   # 计数进摘要头（父可见）
    # MINI-40 后：子层事件以 delegation 类型转发进父流（可观测），但不存在裸
    # permission_denied 类型的子层事件（delegation 载荷携带转发前缀）；子层
    # 拒绝凭证同时在共享审计表
    assert all(e.type != "permission_denied" for e in result.events)
    assert any(e.type == "delegation" and "permission_denied" in e.payload
               for e in result.events)
    denied = [e for e in gate.audit if e["tool"] == "purge" and not e["granted"]]
    assert len(denied) == 1                  # 凭证在共享审计表（子层那条）


def test_swarm_summary_header_denied_count_exact():
    """摘要头的计数口径：本委派窗口内恰好 1 次拒绝 → '权限拒绝 1 次'。"""
    calls: list = []
    reg = make_reg(calls)
    gate = strict_gate()
    subagent_tool = make_subagent_tool(MockLLM(child_purge_script()), tools=reg, gate=gate)
    parent = Agent(MockLLM(delegate_script()), ToolRegistry([subagent_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
                   gate=gate)
    result = parent.run("委派清库")
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("权限拒绝 1 次" in p for p in obs)


def test_swarm_no_gate_zero_behavior_change():
    """gate=None（缺省）：子 Agent 无权限闸，工具全放行——既有调用点零行为变化。"""
    calls: list = []
    reg = make_reg(calls)
    subagent_tool = make_subagent_tool(MockLLM(child_purge_script()), tools=reg)
    parent = Agent(MockLLM(delegate_script()), ToolRegistry([subagent_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()))
    result = parent.run("委派清库")
    assert calls == ["demo"]                 # 无闸 → 照常执行
    assert all("权限拒绝" not in e.payload for e in result.events
               if e.type == "observation")


def test_swarm_denied_count_excludes_prior_parent_denials():
    """拒绝计数只统计本委派窗口的新增审计（快照口径），父层历史拒绝不误入。"""
    calls: list = []
    reg = make_reg(calls)
    gate = strict_gate()
    parent_llm = MockLLM([
        react_step("直接清库", "purge", {"table": "demo"}),       # 父层拒绝（1 条审计）
        react_step("改走委派", "delegate_subtask", {"subtask": "清空 demo 表"}),
        react_final("完成"),
    ])
    subagent_tool = make_subagent_tool(MockLLM(child_purge_script()), tools=reg, gate=gate)
    reg.register(subagent_tool)              # delegate 注册进同一注册表（子注册表在构造时已剔除 delegate）
    parent = Agent(parent_llm, reg,
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
                   gate=gate)
    result = parent.run("清库")
    assert calls == []
    # 父层 1 条 + 子层 1 条都在共享审计表；摘要头只报子层窗口的 1 次
    denied = [e for e in gate.audit if e["tool"] == "purge" and not e["granted"]]
    assert len(denied) == 2
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("权限拒绝 1 次" in p for p in obs)


def test_swarm_shared_hub_parent_side_resolves_child_request():
    """反模式守卫：子层审批请求必须落进共享 hub（父侧可决议）——独立 hub 永不可决。"""
    calls: list = []
    reg = make_reg(calls)
    hub = ApprovalHub(timeout=5.0)
    gate = strict_gate(confirmer=hub.confirm)
    subagent_tool = make_subagent_tool(MockLLM(child_purge_script()), tools=reg, gate=gate)
    parent = Agent(MockLLM(delegate_script()), ToolRegistry([subagent_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
                   gate=gate)
    threading.Thread(target=resolve_when_pending, args=(hub, True), daemon=True).start()
    result = parent.run("委派清库")
    assert calls == ["demo"]                 # 父侧决议 → 子层放行 → 副作用落地
    assert hub.log[0]["approved"] is True
    assert "权限拒绝" not in (result.final or "")


# ---------------- supervisor：运行时闸 + 工厂产物 ----------------


def test_supervisor_default_agent_inherits_gate():
    """默认构建路径：worker Agent 带运行时 gate——危险工具被拒，副作用不落地。"""
    calls: list = []
    reg = make_reg(calls)
    gate = strict_gate()
    rt = SupervisorRuntime(
        MockLLM([react_step("清库", "purge", {"table": "demo"}), react_final("完成")]),
        [Worker(name="w", description="w worker", keywords=("清",))],
        registries={"w": reg}, gate=gate)
    out = rt.run("清库任务")
    assert calls == []
    assert out["stopped_reason"] == "completed"
    denied = [e for e in gate.audit if e["tool"] == "purge" and not e["granted"]]
    assert len(denied) == 1


def test_supervisor_no_gate_zero_behavior_change():
    """gate=None（缺省）：worker 无权限闸——历史行为零变化。"""
    calls: list = []
    reg = make_reg(calls)
    rt = SupervisorRuntime(
        MockLLM([react_step("清库", "purge", {"table": "demo"}), react_final("完成")]),
        [Worker(name="w", description="w worker", keywords=("清",))],
        registries={"w": reg})
    rt.run("清库任务")
    assert calls == ["demo"]


def test_supervisor_factory_product_gets_runtime_gate():
    """工厂产物缺闸 → 运行时补挂（agent.gate = agent.gate or self.gate 的 or 半边）。"""
    calls: list = []
    reg = make_reg(calls)
    gate = strict_gate()

    def factory():
        return Agent(MockLLM([react_step("清库", "purge", {"table": "demo"}),
                              react_final("完成")]),
                     reg, AgentConfig(mode="react"))     # 工厂未配 gate

    rt = SupervisorRuntime(MockLLM([]),
                           [Worker(name="w", description="w worker", keywords=("清",),
                                   agent_factory=factory)],
                           gate=gate)
    rt.run("清库任务")
    assert calls == []                       # 运行时闸生效
    assert len([e for e in gate.audit if not e["granted"]]) == 1


def test_supervisor_factory_explicit_gate_not_overridden():
    """工厂显式自带 gate → 运行时不覆盖（or 的短路半边）——定制闸语义不被偷换。"""
    calls: list = []
    reg = make_reg(calls)
    runtime_gate = strict_gate()
    # 工厂闸：把 purge 定级为 READ（放行）——与运行时闸语义相反
    factory_gate = ToolGate(PermissionConfig(
        default=Permission.READ, classifications={"purge": Permission.READ}))

    def factory():
        return Agent(MockLLM([react_step("清库", "purge", {"table": "demo"}),
                              react_final("完成")]),
                     reg, AgentConfig(mode="react"), gate=factory_gate)

    rt = SupervisorRuntime(MockLLM([]),
                           [Worker(name="w", description="w worker", keywords=("清",),
                                   agent_factory=factory)],
                           gate=runtime_gate)
    rt.run("清库任务")
    assert calls == ["demo"]                 # 工厂闸放行——运行时闸未生效
    assert not any(e["tool"] == "purge" for e in runtime_gate.audit)  # 运行时闸零介入


def test_supervisor_run_many_shared_audit_records_all_denials():
    """run_many 并发派发 + 共享 gate：各 worker 的拒绝都进同一张审计表（GIL 下
    append 原子、总量不丢；条目顺序跨线程交错——总账口径）。"""
    gate = strict_gate()

    def make(name: str) -> Worker:
        reg = make_reg([])                   # 每 worker 独立注册表与副作用记账
        def factory():
            return Agent(MockLLM([react_step("清库", "purge", {"table": "demo"}),
                                  react_final("完成")]),
                         reg, AgentConfig(mode="react"))  # 缺闸 → 运行时补挂
        return Worker(name=name, description=f"{name} worker", keywords=(name,),
                      agent_factory=factory)

    rt = SupervisorRuntime(MockLLM([]), [make("甲"), make("乙")],
                           total_budget_tokens=100000, gate=gate)
    out = rt.run_many(["甲任务", "乙任务"])
    assert [r["task"] for r in out] == ["甲任务", "乙任务"]
    denied = [e for e in gate.audit if e["tool"] == "purge" and not e["granted"]]
    assert len(denied) == 2                  # 两个 worker 的拦截凭证都在总账
