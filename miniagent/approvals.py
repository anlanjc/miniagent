"""异步人工审批（human-in-the-loop 挂起-决议-恢复）：ApprovalHub。

对应 docs/approval_adr.md（MINI-27）。设计核心：**不改 ToolGate.check 的
二态签名，不改 Agent 主循环**——审批就是权限闸 confirmer 缝的一种异步实现：

- DANGEROUS 工具执行前 gate.check 调 confirmer → confirmer 即 ApprovalHub.confirm
  → 在执行线程内挂起等待（与 cancel_event 同款协作式语义：线程不可强杀，
  只保证"决议/超时/取消之前不执行工具"）；
- 决议来自任意线程调 resolve()（API 的 POST /runs/{id}/approvals/{key}、
  终端 y/n、测试线程）；三种出口：批准（confirm 返回 True）/ 人工拒绝 /
  超时或取消（confirm 返回拒绝理由 str）——str 出口让理由一路透传进
  ToolGate.check 的拒绝文案与审计，模型在下一轮看到具体拒绝原因后可改道；
- 审计全留痕：每次请求与决议进 log（key/tool/arguments/approved/reason/
  waited_ms），API 层把它并入 run 记录落册。

诚实边界（approval_adr.md 后果节展开）：
- 并行批中审批等待计入 ParallelToolConfig.timeout 的工具超时窗口——审批
  timeout 需小于工具超时，否则工具先超时（占位观察值回灌），审批条目随后
  自行超时关闭，迟到决议被 resolve 丢弃（返回 False）；
- 审批挂起占用执行线程：进程退出会等待挂起线程，生产环境应把审批超时设小；
- 进程重启后未决审批不复活：checkpoint 续跑会重放该步 LLM 调用，工具请求
  重新发起审批（副作用幂等性由工具语义负责）。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .tools import Tool


@dataclass
class ApprovalRequest:
    """一次待审批的工具调用请求（key 为 run 内序号，如 "a1"）。"""
    key: str
    tool: str
    arguments: dict[str, Any]
    ts: float = field(default_factory=time.time)
    # 决议同步原语：resolve() 置位，confirm() 在其上等待（repr 不进日志）
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    decided: bool = False
    approved: bool | None = None
    reason: str | None = None


class ApprovalHub:
    """per-run 审批中枢：confirmer 兼容入口（confirm）+ 决议入口（resolve）+ 审计（log）。

    confirm 在工具执行线程内阻塞等待，唤醒源优先级：决议 > 取消 > 超时。
    """

    POLL_SECONDS = 0.05   # 轮询步长：Windows Event.wait 双源唤醒的最简实现

    def __init__(
        self,
        timeout: float = 120.0,
        cancel_event: threading.Event | None = None,
        on_request: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.timeout = max(timeout, 0.01)
        self.cancel_event = cancel_event
        # on_request(payload)：挂起瞬间回调（API 层借此发 SSE approval 帧）；
        # payload 不含 run_id——hub 是 per-run 的，调用方闭包知道自己是谁
        self.on_request = on_request
        self._lock = threading.Lock()
        self._seq = 0
        self._index: dict[str, ApprovalRequest] = {}
        # 审计：请求与终态全留痕（含超时/取消这类无人决议的终态）
        self.log: list[dict[str, Any]] = []

    def confirm(self, tool: Tool, arguments: dict[str, Any]) -> "bool | str":
        """ToolGate.confirmer 兼容入口：True=放行；str=拒绝理由（透传进拒绝文案）。"""
        started = time.perf_counter()
        with self._lock:
            self._seq += 1
            req = ApprovalRequest(key=f"a{self._seq}", tool=tool.name,
                                  arguments=dict(arguments))
            self._index[req.key] = req
        if self.on_request is not None:
            self.on_request({"type": "approval_request", "key": req.key,
                             "tool": req.tool, "arguments": req.arguments,
                             "ts": req.ts})

        deadline = time.monotonic() + self.timeout
        approved = False
        reason = ""
        while True:
            if req.done.wait(self.POLL_SECONDS):
                approved = bool(req.approved)
                reason = req.reason or ("人工批准" if approved else "人工拒绝")
                break
            if self.cancel_event is not None and self.cancel_event.is_set():
                reason = "运行已取消，待审批自动拒绝"
                break
            if time.monotonic() >= deadline:
                reason = f"审批超时（{self.timeout:g}s），默认拒绝"
                break

        waited_ms = round((time.perf_counter() - started) * 1000, 2)
        with self._lock:
            # 出表即封闭：此后的 resolve 命中不了任何条目（迟到决议丢弃语义）
            self._index.pop(req.key, None)
            self.log.append({
                "key": req.key, "tool": req.tool, "arguments": req.arguments,
                "ts": req.ts, "approved": approved, "reason": reason,
                "waited_ms": waited_ms,
            })
        return True if approved else reason

    def resolve(self, key: str, approved: bool, reason: str = "") -> bool:
        """决议一条待审批请求。返回是否送达（未决条目才送达；未知 key/迟到决议 False）。"""
        with self._lock:
            req = self._index.get(key)
            if req is None:
                return False
            req.decided = True
            req.approved = approved
            req.reason = reason or ("人工批准" if approved else "人工拒绝")
            req.done.set()
            return True

    def pending(self) -> list[dict[str, Any]]:
        """当前未决请求快照（供 API 层 GET /runs/{id}/approvals 与测试探针）。"""
        with self._lock:
            return [{"key": r.key, "tool": r.tool, "arguments": dict(r.arguments),
                     "ts": r.ts} for r in self._index.values()]
