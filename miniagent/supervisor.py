"""Supervisor 多 Agent 拓扑：中心路由 + 能力化 worker + 聚合预算。

与 swarm.py 的关系：swarm 是"父 Agent 手动委派子任务"（工具视角），
supervisor 是"运行时按能力自动路由"（编排视角）——路由决策不进模型上下文，
在宿主代码里（权限闸同款哲学：护栏在模型控制之外）。

路由两档：
- rule：worker 声明 keywords，命中即路由（确定性，测试/演示用）
- llm：真模型按 worker 描述选人（接口就位，名字不合法抛 RoutingError）

MINI-33（权限闸覆盖面审计）：SupervisorRuntime(gate=...)——worker 的 Agent 执行
工具前过与宿主同一个权限闸。默认构建路径直接传入；工厂产物在**不覆盖工厂显式
gate 的前提下**补挂（agent.gate = agent.gate or self.gate：工厂自带定制闸的语义
不被运行时偷换，缺闸的才继承）。gate=None（缺省）零行为变化。
"""
from __future__ import annotations

import concurrent.futures
import threading
from dataclasses import dataclass
from typing import Any, Callable

from .core import Agent, AgentConfig, AgentEvent, AgentResult
from .llm import LLMProvider, estimate_tokens
from .tools import ToolRegistry


class RoutingError(RuntimeError):
    """路由失败：关键词无命中，或路由模型返回了未知 worker。"""


@dataclass
class Worker:
    """一个有名字、有能力描述、独立预算与工具集的 worker。"""
    name: str
    description: str
    keywords: tuple[str, ...] = ()            # rule 路由用
    agent_factory: Callable[[], Agent] | None = None   # 缺省用默认 Agent 构建
    budget_tokens: int = 1200                 # 单 worker 软预算（事件负载口径）
    max_steps: int = 6


