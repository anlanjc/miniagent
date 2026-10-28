"""Agent 循环测试：react/fc 双模式、纠错、熔断、事件流、token 账目、压缩联动。"""
import json

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolCallReq
from miniagent.context import ContextConfig
from miniagent.guard import GuardConfig
from tests.conftest import react_final, react_step


def run_agent(llm, registry, config=None):
    return Agent(llm, registry, config).run("测试任务")


def test_react_happy_path(registry):
    llm = MockLLM([
        react_step("需要计算", "add", {"a": 2, "b": 40}),
        react_final("结果是 42"),
    ])
    result = run_agent(llm, registry)
    assert result.final == "结果是 42"
    assert result.steps == 1 and result.stopped_reason == "completed"
    types = [e.type for e in result.events]
    assert types == ["thought", "tool_call", "observation", "thought", "final"]


def test_fc_mode_tool_roundtrip(registry):
    llm = MockLLM([
        LLMResponse(tool_calls=[ToolCallReq(name="add", arguments={"a": 1, "b": 2})]),
        LLMResponse(content="加好了：3"),
    ])
    result = run_agent(llm, registry, AgentConfig(mode="fc"))
    assert result.final == "加好了：3"
    assert result.events[0].type == "tool_call"


def test_fc_mode_final_without_tools(registry):
    llm = MockLLM([LLMResponse(content="直接回答")])
    result = run_agent(llm, registry, AgentConfig(mode="fc"))
    assert result.final == "直接回答" and result.steps == 0


def test_react_parse_error_retry_then_recover(registry):
    llm = MockLLM([
        LLMResponse(content="我不会格式"),
        react_step("重新来", "echo", {"text": "hi"}),
        react_final("done"),
    ])
    result = run_agent(llm, registry)
    assert result.final == "done" and result.stopped_reason == "completed"
    # 第二次调用的 messages 里应有纠错提示
    assert any("不符合协议" in (m.get("content") or "") for m in llm.calls[1])


def test_react_three_parse_failures_terminate(registry):
    llm = MockLLM([LLMResponse(content="乱写")] * 5)
    result = run_agent(llm, registry)
    assert result.final is None and result.stopped_reason == "llm_error"


def test_tool_error_becomes_observation_not_crash(registry):
    llm = MockLLM([
        react_step("试一下", "boom", {}),
        react_final("工具坏了，但我知道原因了"),
    ])
    result = run_agent(llm, registry)
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("[工具错误]" in o for o in obs)
    assert result.final == "工具坏了，但我知道原因了"


def test_max_steps_fuse(registry):
    step = react_step("继续", "add", {"a": 1, "b": 1})
    llm = MockLLM([step] * 10)
    config = AgentConfig(mode="react", guard=GuardConfig(max_steps=2))
    result = run_agent(llm, registry, config)
    assert result.final is None and result.stopped_reason == "max_steps" and result.steps == 2


def test_loop_guard_fuse(registry):
    same = react_step("查", "add", {"a": 1, "b": 1})
    llm = MockLLM([same] * 6)
    config = AgentConfig(mode="react", guard=GuardConfig(max_steps=10, loop_window=3))
    result = run_agent(llm, registry, config)
    assert result.stopped_reason == "loop_detected"


def test_unknown_tool_graceful(registry):
    llm = MockLLM([
        react_step("用个不存在的工具", "no_such_tool", {}),
        react_final("换个说法"),
    ])
    result = run_agent(llm, registry)
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("未知工具" in o for o in obs)
    assert result.final == "换个说法"


def test_token_accounting(registry):
    llm = MockLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    result = run_agent(llm, registry)
    assert result.tokens_in > 0 and result.tokens_out > 0


def test_tracer_receives_events_and_messages(registry):
    seen = []
    llm = MockLLM([react_final("好")])
    agent = Agent(llm, registry, tracers=[lambda ev, msgs: seen.append(ev.type)])
    agent.run("x")
    assert "final" in seen


def test_compression_fires_mid_run(registry):
    llm = MockLLM([
        react_step("第一步", "echo", {"text": "很长" * 100}),
        LLMResponse(content="摘要：已执行过长文本回显"),   # 压缩器消费
        react_final("完成"),
    ])
    config = AgentConfig(
        mode="react",
        context=ContextConfig(max_tokens=300, keep_recent=2),
    )
    result = run_agent(llm, registry, config)
    types = [e.type for e in result.events]
    assert "compression" in types
    assert result.final == "完成"


def test_token_budget_stops_before_next_llm_call(registry):
    # 预算=1：首次 LLM 调用后即超限，第二次调用不再发生，任务以 token_budget 终止
    llm = MockLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    config = AgentConfig(mode="react", guard=GuardConfig(max_total_tokens=1))
    result = run_agent(llm, registry, config)
    assert len(llm.calls) == 1
    assert result.final is None and result.stopped_reason == "token_budget"
    assert any("token 预算熔断" in e.payload for e in result.events if e.type == "error")


def test_token_budget_allows_final_within_cap(registry):
    # 预算充足：final 正常送达，不受影响
    llm = MockLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    config = AgentConfig(mode="react", guard=GuardConfig(max_total_tokens=10**6))
    result = run_agent(llm, registry, config)
    assert result.final == "3" and result.stopped_reason == "completed"


def test_token_budget_default_none_no_behavior_change(registry):
    # 默认 None：无预算限制，行为与历史版本一致
    llm = MockLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    result = run_agent(llm, registry)
    assert result.final == "3" and result.stopped_reason == "completed"
    assert "max_total_tokens" not in str(GuardConfig.__dataclass_fields__["max_total_tokens"].default)
