"""并行工具执行测试（parallel.py + core.py 接线）。

用真实线程 sleep 验证三件事：并发加速、信号量上限、单工具超时不拖垮整批。
"""
import json
import threading
import time

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolCallReq, ToolRegistry, tool
from miniagent.guard import GuardConfig
from miniagent.parallel import ParallelToolConfig, execute_tools_async

import asyncio


def fc_multi(calls: list[tuple[str, dict]]) -> LLMResponse:
    """一条 fc 响应携带多个工具调用（并行路径的触发条件：批内 >1 个请求）。"""
    return LLMResponse(tool_calls=[ToolCallReq(n, a) for n, a in calls])


def test_execute_tools_async_preserves_order():
    """三个不同耗时的请求，结果顺序与请求顺序严格一致。"""
    registry_tools = {"a": 0.20, "b": 0.05, "c": 0.12}

    def invoke(req):
        time.sleep(registry_tools[req.name])
        return f"done-{req.name}"

    reqs = [ToolCallReq(n, {}) for n in ("a", "b", "c")]
    outcomes = asyncio.run(execute_tools_async(reqs, invoke, ParallelToolConfig()))
    assert [o.name for o in outcomes] == ["a", "b", "c"]
    assert [o.observation for o in outcomes] == ["done-a", "done-b", "done-c"]
    assert all(not o.timed_out and o.error is None for o in outcomes)


def test_semaphore_limits_concurrency():
    """6 个任务、并发上限 2：同时在途数峰值不超过 2。"""
    lock = threading.Lock()
    state = {"cur": 0, "peak": 0}

    def invoke(req):
        with lock:
            state["cur"] += 1
            state["peak"] = max(state["peak"], state["cur"])
        time.sleep(0.15)
        with lock:
            state["cur"] -= 1
        return "ok"

    reqs = [ToolCallReq(f"t{i}", {}) for i in range(6)]
    outcomes = asyncio.run(
        execute_tools_async(reqs, invoke, ParallelToolConfig(max_concurrency=2)))
    assert len(outcomes) == 6 and all(o.observation == "ok" for o in outcomes)
    assert state["peak"] == 2


def test_single_timeout_does_not_kill_batch():
    """批内一个慢工具超时：该工具得到超时观察值，其余工具结果完好。"""

    def invoke(req):
        if req.name == "slow":
            time.sleep(0.6)
            return "slow-done"
        time.sleep(0.02)
        return f"fast-{req.name}"

    reqs = [ToolCallReq("fast1", {}), ToolCallReq("slow", {}), ToolCallReq("fast2", {})]
    outcomes = asyncio.run(
        execute_tools_async(reqs, invoke, ParallelToolConfig(timeout=0.15)))
    assert outcomes[0].observation == "fast-fast1" and not outcomes[0].timed_out
    assert outcomes[2].observation == "fast-fast2" and not outcomes[2].timed_out
    assert outcomes[1].timed_out and "[工具超时]" in outcomes[1].observation


def _build_slow_registry(sleeps: dict[str, float], track: dict | None = None):
    tools = []
    for name, secs in sleeps.items():

        def make(secs=secs, name=name):
            @tool
            def _fn() -> str:
                """sleep 工具"""
                if track is not None:
                    with track["lock"]:
                        track["cur"] += 1
                        track["peak"] = max(track["peak"], track["cur"])
                time.sleep(secs)
                if track is not None:
                    with track["lock"]:
                        track["cur"] -= 1
                return f"{name}-done"
            _fn.__name__ = name
            # @tool 装饰器已把 _fn 包装成 Tool；改注册名用 Tool.name 字段
            from miniagent.tools import Tool
            if isinstance(_fn, Tool):
                _fn.name = name
            return _fn

        tools.append(make())
    return tools


def test_agent_fc_parallel_end_to_end():
    """Agent fc 模式一次响应 3 个工具调用：并行执行、观察值齐全、final 正常。"""
    tools = _build_slow_registry({"slow_a": 0.25, "slow_b": 0.25, "slow_c": 0.25})
    llm = MockLLM([
        fc_multi([("slow_a", {}), ("slow_b", {}), ("slow_c", {})]),
        LLMResponse(content="全部完成"),
    ])
    cfg = AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(max_concurrency=3))
    t0 = time.perf_counter()
    result = Agent(llm, ToolRegistry(tools), cfg).run("并行任务")
    wall = time.perf_counter() - t0
    assert result.final == "全部完成" and result.stopped_reason == "completed"
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert sorted(obs) == ["slow_a-done", "slow_b-done", "slow_c-done"]
    # 并行墙钟：3×0.25s 串行需 ~0.75s+，并行应在 ~0.3s 量级（留双倍余量防 CI 抖动）
    assert wall < 0.6, f"并行执行未生效：wall={wall:.2f}s"


def test_agent_parallel_semaphore_holds_inside_agent():
    """Agent 层并行也受信号量约束：上限 2 时峰值 ≤ 2。"""
    track = {"lock": threading.Lock(), "cur": 0, "peak": 0}
    tools = _build_slow_registry({f"t{i}": 0.2 for i in range(4)}, track)
    llm = MockLLM([
        fc_multi([(f"t{i}", {}) for i in range(4)]),
        LLMResponse(content="done"),
    ])
    cfg = AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(max_concurrency=2))
    result = Agent(llm, ToolRegistry(tools), cfg).run("限并发任务")
    assert result.final == "done"
    assert track["peak"] == 2


def test_agent_parallel_disabled_default_unchanged():
    """默认不开并行：串行路径事件交错序（tool_call/observation 成对）保持原样。"""
    calls = []

    @tool
    def probe(x: int) -> str:
        """记录调用"""
        calls.append(x)
        return f"got-{x}"

    llm = MockLLM([
        fc_multi([("probe", {"x": 1}), ("probe", {"x": 2})]),
        LLMResponse(content="ok"),
    ])
    result = Agent(llm, ToolRegistry([probe]), AgentConfig(mode="fc")).run("串行任务")
    assert result.final == "ok" and calls == [1, 2]
    types = [e.type for e in result.events]
    assert types == ["tool_call", "observation", "tool_call", "observation", "final"]
