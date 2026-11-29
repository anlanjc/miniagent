"""API 层测试：SSE 流式端点与运行记录查询（TestClient，无网络）。"""
import json

from fastapi.testclient import TestClient

from miniagent import AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.api import create_app
from miniagent.permissions import Permission, PermissionConfig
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
    done_line = [ln for ln in body.splitlines() if ln.startswith("data:") and "final" in ln][-1]
    payload = json.loads(done_line[5:])
    assert payload["final"] == "42" and payload["steps"] == 1


def test_get_run_returns_recorded_events():
    client, _ = make_client([react_final("直接答案")])
    resp = client.post("/agent/run", json={"task": "x"})
    done_line = [ln for ln in resp.text.splitlines() if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done_line[5:])["run_id"]

    detail = client.get(f"/runs/{run_id}").json()
    assert detail["run_id"] == run_id
    assert [e["type"] for e in detail["events"]] == ["thought", "final"]
    assert detail["tokens_in"] > 0


def test_get_unknown_run_404_contract():
    """评审 2.0 MA-10：未知 run 返回 404（旧契约恒 200+events:[] 不可证伪，已废）。"""
    client, _ = make_client([])
    assert client.get("/runs/unknown").status_code == 404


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


# ---------- 评审 2.0 MA-10：错误与断连运行的记录不丢 + GET /runs 契约 ----------

def _read_run_id_from_stream(resp) -> str:
    """从 SSE 流里解析 event: run 帧的 run_id（读到即返回，流保持打开）。"""
    import json as _json

    buf = ""
    for chunk in resp.iter_raw():
        buf += chunk.decode("utf-8", errors="replace")
        if "event: run" in buf and "data: " in buf:
            data_part = buf.split("event: run", 1)[1].split("data: ", 1)[1]
            return _json.loads(data_part.split("\n", 1)[0])["run_id"]
    raise AssertionError("未收到 run 帧")


def _poll_run(client, run_id, seconds=6.0):
    import time as _time

    deadline = _time.time() + seconds
    last = None
    while _time.time() < deadline:
        last = client.get(f"/runs/{run_id}")
        if last.status_code == 200:
            body = last.json()
            if body.get("status") in ("completed", "error"):
                return body
        _time.sleep(0.05)
    return last.json() if last is not None else {}


def test_disconnected_run_still_recorded():
    """断连后运行照常完成：记录必须由 worker 落册（修复前只由 gen 消费时落册）。

    时序确定性：等到观察帧已推送（worker 已阻塞在最后一次 LLM 调用内）再断开——
    在飞调用自然完成，无下一次调用，取消标志不再改变结果，status 恒为 completed。
    """
    import json as _json
    import threading

    gate = threading.Event()

    class GatedLLM(MockLLM):
        def complete(self, messages, tools=None):
            gate.wait(timeout=5)
            return super().complete(messages, tools)

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = GatedLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    c1, c2 = TestClient(app), TestClient(app)

    run_id = None
    with c1.stream("POST", "/agent/run", json={"task": "1+2"}) as resp:
        buf = ""
        for chunk in resp.iter_raw():
            buf += chunk.decode("utf-8", errors="replace")
            if run_id is None and "event: run" in buf and "data: " in buf:
                data_part = buf.split("event: run", 1)[1].split("data: ", 1)[1]
                run_id = _json.loads(data_part.split("\n", 1)[0])["run_id"]
            if run_id is not None and '"observation"' in buf:
                break   # worker 已进入最后一次（被门控的）LLM 调用，此刻断开
    assert run_id, "未收到 run 帧"
    gate.set()   # 在飞调用完成 → final 送达 → worker 落册 completed
    body = _poll_run(c2, run_id)
    assert body.get("status") == "completed", f"断连运行记录丢失: {body}"
    assert [e["type"] for e in body["events"]] == ["thought", "tool_call", "observation",
                                                   "thought", "final"]
    assert body["tokens_in"] > 0


