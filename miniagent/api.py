"""FastAPI 服务：SSE 流式跑 Agent + 运行记录查询。

POST /agent/run  → SSE 逐事件推送（真流式：Agent 在后台线程跑，tracer 把事件经
                   loop.call_soon_threadsafe 推入 asyncio.Queue，**async 生成器**
                   边收边推——首事件在 Agent 结束前即可到达客户端）。
GET  /runs/{id}  → 该次运行的完整事件与 token 账目（含 status: running/completed/
                   error；不存在或已过期的 id 返回 404——评审 2.0 MA-10：
                   记账从 gen 移到 worker，错误与断连运行的记录不再丢失）。
                   MINI-15：create_app(record_db_path=...) 启用 SQLite 写穿透后，
                   重启进程仍可查（内存 LRU+TTL 语义不变，查不到回库读取）。
GET  /runs       → 历史运行列表（MINI-36）：内存热条目在前（LRU 序）+ 库内排除
                   已有 id 按 updated DESC——跨册时钟不可比（monotonic vs
                   time.time），绝不排序合并；limit 缺省 50 上限 200，明细走
                   /runs/{id}；重启后库内条目仍在列表里（FIFO 上限内，持久化
                   ≠ 无限留存）。
GET/POST /runs/{id}/approvals[/{key}] → 异步人工审批（MINI-28）：危险工具执行前
                   经 ApprovalHub 挂起（SSE approval 帧 + GET 可查未决清单），
                   POST {approved, reason} 决议后放行/拒绝（拒绝理由回灌模型可改道）。
                   审批是权限闸 confirmer 缝的异步实现（approvals.py），主循环零改动；
                   approval_timeout=None（缺省）时不接审批，零行为变化。

并发与内存边界（评审 2.0 MA-4）：
- 生成器是 async 的：不再阻塞 anyio 线程池 token——旧版同步生成器阻塞在
  q.get() 上，40 token 线程池被慢 SSE 占满即饿死全部端点；
- 信号量限制同时在跑的 Agent 数（默认 8），打满返回 429 背压；
- 运行记录 LRU+TTL 淘汰（RunRecordStore），防长跑进程内存无界；
- 客户端断连：生成器被取消，置协作式取消标志——worker 线程在下一次 LLM
  调用前止损（线程不可强杀，ADR-4 同款边界；在飞的调用自然跑完）。
"""
from __future__ import annotations

import asyncio
import collections
import json
import queue  # noqa: F401  （保留 import 兼容外部引用；流式已改 asyncio.Queue）
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .approvals import ApprovalHub
from .core import Agent, AgentConfig, AgentEvent
from .llm import LLMProvider
from .permissions import PermissionConfig, ToolGate
from .tools import ToolRegistry

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class RunRequest(BaseModel):
    task: str
    # MINI-10（评审4.0）：mode 端到端契约——此前声明后整个 api.py 从不读取，客户端
    # 传 mode 静默被忽略。None=沿用服务端配置（缺省不劫持 fc 服务端）；显式
    # react/fc 覆盖服务端配置；白名单外 pydantic 直接 422。
    mode: Literal["react", "fc"] | None = None


class ApprovalDecision(BaseModel):
    """人工审批决议（POST /runs/{id}/approvals/{key} 的请求体）。"""
    approved: bool
    reason: str = ""   # 拒绝理由会回灌给模型（permission_denied 事件），可据此改道


