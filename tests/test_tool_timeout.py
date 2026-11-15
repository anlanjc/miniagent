"""串行路径工具超时可配（评审 4.0 MINI-1，先红后绿）。

问题：串行路径（react 单工具 / fc 单调用 / 默认串行）此前固定走 Tool.invoke
硬编码缺省 30s——delegate_subtask 一次调用 = 子 Agent 完整多步 LLM 往返，真模型
下几乎必然超时；被放弃线程继续跑完子循环烧 token（无协作式取消），父侧只拿到
超时观察值。

修复口径（缺省 30s 不变，零漂移）：
- AgentConfig.tool_timeout：串行路径全局缺省（30.0，与 Tool.invoke 旧默认一致）
- AgentConfig.tool_timeouts：按工具名覆盖（delegate 类长任务的放行通道）
- swarm.DEFAULT_DELEGATE_TIMEOUT / delegate_tool_timeouts()：swarm 侧给 delegate
  的推荐缺省（300s，容纳 max_steps=6 子循环的正常完成）
"""
import pytest

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry, tool
from miniagent.swarm import (
    DELEGATE_TOOL_NAME,
    DEFAULT_DELEGATE_TIMEOUT,
    delegate_tool_timeouts,
    make_subagent_tool,
)
from miniagent.tools import Tool
from tests.conftest import react_final, react_step


@pytest.fixture
def timeout_spy(monkeypatch):
    """记录每次 Tool.invoke 收到的 timeout（透传原实现，不改行为）。"""
    seen: list[tuple[str, float]] = []
    original = Tool.invoke

    def spy(self, arguments, timeout=30.0, max_result_chars=4000):
        seen.append((self.name, timeout))
        return original(self, arguments, timeout=timeout, max_result_chars=max_result_chars)

    monkeypatch.setattr(Tool, "invoke", spy)
    return seen


def test_agentconfig_tool_timeout_defaults():
    """新字段缺省值 = 旧硬编码行为（30s、无按工具覆盖）——零漂移。"""
    cfg = AgentConfig()
    assert cfg.tool_timeout == 30.0
    assert cfg.tool_timeouts == {}


def test_serial_path_uses_agentconfig_tool_timeout(timeout_spy):
    """串行路径超时应来自 AgentConfig.tool_timeout，而非 Tool.invoke 硬编码 30s。"""

    @tool
    def slow(text: str) -> str:
        """任意普通工具"""
        return text

    llm = MockLLM([react_step("调工具", "slow", {"text": "x"}), react_final("done")])
    agent = Agent(llm, ToolRegistry([slow]), AgentConfig(mode="react", tool_timeout=45.0))
    agent.run("任务")
    assert timeout_spy == [("slow", 45.0)]


def test_serial_path_per_tool_override(timeout_spy):
    """按工具名覆盖：长任务工具放行更长超时，其余工具保持全局缺省 30s。"""

    @tool
    def slow(text: str) -> str:
        """长任务工具"""
        return text

    @tool
    def fast(text: str) -> str:
        """普通工具"""
        return text

    llm = MockLLM([
        react_step("a", "slow", {"text": "1"}),
        react_step("b", "fast", {"text": "2"}),
        react_final("done"),
    ])
    cfg = AgentConfig(mode="react", tool_timeouts={"slow": 300.0})
    Agent(llm, ToolRegistry([slow, fast]), cfg).run("任务")
    assert timeout_spy == [("slow", 300.0), ("fast", 30.0)]


def test_swarm_delegate_recommended_timeout(timeout_spy):
    """父 Agent 采用 swarm 推荐配置后，delegate_subtask 拿到 300s 而非 30s。

    delegate_subtask 一次调用 = 子 Agent 完整多步循环（max_steps=6），每次 LLM
    往返在真模型下可达数十秒，30s 必超时。
    """
    assert DEFAULT_DELEGATE_TIMEOUT == 300.0

    child_llm = MockLLM([react_final("子任务答案")])
    sub_tool = make_subagent_tool(child_llm, tools=[], budget_tokens=1500)
    llm = MockLLM([
        react_step("委派", DELEGATE_TOOL_NAME, {"subtask": "查"}),
        react_final("done"),
    ])
    cfg = AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts())
    Agent(llm, ToolRegistry([sub_tool]), cfg).run("父任务")
    assert timeout_spy[0] == (DELEGATE_TOOL_NAME, 300.0)


def test_delegate_tool_timeouts_override_value():
    """推荐覆盖项可按宿主需要调整数值。"""
    assert delegate_tool_timeouts() == {DELEGATE_TOOL_NAME: 300.0}
    assert delegate_tool_timeouts(120.0) == {DELEGATE_TOOL_NAME: 120.0}