def test_crashed_run_recorded_even_when_disconnected():
    """worker 崩溃（非 LLMError 异常）且客户端已断开：错误记录仍须落册留事件。"""
    class BoomSecondLLM(MockLLM):
        def complete(self, messages, tools=None):
            if len(self._script) == 1:      # 第二次调用时炸（非 LLMError）
                raise RuntimeError("模拟循环外的意外异常")
            return super().complete(messages, tools)

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = BoomSecondLLM([react_step("算", "add", {"a": 1, "b": 2}), react_final("3")])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    c1, c2 = TestClient(app), TestClient(app)

    with c1.stream("POST", "/agent/run", json={"task": "1+2"}) as resp:
        run_id = _read_run_id_from_stream(resp)
    body = _poll_run(c2, run_id)
    assert body.get("status") == "error", f"崩溃运行记录丢失: {body}"
    assert body["events"], "错误运行的事件账目为空"
    assert any(e["type"] == "observation" for e in body["events"])


def test_get_unknown_run_404():
    """GET /runs/{id} 对不存在/过期的 id 返回 404（修复前恒 200+events:[]，契约不可证伪）。"""
    app = create_app(MockLLM([]), ToolRegistry([]), AgentConfig(mode="react"))
    client = TestClient(app)
    resp = client.get("/runs/no-such-run")
    assert resp.status_code == 404, f"未知 run 应 404: {resp.status_code} {resp.text}"


def test_run_record_placeholder_running():
    """运行开始即占位 status=running：GET /runs/{id} 在运行中即可读到状态。"""
    import threading

    gate = threading.Event()

    class GatedLLM(MockLLM):
        def complete(self, messages, tools=None):
            gate.wait(timeout=5)
            return super().complete(messages, tools)

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = GatedLLM([react_step("算", "add", {"a": 1, "b": 1}), react_final("2")])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    c1, c2 = TestClient(app), TestClient(app)

    with c1.stream("POST", "/agent/run", json={"task": "占位"}) as resp:
        # MINI-15：单循环内取 run 帧 → 中检 → 连接内放行并排空到 done。
        # 不能在 gate 放行后立刻断连——断连触发协作式取消，运行真实结局是
        # error（取消），旧断言 completed 是被 MINI-15 修掉的谎报（此前靠
        # "worker 比断连快"的调度运气碰过）
        buf = ""
        run_id = None
        for chunk in resp.iter_raw():
            buf += chunk.decode("utf-8", errors="replace")
            if run_id is None and "event: run" in buf and "data: " in buf:
                data_part = buf.split("event: run", 1)[1].split("data: ", 1)[1]
                run_id = json.loads(data_part.split("\n", 1)[0])["run_id"]
                detail = c2.get(f"/runs/{run_id}").json()
                assert detail.get("status") == "running", (
                    f"运行中应占位 running: {detail}")
                assert detail["events"] == []
                gate.set()
    body = _poll_run(c2, run_id)
    assert body.get("status") == "completed"


# ---------- 评审 4.0 MINI-8：running 记录豁免 TTL/LRU（堵 404→完成时复活翻转） ----------

def test_running_run_survives_ttl_window():
    """超 record_ttl_seconds 的合法运行，跑期间 GET 不得 404。

    修复前：TTL 锚定条目首写时刻且运行中不刷新——门控运行被拖过 TTL 窗口后
    GET 已 404，完成时 worker put 以新 _ts 复活（404→重现翻转），与
    『运行中即可读到 status=running』（MA-10 占位承诺）不自洽。
    """
    import threading
    import time as _time

    gate = threading.Event()

    class GatedLLM(MockLLM):
        def complete(self, messages, tools=None):
            gate.wait(timeout=5)
            return super().complete(messages, tools)

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = GatedLLM([react_step("算", "add", {"a": 1, "b": 1}), react_final("2")])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"),
                     record_ttl_seconds=0.05)   # TTL 远短于被门控拖住的运行时长
    c1, c2 = TestClient(app), TestClient(app)
    with c1.stream("POST", "/agent/run", json={"task": "慢运行"}) as resp:
        # 单次 iter_raw 消费整个流（二次调用会 StreamClosed）：拿到 run 帧后
        # 原地拖过 TTL 窗口做中检，再放行门控并排空到 done——保持连接，
        # 不给协作式取消介入的机会（MINI-15：断连的真实结局是取消非完成）
        buf = ""
        run_id = None
        for chunk in resp.iter_raw():
            buf += chunk.decode("utf-8", errors="replace")
            if run_id is None and "event: run" in buf and "data: " in buf:
                data_part = buf.split("event: run", 1)[1].split("data: ", 1)[1]
                run_id = json.loads(data_part.split("\n", 1)[0])["run_id"]
                _time.sleep(0.2)   # 运行仍被门控着，但已远超 TTL 窗口
                mid = c2.get(f"/runs/{run_id}")
                assert mid.status_code == 200, (
                    f"运行中记录被 TTL 判死（完成时会 404→复活翻转）: {mid.status_code}")
                assert mid.json().get("status") == "running"
                gate.set()
    body = _poll_run(c2, run_id)
    assert body.get("status") == "completed"
    # 完成后重新计时：TTL 窗口过后正常过期（running 豁免不破坏正常 TTL 语义）
    _time.sleep(0.08)
    assert c2.get(f"/runs/{run_id}").status_code == 404


