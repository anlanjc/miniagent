"""FastAPI 服务：SSE 流式跑 Agent + 运行记录查询。

POST /agent/run  → SSE 逐事件推送（真流式：Agent 在后台线程跑，tracer 把事件经
                   loop.call_soon_threadsafe 推入 asyncio.Queue，**async 生成器**
                   边收边推——首事件在 Agent 结束前即可到达客户端）。
GET  /runs/{id}  → 该次运行的完整事件与 token 账目（含 status: running/completed/
                   error；不存在或已过期的 id 返回 404——评审 2.0 MA-10：
                   记账从 gen 移到 worker，错误与断连运行的记录不再丢失）。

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
import threading
import time
from dataclasses import replace
from typing import Any, Literal
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .core import Agent, AgentConfig, AgentEvent
from .llm import LLMError, LLMProvider
from .tools import ToolRegistry

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class RunRequest(BaseModel):
    task: str
    # MINI-10（评审4.0）：mode 端到端契约——此前声明后整个 api.py 从不读取，客户端
    # 传 mode 静默被忽略。None=沿用服务端配置（缺省不劫持 fc 服务端）；显式
    # react/fc 覆盖服务端配置；白名单外 pydantic 直接 422。
    mode: Literal["react", "fc"] | None = None


class RunRecordStore:
    """运行记录册：LRU 上限 + TTL 淘汰（评审 2.0 MA-4）。

    旧实现是 runs/tokens 两个普通 dict，永不淘汰——长跑进程内存随运行数无界增长。
    worker 线程写、事件循环线程读，全部操作在锁内。
    """

    def __init__(self, max_entries: int = 128, ttl_seconds: float = 1800.0):
        self._max = max(1, max_entries)
        self._ttl = max(ttl_seconds, 0.001)
        self._lock = threading.Lock()
        self._data: "collections.OrderedDict[str, dict]" = collections.OrderedDict()

    def put(self, run_id: str, status: str, events: list, tokens: dict | None) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[run_id] = {
                "status": status, "events": events, "tokens": tokens, "_ts": now,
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
            return {"status": rec["status"], "events": rec["events"], "tokens": rec["tokens"]}


def create_app(
    llm: LLMProvider,
    registry: ToolRegistry,
    config: AgentConfig | None = None,
    max_concurrent_agents: int = 8,
    record_max_entries: int = 128,
    record_ttl_seconds: float = 1800.0,
) -> FastAPI:
    app = FastAPI(title="miniagent")
    records = RunRecordStore(record_max_entries, record_ttl_seconds)
    agent_slots = threading.Semaphore(max(1, max_concurrent_agents))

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

        class CancellableLLM:
            """MA-4 协作式取消：客户端断连后，下一次 LLM 调用前止损。

            线程不可强杀（ADR-4 语义），在飞的调用自然跑完；取消以 LLMError
            呈现，agent 循环按既有错误路径收尾（error 事件 + stopped_reason）。
            """

            def complete(self, messages, tools=None):
                if cancelled.is_set():
                    raise LLMError("客户端已断开，本次运行协作式取消")
                return llm.complete(messages, tools)

            def stream(self, messages):
                return llm.stream(messages)

        def tracer(event: AgentEvent, messages):
            events.append(event)
            _post("event", event)          # 真流式：事件发生即入队

        def _post(kind: str, obj: Any) -> None:
            try:
                loop.call_soon_threadsafe(aq.put_nowait, (kind, obj))
            except RuntimeError:
                pass   # 事件循环已关（客户端与 portal 都没了）：worker 照常收尾

        def worker():
            try:
                result = agent.run(req.task, run_id=run_id)
                # MA-10：记账在 worker 完成/异常时统一写——客户端断连（gen 不再被
                # 消费）不再导致成功运行或崩溃运行的记录永久丢失
                records.put(
                    run_id, "completed",
                    [json.loads(e.to_json()) for e in result.events],
                    {"tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                     "steps": result.steps, "stopped_reason": result.stopped_reason},
                )
                _post("__done__", result)
            except Exception as e:  # noqa: BLE001 - 后台线程错误转 error 帧不崩连接
                records.put(run_id, "error",
                            [json.loads(e.to_json()) for e in events], None)
                _post("__error__", e)
            finally:
                agent_slots.release()

        try:
            # MINI-10（评审4.0）：客户端 mode 接线——None 沿用服务端配置，显式值覆盖。
            # replace 共享 guard/context 等嵌套字段引用（与共享 config 行为一致）。
            eff_config = config or AgentConfig()
            if req.mode is not None and req.mode != eff_config.mode:
                eff_config = replace(eff_config, mode=req.mode)
            agent = Agent(CancellableLLM(), registry, eff_config, tracers=[tracer])
            # MA-10：运行开始即占位——GET /runs/{id} 在运行中即可读到 status=running
            records.put(run_id, "running", [], None)
            threading.Thread(target=worker, daemon=True, name=f"agent-{run_id}").start()
        except Exception as e:
            # MINI-2（评审4.0）：acquire 之后、worker 真正接管之前的任何失败
            # （Agent 构造 / 记录写入 / Thread.start 抛 RuntimeError 等）必须
            # 归还槽位并记 error 留痕——否则 release 只存在于 worker 的 finally，
            # 泄漏累计 max_concurrent_agents 次后 /agent/run 永久 429，只能重启
            # 进程。worker 未启动（start 失败即未运行），此处 release 无双重归还。
            agent_slots.release()
            records.put(run_id, "error", [], None)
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

    @app.get("/runs/{run_id}")
    def get_run(run_id: str):
        # MA-10：对不存在/已过期的 id 返回 404——恒 200+events:[] 是不可证伪的假契约
        rec = records.get(run_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"运行记录不存在或已过期: {run_id}")
        out = {"run_id": run_id, "status": rec["status"], "events": rec["events"]}
        if rec["tokens"]:
            out.update(rec["tokens"])
        return out

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    return app
