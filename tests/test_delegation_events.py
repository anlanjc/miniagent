"""MINI-40：委派子过程可观测——"看得见但不进父窗口"。

父工具执行窗口内（core._DELEGATION_SINK ContextVar 缝），子 Agent 事件以
"delegation" 类型转发进父 run 的事件流（SSE/记录/trace 免费获得）。三个不变量
钉死：
1. 子过程细节不进父模型窗口（events≠messages——父 LLM 收到的消息里没有子事件，
   swarm 设计原则 3"子过程细节不进父窗口"不破）；
2. 幻觉写入防御不受污染（_unbacked_write_claims 只认 type=="tool_call"——
   子 Agent 的写文件凭证不能背书父 final 的写入声明）；
3. 零委派零新事件、窗口外 sink 为 None（ContextVar token reset，无泄漏）。
"""
import json

from miniagent import Agent, AgentConfig, AgentEvent, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.core import _DELEGATION_SINK, _unbacked_write_claims
from miniagent.llm import ToolCallReq
from miniagent.parallel import ParallelToolConfig
from miniagent.swarm import delegate_tool_timeouts, make_subagent_tool
from tests.conftest import react_final, react_step


def make_delegate_setup(child_script):
    @tool
    def lookup(keyword: str) -> str:
        """子 Agent 的查询工具"""
        return "答案是 42"

    sub_tool = make_subagent_tool(MockLLM(child_script),
                                  tools=ToolRegistry([lookup]), budget_tokens=1200)
    parent_llm = MockLLM([
        react_step("委派", "delegate_subtask", {"subtask": "查 42"}),
        react_final("父完成"),
    ])
    parent = Agent(parent_llm, ToolRegistry([sub_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()))
    return parent, parent_llm


def test_child_events_forwarded_as_delegation():
    """子事件以 delegation 类型进父事件流，payload 带 [子Agent] 前缀；关键事件全可见。"""
    parent, _ = make_delegate_setup([
        react_step("查询", "lookup", {"keyword": "x"}),
        react_final("子任务答案 42"),
    ])
    result = parent.run("委派任务")
    deleg = [e for e in result.events if e.type == "delegation"]
    assert deleg, "父事件流应包含 delegation 转发事件"
    assert all(e.payload.startswith("[子Agent] ") for e in deleg)
    wrapped = {e.payload.split(":", 1)[0].replace("[子Agent] ", "") for e in deleg}
    assert {"thought", "tool_call", "observation", "final"} <= wrapped  # 子 Agent 关键事件全可见
    assert any("lookup" in e.payload for e in deleg)
    assert any("42" in e.payload for e in deleg)


def test_child_details_never_enter_parent_model_window():
    """不变量 1：delegation 事件载荷与子过程原始事件（子 thought 原文）不进父
    模型窗口。注意：子 final 答案经摘要头文本回父上下文是 swarm 设计原则 3 的
    **设计内行为**（"只有摘要化的最终结果回传父上下文"），不算泄漏。"""
    parent, parent_llm = make_delegate_setup([
        react_step("查询", "lookup", {"keyword": "x"}),
        react_final("子任务答案 42"),
    ])
    parent.run("委派任务")
    for call in parent_llm.calls:
        ctx = json.dumps(call, ensure_ascii=False)
        assert "delegation" not in ctx            # 新事件类型不进消息
        assert "[子Agent] thought" not in ctx     # delegation 载荷前缀不进消息
        assert "Thought: 查询" not in ctx         # 子 Agent 的 thought 原文不进消息
        assert "Action: lookup" not in ctx        # 子 Agent 的工具调用原文不进消息


def test_no_delegation_zero_new_events_and_no_sink_leak():
    """零委派零新事件；run() 结束后窗口关闭（ContextVar token reset 无泄漏）。"""
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    agent = Agent(MockLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")]),
                  ToolRegistry([add]), AgentConfig(mode="react"))
    result = agent.run("算加法")
    assert all(e.type != "delegation" for e in result.events)
    assert _DELEGATION_SINK.get() is None
    # 窗口外直调 delegate 工具（不经父 run）也安全：sink None，仅无转发
    @tool
    def noop() -> str:
        """空操作"""
        return "done"

    sub_tool = make_subagent_tool(MockLLM([react_final("子完成")]), ToolRegistry([noop]))
    out = sub_tool.invoke({"subtask": "x"})
    assert out.startswith("[子Agent报告]")
    assert _DELEGATION_SINK.get() is None


def test_write_claim_defense_not_polluted_by_delegation():
    """不变量 2：delegation 类型不能背书父 final 的写入声明——子 Agent 真写过
    child.txt（delegation 事件在场），父 final 声称写入 child.txt 仍判 unbacked。"""
    deleg_write = AgentEvent(type="delegation",
                             payload='[子Agent] tool_call: write_file {"path": "child.txt"}',
                             step=1)
    deleg_obs = AgentEvent(type="delegation",
                           payload="[子Agent] observation: 已写入 child.txt", step=1)
    assert _unbacked_write_claims("已完成写入 child.txt", [deleg_write, deleg_obs]) == ["child.txt"]
    # 对照组：父自己的 tool_call 类型凭证能背书（防御语义未被放松）
    own_call = AgentEvent(type="tool_call",
                          payload='write_file {"path": "x.txt"}', step=1)
    own_obs = AgentEvent(type="observation", payload="已写入 x.txt", step=1)
    assert _unbacked_write_claims("已完成写入 x.txt", [own_call, own_obs]) == []


def test_fc_parallel_delegation_forwarded():
    """fc 并行批内的委派同样转发——ContextVar 经 parallel.copy_context().run
    传播进池线程（run_in_executor 本身不拷贝上下文，MINI-40 补的传播）。"""
    @tool
    def lookup(keyword: str) -> str:
        """子 Agent 的查询工具"""
        return "答案是 42"

    @tool
    def noop() -> str:
        """空操作"""
        return "done"

    sub_tool = make_subagent_tool(MockLLM([react_final("子任务答案 42")]),
                                  tools=ToolRegistry([lookup]), budget_tokens=1200)
    parent_llm = MockLLM([
        LLMResponse(tool_calls=[
            ToolCallReq("delegate_subtask", {"subtask": "查 42"}),
            ToolCallReq("noop", {}),
        ]),
        LLMResponse(content="父完成"),
    ])
    parent = Agent(parent_llm, ToolRegistry([sub_tool, noop]),
                   AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(timeout=10.0),
                               tool_timeouts=delegate_tool_timeouts()))
    result = parent.run("委派任务")
    deleg = [e for e in result.events if e.type == "delegation"]
    assert deleg, "并行批池线程内的子事件应经上下文拷贝转发进父事件流"
    assert any("42" in e.payload for e in deleg)
    assert _DELEGATION_SINK.get() is None