def test_lru_eviction_spares_running_entries():
    """LRU 淘汰不挤掉在跑记录：优先淘汰最旧的非 running 条目。"""
    from miniagent.api import RunRecordStore

    store = RunRecordStore(max_entries=3, ttl_seconds=60.0)
    store.put("run-a", "running", [], None)
    store.put("b", "completed", [], {})
    store.put("c", "completed", [], {})   # 满 3
    store.put("d", "completed", [], {})   # 超限：淘汰最旧非 running（b），running 豁免
    assert store.get("run-a") is not None and store.get("run-a")["status"] == "running"
    assert store.get("b") is None, "应淘汰最旧的非 running 条目"
    # 极端兜底：全部 running 时仍淘汰最旧（内存有界底线；running 受并发槽位约束
    # 不会堆积到 _max，实际走不到兜底）
    store2 = RunRecordStore(max_entries=2, ttl_seconds=60.0)
    store2.put("r1", "running", [], None)
    store2.put("r2", "running", [], None)
    store2.put("r3", "running", [], None)
    assert store2.get("r1") is None, "全部 running 时兜底淘汰最旧"
    assert store2.get("r3") is not None


def test_ttl_sweep_spares_running_entries():
    """put 懒式 TTL 清扫同样豁免 running 条目（否则清扫后完成时仍会复活翻转）。"""
    import time

    from miniagent.api import RunRecordStore

    store = RunRecordStore(max_entries=8, ttl_seconds=0.05)
    store.put("r", "running", [], None)
    time.sleep(0.08)
    store.put("x", "completed", [], {})   # 触发懒式清扫
    got = store.get("r")
    assert got is not None and got["status"] == "running", "懒式清扫不得清掉 running 条目"


# ---------- 评审 4.0 MINI-2：acquire 后、worker 接管前的失败必须归还槽位 ----------

def _startup_client():
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    app = create_app(MockLLM([react_final("ok")]), ToolRegistry([add]),
                     AgentConfig(mode="react"))
    return TestClient(app)


def test_agent_construction_failure_releases_slot(monkeypatch):
    """Agent(...) 构造抛异常：500 + 失败运行记 error + 槽位回收（紧接请求非 429）。

    修复前：acquire 之后、worker finally 之前的异常使槽位永不释放——泄漏累计
    max_concurrent_agents（默认 8）次后 /agent/run 永久 429，只能重启进程。
    """
    import re

    import miniagent.api as api_module

    def boom(*a, **k):
        raise RuntimeError("模拟 Agent 构造失败")

    monkeypatch.setattr(api_module, "Agent", boom)
    client = _startup_client()

    r1 = client.post("/agent/run", json={"task": "x"})
    assert r1.status_code == 500, f"启动失败应 500: {r1.status_code}"
    m = re.search(r"run ([0-9a-f]{12})", r1.json()["detail"])
    assert m, f"错误详情缺 run_id: {r1.json()}"
    rec = client.get(f"/runs/{m.group(1)}").json()
    assert rec["status"] == "error", f"失败运行未记 error 留痕: {rec}"

    r2 = client.post("/agent/run", json={"task": "y"})
    assert r2.status_code == 500, \
        f"槽位未回收（泄漏会让后续请求 429）: {r2.status_code}"


def test_thread_start_failure_releases_slot(monkeypatch):
    """threading.Thread.start() 抛 RuntimeError（线程资源耗尽，文档化行为）：
    槽位必须回收，/agent/run 不得永久 429。"""
    import threading as _threading
    import types

    import miniagent.api as api_module

    class BoomThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    fake = types.SimpleNamespace(Thread=BoomThread, Event=_threading.Event)
    # 先建 app（RunRecordStore 初始化要真 threading.Lock），再在请求路径上注入
    client = _startup_client()
    monkeypatch.setattr(api_module, "threading", fake)

    r1 = client.post("/agent/run", json={"task": "x"})
    assert r1.status_code == 500, f"启动失败应 500: {r1.status_code}"
    r2 = client.post("/agent/run", json={"task": "y"})
    assert r2.status_code == 500, \
        f"槽位未回收（泄漏会让后续请求 429）: {r2.status_code}"

    # 注入解除后同一 client 可正常完成一次运行——槽位确实回来了
    monkeypatch.undo()
    r3 = client.post("/agent/run", json={"task": "z"})
    assert r3.status_code == 200, f"槽位回收后正常请求失败: {r3.status_code}"


