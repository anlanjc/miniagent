"""工具权限分级测试：三级分类、危险确认、审计、与 Agent 循环集成。"""
import pytest

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry, tool
from miniagent.core import Agent as _Agent  # noqa: F401
from miniagent.permissions import Permission, PermissionConfig, ToolGate
from tests.conftest import react_final, react_step


@pytest.fixture
def registry():
    @tool
    def search(q: str) -> str:
        """查询（只读）"""
        return f"结果:{q}"

    @tool
    def write_file(path: str, content: str) -> str:
        """写入文件（写入级）"""
        return f"written:{path}"

    @tool
    def delete_all(confirm_token: str) -> str:
        """删除全部数据（危险级）"""
        return "deleted"

    return ToolRegistry([search, write_file, delete_all])


def test_default_read_auto_granted(registry):
    gate = ToolGate()
    ok, reason, level = gate.check(registry.get("search"), {"q": "x"})
    assert ok and level is Permission.READ and reason == "auto"
    assert gate.audit[-1]["granted"] is True


def test_explicit_classification(registry):
    gate = ToolGate(PermissionConfig(
        classifications={"write_file": Permission.WRITE, "delete_all": Permission.DANGEROUS}))
    assert gate.classify(registry.get("write_file")) is Permission.WRITE
    assert gate.classify(registry.get("delete_all")) is Permission.DANGEROUS
    assert gate.classify(registry.get("search")) is Permission.READ


def test_dangerous_denied_without_confirmer(registry):
    gate = ToolGate(PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}))
    ok, reason, _ = gate.check(registry.get("delete_all"), {})
    assert not ok and "人工确认" in reason
    assert gate.audit[-1]["granted"] is False


def test_dangerous_allowed_when_confirmer_approves(registry):
    gate = ToolGate(
        PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}),
        confirmer=lambda t, a: True)
    ok, _, _ = gate.check(registry.get("delete_all"), {})
    assert ok and gate.audit[-1]["reason"] == "人工确认通过"


def test_dangerous_denied_when_confirmer_rejects(registry):
    gate = ToolGate(
        PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}),
        confirmer=lambda t, a: False)
    ok, reason, _ = gate.check(registry.get("delete_all"), {})
    assert not ok and "未通过" in reason


def test_dangerous_hidden_from_model_menu_when_no_confirmer(registry):
    gate = ToolGate(PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}))
    names = [t.name for t in gate.visible_tools(registry)]
    assert "delete_all" not in names and "search" in names


def test_agent_loop_denies_dangerous(registry):
    gate = ToolGate(PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}))
    llm = MockLLM([react_step("清库", "delete_all", {}), react_final("被拒了，我换个说法")])
    agent = Agent(llm, registry, AgentConfig(mode="react"), gate=gate)
    result = agent.run("删除全部数据")
    assert any(e.type == "permission_denied" and "[权限拒绝]" in e.payload
               for e in result.events)
    assert result.final == "被拒了，我换个说法"   # 模型收到拒绝后自行调整
    assert gate.audit[-1]["granted"] is False
    assert gate.audit and gate.audit[-1]["granted"] is False


def test_agent_loop_allows_with_confirmer(registry):
    gate = ToolGate(
        PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}),
        confirmer=lambda t, a: True)
    llm = MockLLM([react_step("清库", "delete_all", {"confirm_token": "yes"}),
                   react_final("已删除")])
    agent = Agent(llm, registry, AgentConfig(mode="react"), gate=gate)
    result = agent.run("删除全部数据")
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("deleted" in o for o in obs)


def test_no_gate_zero_behavior_change(registry):
    llm = MockLLM([react_step("用", "delete_all", {"confirm_token": "yes"}), react_final("done")])
    result = Agent(llm, registry, AgentConfig(mode="react")).run("x")
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("deleted" in o for o in obs)   # 未接 gate 时一切照旧


def test_dangerous_tool_hidden_from_react_menu(registry):
    """评审修复回归：接 gate 后，无确认通道的危险工具从模型可见菜单裁剪。"""
    gate = ToolGate(PermissionConfig(classifications={"delete_all": Permission.DANGEROUS}))
    llm = MockLLM([react_step("试试被隐藏的工具", "delete_all", {"confirm_token": "x"}),
                   react_final("它不在我的工具列表里")])
    agent = Agent(llm, registry, AgentConfig(mode="react"), gate=gate)
    result = agent.run("删除全部数据")
    # 两层防御：菜单已隐藏（模型"不知道"它）+ 即便猜到名字，权限闸仍拒绝
    denied = [e for e in result.events if e.type == "permission_denied"]
    assert denied and "delete_all" in denied[0].payload
    assert not any("deleted" in e.payload for e in result.events if e.type == "observation")


def test_dynamic_rule_escalates_by_argument():
    """A8：参数动态判级——write_file 写部署目录 → 升级 DANGEROUS。"""
    from miniagent.permissions import param_contains_rule
    gate = ToolGate(PermissionConfig(
        classifications={"write_file": Permission.WRITE},
        dynamic_rules=(param_contains_rule(
            "prod_path", "path", ("deploy", "prod"), Permission.DANGEROUS,
            description="写部署目录视为危险"),),))
    ok, _, level = gate.check(registry_get(gate, "write_file"), {"path": "notes.txt"})
    assert ok and level is Permission.WRITE           # 普通路径：维持 WRITE
    ok, reason, level = gate.check(registry_get(gate, "write_file"), {"path": "deploy/config.yaml"})
    assert not ok and level is Permission.DANGEROUS   # 部署路径：升级危险且被拒（无确认通道）


def test_dynamic_rule_order_sensitive():
    from miniagent.permissions import DynamicRule, param_contains_rule
    from miniagent.permissions import Permission as P
    rule1 = param_contains_rule("r1", "path", ("a",), P.WRITE)
    rule2 = DynamicRule(name="r2", matcher=lambda t, a: P.READ if a.get("path") == "a" else None)
    # rule1 先命中 → WRITE；交换顺序则 READ——顺序敏感是文档化行为
    gate1 = ToolGate(PermissionConfig(dynamic_rules=(rule1, rule2)))
    gate2 = ToolGate(PermissionConfig(dynamic_rules=(rule2, rule1)))
    t = registry_get(gate1, "write_file")
    assert gate1.classify(t, {"path": "a"}) is P.WRITE
    assert gate2.classify(t, {"path": "a"}) is P.READ


def registry_get(gate, name):
    from miniagent import ToolRegistry, tool

    @tool
    def write_file(path: str, content: str) -> str:
        """写入文件"""
        return f"written:{path}"

    return ToolRegistry([write_file]).get(name)


def test_dynamic_audit_records_level():
    from miniagent.permissions import param_contains_rule
    gate = ToolGate(PermissionConfig(
        classifications={"write_file": Permission.WRITE},
        dynamic_rules=(param_contains_rule(
            "prod", "path", ("prod",), Permission.DANGEROUS),),))
    t = registry_get(gate, "write_file")
    gate.check(t, {"path": "prod/x"})
    assert gate.audit[-1]["level"] == "dangerous"