class SupervisorRuntime:
    """supervisor 运行时：route → delegate → aggregate。

    聚合预算：以锁内累加后的聚合实耗与 total_budget 比较，超限的结果标记
    over_budget + 部分结果（事后记账判定，不阻断已开始的执行）——
    "多 Agent 并发怎么控成本"的答案。

    并发安全（评审 2.0 MA-2）：锁只护聚合账目——路由与 worker 执行全程在锁外
    真并发；账目的"读快照 / 累加 / 判定"在锁内完成，公开 run() 被多线程直接
    调用时 spent 读改写不丢更新。
    """

    def __init__(
        self,
        llm: LLMProvider,
        workers: list[Worker],
        registries: dict[str, ToolRegistry] | None = None,
        total_budget_tokens: int = 4000,
        routing: str = "rule",
        gate=None,
    ):
        if not workers:
            raise ValueError("至少需要一个 worker")
        self.llm = llm
        self.workers = {w.name: w for w in workers}
        self.registries = registries or {}
        self.total_budget = total_budget_tokens
        self.routing = routing
        # MINI-33：worker Agent 共享的权限闸（与宿主 Agent 同一对象 = 同一审计表/
        # 同一 confirmer；None = 不挂闸，与历史行为一致）
        self.gate = gate
        self.spent: dict[str, int] = {w.name: 0 for w in workers}
        self._budget_lock = threading.Lock()

    # ---- 路由 ---- #

    def route(self, task: str) -> Worker:
        if self.routing == "llm":
            return self._route_llm(task)
        return self._route_rule(task)

    def _route_rule(self, task: str) -> Worker:
        scored = []
        for w in self.workers.values():
            hits = sum(1 for k in w.keywords if k in task)
            if hits:
                scored.append((hits, w.name, w))
        if not scored:
            raise RoutingError(
                f"没有 worker 的能力关键词命中任务 {task!r}，"
                f"可用: {[(w.name, w.keywords) for w in self.workers.values()]}")
        scored.sort(key=lambda x: (-x[0], x[1]))
        return scored[0][2]

    def _route_llm(self, task: str) -> Worker:
        menu = "\n".join(f"- {w.name}: {w.description}" for w in self.workers.values())
        resp = self.llm.complete([
            {"role": "system", "content": "你是任务路由器。只输出一个 worker 名字，不要输出别的。"},
            {"role": "user", "content": f"可用 worker：\n{menu}\n\n任务：{task}"},
        ])
        name = (resp.content or "").strip()
        if name not in self.workers:
            raise RoutingError(f"路由器返回了未知 worker：{name!r}")
        return self.workers[name]

    # ---- 执行 ---- #

    def run(self, task: str) -> dict[str, Any]:
        """路由并执行，返回聚合结果（worker 名/摘要/实耗/是否超总预算/事件数）。

        MA-2：路由与执行全程无锁（真并发）；只有两段账目操作在锁内——
        入口的 spent 快照与结束后的累加+聚合判定。
        """
        worker = self.route(task)

        reg = self.registries.get(worker.name, ToolRegistry([]))
        agent = (worker.agent_factory() if worker.agent_factory
                 else Agent(self.llm, reg, AgentConfig(mode="react"), gate=self.gate))
        agent.config.guard.max_steps = worker.max_steps
        agent.config.context.max_tokens = worker.budget_tokens
        # MINI-33：工厂产物补挂运行时闸——`or` 不覆盖工厂显式自带的 gate（定制闸
        # 的语义不被运行时偷换），只给缺闸的继承；运行时不新建闸（见模块 docstring）
        if self.gate is not None:
            agent.gate = agent.gate or self.gate

        spent = {"tokens": 0}

        def tracer(event: AgentEvent, messages):
            spent["tokens"] += estimate_tokens(event.payload)

        agent.tracers.append(tracer)
        result: AgentResult = agent.run(task)
        with self._budget_lock:
            self.spent[worker.name] += spent["tokens"]
            spent_total = sum(self.spent.values())
        # 聚合判定以累加后的实际总额为准（并发派发下包含其他任务的真实开销）
        over = spent_total > self.total_budget

        final = result.final or (
            f"[子任务未完成] 状态 {result.stopped_reason}，已推进 {result.steps} 步")
        if over:
            final = f"[聚合预算耗尽，结果为部分结果] {final}"

        return {
            "worker": worker.name,
            "final": final,
            "tokens": spent["tokens"],
            "spent_total": spent_total,
            "over_budget": over,
            "events": len(result.events),
            "stopped_reason": result.stopped_reason,
        }

    # ---- 并发派发（A11；MA-2 修复：执行真并发，锁只护账目）----

    def run_many(self, tasks: list[str], max_parallel: int = 4) -> list[dict[str, Any]]:
        """多任务并发派发（线程池）——每个任务独立路由/独立 worker/共享聚合预算。

        线程安全前提：各 worker 的 agent_factory 必须返回**独立实例**（自带独立
        MockLLM/连接），共享可变状态的 factory 不适合并发。路由与执行真并发，
        聚合账目的读改写在锁内串行化，超总预算的任务产出部分结果标记。
        结果按入参顺序返回，单任务失败不拖垮整批（dispatch_error 归因）。

        MINI-33：共享 gate 时各 worker 的权限审计都追加进**同一张 audit 表**——
        GIL 下 list.append 原子、记录不丢，但条目顺序跨线程交错、无法按任务归属
        归组（审计总账口径，非按任务分账）；需要按任务分账时给每个 worker 独立
        配闸。审批同理：共享 confirmer/hub 的 pending 请求在父侧端点统一决议。
        """
        if not tasks:
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_parallel, len(tasks))) as pool:
            futures = {pool.submit(self.run, t): t for t in tasks}
            by_task: dict[str, dict[str, Any]] = {}
            for fut in concurrent.futures.as_completed(futures):
                task = futures[fut]
                try:
                    result = fut.result()
                except Exception as e:      # noqa: BLE001 - 单任务失败不拖垮整批
                    result = {"final": f"[派发失败] {type(e).__name__}: {e}", "worker": None,
                              "tokens": 0, "over_budget": False, "events": 0,
                              "stopped_reason": "dispatch_error"}
                result["task"] = task
                by_task[task] = result
        return [by_task[t] for t in tasks]