# ---------- 评审 4.0 MINI-10：mode 端到端契约（req.mode 接线 + 白名单校验） ----------

class RecordingMockLLM(MockLLM):
    """记录每次 complete 收到的 tools 实参（MockLLM 只记 messages）。"""

    def __init__(self, script):
        super().__init__(script)
        self.seen_tools = []

    def complete(self, messages, tools=None):
        self.seen_tools.append(tools)
        return super().complete(messages, tools)


def _mini10_client(llm, server_mode):
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode=server_mode))
    return TestClient(app)


def test_run_request_mode_wired_to_agent():
    """客户端显式 mode=fc 覆盖服务端 react 配置：FC 提示词 + tools schema 下发。

    修复前：RunRequest.mode 声明后整个 api.py 从不读取——客户端传 mode 静默被
    忽略，仍按服务端配置跑。
    """
    from miniagent import ToolCallReq
    from miniagent.core import FC_SYSTEM

    llm = RecordingMockLLM([
        LLMResponse(tool_calls=[ToolCallReq(name="add", arguments={"a": 1, "b": 1})]),
        LLMResponse(content="完成"),
    ])
    client = _mini10_client(llm, server_mode="react")
    resp = client.post("/agent/run", json={"task": "1+1", "mode": "fc"})
    assert resp.status_code == 200
    assert llm.seen_tools[0] is not None, "fc 模式应下发 tools schema（修复前 mode 被静默忽略）"
    assert llm.calls[0][0]["content"] == FC_SYSTEM, "应使用 FC 系统提示（修复前静默落 react）"


def test_run_request_mode_default_follows_server_config():
    """缺省（不传 mode）：沿用服务端配置——fc 服务端不被缺省值悄悄拉回 react。"""
    llm = RecordingMockLLM([LLMResponse(content="直接回答")])
    client = _mini10_client(llm, server_mode="fc")
    resp = client.post("/agent/run", json={"task": "x"})
    assert resp.status_code == 200
    assert llm.seen_tools[0] is not None, "服务端 fc 配置缺省应保持 fc"


def test_run_request_mode_invalid_returns_422():
    """白名单外 mode：pydantic Literal 校验直接 422（修复前静默按服务端配置跑）。"""
    llm = RecordingMockLLM([LLMResponse(content="x")])
    client = _mini10_client(llm, server_mode="react")
    resp = client.post("/agent/run", json={"task": "x", "mode": "fcreact"})
    assert resp.status_code == 422, f"非法 mode 应 422: {resp.status_code}"


# ---------- MINI-15（TAKEOVER N2）：runs 记录 SQLite 持久化 ----------

def _make_db_client(script, db_path):
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = MockLLM(script)
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"),
                     record_db_path=str(db_path))
    return TestClient(app), llm


def _final_run_id(resp) -> str:
    done_line = [ln for ln in resp.text.splitlines()
                 if ln.startswith("data:") and "final" in ln][-1]
    return json.loads(done_line[5:])["run_id"]


def test_runs_persist_across_restart(tmp_path):
    """TAKEOVER N2 验收：重启（全新 app 实例 + 全新 client，同一 db 文件）后
    GET /runs/{id} 仍可读——内存 LRU/TTL 语义不变，查不到回 SQLite 档案层。"""
    db = tmp_path / "runs.db"
    client1, _ = _make_db_client([react_final("重启后仍在")], db)
    run_id = _final_run_id(client1.post("/agent/run", json={"task": "x"}))

    client2, _ = _make_db_client([], db)   # "重启"：另一份 app/client，同库
    detail = client2.get(f"/runs/{run_id}")
    assert detail.status_code == 200, f"重启后应仍可查: {detail.status_code}"
    body = detail.json()
    assert body["status"] == "completed"
    assert [e["type"] for e in body["events"]] == ["thought", "final"]
    assert body["tokens_in"] > 0
    # 库里查不到的 id 仍是 404（契约不变）
    assert client2.get("/runs/no-such-run").status_code == 404


