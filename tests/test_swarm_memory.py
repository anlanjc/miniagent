"""子 Agent 委派与 checkpoint 恢复测试。"""
import json

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM
from miniagent.guard import GuardConfig
from miniagent.memory import CheckpointStore
from miniagent.swarm import make_subagent_tool
from tests.conftest import react_final, react_step


# ---------------- 子 Agent 委派 ---------------- #

def test_subagent_returns_final_with_report_header():
    child_llm = MockLLM([react_final("子任务答案")])
    sub_tool = make_subagent_tool(child_llm, tools=[], budget_tokens=1500)
    out = sub_tool.invoke({"subtask": "查一下"})
    assert out.startswith("[子Agent报告]")
    assert "子任务答案" in out
    assert "completed" in out


def test_subagent_budget_recorded():
    child_llm = MockLLM([react_step("做点事", "noop", {}), react_final("ok")])

    from miniagent.tools import ToolRegistry, tool

    @tool
    def noop() -> str:
        """什么都不做"""
        return "done"

    sub_tool = make_subagent_tool(child_llm, tools=ToolRegistry([noop]), budget_tokens=1500)
    out = sub_tool.invoke({"subtask": "x"})
    assert "实耗" in out and "预算 1500" in out


def test_subagent_partial_result_on_child_failure():
    child_llm = MockLLM([])   # 空脚本 → 子 Agent 第一步就 llm_error
    sub_tool = make_subagent_tool(child_llm, tools=[], budget_tokens=1500)
    out = sub_tool.invoke({"subtask": "必挂"})
    assert "子任务未完成" in out and "llm_error" in out


def test_subagent_isolated_context_from_parent():
    """子 Agent 的首条消息应包含子任务文本，而不携带父级历史。"""
    child_llm = MockLLM([react_final("done")])
    sub_tool = make_subagent_tool(child_llm, tools=[], budget_tokens=1500)
    sub_tool.invoke({"subtask": "独立小任务"})
    first_user = [m for m in child_llm.calls[0] if m["role"] == "user"][0]
    assert "独立小任务" in first_user["content"]


# ---------------- checkpoint 恢复 ---------------- #

def test_checkpoint_roundtrip(tmp_path):
    store = CheckpointStore(tmp_path / "cp.db")
    store.save("r1", 1, {"messages": [{"role": "user", "content": "a"}], "step": 1})
    store.save("r1", 2, {"messages": [{"role": "user", "content": "ab"}], "step": 2})
    snap = store.load_latest("r1")
    assert snap["step"] == 2 and snap["messages"][0]["content"] == "ab"
    assert store.load_latest("no-such-run") is None


def test_agent_resumes_from_checkpoint(registry, tmp_path):
    store = CheckpointStore(tmp_path / "cp.db")

    # 第一段：跑 1 步后步数熔断（checkpoint 落在 step=1）
    llm_a = MockLLM([react_step("先算一步", "add", {"a": 1, "b": 2})])
    agent_a = Agent(
        llm_a, registry,
        AgentConfig(mode="react", guard=GuardConfig(max_steps=1)),
        checkpoint=store,
    )
    r1 = agent_a.run("两步任务", run_id="resume-1")
    assert r1.stopped_reason == "max_steps" and r1.steps == 1

    # 第二段：同 run_id 续跑——新 LLM 从恢复的现场直接给最终答案
    llm_b = MockLLM([react_final("恢复后完成")])
    agent_b = Agent(llm_b, registry, AgentConfig(mode="react"), checkpoint=store)
    r2 = agent_b.run("两步任务", run_id="resume-1")
    assert r2.final == "恢复后完成"
    # 恢复的现场里应包含第一段的工具观察，而不是从零开始
    restored_text = "\n".join(m.get("content") or "" for m in llm_b.calls[0])
    assert "Observation: 3" in restored_text and '"a": 1' in restored_text
