"""并行工具执行：asyncio.gather + 信号量限并发 + 单工具超时不拖垮整批。

设计（详见 docs/adr.md ADR-8）：
- 入口 :func:`execute_tools_async`：一批 ToolCallReq 并发执行，结果按请求顺序返回；
- 信号量限制同时在途的工具数（防打爆下游）；
- 每个工具独立超时（asyncio.wait_for 包 to_thread）：慢工具被放弃（线程按 ADR-4
  语义继续跑到自然结束），观察值置为超时占位，其余工具结果不受影响；
- 工具本身仍是同步函数（ToolRegistry.invoke 的线程池超时/结果限长照常生效）——
  本模块只解决"批内并发"，不改变单个工具的执行语义。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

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

    async def one(req: ToolCallReq) -> ToolOutcome:
        async with sem:
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(invoke, req), timeout=config.timeout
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

    return list(await asyncio.gather(*(one(r) for r in reqs)))