def test_interrupted_running_swept_to_error_on_restart(tmp_path):
    """重启清扫：上次进程带着在跑（running）任务被杀 → 新进程改判 error，
    事件留痕可归因。谎报 running 比 404 更糟。"""
    from miniagent.api import RunArchive

    db = tmp_path / "runs.db"
    arch = RunArchive(str(db))
    arch.put("lost-run", "running",
             [{"type": "thought", "payload": "半句话", "step": 0}], None)
    arch.close()

    client, _ = _make_db_client([], db)
    body = client.get("/runs/lost-run").json()
    assert body["status"] == "error", f"重启后 running 应改判 error: {body}"
    assert body["events"] and body["events"][0]["type"] == "thought"


def test_archive_fifo_prune(tmp_path):
    """档案行数上限：超出 max_rows FIFO 淘汰最旧（持久化 ≠ 无限留存）。"""
    from miniagent.api import RunArchive

    arch = RunArchive(str(tmp_path / "runs.db"), max_rows=3)
    for i in range(5):
        arch.put(f"r{i}", "completed", [], {"n": i})
    assert arch.get("r0") is None and arch.get("r1") is None
    assert arch.get("r4") is not None
    arch.close()


# ---------- MINI-36：GET /runs 历史列表（内存 LRU 在前 + 库内排除重复，绝不跨册排序） ----------

def test_list_runs_includes_archive_rows_after_restart(tmp_path):
    """重启后 GET /runs 列出库内条目（兑现 api 模块 docstring 既有承诺）；带
    archive_max_rows（FIFO 上限语义如实出现在响应：持久化 ≠ 无限留存）。"""
    db = tmp_path / "runs.db"
    client1, _ = _make_db_client([react_final("一"), react_final("二")], db)
    id1 = _final_run_id(client1.post("/agent/run", json={"task": "t1"}))
    id2 = _final_run_id(client1.post("/agent/run", json={"task": "t2"}))

    client2, _ = _make_db_client([], db)   # "重启"
    body = client2.get("/runs").json()
    got = {r["run_id"]: r for r in body["runs"]}
    assert {id1, id2} <= set(got)
    assert all(r["source"] == "archive" and r["updated"] is not None
               for r in (got[id1], got[id2]))
    assert body["archive_max_rows"] >= 1


def test_list_runs_memory_rows_first_and_dedup(tmp_path):
    """同进程：热条目 LRU 序在前（最近写最先，updated=None 诚实缺席），库内
    重复 id 不二次出现；无 archive_max_rows 之外的多余档案行。"""
    db = tmp_path / "runs.db"
    client, _ = _make_db_client([react_final("一"), react_final("二")], db)
    id1 = _final_run_id(client.post("/agent/run", json={"task": "t1"}))
    id2 = _final_run_id(client.post("/agent/run", json={"task": "t2"}))

    body = client.get("/runs").json()
    ids = [r["run_id"] for r in body["runs"]]
    assert ids[0] == id2 and id1 in ids          # LRU 序：后写的在前
    assert all(r["source"] == "memory" for r in body["runs"])   # 库内重复全排除
    assert all(r["updated"] is None for r in body["runs"])


def test_list_runs_fifo_evicted_row_absent(tmp_path):
    """档案 FIFO 淘汰的最旧行不出现在重启后的列表里（列表如实反映留存边界）。"""
    db = tmp_path / "runs.db"

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    script = [react_final(f"答{i}") for i in range(4)]
    app = create_app(MockLLM(script), ToolRegistry([add]), AgentConfig(mode="react"),
                     record_db_path=str(db), record_archive_max_rows=3)
    client = TestClient(app)
    ids = [_final_run_id(client.post("/agent/run", json={"task": f"t{i}"})) for i in range(4)]

    client2 = TestClient(create_app(MockLLM([]), ToolRegistry([add]),
                                    AgentConfig(mode="react"), record_db_path=str(db)))
    got = {r["run_id"] for r in client2.get("/runs?limit=50").json()["runs"]}
    assert ids[0] not in got                     # 最旧者被 FIFO 淘汰
    assert {ids[1], ids[2], ids[3]} <= got