# ---------------- MINI-43：子 Agent token 真实账目（终局事件 → 记录/trace 聚合） ----------------

def test_child_real_usage_forwarded_as_tokens_event():
    """委派终局发 tokens 事件（真实 usage 口径，区别于摘要头的估算口径）——
    子脚本显式填 LLMResponse.tokens_in/out，父事件流应出现 "[子Agent] tokens:"。"""
    from miniagent import LLMResponse

    @tool
    def lookup(keyword: str) -> str:
        """子 Agent 的查询工具"""
        return "答案是 42"

    sub_tool = make_subagent_tool(
        MockLLM([LLMResponse(content=react_final("子任务答案 42").content,
                             tokens_in=100, tokens_out=10)]),
        tools=ToolRegistry([lookup]), budget_tokens=1200)
    parent = Agent(MockLLM([react_step("委派", "delegate_subtask", {"subtask": "查 42"}),
                            react_final("父完成")]),
                   ToolRegistry([sub_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()))
    result = parent.run("委派任务")
    hit = [e for e in result.events
           if e.type == "delegation" and "[子Agent] tokens: in=" in e.payload]
    assert hit, "委派终局应有 tokens 账目事件"
    assert "in=100" in hit[0].payload and "out=10" in hit[0].payload


def test_api_run_record_and_trace_carry_sub_tokens(tmp_path):
    """服务层聚合：GET /runs/{id} 的 sub_tokens（真实 usage 求和 + 次数），
    GET /runs/{id}/trace 同样带出；无委派 run 如实缺席。"""
    from fastapi.testclient import TestClient

    from miniagent import LLMResponse
    from miniagent.api import create_app

    @tool
    def lookup(keyword: str) -> str:
        """子 Agent 的查询工具"""
        return "答案是 42"

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    sub_tool = make_subagent_tool(
        MockLLM([LLMResponse(content=react_final("子答案").content,
                             tokens_in=100, tokens_out=10)]),
        tools=ToolRegistry([lookup]), budget_tokens=1200)
    # 共享 llm 供两次 run：委派步+final / add 步+final（MockLLM 按调用序弹出）
    parent_script = [react_step("委派", "delegate_subtask", {"subtask": "查"}),
                     react_final("父完成"),
                     react_step("算", "add", {"a": 2, "b": 3}),
                     react_final("5")]
    app = create_app(MockLLM(parent_script), ToolRegistry([sub_tool, add]),
                     AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
                     record_db_path=str(tmp_path / "runs.db"))
    client = TestClient(app)
    done = [ln for ln in client.post("/agent/run", json={"task": "委派查询"}).text.splitlines()
            if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done[5:])["run_id"]

    detail = client.get(f"/runs/{run_id}").json()
    assert detail["sub_tokens"] == {"in": 100, "out": 10, "delegations": 1}
    trace = client.get(f"/runs/{run_id}/trace").json()
    assert trace["sub_tokens"] == {"in": 100, "out": 10, "delegations": 1}

    # 对照：无委派的纯 add run → sub_tokens 如实缺席（不谎报 0）
    done2 = [ln for ln in client.post("/agent/run", json={"task": "算加法 2,3"}).text.splitlines()
             if ln.startswith("data:") and "final" in ln][-1]
    run_id2 = json.loads(done2[5:])["run_id"]
    assert "sub_tokens" not in client.get(f"/runs/{run_id2}").json()
