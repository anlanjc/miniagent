"""工具权限分级：只读 / 写入 / 危险 三级 + 危险工具人工确认（human-in-the-loop）。

设计原则（对应面试题"Agent 权限与安全体系怎么设计"）：
1. 权限判定在**宿主代码**里，不在 prompt 里——模型看到的工具菜单按权限裁剪，
   但判定的最终依据是这里的规则，模型无法用话术绕过（护栏在模型控制之外）。
2. 写入类默认放行但记录审计事件；危险类（删除/外发/支付级）**默认拒绝**，
   除非调用方提供 confirmer 回调且回调返回 True——这就是 human-in-the-loop 的挂起点。
   MINI-27：confirmer 出口扩为 bool | str——True 放行；False 走通用拒绝文案；
   str 作为具体拒绝理由透传进审计与 permission_denied 事件（ApprovalHub
   的挂起-决议-恢复即建在此缝上，见 approvals.py）。
3. 每个判定都产生审计记录（granted/denied + 理由），可回放。
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Callable

from .tools import Tool, ToolRegistry


class Permission(enum.Enum):
    READ = "read"          # 只读：查询/检索类，默认放行
    WRITE = "write"        # 写入：落库/改文件，放行但审计
    DANGEROUS = "dangerous"  # 危险：删除/外发/资金类，默认拒绝，需人工确认


DEFAULT_CLASSIFICATION: dict[str, Permission] = {}


@dataclass
class DynamicRule:
    """动态判级规则：按"工具+参数"升级权限级别（permissions_adr §扩展的实现）。

    matcher 返回 Permission（命中，判级生效）或 None（未命中，继续下一条）。
    典型用途：write_file 的 path 落在生产/部署目录 → WRITE 升级 DANGEROUS。
    level 供 param_contains_rule 这类构造器携带语义（matcher 闭包亦可自带）。
    """
    name: str
    matcher: Callable[[Tool, dict[str, Any]], "Permission | None"]
    description: str = ""
    level: "Permission | None" = None


@dataclass
class PermissionConfig:
    default: Permission = Permission.READ                     # 未声明工具的默认级别
    classifications: dict[str, Permission] = field(default_factory=dict)
    require_confirmation: bool = True                         # 危险工具是否必须人工确认
    dynamic_rules: tuple[DynamicRule, ...] = ()               # 顺序敏感：先命中先生效


class ToolGate:
    """权限闸：Agent 执行每个工具前过这里。"""

    def __init__(
        self,
        config: PermissionConfig | None = None,
        confirmer: Callable[[Tool, dict[str, Any]], "bool | str"] | None = None,
        audit: list[dict[str, Any]] | None = None,
    ):
        self.config = config or PermissionConfig()
        self.confirmer = confirmer
        self.audit = audit if audit is not None else []

    def classify(self, tool: Tool, arguments: dict[str, Any] | None = None) -> Permission:
        # 动态规则优先（顺序敏感）：按"工具+参数"判级；未命中走静态表
        for rule in self.config.dynamic_rules:
            level = rule.matcher(tool, arguments or {})
            if level is not None:
                return level
        return self.config.classifications.get(tool.name, self.config.default)

    def visible_tools(self, registry: ToolRegistry) -> list[Tool]:
        """危险工具在 require_confirmation 且无人工确认通道时，对模型隐藏。"""
        out = []
        for name in registry.names():
            t = registry.get(name)
            if (self.classify(t) is Permission.DANGEROUS
                    and self.config.require_confirmation and self.confirmer is None):
                continue
            out.append(t)
        return out

    def check(self, tool: Tool, arguments: dict[str, Any]) -> tuple[bool, str, Permission]:
        """返回 (是否放行, 理由, 级别)，并写审计。"""
        level = self.classify(tool, arguments)
        if level is Permission.DANGEROUS:
            if self.config.require_confirmation:
                if self.confirmer is None:
                    self._audit(tool, arguments, level, False, "危险工具且无人工确认通道")
                    return False, "危险工具且未接入人工确认通道，已拒绝", level
                # MINI-27：verdict 三出口——True 放行 / str 拒绝理由透传 /
                # False 兜底通用文案（旧语义逐字保留，存量 confirmer 零感知）
                verdict = self.confirmer(tool, arguments)
                if verdict is True:
                    pass
                elif isinstance(verdict, str) and verdict:
                    self._audit(tool, arguments, level, False, verdict)
                    return False, verdict, level
                else:
                    self._audit(tool, arguments, level, False, "人工确认拒绝")
                    return False, "人工确认未通过，已拒绝", level
            self._audit(tool, arguments, level, True, "人工确认通过" if self.confirmer else "未启用确认")
            return True, "confirmed", level
        self._audit(tool, arguments, level, True, "自动放行")
        return True, "auto", level

    def _audit(self, tool: Tool, arguments: dict[str, Any], level: Permission,
               granted: bool, reason: str) -> None:
        self.audit.append({
            "tool": tool.name, "level": level.value,
            "granted": granted, "reason": reason,
            "arguments": dict(arguments),
        })


def param_contains_rule(name: str, param: str, needles: tuple[str, ...],
                        level: Permission, description: str = "") -> DynamicRule:
    """内置规则构造器：参数值包含任一关键词（大小写不敏感）→ 升级到指定级别。"""
    def matcher(tool: Tool, arguments: dict[str, Any]) -> "Permission | None":
        value = str(arguments.get(param, ""))
        lowered = value.lower()
        if any(needle.lower() in lowered for needle in needles):
            return level
        return None
    return DynamicRule(name=name, matcher=matcher, level=level,
                       description=description or f"{param} 含 {needles} → {level.value}")
