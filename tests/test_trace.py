"""步级耗时归因测试（MINI-18）：timings 记录结构、outcome 语义、trace 端点归因。

归因的面试叙事（README 面试六连答 #6）："长程任务变慢怎么归因"——LLM 慢 /
工具慢 / 压缩频繁，三类嫌疑各占多少毫秒，bottleneck 是谁。
"""
import json

from fastapi.testclient import TestClient

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.api import create_app
from tests.conftest import react_final, react_step


def _run(script, registry=None, config=None):
    reg = registry or ToolRegistry([])
    return Agent(MockLLM(script), reg, config).run("归因测试")


def test_timings_record_per_iteration():
    """常规两步任务：工具迭代（outcome=tools）+ final 迭代，三段字段齐备。"""
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    result = _run(
        [react_step("算", "add", {"a": 1, "b": 2}), react_final("3")],
        ToolRegistry([add]),
    )
    assert result.stopped_reason == "completed"
    assert len(result.timings) == 2
    t0, t1 = result.timings
    assert t0["outcome"] == "tools" and t1["outcome"] == "final"
    assert t0["tools_ms"] is not None and t0["tools_ms"] >= 0
    assert t1["tools_ms"] is None, "final 迭代不执行工具"
    for t in (t0, t1):
        assert t["llm_ms"] is not None and t["llm_ms"] >= 0
        assert t["compress_ms"] >= 0
        assert t["step"] in (0, 1)


def test_timings_outcome_parse_retry():
    """格式不合法 → parse_retry 迭代（有 LLM 耗时、无工具耗时）→ 再来一次。"""
    result = _run([LLMResponse(content="完全不符合协议的输出"), react_final("好了")])
    outcomes = [t["outcome"] for t in result.timings]
    assert outcomes == ["parse_retry", "final"]
    assert result.timings[0]["tools_ms"] is None


def test_timings_outcome_loop_reminder_and_detect():
    """两段式死循环护栏：连续 3 次判环 → 提醒迭代（loop_reminder）→
    仍重复 → 终止迭代（loop_detected）。脚本需 4 次调用。"""
    @tool
    def echo(text: str) -> str:
        """原样返回"""
        return text

    step = react_step("再查", "echo", {"text": "同一句"})
    result = _run([step, step, step, step], ToolRegistry([echo]))
    outcomes = [t["outcome"] for t in result.timings]
    assert outcomes[-1] == "loop_detected"
    assert "loop_reminder" in outcomes
    assert result.stopped_reason == "loop_detected"


def test_timings_outcome_token_budget():
    """预算熔断：第一次迭代消耗完预算 → 第二次循环顶部熔断
    （outcome=token_budget，llm/tools 均无——烧钱止损发生在调用前）。"""
    from miniagent.guard import GuardConfig

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    result = _run(
        [react_step("算", "add", {"a": 1, "b": 2}), react_final("3")],
        ToolRegistry([add]),
        config=AgentConfig(guard=GuardConfig(max_total_tokens=50)),
    )
    assert result.stopped_reason == "token_budget"
    outcomes = [t["outcome"] for t in result.timings]
    assert outcomes == ["tools", "token_budget"]
    assert result.timings[-1]["llm_ms"] is None
    assert result.timings[-1]["tools_ms"] is None


def test_timings_llm_sleep_dominates_attribution():
    """归因有效性的确定性证明：LLM 睡 80ms、工具睡 0ms → llm 是 bottleneck，
    llm_pct 显著高于 tools_pct。"""
    @tool
    def instant() -> str:
        """零耗时工具"""
        return "ok"

    class SlowLLM(MockLLM):
        def complete(self, messages, tools=None):
            import time as _t
            _t.sleep(0.08)
            return super().complete(messages, tools)

    result = Agent(SlowLLM([react_step("查", "instant", {}), react_final("完")]),
                   ToolRegistry([instant])).run("慢 LLM")
    llm_ms = sum(t["llm_ms"] or 0 for t in result.timings)
    tools_ms = sum(t["tools_ms"] or 0 for t in result.timings)
    assert llm_ms >= 160, f"两次 LLM 调用应各含 ~80ms: {llm_ms}"
    assert llm_ms > tools_ms * 10


def test_trace_endpoint_attribution():
    """端到端：API 运行 → /runs/{id}/trace 返回归因三段 + bottleneck + timeline。"""
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    app = create_app(MockLLM([react_step("算", "add", {"a": 2, "b": 3}),
                              react_final("5")]),
                     ToolRegistry([add]), AgentConfig(mode="react"))
    client = TestClient(app)
    resp = client.post("/agent/run", json={"task": "2+3"})
    done = [ln for ln in resp.text.splitlines()
            if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done[5:])["run_id"]

    trace = client.get(f"/runs/{run_id}/trace")
    assert trace.status_code == 200
    body = trace.json()
    assert body["status"] == "completed"
    assert body["iterations"] == 2
    attr = body["attribution"]
    assert attr["total_ms"] > 0
    assert abs(attr["llm_pct"] + attr["tools_pct"] + attr["compress_pct"] - 100) < 0.5
    assert attr["bottleneck"] in ("llm", "tools", "compress")
    assert [t["outcome"] for t in body["timings"]] == ["tools", "final"]
    assert [e["type"] for e in body["timeline"]] == [
        "thought", "tool_call", "observation", "thought", "final"]
    assert all(len(e["payload"]) <= 120 for e in body["timeline"])
    # 明细端点不受影响（tokens 里新增 timings 字段向后兼容）
    detail = client.get(f"/runs/{run_id}").json()
    assert detail["steps"] == 1 and len(detail["events"]) == 5