def test_list_runs_limit_bounds(tmp_path):
    """limit 边界：缺省 50、上限 200、下限 1（0/负数不产生空除或无界查询）。"""
    db = tmp_path / "runs.db"
    client, _ = _make_db_client([react_final("一"), react_final("二")], db)
    client.post("/agent/run", json={"task": "t1"})
    client.post("/agent/run", json={"task": "t2"})
    assert client.get("/runs").json()["limit"] == 50
    r = client.get("/runs?limit=1").json()
    assert r["count"] == 1 and r["limit"] == 1
    assert client.get("/runs?limit=9999").json()["limit"] == 200
    assert client.get("/runs?limit=0").json()["limit"] == 1


def test_list_runs_without_archive_pure_memory(tmp_path):
    """未启用 SQLite（record_db_path 缺省 None）：列表纯内存，无 archive 字段——
    零配置行为与历史一致。"""

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    client = TestClient(create_app(MockLLM([react_final("答")]), ToolRegistry([add]),
                                   AgentConfig(mode="react")))
    client.post("/agent/run", json={"task": "t"})
    body = client.get("/runs").json()
    assert body["count"] == 1
    assert body["runs"][0]["source"] == "memory"


# ---------- MINI-41：runs 记录带任务上下文（task/生效 mode 列，旧库幂等迁移） ----------

def test_run_record_carries_task_and_effective_mode(tmp_path):
    """GET /runs/{id} 带出 task 与生效 mode——"历史运行查得到"还要查得出
    "哪次跑的什么"；显式 mode 覆盖服务端配置时记生效值。"""
    db = tmp_path / "runs.db"
    client, _ = _make_db_client([react_final("答")], db)
    run_id = _final_run_id(client.post("/agent/run",
                                       json={"task": "查询任务甲", "mode": "fc"}))
    body = client.get(f"/runs/{run_id}").json()
    assert body["task"] == "查询任务甲"
    assert body["mode"] == "fc"          # 请求显式覆盖 → 记生效 mode


def test_run_record_defaults_to_server_mode(tmp_path):
    """请求不带 mode → 记服务端配置的生效 mode（缺省 react）。"""
    db = tmp_path / "runs.db"
    client, _ = _make_db_client([react_final("答")], db)
    run_id = _final_run_id(client.post("/agent/run", json={"task": "默认模式任务"}))
    body = client.get(f"/runs/{run_id}").json()
    assert body["task"] == "默认模式任务" and body["mode"] == "react"


def test_list_runs_includes_task_and_mode(tmp_path):
    """GET /runs 列表行带 task/mode；长任务文本在列表页截断到 120 字符。"""
    db = tmp_path / "runs.db"
    client, _ = _make_db_client([react_final("答"), react_final("答二")], db)
    long_task = "这是一个非常长的任务描述" * 15          # 165 字符
    _final_run_id(client.post("/agent/run", json={"task": long_task}))
    _final_run_id(client.post("/agent/run", json={"task": "短任务", "mode": "fc"}))
    rows = client.get("/runs").json()["runs"]
    by_len = [r for r in rows if r["task"] and len(r["task"]) > 100]
    short = [r for r in rows if r["task"] == "短任务"]
    assert by_len and len(by_len[0]["task"]) == 120     # 截断口径
    assert short and short[0]["mode"] == "fc"


def test_legacy_schema_migrated_on_open(tmp_path):
    """旧 schema 库（无 task/mode 列）打开时幂等迁移：旧行 get/list 如实
    task=None，新写入行正常带 task——迁移非破坏、可重复执行。"""
    import sqlite3 as _sq


    db = tmp_path / "legacy.db"
    conn = _sq.connect(str(db))
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, status TEXT, "
                 "events TEXT, tokens TEXT, updated REAL)")
    conn.execute("INSERT INTO runs VALUES ('old-run', 'completed', '[]', NULL, 1.0)")
    conn.commit()
    conn.close()

    client, _ = _make_db_client([react_final("答")], db)   # 打开即迁移
    detail = client.get("/runs/old-run").json()
    assert detail["status"] == "completed" and "task" not in detail   # 旧行如实缺席
    rows = client.get("/runs").json()["runs"]
    assert any(r["run_id"] == "old-run" for r in rows)

    new_id = _final_run_id(client.post("/agent/run", json={"task": "迁移后新任务"}))
    body = client.get(f"/runs/{new_id}").json()
    assert body["task"] == "迁移后新任务" and body["mode"] == "react"