class RunRecordStore:
    """运行记录册：LRU 上限 + TTL 淘汰（评审 2.0 MA-4）。

    旧实现是 runs/tokens 两个普通 dict，永不淘汰——长跑进程内存随运行数无界增长。
    worker 线程写、事件循环线程读，全部操作在锁内。
    """

    def __init__(self, max_entries: int = 128, ttl_seconds: float = 1800.0):
        self._max = max(1, max_entries)
        self._ttl = max(ttl_seconds, 0.001)
        self._lock = threading.Lock()
        self._data: collections.OrderedDict[str, dict] = collections.OrderedDict()

    def put(self, run_id: str, status: str, events: list, tokens: dict | None,
            task: str | None = None, mode: str | None = None) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[run_id] = {
                "status": status, "events": events, "tokens": tokens, "_ts": now,
                "task": task, "mode": mode,
            }
            self._data.move_to_end(run_id)
            while len(self._data) > self._max:
                # MINI-8（评审4.0）：running 条目豁免 LRU 淘汰——在跑记录被挤掉后，
                # 完成/失败时 worker put 又以新 _ts 复活（404→重现翻转）。优先淘汰
                # 最旧的非 running；全部为 running 时兜底淘汰最旧（内存有界底线，
                # running 条目数受并发信号量约束不会堆积到 _max，实际走不到兜底）。
                victim = next((k for k, v in self._data.items()
                               if v["status"] != "running"), None)
                if victim is None:
                    victim = next(iter(self._data))
                del self._data[victim]
            # 懒式 TTL 清扫：put 时顺手清掉过期条目（running 豁免，同 get 侧理由）
            expired = [k for k, v in self._data.items()
                       if v["status"] != "running" and now - v["_ts"] > self._ttl]
            for k in expired:
                del self._data[k]

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            rec = self._data.get(run_id)
            if rec is None:
                return None
            # MINI-8（评审4.0）：running 条目豁免 TTL——_ts 锚定首写时刻且运行中
            # 不刷新，超 record_ttl_seconds 的合法运行（max_steps × LLM 超时 +
            # 压缩/工具耗时即可逼近）在跑期间 GET 不得 404；完成/失败时 put 覆盖
            # 写（新 _ts）后进入正常 TTL。诚实边界：worker 硬死（BaseException/
            # 进程级）导致的孤儿 running 条目不再过期（数量受并发槽位约束）。
            if rec["status"] != "running" and time.monotonic() - rec["_ts"] > self._ttl:
                del self._data[run_id]
                return None
            return {"status": rec["status"], "events": rec["events"],
                    "tokens": rec["tokens"], "task": rec.get("task"),
                    "mode": rec.get("mode")}

    def list_rows(self) -> list[dict]:
        """热条目元数据快照（MINI-36）：LRU 序（最近写在最前），只取 id/status。

        _ts 是 time.monotonic()——与档案层的 updated（time.time()，wall clock）
        不可比，快照不带时间戳，合并逻辑在 GET /runs 处"内存在前 + 库内排除重复"
        （绝不跨册排序）。task/mode 为 MINI-41 增补。
        """
        with self._lock:
            # 懒式 TTL 清扫顺手做：列表里不出现过期条目（running 豁免同 get 侧）
            now = time.monotonic()
            expired = [k for k, v in self._data.items()
                       if v["status"] != "running" and now - v["_ts"] > self._ttl]
            for k in expired:
                del self._data[k]
            return [{"run_id": rid, "status": v["status"],
                     "task": v.get("task"), "mode": v.get("mode")}
                    for rid, v in reversed(self._data.items())]


