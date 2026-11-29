"""并行工具执行：asyncio.gather + 信号量限并发 + 单工具超时不拖垮整批。

设计（详见 docs/adr.md ADR-8）：
- 入口 :func:`execute_tools_async`：一批 ToolCallReq 并发执行，结果按请求顺序返回；
- 信号量限制同时在途的工具数（防打爆下游）；
- 每个工具独立超时（asyncio.wait_for 包 run_in_executor）：慢工具被放弃
  （线程按 ADR-4 语义继续跑到自然结束），观察值置为超时占位，其余工具结果不受影响；
- 工具本身仍是同步函数（ToolRegistry.invoke 的线程池超时/结果限长照常生效）——
  本模块只解决"批内并发"，不改变单个工具的执行语义。

超时墙钟（评审 2.0 MA-1）：批使用**专用线程池**并在收尾 shutdown(wait=False)——
被弃线程不进 asyncio 默认执行器，asyncio.run 收尾 shutdown_default_executor
不会被忙线程 join 拖住；配合 core._invoke_tool 把 config.timeout 透传给内层
tool.invoke（被困线程的内层超时同样到点），超时后整批在墙钟上即时返回。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
from dataclasses import dataclass, field
from functools import partial

from .llm import ToolCallReq

__all__ = ["ParallelToolConfig", "ToolOutcome", "execute_tools_async"]


@dataclass
class ParallelToolConfig:
    """并行执行一批工具请求的参数（AgentConfig.parallel_tools；None=保持串行）。"""

    max_concurrency: int = 4     # 信号量：同时在途工具数上限
    timeout: float = 30.0        # 单工具超时（秒）：超时不拖垮同批其他工具


@dataclass
class ToolOutcome:
    """一次工具执行的结果（与请求一一对应，顺序保持）。"""

    name: str
    arguments: dict = field(default_factory=dict)
    observation: str = ""
    event_type: str = "observation"   # observation / permission_denied（权限闸的独立留痕）
    timed_out: bool = False
    error: str | None = None


async def execute_tools_async(
    reqs: list[ToolCallReq],
    invoke,  # Callable[[ToolCallReq], str | tuple[str, str]]：同步工具调用；
             # 返回 (观察值, 事件类型) 或仅观察值字符串（两种都兼容）
    config: ParallelToolConfig,
) -> list[ToolOutcome]:
    """并发执行一批工具请求。

    - gather 汇聚，每个任务自带异常/超时兜底——任何单工具失败都不会取消同批其他任务；
    - 信号量控制并发度；
    - 结果列表与 reqs 顺序严格一致（消息回灌依赖顺序正确）。
    """
    sem = asyncio.Semaphore(max(1, config.max_concurrency))
    loop = asyncio.get_running_loop()
    # MA-1：批次专用线程池（不用 asyncio 默认执行器）——wait_for 超时放弃的线程
    # 留在这里，asyncio.run 收尾的 shutdown_default_executor 不再 join 忙线程。
    # MINI-6（评审4.0）：worker 数封顶 min(len(reqs), max_concurrency)——信号量
    # 在 run_in_executor 提交前拦截，同时在途任务数 ≤ max_concurrency，超过它的
    # 线程只会排队空转；旧实现 max_workers=len(reqs) 随批大小线性建线程（一条
    # fc 响应携带任意多 tool_calls 时线程数无界）。
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, min(len(reqs), config.max_concurrency)),
        thread_name_prefix="miniagent-parallel",
    )

    async def one(req: ToolCallReq) -> ToolOutcome:
        async with sem:
            try:
                # MINI-40：run_in_executor 不拷贝上下文（asyncio.to_thread 才拷）——
                # 显式 copy_context().run 把父线程的 ContextVar（委派转发缝
                # core._DELEGATION_SINK）带进池线程，并行批内的子 Agent 事件
                # 同样可转发；拷贝的是进入批时的快照，语义与串行窗口一致
                ctx = contextvars.copy_context()
                result = await asyncio.wait_for(
                    loop.run_in_executor(pool, partial(ctx.run, invoke, req)),
                    timeout=config.timeout,
                )
                if isinstance(result, tuple):
                    observation, etype = result
                else:
                    observation, etype = result, "observation"
                return ToolOutcome(req.name, req.arguments, observation, etype)
            except asyncio.TimeoutError:
                return ToolOutcome(
                    req.name, req.arguments,
                    f"[工具超时] {req.name} 执行超时（>{config.timeout}s），本批其他工具不受影响",
                    timed_out=True,
                )
            except Exception as exc:  # noqa: BLE001 - 单工具异常降级为观察值
                return ToolOutcome(req.name, req.arguments, f"[工具错误] {exc}", error=str(exc))

    try:
        return list(await asyncio.gather(*(one(r) for r in reqs)))
    finally:
        # 不等待仍在跑的线程（线程无法强杀，只能放弃等待——ADR-4 同款已知限制），
        # 并取消还在排队的任务。被困线程的实际寿命由内层 invoke 的超时兜底
        # （core._invoke_tool 已透传 config.timeout）；解释器退出时由
        # concurrent.futures 的 atexit 钩子统一收尾。
        pool.shutdown(wait=False, cancel_futures=True)