def test_pure_memory_record_carries_task(tmp_path):
    """无 SQLite（纯内存）：task/mode 同样随记录带出——零配置行为一致。"""

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    client = TestClient(create_app(MockLLM([react_final("答")]), ToolRegistry([add]),
                                   AgentConfig(mode="react")))
    run_id = _final_run_id(client.post("/agent/run", json={"task": "内存任务"}))
    body = client.get(f"/runs/{run_id}").json()
    assert body["task"] == "内存任务" and body["mode"] == "react"
    assert "archive_max_rows" not in body


def test_disconnect_cancellation_stops_worker_before_next_llm_call():
    """TAKEOVER N2 断连取消端到端：客户端断开 → 协作式取消标志置位 → worker
    在下一次 LLM 调用入口止损（LLMError）→ status=error 且 LLM 实际只被调用
    2 次（止损发生在第 3 次调用之前，不再为已离开的客户端烧 token）。"""
    import threading

    gate = threading.Event()

    class GatedLLM(MockLLM):
        def __init__(self, script):
            super().__init__(script)
            self._n = 0

        def complete(self, messages, tools=None):
            self._n += 1
            if self._n == 2:
                gate.wait(timeout=5)   # 第二次调用被门控拖住，等断连
            return super().complete(messages, tools)

    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    llm = GatedLLM([react_step("一", "add", {"a": 1, "b": 2}),
                    react_step("二", "add", {"a": 3, "b": 4}),
                    react_final("不会到这里")])
    app = create_app(llm, ToolRegistry([add]), AgentConfig(mode="react"))
    c1, c2 = TestClient(app), TestClient(app)

    run_id = None
    with c1.stream("POST", "/agent/run", json={"task": "1+2"}) as resp:
        buf = ""
        for chunk in resp.iter_raw():
            buf += chunk.decode("utf-8", errors="replace")
            if run_id is None and "event: run" in buf and "data: " in buf:
                data_part = buf.split("event: run", 1)[1].split("data: ", 1)[1]
                run_id = json.loads(data_part.split("\n", 1)[0])["run_id"]
            if run_id is not None and '"observation"' in buf:
                break   # worker 已阻塞在第二次（被门控的）LLM 调用，此刻断开
    assert run_id, "未收到 run 帧"
    gate.set()      # worker 从门控醒来走完第二次调用，第三次调用入口被取消
    body = _poll_run(c2, run_id)
    assert body.get("status") == "error", f"断连后应协作式取消: {body}"
    # MINI-23：取消语义上收 Agent 后细因显形——stopped_reason=cancelled
    # （此前走 CancellableLLM 的 llm_error 路径，细因混在通用错误里）
    assert body.get("stopped_reason") == "cancelled", (
        f"取消应成为独立细因: {body.get('stopped_reason')}")
    assert not any(e["type"] == "final" for e in body["events"])
    assert len(llm.calls) == 2, (
        f"止损应在第 3 次 LLM 调用之前（实际 {len(llm.calls)} 次）")


# ---------- MINI-28：异步人工审批（挂起-决议-恢复）----------

def _approval_app(script, calls: list, approval_timeout=30.0):
    """危险工具 purge + 只读 lookup 的服务层（approval_timeout 给定即挂审批通道）。"""
    @tool
    def purge(table: str) -> str:
        """危险：清空表"""
        calls.append(table)
        return f"已清空 {table}"

    @tool
    def lookup(query: str) -> str:
        """只读查询"""
        return f"命中:{query}"

    llm = MockLLM(script)
    app = create_app(
        llm, ToolRegistry([purge, lookup]), AgentConfig(mode="react"),
        approval_timeout=approval_timeout,
        permission_config=PermissionConfig(
            classifications={"purge": Permission.DANGEROUS}),
    )
    return app, llm


def _run_id_from(buf: str) -> str:
    data_part = buf.split("event: run", 1)[1].split("data: ", 1)[1]
    return json.loads(data_part.split("\n", 1)[0])["run_id"]