def test_trace_endpoint_404_contract():
    app = create_app(MockLLM([]), ToolRegistry([]), AgentConfig(mode="react"))
    client = TestClient(app)
    assert client.get("/runs/no-such-run/trace").status_code == 404


def test_timings_survive_persistence_restart(tmp_path):
    """timings 进 tokens 账目 → SQLite 持久化 → 重启后 trace 端点仍可归因。"""
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    db = tmp_path / "runs.db"
    script = [react_step("算", "add", {"a": 1, "b": 1}), react_final("2")]
    app1 = create_app(MockLLM(script), ToolRegistry([add]),
                      AgentConfig(mode="react"), record_db_path=str(db))
    c1 = TestClient(app1)
    resp = c1.post("/agent/run", json={"task": "1+1"})
    done = [ln for ln in resp.text.splitlines()
            if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done[5:])["run_id"]

    app2 = create_app(MockLLM([]), ToolRegistry([add]),
                      AgentConfig(mode="react"), record_db_path=str(db))
    trace = TestClient(app2).get(f"/runs/{run_id}/trace")
    assert trace.status_code == 200
    assert [t["outcome"] for t in trace.json()["timings"]] == ["tools", "final"]


# ---------- MINI-29：步级 token 归因 ----------

def test_timings_tokens_per_iteration():
    """每步 rec 的 tokens 四键齐全：LLM 主调用两笔账 >0，压缩账缺省为零，
    步级合计与 run 级总账一致。"""
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    result = _run(
        [react_step("算", "add", {"a": 1, "b": 2}), react_final("3")],
        ToolRegistry([add]),
    )
    assert len(result.timings) == 2
    for t in result.timings:
        assert t["tokens"]["llm_in"] > 0 and t["tokens"]["llm_out"] >= 0
        assert t["tokens"]["comp_in"] == 0 and t["tokens"]["comp_out"] == 0
    assert sum(t["tokens"]["llm_in"] for t in result.timings) == result.tokens_in
    assert sum(t["tokens"]["llm_out"] for t in result.timings) == result.tokens_out


def test_timings_tokens_fallback_rec_zeroed():
    """循环顶熔断的兜底 rec（outcome=token_budget）：tokens 四键齐全且为零
    ——形状契约，保证 trace 聚合对旧/新记录都不炸。"""
    from miniagent.guard import GuardConfig

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    result = _run(
        [react_step("算", "add", {"a": 1, "b": 2}), react_final("3")],
        ToolRegistry([add]),
        config=AgentConfig(guard=GuardConfig(max_total_tokens=50)),
    )
    assert result.stopped_reason == "token_budget"
    assert result.timings[-1]["outcome"] == "token_budget"
    assert all(v == 0 for v in result.timings[-1]["tokens"].values())


def test_timings_tokens_compression_recorded():
    """触发压缩的迭代：摘要开销记进该步 rec 的 comp_in/out（与 LLM 主调用分开归因）。
    摘要器返回的 tokens_in/out 即 summarize_history 记账来源，必须显式填。"""
    from miniagent.context import ContextConfig

    class CannedSummarizer:
        """固定摘要器：压缩开销由此产生（不混入主 LLM 调用账）。"""

        def complete(self, messages, tools=None):
            return LLMResponse(content="摘要：保留事实", tokens_in=50, tokens_out=6)

        def stream(self, messages):
            yield "摘要：保留事实"

    @tool
    def echo(text: str) -> str:
        """原样返回"""
        return text

    long_text = "x" * 400
    agent = Agent(MockLLM([react_step("查", "echo", {"text": long_text}), react_final("完")]),
                  ToolRegistry([echo]),
                  AgentConfig(context=ContextConfig(max_tokens=150, keep_recent=2)),
                  summarizer=CannedSummarizer())
    result = agent.run("归因测试")
    assert result.stopped_reason == "completed"
    comp_rows = [t for t in result.timings
                 if t["tokens"]["comp_in"] > 0 or t["tokens"]["comp_out"] > 0]
    assert comp_rows, f"应有一步记录了摘要开销: {result.timings}"
    assert sum(t["tokens"]["comp_in"] for t in result.timings) == 50
    assert sum(t["tokens"]["comp_out"] for t in result.timings) == 6


def test_trace_endpoint_tokens_summary():
    """trace 端点新增 tokens 聚合：LLM 账合计与 run 级 tokens_in/out 相等。"""
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    app = create_app(MockLLM([react_step("算", "add", {"a": 2, "b": 3}),
                              react_final("5")]),
                     ToolRegistry([add]), AgentConfig(mode="react"))
    client = TestClient(app)
    resp = client.post("/agent/run", json={"task": "2+3"})
    done = [ln for ln in resp.text.splitlines()
            if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done[5:])["run_id"]

    body = client.get(f"/runs/{run_id}/trace").json()
    assert body["tokens"]["llm_in"] == body["timings"][0]["tokens"]["llm_in"] + \
        body["timings"][1]["tokens"]["llm_in"]
    detail = client.get(f"/runs/{run_id}").json()
    assert body["tokens"]["llm_in"] == detail["tokens_in"]
    assert body["tokens"]["llm_out"] == detail["tokens_out"]
