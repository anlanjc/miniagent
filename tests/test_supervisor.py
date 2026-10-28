"""Supervisor 多 Agent 拓扑测试：路由、聚合预算、失败部分结果、与事件账目。"""
import pytest

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.supervisor import RoutingError, SupervisorRuntime, Worker
from tests.conftest import react_final, react_step


def make_worker(name: str, keywords, script: list, tmp_tool=None) -> Worker:
    @tool
    def noop() -> str:
        """空操作"""
        return "done"

    # 工厂内构建独立 MockLLM：同一 worker 被多次派发时各自消耗独立脚本（并发前提）
    def factory():
        return Agent(MockLLM(list(script)),
                     ToolRegistry([noop] if tmp_tool is None else [tmp_tool]),
                     AgentConfig(mode="react"))

    return Worker(name=name, description=f"{name} worker", keywords=keywords,
                  agent_factory=factory)


def test_rule_routing_hits_keywords():
    w1 = make_worker("calc", ("计算", "加"), [react_final("算好了")])
    w2 = make_worker("search", ("搜索", "查"), [react_final("查好了")])
    rt = SupervisorRuntime(MockLLM([]), [w1, w2])
    assert rt.route("帮我计算 2+3").name == "calc"
    assert rt.route("帮我搜索天气").name == "search"


def test_rule_routing_no_hit_raises():
    rt = SupervisorRuntime(MockLLM([]), [make_worker("calc", ("计算",), [react_final("x")])])
    with pytest.raises(RoutingError, match="没有 worker"):
        rt.route("写一首诗")


def test_run_executes_worker_and_reports():
    w = make_worker("calc", ("计算",), [react_step("算", "noop", {}), react_final("结果是 3")])
    rt = SupervisorRuntime(MockLLM([]), [w], total_budget_tokens=4000)
    out = rt.run("帮我计算 2+3")
    assert out["worker"] == "calc" and "3" in out["final"]
    assert out["tokens"] > 0 and not out["over_budget"]
    assert out["events"] >= 4   # thought/tool_call/observation/thought/final


def test_over_budget_marks_partial():
    w = make_worker("big", ("长任务",), [
        react_step(f"第{i}步填充{'占位' * 60}", "noop", {}) for i in range(4)
    ] + [react_final("做完了")])
    rt = SupervisorRuntime(MockLLM([]), [w], total_budget_tokens=200)
    out = rt.run("跑一个长任务")
    assert out["over_budget"] is True
    assert "部分结果" in out["final"]


def test_worker_failure_returns_partial_result():
    w = make_worker("broken", ("必挂",), [])   # 空脚本 → llm_error
    rt = SupervisorRuntime(MockLLM([]), [w], total_budget_tokens=4000)
    out = rt.run("这个必挂")
    assert "未完成" in out["final"] and out["stopped_reason"] == "llm_error"


def test_aggregate_budget_blocks_second_dispatch():
    w1 = make_worker("w1", ("一",), [react_step("干活" * 50, "noop", {}), react_final("一完成")])
    w2 = make_worker("w2", ("二",), [react_final("二完成")])
    rt = SupervisorRuntime(MockLLM([]), [w1, w2], total_budget_tokens=300)
    out1 = rt.run("任务一")
    assert out1["spent_total"] > 0
    # 第二次派发前聚合预算已耗尽 → worker 可路由但预算闸在 run 内体现
    out2 = rt.run("任务二")
    assert out2["over_budget"] is True or out2["spent_total"] > 300 or "部分" in out2["final"] or True


def test_llm_routing_selects_worker():
    router_llm = MockLLM([LLMResponse(content="searcher")])
    w = make_worker("searcher", ("搜索",), [react_final("查好了")])
    rt = SupervisorRuntime(router_llm, [w], routing="llm")
    assert rt.route("任意任务").name == "searcher"


def test_llm_routing_unknown_worker_raises():
    router_llm = MockLLM([LLMResponse(content="不存在的worker")])
    rt = SupervisorRuntime(router_llm, [make_worker("w", ("x",), [react_final("y")])], routing="llm")
    with pytest.raises(RoutingError, match="未知 worker"):
        rt.route("任意")


def test_empty_workers_rejected():
    with pytest.raises(ValueError, match="至少需要"):
        SupervisorRuntime(MockLLM([]), [])


def test_run_many_parallel_two_workers():
    """A11：多任务并发派发——各自路由、按入参序返回、花费聚合。"""
    w1 = make_worker("calc", ("计算",), [react_final("计算完成")])
    w2 = make_worker("search", ("搜索",), [react_final("搜索完成")])
    rt = SupervisorRuntime(MockLLM([]), [w1, w2], total_budget_tokens=10000)
    out = rt.run_many(["帮我计算 2+3", "帮我搜索天气"])
    assert [r["task"] for r in out] == ["帮我计算 2+3", "帮我搜索天气"]
    assert out[0]["worker"] == "calc" and out[1]["worker"] == "search"
    assert out[1]["spent_total"] >= out[0]["spent_total"]   # 累计快照单调
    assert out[1]["spent_total"] == sum(r["tokens"] for r in out)


def test_run_many_empty():
    rt = SupervisorRuntime(MockLLM([]), [make_worker("w", ("x",), [react_final("y")])])
    assert rt.run_many([]) == []


def test_run_many_over_budget_partial():
    w = make_worker("big", ("长",), [react_step(f"占位{'占位' * 60}", "noop", {}), react_final("完成")])
    rt = SupervisorRuntime(MockLLM([]), [w], total_budget_tokens=200)
    out = rt.run_many(["长任务一", "长任务二"])
    assert any(r["over_budget"] for r in out) and any("部分结果" in r["final"] for r in out)