class RunArchive:
    """运行记录的 SQLite 落盘层（MINI-15 / TAKEOVER N2：runs 持久化）。

    内存 RunRecordStore 的语义（LRU+TTL、running 豁免）不动——本层只负责
    "重启后 GET /runs/{id} 与 GET /runs 历史列表仍可读"（MINI-36 补列表端点）：
    worker 写记录时写穿透落库，内存查不到时回库读取并回填热缓存。状态持久化
    是 Harness 的份内事（腾讯 Agent Harness 岗 JD 原文关键词），也是 checkpoint
    （单 run 续跑）之外 run 册子的对偶能力：checkpoint 管"任务从哪一步继续"，
    这里管"历史运行查得到"。

    诚实边界：
    - 重启时 status="running" 的库内记录统一清为 status="error"——重启即中断，
      谎报 running 比 404 更糟；被清记录事件原样保留可归因。
    - 库行数有上限（FIFO 淘汰最旧），持久化不等于无限留存。
    - 断连取消是协作式（CancellableLLM），进程级硬死时最后一条记录可能停在
      running——由下一次启动的中断清扫收口，不丢只改判。
    """

    def __init__(self, db_path: str | Path, max_rows: int = 1000):
        self._max = max(1, max_rows)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS runs ("
            "run_id TEXT PRIMARY KEY, status TEXT, events TEXT, tokens TEXT,"
            "updated REAL, task TEXT, mode TEXT)"
        )
        self._conn.commit()
        # MINI-41：旧 schema 幂等迁移——CREATE IF NOT EXISTS 对已存在的旧表
        # （无 task/mode 列）静默跳过，ALTER ADD COLUMN 补列（旧行以 NULL 回填，
        # get/list 如实返回 None）；列已存在时 OperationalError 吞掉 = 可重复执行
        for col in ("task", "mode"):
            try:
                self._conn.execute(f"ALTER TABLE runs ADD COLUMN {col} TEXT")
                self._conn.commit()
            except sqlite3.OperationalError:
                pass
        # 启动清扫：上次进程的在跑任务已随进程死去，改判 error（事件留痕可归因）
        cur = self._conn.execute("UPDATE runs SET status='error' WHERE status='running'")
        if cur.rowcount:
            self._conn.commit()

    def put(self, run_id: str, status: str, events: list, tokens: dict | None,
            task: str | None = None, mode: str | None = None) -> None:
        row = (
            run_id, status,
            json.dumps(events, ensure_ascii=False, default=str),
            json.dumps(tokens, ensure_ascii=False) if tokens else None,
            time.time(),
            task, mode,
        )
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs (run_id, status, events, tokens, updated, task, mode) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status, "
                "events=excluded.events, tokens=excluded.tokens, updated=excluded.updated, "
                "task=excluded.task, mode=excluded.mode",
                row,
            )
            self._conn.execute(
                "DELETE FROM runs WHERE run_id NOT IN "
                "(SELECT run_id FROM runs ORDER BY updated DESC LIMIT ?)",
                (self._max,),
            )
            self._conn.commit()

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, events, tokens, task, mode FROM runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        status, events, tokens, task, mode = row
        try:
            events = json.loads(events or "[]")
            tokens = json.loads(tokens) if tokens else None
        except ValueError:
            events, tokens = [], None
        return {"status": status, "events": events, "tokens": tokens,
                "task": task, "mode": mode}

    def list_rows(self, limit: int = 50) -> list[dict]:
        """历史列表（MINI-36）：SQL 只取 run_id/status/updated/task/mode 元数据列。

        events/tokens 的 JSON 体不进列表——列表页拉全量事件 = 每次查询拖全表
        JSON 的 payload 雷（审计 2 立项口径）；明细走 GET /runs/{id}。
        按 updated DESC（wall clock，与本库内行可比；跨册与内存 LRU 不可比）。
        task/mode 为 MINI-41 增补（旧库旧行如实 None）。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id, status, updated, task, mode FROM runs "
                "ORDER BY updated DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [{"run_id": r, "status": s, "updated": u, "task": t, "mode": m}
                for r, s, u, t, m in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def create_app(
    llm: LLMProvider,
    registry: ToolRegistry,
    config: AgentConfig | None = None,
    max_concurrent_agents: int = 8,
    record_max_entries: int = 128,
    record_ttl_seconds: float = 1800.0,
    record_db_path: str | Path | None = None,
    record_archive_max_rows: int = 1000,
    # MINI-28：异步人工审批（可选）。approval_timeout 给定才挂审批通道
    # （危险工具执行前挂起等 POST 决议）；permission_config 给定则服务层
    # 接权限闸（缺省全 READ，危险类按需声明）。两者都缺省 = 零行为变化。
    approval_timeout: float | None = None,
    permission_config: PermissionConfig | None = None,
) -> FastAPI:
    app = FastAPI(title="miniagent")
    records = RunRecordStore(record_max_entries, record_ttl_seconds)
    # MINI-15：record_db_path 给定即启用 SQLite 落盘（重启可查）；缺省 None
    # 保持纯内存（零行为变化，存量测试口径不动）。
    archive = (RunArchive(record_db_path, record_archive_max_rows)
               if record_db_path else None)

    def record_put(run_id: str, status: str, events: list, tokens: dict | None,
                   task: str | None = None, mode: str | None = None) -> None:
        records.put(run_id, status, events, tokens, task=task, mode=mode)
        if archive is not None:
            archive.put(run_id, status, events, tokens, task=task, mode=mode)

    def record_get(run_id: str) -> dict | None:
        rec = records.get(run_id)
        if rec is not None:
            return rec
        if archive is None:
            return None
        rec = archive.get(run_id)
        if rec is not None:
            # 回填热缓存（put 会刷新 _ts，回填条目重新获得一个完整 TTL 窗口）
            records.put(run_id, rec["status"], rec["events"], rec["tokens"])
        return rec

    agent_slots = threading.Semaphore(max(1, max_concurrent_agents))
    # MINI-28：per-run 审批中枢注册表——approve/deny 端点据此路由决议；
    # worker 收尾时清理（running 记录同理：挂起审批随运行结束而封闭）
    hubs: dict[str, ApprovalHub] = {}
    hubs_lock = threading.Lock()

    @app.post("/agent/run")
    async def run_agent(req: RunRequest):
        # MA-4 背压：并发 Agent 数打满直接 429，不再无限排队占线程池
        if not agent_slots.acquire(blocking=False):
            raise HTTPException(
                status_code=429,
                detail=f"并发 Agent 数已达上限（{max_concurrent_agents}），请稍后重试",
            )
        run_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        aq: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        events: list[AgentEvent] = []
        cancelled = threading.Event()

        def tracer(event: AgentEvent, messages):
            events.append(event)
            _post("event", event)          # 真流式：事件发生即入队

        def _post(kind: str, obj: Any) -> None:
            try:
                loop.call_soon_threadsafe(aq.put_nowait, (kind, obj))
            except RuntimeError:
                pass   # 事件循环已关（客户端与 portal 都没了）：worker 照常收尾

        # MINI-28：审批接线（可选）——hub 的 on_request 借 _post 发 SSE
        # approval 帧；confirmer 即 hub.confirm（挂起在 worker 线程内，
        # 与 cancel_event 同款协作式语义）。缺省不接，零行为变化。
        hub: ApprovalHub | None = None
        gate = None
        if permission_config is not None or approval_timeout is not None:
            if approval_timeout is not None:
                hub = ApprovalHub(timeout=approval_timeout, cancel_event=cancelled,
                                  on_request=lambda payload: _post("approval", payload))
                with hubs_lock:
                    hubs[run_id] = hub
            gate = ToolGate(permission_config or PermissionConfig(),
                            confirmer=hub.confirm if hub is not None else None)

        def worker():
            try:
                result = agent.run(req.task, run_id=run_id)
                # MA-10：记账在 worker 完成/异常时统一写——客户端断连（gen 不再被
                # 消费）不再导致成功运行或崩溃运行的记录永久丢失。
                # MINI-15 语义修正：run() 正常返回 ≠ 任务完成——协作式取消
                # （stopped_reason=llm_error）、死循环/步数/token 预算熔断都走
                # "内部捕获后正常返回"路径，此前一律记 completed（真相只在
                # stopped_reason 字段里）。status 按是否完成落册，细因看
                # stopped_reason。
                status = ("completed" if result.stopped_reason == "completed"
                          else "error")
                tokens_record: dict[str, Any] = {
                    "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                    "steps": result.steps, "stopped_reason": result.stopped_reason,
                    "timings": result.timings,
                }
                if hub is not None:
                    # MINI-28：审批审计随 run 落册（GET /runs/{id} 经 tokens 键自动带出）
                    tokens_record["approvals"] = list(hub.log)
                # MINI-43：子 Agent token 真实账目聚合——swarm 在委派终局发的
                # delegation 事件（"[子Agent] tokens: in=X out=Y"）按真实 usage
                # 求和；多 Agent run 的总账可拆分（"这次 run 烧了多少、其中
                # 子 Agent 占多少"）。解析失败的事件静默跳过（诚实边界：账目
                # 以事件流为准，事件缺失=账目缺席，不谎报 0）
                sub_tokens = {"in": 0, "out": 0, "delegations": 0}
                for e in result.events:
                    if e.type == "delegation" and "[子Agent] tokens: in=" in e.payload:
                        try:
                            body = e.payload.split("[子Agent] tokens: ", 1)[1]
                            pair = {k: int(v) for k, v in
                                    (kv.split("=") for kv in body.split() if "=" in kv)}
                            sub_tokens["in"] += pair.get("in", 0)
                            sub_tokens["out"] += pair.get("out", 0)
                            sub_tokens["delegations"] += 1
                        except (IndexError, ValueError):
                            pass
                if sub_tokens["delegations"]:
                    tokens_record["sub_tokens"] = sub_tokens
                record_put(run_id, status,
                           [json.loads(e.to_json()) for e in result.events],
                           tokens_record, task=req.task, mode=eff_config.mode)
                _post("__done__", result)
            except Exception as e:  # noqa: BLE001 - 后台线程错误转 error 帧不崩连接
                record_put(run_id, "error",
                           [json.loads(e.to_json()) for e in events], None,
                           task=req.task, mode=eff_config.mode)
                _post("__error__", e)
            finally:
                agent_slots.release()
                if hub is not None:
                    with hubs_lock:
                        hubs.pop(run_id, None)

        try:
            # MINI-10（评审4.0）：客户端 mode 接线——None 沿用服务端配置，显式值覆盖。
            # replace 共享 guard/context 等嵌套字段引用（与共享 config 行为一致）。
            eff_config = config or AgentConfig()
            if req.mode is not None and req.mode != eff_config.mode:
                eff_config = replace(eff_config, mode=req.mode)
            # MINI-23：协作式取消上收为 Agent 本体能力（cancel_event 两个检查点：
            # 循环顶/工具执行前），CancellableLLM 包装层退役——语义不变，少一层壳
            agent = Agent(llm, registry, eff_config, tracers=[tracer],
                          cancel_event=cancelled, gate=gate)
            # MA-10：运行开始即占位——GET /runs/{id} 在运行中即可读到 status=running
            record_put(run_id, "running", [], None, task=req.task, mode=eff_config.mode)
            threading.Thread(target=worker, daemon=True, name=f"agent-{run_id}").start()
        except Exception as e:
            # MINI-2（评审4.0）：acquire 之后、worker 真正接管之前的任何失败
            # （Agent 构造 / 记录写入 / Thread.start 抛 RuntimeError 等）必须
            # 归还槽位并记 error 留痕——否则 release 只存在于 worker 的 finally，
            # 泄漏累计 max_concurrent_agents 次后 /agent/run 永久 429，只能重启
            # 进程。worker 未启动（start 失败即未运行），此处 release 无双重归还。
            agent_slots.release()
            record_put(run_id, "error", [], None, task=req.task, mode=eff_config.mode)
            raise HTTPException(
                status_code=500,
                detail=f"agent 运行启动失败（槽位已回收，run {run_id} 已记 error）: {e}",
            ) from e

        async def gen():
            try:
                yield f"event: run\ndata: {json.dumps({'run_id': run_id}, ensure_ascii=False)}\n\n"
                while True:
                    kind, obj = await aq.get()
                    if kind == "event":
                        yield f"data: {obj.to_json()}\n\n"
                    elif kind == "approval":
                        # MINI-28：审批请求帧——payload 自带 type=approval_request，
                        # 旧客户端按普通事件渲染，控制台据此挂批准/拒绝按钮
                        yield ("event: approval\ndata: "
                               + json.dumps(obj, ensure_ascii=False) + "\n\n")
                    elif kind == "__done__":
                        result = obj
                        yield (
                            "event: done\ndata: "
                            + json.dumps(
                                {"final": result.final, "run_id": run_id,
                                 "tokens_in": result.tokens_in,
                                 "tokens_out": result.tokens_out,
                                 "steps": result.steps,
                                 "stopped_reason": result.stopped_reason},
                                ensure_ascii=False,
                            )
                            + "\n\n"
                        )
                        break
                    else:   # __error__
                        yield (
                            "event: done\ndata: "
                            + json.dumps({"run_id": run_id, "error": str(obj)},
                                         ensure_ascii=False)
                            + "\n\n"
                        )
                        break
            finally:
                # 客户端断连（流被取消）或正常收尾都置协作式取消标志：
                # worker 在下一次 LLM 调用前止损，不再为已离开的客户端白烧 token
                cancelled.set()

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/runs/{run_id}/trace")
    def get_run_trace(run_id: str):
        """步级耗时归因（MINI-18）：LLM 慢还是工具慢还是压缩频繁，一眼看穿。

        归因三段来自 core 的步级 timings（perf_counter 实测，非事件时间戳推算
        ——Windows 上 time.time() 粒度 ~15ms，量不了单次调用）；timeline 是
        事件序列的截断视图（payload 限 120 字符，明细走 /runs/{id}）。
        """
        rec = record_get(run_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"运行记录不存在或已过期: {run_id}")
        tokens = rec["tokens"] or {}
        timings: list[dict] = tokens.get("timings") or []

        def _sum(key: str) -> float:
            return round(sum(t.get(key) or 0.0 for t in timings), 2)

        # MINI-29：步级 token 聚合——LLM 主调用 / 压缩摘要两笔账（与耗时归因同源）
        def _tsum(key: str) -> int:
            return sum((t.get("tokens") or {}).get(key) or 0 for t in timings)

        tokens_summary = {"llm_in": _tsum("llm_in"), "llm_out": _tsum("llm_out"),
                          "comp_in": _tsum("comp_in"), "comp_out": _tsum("comp_out")}

        llm_ms, tools_ms, compress_ms = _sum("llm_ms"), _sum("tools_ms"), _sum("compress_ms")
        total = round(llm_ms + tools_ms + compress_ms, 2)
        parts = {"llm": llm_ms, "tools": tools_ms, "compress": compress_ms}
        attribution = {
            "llm_ms": llm_ms, "tools_ms": tools_ms, "compress_ms": compress_ms,
            "total_ms": total,
            "llm_pct": round(llm_ms / total * 100, 1) if total else None,
            "tools_pct": round(tools_ms / total * 100, 1) if total else None,
            "compress_pct": round(compress_ms / total * 100, 1) if total else None,
            "bottleneck": max(parts, key=lambda k: parts[k]) if total else None,
        }
        timeline = [
            {"type": e.get("type"), "step": e.get("step"),
             "payload": (e.get("payload") or "")[:120], "ts": e.get("ts")}
            for e in rec["events"]
        ]
        return {
            "run_id": run_id, "status": rec["status"],
            "steps": tokens.get("steps"), "stopped_reason": tokens.get("stopped_reason"),
            "iterations": len(timings), "attribution": attribution,
            "tokens": tokens_summary,
            # MINI-43：子 Agent token 账目（无委派 run 如实缺席，不谎报 0）
            "sub_tokens": tokens.get("sub_tokens"),
            "timings": timings, "timeline": timeline,
        }

    @app.get("/runs")
    def list_runs(limit: int = 50):
        """历史运行列表（MINI-36，兑现模块 docstring 既有承诺）。

        合并语义：内存热条目按 LRU 序在前（最近写最先）+ 库内排除内存已有 id
        按 updated DESC。**绝不跨册排序**：内存 _ts 是 time.monotonic()（不可跨
        进程的相对时钟），库内 updated 是 time.time()（wall clock）——两者数值
        不可比。正确性论证：record_put 每笔都同时写两册，库内独有的行必然比全部
        热条目更旧（热侧被 TTL/FIFO 淘汰的行），故"热在前 + 库内排除重复"即
        正确的近因序，无需统一时钟。
        """
        limit = max(1, min(int(limit), 200))
        hot = records.list_rows()
        seen = {r["run_id"] for r in hot}
        merged = [{**r, "source": "memory", "updated": None} for r in hot]
        if archive is not None:
            for r in archive.list_rows(limit):
                if r["run_id"] not in seen:
                    merged.append({**r, "source": "archive"})
        merged = merged[:limit]
        # MINI-41：列表页 task 截断（元数据口径——长任务文本不在列表页全文展示）
        for r in merged:
            if r.get("task"):
                r["task"] = r["task"][:120]
        out = {"runs": merged, "count": len(merged), "limit": limit,
               "note": "热条目 LRU 序（monotonic，updated 缺席）；库内 updated DESC"
                       "（wall clock）；跨册时钟不可比，不排序合并"}
        if archive is not None:
            # FIFO 上限语义如实出现在响应：持久化 ≠ 无限留存
            out["archive_max_rows"] = record_archive_max_rows
        return out

    @app.get("/runs/{run_id}")
    def get_run(run_id: str):
        # MA-10：对不存在/已过期的 id 返回 404——恒 200+events:[] 是不可证伪的假契约。
        # MINI-15：内存（LRU+TTL）查不到时回 SQLite 档案层读取（重启后仍可查）。
        rec = record_get(run_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"运行记录不存在或已过期: {run_id}")
        out = {"run_id": run_id, "status": rec["status"], "events": rec["events"]}
        # MINI-41：任务上下文（task/生效 mode）随明细带出——"历史运行查得到"
        # 还要查得出"哪次跑的什么"；旧库旧行如实缺席
        if rec.get("task"):
            out["task"] = rec["task"]
        if rec.get("mode"):
            out["mode"] = rec["mode"]
        if rec["tokens"]:
            out.update(rec["tokens"])
        return out

    @app.get("/runs/{run_id}/approvals")
    def list_approvals(run_id: str):
        """当前未决审批快照（MINI-28）：运行不存在 404；无审批通道/无未决为空表。"""
        with hubs_lock:
            hub = hubs.get(run_id)
        pending = hub.pending() if hub is not None else []
        if hub is None and record_get(run_id) is None:
            raise HTTPException(status_code=404, detail=f"运行记录不存在或已过期: {run_id}")
        return {"run_id": run_id, "pending": pending}

    @app.post("/runs/{run_id}/approvals/{key}")
    def resolve_approval(run_id: str, key: str, decision: ApprovalDecision):
        """人工决议一条挂起的审批（MINI-28）。

        resolved=False = 迟到决议（条目已出表：运行结束/审批超时/已被决议），
        不报错如实返回——决议方据此知道自己的决定没有生效。
        """
        with hubs_lock:
            hub = hubs.get(run_id)
        if hub is None:
            raise HTTPException(status_code=404,
                                detail=f"运行无待审批通道或已结束: {run_id}")
        resolved = hub.resolve(key, decision.approved, decision.reason)
        return {"run_id": run_id, "key": key, "resolved": resolved,
                "approved": decision.approved}

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    return app
