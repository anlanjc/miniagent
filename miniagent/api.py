"""FastAPI 服务：SSE 流式跑 Agent + 运行记录查询。

POST /agent/run  → SSE 逐事件推送（真流式：Agent 在后台线程跑，
                   tracer 把事件推入队列，生成器边收边推——首事件
                   在 Agent 结束前即可到达客户端）。
GET  /runs/{id}  → 该次运行的完整事件与 token 账目。
"""
from __future__ import annotations

import json
import queue
import threading
from typing import Any
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .core import Agent, AgentConfig, AgentEvent
from .llm import LLMProvider
from .tools import ToolRegistry

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class RunRequest(BaseModel):
    task: str
    mode: str = "react"


def create_app(llm: LLMProvider, registry: ToolRegistry, config: AgentConfig | None = None) -> FastAPI:
    app = FastAPI(title="miniagent")
    runs: dict[str, list[dict]] = {}
    tokens: dict[str, dict] = {}

    @app.post("/agent/run")
    def run_agent(req: RunRequest):
        run_id = uuid.uuid4().hex[:12]
        events: list[AgentEvent] = []
        q: "queue.Queue[tuple[str, Any]]" = queue.Queue()

        def tracer(event: AgentEvent, messages):
            events.append(event)
            q.put(("event", event))          # 真流式：事件发生即入队

        agent = Agent(llm, registry, config, tracers=[tracer])

        holder: dict[str, Any] = {}

        def worker():
            try:
                result = agent.run(req.task, run_id=run_id)
                holder["result"] = result
                q.put(("__done__", result))
            except Exception as e:  # noqa: BLE001 - 后台线程错误转 error 帧不崩连接
                q.put(("__error__", e))

        threading.Thread(target=worker, daemon=True, name=f"agent-{run_id}").start()

        def gen():
            yield f"event: run\ndata: {json.dumps({'run_id': run_id}, ensure_ascii=False)}\n\n"
            while True:
                kind, obj = q.get()
                if kind == "event":
                    yield f"data: {obj.to_json()}\n\n"
                elif kind == "__done__":
                    result = obj
                    runs[run_id] = [json.loads(e.to_json()) for e in result.events]
                    tokens[run_id] = {
                        "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                        "steps": result.steps, "stopped_reason": result.stopped_reason,
                    }
                    yield (
                        "event: done\ndata: "
                        + json.dumps(
                            {"final": result.final, "run_id": run_id, **tokens[run_id]},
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

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/runs/{run_id}")
    def get_run(run_id: str):
        return {"run_id": run_id, "events": runs.get(run_id, []), **tokens.get(run_id, {})}

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    return app
