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


# ---------- 评审 4.0 MINI-7：死循环护栏两段式（提醒回灌 messages 给最后一次机会） ----------

def test_loop_guard_reminder_fed_back_then_terminate(registry):
    """两段式契约：首次判环→LOOP_REMINDER append 进 messages+再给一轮→仍环才终止。

    修复前：guard.record 首次判环即终止，LOOP_REMINDER 只 emit error 事件、从不
    回灌 messages——模型永远收不到提醒，README/guard.py docstring 契约与实现不符。
    本测试证明：第 4 次 LLM 调用确实发生（给了机会）且其消息史里有提醒文本。
    """
    from miniagent.core import LOOP_REMINDER

    same = react_step("查", "add", {"a": 1, "b": 1})
    llm = MockLLM([same] * 4)   # 3 次判环 → 提醒 → 无视提醒再重复 → 终止
    config = AgentConfig(mode="react", guard=GuardConfig(max_steps=10, loop_window=3))
    result = run_agent(llm, registry, config)
    assert result.stopped_reason == "loop_detected"
    assert len(llm.calls) == 4, f"提醒后应再给一轮（4 次调用），实际 {len(llm.calls)} 次"
    # 第 4 次调用（最后一次机会）的消息史里必须包含回灌的提醒
    fed_back = [m for m in llm.calls[3]
                if m.get("role") == "user" and "检测到你连续" in (m.get("content") or "")]
    assert fed_back, "LOOP_REMINDER 未回灌进 messages（两段式第一阶段缺失）"
    types = [e.type for e in result.events]
    assert "recovery" in types, "首次判环应有 recovery 事件留痕"
    assert any("死循环护栏" in e.payload for e in result.events if e.type == "recovery")
    # 第二次判环才终止（error 事件 + loop_detected）
    assert any("检测到你连续" in e.payload for e in result.events if e.type == "error")


def test_loop_guard_reminder_breaks_loop(registry):
    """模型收到提醒后改过自新：不再重复调用、正常给出 final（两段式的价值所在）。"""
    same = react_step("查", "add", {"a": 1, "b": 1})
    llm = MockLLM([same, same, same, react_final("换个方法做完了")])
    config = AgentConfig(mode="react", guard=GuardConfig(max_steps=10, loop_window=3))
    result = run_agent(llm, registry, config)
    assert result.stopped_reason == "completed", (
        f"提醒后模型改答 final 应放行，实际 {result.stopped_reason}")
    assert result.final == "换个方法做完了"
    assert len(llm.calls) == 4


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


# ---------- 评审 2.0 MA-7：压缩（摘要）开销必须入预算账并参与熔断 ----------

def test_compression_overhead_counts_into_budget(registry):
    """摘要 LLM 调用的 token 计入 tokens_in/out → max_total_tokens 熔断覆盖压缩开销。

    修复前：压缩调用不走主循环记账，绕过预算熔断——真模型下每步摘要调用成本失控。
    """
    from tests.conftest import react_final, react_step

    llm = MockLLM([
        react_step("第一步", "echo", {"text": "x"}),
        react_step("第二步", "echo", {"text": "y"}),
        react_final("完成"),
    ])
    # 摘要器返回超长摘要（2000 token 级开销）——预算 450 必然被压缩开销击穿
    summarizer = MockLLM([LLMResponse(content="字" * 2000)] * 5)
    config = AgentConfig(
        mode="react",
        context=ContextConfig(max_tokens=120, keep_recent=1),
        guard=GuardConfig(max_total_tokens=450),
    )
    result = Agent(llm, registry, config, summarizer=summarizer).run("测试任务")
    assert result.stopped_reason == "token_budget", (
        f"压缩开销未入账：stopped_reason={result.stopped_reason}（修复前熔断不可见）")
    assert any("token 预算熔断" in e.payload for e in result.events if e.type == "error")
    # 熔断检查在循环顶：第 2 轮检查时压缩开销尚未入账（compress 在其后），合法放行；
    # 第 3 轮检查时 2000+ token 的摘要开销已在账 → 熔断（修复前：3 次调用全部放行跑完）
    assert len(llm.calls) == 2


# ---------- 评审 4.0 MINI-6：fc 主路径 tool_calls 批大小上限（对齐 FC_JSON_MAX_CALLS） ----------

def test_fc_tool_calls_batch_capped(registry):
    """fc 原生 tool_calls 无批上限 → 单步无界次执行（每条最长 tool_timeout 秒）。

    串扰路径同场景早有 FC_JSON_MAX_CALLS=10『防幻觉批调用』（core.py:162 截断），
    fc 主路径漏配。修复后：超限截断到前 10 个 + error 事件留痕，语义对齐串扰路径。
    注意参数各不相同——相同参数会先触发 MINI-7 死循环护栏，混淆本测试对象。
    """
    from miniagent.core import FC_JSON_MAX_CALLS

    batch = [ToolCallReq(name="add", arguments={"a": i, "b": i}) for i in range(15)]
    llm = MockLLM([
        LLMResponse(tool_calls=batch),
        LLMResponse(content="完成"),
    ])
    result = run_agent(llm, registry, AgentConfig(mode="fc"))
    executed = [e for e in result.events if e.type == "tool_call"]
    assert len(executed) == FC_JSON_MAX_CALLS, (
        f"应截断到 {FC_JSON_MAX_CALLS} 个执行，实际 {len(executed)} 个（无界执行未堵）")
    assert result.stopped_reason == "completed"
    assert any(e.type == "error" and "截断" in e.payload for e in result.events), (
        "超限截断必须以 error 事件留痕（可观察性）")
    # 下一步正常收到 final（截断不破坏循环）
    assert result.final == "完成"


# ---------- 评审 4.0 MINI-10：AgentConfig.mode 白名单校验 ----------

def test_agent_rejects_unknown_mode():
    """非 react/fc 的 mode 在 Agent 构造时抛 ValueError（修复前静默落混合降级分支）。

    cfg.mode=="react"（文本协议）与 =="fc"（tools schema）两处精确比较，任意
    拼写变体（"React"/"fcreact"）拼出『FC 提示词却无 tools schema』的未定义行为。
    """
    import pytest
    from miniagent import ToolRegistry

    with pytest.raises(ValueError):
        Agent(MockLLM([]), ToolRegistry([]), AgentConfig(mode="fcreact"))
    with pytest.raises(ValueError):
        Agent(MockLLM([]), ToolRegistry([]), AgentConfig(mode="React"))
