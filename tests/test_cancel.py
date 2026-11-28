"""协作式取消泛化测试（MINI-23）：Agent.cancel_event 两个检查点 + 续跑语义。

语义核心：线程不可强杀（ADR-4），取消保证的是"不再发起新调用/不再执行
新工具"——两个检查点各钉一个断言；checkpoint 留现场，取消后可续跑。

取消时机感知用 tracer（observation 事件后置位）或 provider 返回文本探测，
不用 resp.tool_calls——react 模式下工具请求在文本里、tool_calls 恒空。
"""
import threading

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry, tool
from miniagent.memory import CheckpointStore
from tests.conftest import react_final, react_step


@tool
def add(a: int, b: int) -> str:
    """两数相加"""
    return str(a + b)


def test_cancel_before_run_zero_llm_calls():
    """检查点①（循环顶）：run 前已置取消 → 零 LLM 调用、零工具执行。"""
    ev = threading.Event()
    ev.set()
    llm = MockLLM([react_final("不该被调用")])
    result = Agent(llm, ToolRegistry([add]), AgentConfig(mode="react"),
                   cancel_event=ev).run("已取消的任务")
    assert result.stopped_reason == "cancelled"
    assert len(llm.calls) == 0
    assert [t["outcome"] for t in result.timings] == ["cancelled"]
    assert any("取消信号" in e.payload for e in result.events if e.type == "error")


def test_cancel_mid_run_at_loop_top():
    """检查点①（运行中）：第一批观察回灌后置取消 → 第二次 LLM 调用不发生。"""
    cancel_ev = threading.Event()

    def after_observation(_event, _messages):
        if _event.type == "observation":
            cancel_ev.set()

    llm = MockLLM([
        react_step("算", "add", {"a": 1, "b": 2}),
        react_step("再算", "add", {"a": 3, "b": 4}),
        react_final("不会到这里"),
    ])
    result = Agent(llm, ToolRegistry([add]), AgentConfig(mode="react"),
                   tracers=[after_observation], cancel_event=cancel_ev).run("中途取消")
    assert result.stopped_reason == "cancelled"
    assert len(llm.calls) == 1, "第二次 LLM 调用必须被检查点①拦下"
    assert not any('"a": 3' in e.payload for e in result.events
                   if e.type == "tool_call")


def test_cancel_at_tool_boundary_skips_batch():
    """检查点②（工具执行前）：LLM 已响应工具请求但取消已置 → 整批工具不执行
    （副作用不落），stopped_reason=cancelled。"""
    cancel_ev = threading.Event()

    class CancelsOnToolResponse(MockLLM):
        def complete(self, messages, tools=None):
            resp = super().complete(messages, tools)
            if "Action:" in (resp.content or "") or resp.tool_calls:
                cancel_ev.set()   # 响应携带工具请求后才置位——工具执行前瞬间取消
            return resp

    llm = CancelsOnToolResponse([
        react_step("算", "add", {"a": 1, "b": 2}),
        react_final("不会到这里"),
    ])
    result = Agent(llm, ToolRegistry([add]), AgentConfig(mode="react"),
                   cancel_event=cancel_ev).run("工具边界取消")
    assert result.stopped_reason == "cancelled"
    tool_calls = [e.payload for e in result.events if e.type == "tool_call"]
    assert tool_calls == [], "检查点②必须拦在工具执行之前（副作用不落）"
    assert len(llm.calls) == 1


def test_cancel_preserves_checkpoint_for_resume(tmp_path):
    """取消不是丢弃：checkpoint 留现场，同 run_id 换新 Agent 从断点续跑完成。"""
    store = CheckpointStore(tmp_path / "cp.db")
    cancel_ev = threading.Event()

    def after_observation(_event, _messages):
        if _event.type == "observation":
            cancel_ev.set()

    llm_a = MockLLM([
        react_step("算", "add", {"a": 1, "b": 2}),
        react_final("不会到这里"),
    ])
    r1 = Agent(llm_a, ToolRegistry([add]), AgentConfig(mode="react"),
               checkpoint=store, tracers=[after_observation],
               cancel_event=cancel_ev).run("两步任务", run_id="cancel-1")
    assert r1.stopped_reason == "cancelled"

    llm_b = MockLLM([react_final("恢复后完成")])
    r2 = Agent(llm_b, ToolRegistry([add]), AgentConfig(mode="react"),
               checkpoint=store).run("两步任务", run_id="cancel-1")
    assert r2.final == "恢复后完成"
    restored_text = "\n".join(m.get("content") or "" for m in llm_b.calls[0])
    assert "Observation: 3" in restored_text, "恢复现场应包含取消前完成的工具观察"


def test_no_cancel_event_zero_overhead():
    """cancel_event=None（缺省）：行为与旧版完全一致（零行为变化契约）。"""
    llm = MockLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    result = Agent(llm, ToolRegistry([add]), AgentConfig(mode="react")).run("正常路径")
    assert result.stopped_reason == "completed" and result.final == "3"
    assert all(t["outcome"] != "cancelled" for t in result.timings)