def test_approval_flow_approve_via_endpoint():
    """挂起 → SSE approval 帧 → 第二连接 POST 决议 → 恢复执行，审计落册。"""
    calls: list[str] = []
    script = [react_step("清理", "purge", {"table": "users"}), react_final("清完了")]
    app, _ = _approval_app(script, calls)
    c1, c2 = TestClient(app), TestClient(app)

    run_id, approval_key = None, None
    with c1.stream("POST", "/agent/run", json={"task": "清空 users"}) as resp:
        buf = ""
        for chunk in resp.iter_raw():
            buf += chunk.decode("utf-8", errors="replace")
            if run_id is None and "event: run" in buf:
                run_id = _run_id_from(buf)
            if "event: approval" in buf and approval_key is None:
                data_part = buf.split("event: approval", 1)[1].split("data: ", 1)[1]
                approval_key = json.loads(data_part.split("\n", 1)[0])["key"]
                r = c2.post(f"/runs/{run_id}/approvals/{approval_key}",
                            json={"approved": True})
                assert r.status_code == 200 and r.json()["resolved"] is True
            if "event: done" in buf:
                break
    assert approval_key, "必须收到 approval 帧"
    detail = c2.get(f"/runs/{run_id}").json()
    assert detail["stopped_reason"] == "completed"
    assert calls == ["users"], "批准后副作用必须落地"
    assert detail["approvals"][0]["approved"] is True, "审批审计必须随 run 落册"
    obs = [e for e in detail["events"] if e["type"] == "observation"]
    assert any("已清空 users" in e["payload"] for e in obs)


def test_approval_flow_deny_reason_feeds_back():
    """拒绝流：理由经 permission_denied 事件回灌模型改道，副作用不落地。"""
    calls: list[str] = []
    script = [react_step("清理", "purge", {"table": "users"}),
              react_step("改查", "lookup", {"query": "users"}),
              react_final("已改只读")]
    app, _ = _approval_app(script, calls)
    c1, c2 = TestClient(app), TestClient(app)

    run_id, approval_key = None, None
    with c1.stream("POST", "/agent/run", json={"task": "清空 users"}) as resp:
        buf = ""
        for chunk in resp.iter_raw():
            buf += chunk.decode("utf-8", errors="replace")
            if run_id is None and "event: run" in buf:
                run_id = _run_id_from(buf)
            if "event: approval" in buf and approval_key is None:
                data_part = buf.split("event: approval", 1)[1].split("data: ", 1)[1]
                approval_key = json.loads(data_part.split("\n", 1)[0])["key"]
                r = c2.post(f"/runs/{run_id}/approvals/{approval_key}",
                            json={"approved": False, "reason": "生产表禁止清空"})
                assert r.status_code == 200 and r.json()["resolved"] is True
            if "event: done" in buf:
                break
    assert approval_key
    detail = c2.get(f"/runs/{run_id}").json()
    assert detail["stopped_reason"] == "completed"
    assert calls == [], "拒绝的工具副作用不得落地"
    denied = [e for e in detail["events"] if e["type"] == "permission_denied"]
    assert any("生产表禁止清空" in e["payload"] for e in denied), "拒绝理由必须回灌"
    assert detail["approvals"][0]["approved"] is False


def test_approval_endpoints_404_and_closed_registry():
    """404 契约与注册表封闭：未知 run 404；运行结束后 hub 出表（POST 404、GET 空表）。"""
    calls: list[str] = []
    app, _ = _approval_app([react_final("直接完成")], calls)
    client = TestClient(app)
    assert client.get("/runs/unknown/approvals").status_code == 404

    resp = client.post("/agent/run", json={"task": "x"})   # 无危险调用，全程不挂起
    done_line = [ln for ln in resp.text.splitlines()
                 if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done_line[5:])["run_id"]
    assert client.post(f"/runs/{run_id}/approvals/a1",
                       json={"approved": True}).status_code == 404
    assert client.get(f"/runs/{run_id}/approvals").json()["pending"] == []


def test_no_approval_config_keeps_legacy_behavior():
    """缺省（approval_timeout/permission_config=None）零行为变化：服务层无闸，
    危险工具直接执行，记录不带 approvals 键（与 MINI-28 之前口径一致）。"""
    calls: list[str] = []

    @tool
    def purge(table: str) -> str:
        """危险：清空表"""
        calls.append(table)
        return f"已清空 {table}"

    llm = MockLLM([react_step("清理", "purge", {"table": "users"}), react_final("清完了")])
    client = TestClient(create_app(llm, ToolRegistry([purge]), AgentConfig(mode="react")))
    resp = client.post("/agent/run", json={"task": "清空 users"})
    done_line = [ln for ln in resp.text.splitlines()
                 if ln.startswith("data:") and "final" in ln][-1]
    run_id = json.loads(done_line[5:])["run_id"]
    detail = client.get(f"/runs/{run_id}").json()
    assert calls == ["users"], "未接审批时行为必须与旧版完全一致"
    assert "approvals" not in detail
