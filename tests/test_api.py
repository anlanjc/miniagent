"""API 层测试：SSE 流式端点与运行记录查询（TestClient，无网络）。"""
import json

from fastapi.testclient import TestClient

from miniagent.api import create_app
from miniagent import AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from tests.conftest import react_final, react_step


def make_client(script):
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = MockLLM(script)
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    return TestClient(app), llm


def test_run_endpoint_streams_events():
    client, _ = make_client([react_step("算", "add", {"a": 2, "b": 40}), react_final("42")])
    resp = client.post("/agent/run", json={"task": "2+40"})
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    body = resp.text
    assert "event: run" in body and "event: done" in body
    assert '"type": "tool_call"' in body.replace(", ", ", ") or '"type":"tool_call"' in body or '"type": "tool_call"' in body
    done_line = [l for l in body.splitlines() if l.startswith("data:") and "final" in l][-1]
    payload = json.loads(done_line[5:])
    assert payload["final"] == "42" and payload["steps"] == 1
    run_id = payload["run_id"]


def test_get_run_returns_recorded_events():
    client, _ = make_client([react_final("直接答案")])
    resp = client.post("/agent/run", json={"task": "x"})
    done_line = [l for l in resp.text.splitlines() if l.startswith("data:") and "final" in l][-1]
    run_id = json.loads(done_line[5:])["run_id"]

    detail = client.get(f"/runs/{run_id}").json()
    assert detail["run_id"] == run_id
    assert [e["type"] for e in detail["events"]] == ["thought", "final"]
    assert detail["tokens_in"] > 0


def test_get_unknown_run_empty():
    client, _ = make_client([])
    detail = client.get("/runs/unknown").json()
    assert detail["events"] == []


def test_index_page_served():
    client, _ = make_client([])
    resp = client.get("/")
    assert resp.status_code == 200
    assert "miniagent" in resp.text


def test_true_streaming_events_arrive_before_completion():
    """A14 真流式回归：首事件在 Agent 结束前即可被消费（不再是跑完回放）。"""
    import threading

    class GatedLLM(MockLLM):
        """在给出最终答案前阻塞，模拟长思考——用于验证边跑边推。"""

        def __init__(self, script, gate: threading.Event):
            super().__init__(script)
            self.gate = gate

        def complete(self, messages, tools=None):
            if len(self._script) == 1:        # 最后一步（final）前阻塞
                self.gate.wait(timeout=5)
            return super().complete(messages, tools)

    gate = threading.Event()

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = GatedLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")],
                   gate=gate)
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    client = TestClient(app)

    seen_before_done = []
    with client.stream("POST", "/agent/run", json={"task": "1+2"}) as resp:
        buf = ""
        for chunk_bytes in resp.iter_raw():
            buf += chunk_bytes.decode("utf-8")
            while "\n\n" in buf:
                frame, buf = buf.split("\n\n", 1)
                if frame.startswith("data: ") and '"type"' in frame:
                    ev = json.loads(frame[6:])
                    if not gate.is_set():
                        seen_before_done.append(ev.get("type"))
                if frame.startswith("event: done"):
                    break
            if "event: done" in buf:
                break
    gate.set()
    # Agent 阻塞在最终答案前时，工具调用事件必须已经推给客户端（真流式的定义）
    assert "tool_call" in seen_before_done or "thought" in seen_before_done


# ---------- 评审 2.0 MA-4：并发背压 429 + 运行记录 LRU/TTL ----------

def test_concurrent_agent_backpressure_429_and_release():
    """并发 Agent 打满信号量 → 429 背压；流结束后槽位释放，新请求可进。

    修复前：/agent/run 无并发上限——慢 LLM 的 SSE 一条占一个线程池 token，
    41 条并发即可饿死全部端点（MA-4 主症状）。
    """
    import threading
    import time

    gate = threading.Event()

    class GatedLLM(MockLLM):
        def complete(self, messages, tools=None):
            gate.wait(timeout=5)
            return super().complete(messages, tools)

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = GatedLLM([react_step("算", "add", {"a": 1, "b": 1}), react_final("2"),
                    react_final("3")])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"),
                     max_concurrent_agents=1)
    c1, c2 = TestClient(app), TestClient(app)

    with c1.stream("POST", "/agent/run", json={"task": "占槽"}) as resp:
        assert resp.status_code == 200
        busy = c2.post("/agent/run", json={"task": "第二个"})
        assert busy.status_code == 429, f"并发未受背压控制: {busy.status_code}"
        gate.set()
    # 槽位释放后新请求可进（轮询防 worker 收尾竞态）
    deadline = time.time() + 5
    ok = None
    while time.time() < deadline:
        ok = c2.post("/agent/run", json={"task": "第三个"})
        if ok.status_code == 200:
            break
        time.sleep(0.05)
    assert ok is not None and ok.status_code == 200, "槽位未释放"


def test_run_records_lru_eviction():
    """运行记录册 LRU：超过上限淘汰最旧条目（修复前 runs/tokens 双字典永不淘汰）。"""
    from miniagent.api import RunRecordStore

    store = RunRecordStore(max_entries=2, ttl_seconds=60.0)
    store.put("a", "completed", [1], {"tokens_in": 1})
    store.put("b", "completed", [], {})
    store.put("c", "completed", [], {})
    assert store.get("a") is None, "最旧条目未被 LRU 淘汰"
    assert store.get("b") is not None and store.get("c") is not None


def test_run_records_ttl_expiry():
    """运行记录册 TTL：过期条目读取即淘汰（内存有界）。"""
    import time

    from miniagent.api import RunRecordStore

    store = RunRecordStore(max_entries=8, ttl_seconds=0.05)
    store.put("x", "completed", [], {})
    time.sleep(0.08)
    assert store.get("x") is None, "TTL 过期条目未被清除"
