"""并行工具执行测试（parallel.py + core.py 接线）。

用真实线程 sleep 验证三件事：并发加速、信号量上限、单工具超时不拖垮整批。
"""
import asyncio
import json
import threading
import time

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolCallReq, ToolRegistry, tool
from miniagent.guard import GuardConfig
from miniagent.parallel import ParallelToolConfig, execute_tools_async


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


# ---------- 评审 2.0 MA-1：并行超时的墙钟必须成立 ----------

def test_timeout_wall_clock_not_blocked_by_abandoned_thread():
    """超时后 asyncio.run 收尾不得被被弃线程拖住（专用线程池 + shutdown(wait=False)）。

    修复前：被弃线程跑在默认执行器，asyncio.run 收尾 shutdown_default_executor
    会 join 忙线程——timeout=0.2 + invoke 睡 1.0s 时墙钟≈1.0s 而非≈0.2s。
    """
    def invoke(req):
        if req.name == "slow":
            time.sleep(1.0)
            return "late"
        return "ok"

    reqs = [ToolCallReq("slow", {}), ToolCallReq("f", {})]
    t0 = time.perf_counter()
    outcomes = asyncio.run(execute_tools_async(reqs, invoke, ParallelToolConfig(timeout=0.2)))
    wall = time.perf_counter() - t0
    assert outcomes[0].timed_out and "[工具超时]" in outcomes[0].observation
    assert outcomes[1].observation == "ok"
    assert wall < 0.8, f"超时墙钟不成立：wall={wall:.2f}s（被弃线程拖住了收尾）"


def test_agent_parallel_timeout_passes_through_wall_clock():
    """Agent 级：config.timeout 透传给内层 tool.invoke——被困线程寿命被超时兜住。

    修复前：内层 Tool.invoke 固定 30s 超时，被弃线程要等工具自然跑完（本用例 1s）
    才结束，asyncio.run 收尾 join 拖到≈1s；修复后内层 0.3s 即抛 ToolError，
    墙钟回到超时本身量级。
    """
    from miniagent import Agent, AgentConfig, LLMResponse, ToolRegistry, tool

    @tool
    def slow() -> str:
        """睡 1 秒的慢工具"""
        time.sleep(1.0)
        return "slow-done"

    @tool
    def quick() -> str:
        """快工具"""
        return "quick-done"

    llm = MockLLM([
        fc_multi([("slow", {}), ("quick", {})]),
        LLMResponse(content="完成"),
    ])
    cfg = AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(timeout=0.3))
    t0 = time.perf_counter()
    result = Agent(llm, ToolRegistry([slow, quick]), cfg).run("并行超时")
    wall = time.perf_counter() - t0
    assert result.stopped_reason == "completed"
    timeout_obs = [e.payload for e in result.events if "超时" in e.payload]
    assert timeout_obs and timeout_obs[0].startswith("[工具错误]")   # MA-5 归一后仍成立
    assert wall < 0.7, f"内层超时未透传：wall={wall:.2f}s（内层仍按 30s 兜底）"


# ---------- 评审 4.0 MINI-6：并行批次线程池 worker 上限（不再随批大小线性建线程） ----------

def test_parallel_pool_worker_cap(monkeypatch):
    """批次专用线程池的 max_workers 必须以 max_concurrency 为上限。

    修复前：max_workers=max(1, len(reqs))——一条 fc 响应可携带任意多 tool_calls，
    线程数随批大小线性增长（信号量只限"在途"，不限"建线程"）。修复后：信号量
    本就限制同时在途任务数，超过它的线程只会排队空转——worker 数封顶
    min(len(reqs), max_concurrency)，批小足额、批大不超配。
    """
    import miniagent.parallel as parallel_module

    captured = []
    real = parallel_module.concurrent.futures.ThreadPoolExecutor

    def spy(*args, **kwargs):
        captured.append(kwargs.get("max_workers"))
        return real(*args, **kwargs)

    monkeypatch.setattr(parallel_module.concurrent.futures, "ThreadPoolExecutor", spy)

    def invoke(req):
        return "ok"

    # 批 20 个请求、并发上限 4：worker 封顶 4（修复前 20）
    reqs = [ToolCallReq(f"t{i}", {}) for i in range(20)]
    outcomes = asyncio.run(
        execute_tools_async(reqs, invoke, ParallelToolConfig(max_concurrency=4)))
    assert len(outcomes) == 20 and all(o.observation == "ok" for o in outcomes)
    assert captured[0] == 4, f"批 20 上限 4 应建 4 线程，实际 {captured[0]}"

    # 批 3 个请求、上限 4：worker 足额 3（小批不受封顶影响）
    small = [ToolCallReq(f"s{i}", {}) for i in range(3)]
    asyncio.run(execute_tools_async(small, invoke, ParallelToolConfig(max_concurrency=4)))
    assert captured[1] == 3, f"批 3 应建 3 线程，实际 {captured[1]}"
