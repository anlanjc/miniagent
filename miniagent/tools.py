"""工具注册器：@tool 装饰器 + 从类型注解自动生成 JSON Schema + 受控执行。

Function Calling 的地基：模型只看到 schema，执行权永远在宿主手里。
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import inspect
import json
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, get_args, get_origin, get_type_hints


class ToolError(Exception):
    """工具执行失败的统一异常（参数非法/执行出错/超时/未知工具）。"""


_PRIMITIVES: dict[type, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}

# Windows 盘符（C: / c:\ 相对形态如 C:x 也拦）
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def resolve_under(base: Path, path: str) -> Path:
    """把模型可控的 path 参数安全落进 base 目录（评审 2.0 MA-9）。

    拒绝（抛 ValueError）：绝对路径/盘符、任何含 ".." 段的路径、空串；
    其余按 base 拼接后 resolve，再断言仍在 base 内（防符号链接等逃逸）。
    所有以模型输出为 path 的写盘工具都应过这里——评测脚本的三处 write_file
    （run_real_batch / run_eval / 协议恢复测试夹具）是同一款守卫的接线点。
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"拒绝非法路径: {path!r}")
    p = Path(path)
    if p.is_absolute() or _DRIVE_RE.match(path):
        raise ValueError(f"拒绝绝对路径/盘符: {path!r}")
    if ".." in p.parts:
        raise ValueError(f"拒绝包含 '..' 的路径: {path!r}")
    root = base.resolve()
    resolved = (base / p).resolve()
    if not (resolved == root or resolved.is_relative_to(root)):
        raise ValueError(f"拒绝路径越界: {path!r} 落在 {root} 之外")
    return resolved


def _schema_for(hint: Any) -> dict:
    """单个类型注解 → JSON Schema 片段（支持 list[X]、dict、基础类型）。"""
    if hint in _PRIMITIVES:
        return {"type": _PRIMITIVES[hint]}
    origin = get_origin(hint)
    if origin in (list,):
        args = get_args(hint)
        return {"type": "array", "items": _schema_for(args[0]) if args else {}}
    if origin in (dict,):
        return {"type": "object"}
    return {"type": "string"}  # 未识别注解的保守回退


def _build_parameters(fn: Callable) -> dict:
    sig = inspect.signature(fn)
    properties: dict[str, dict] = {}
    required: list[str] = []
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
    for name, param in sig.parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        hint = hints.get(name, str)
        properties[name] = _schema_for(hint)
        if param.default is inspect.Parameter.empty:
            required.append(name)
        else:
            properties[name]["default"] = param.default
    return {"type": "object", "properties": properties, "required": required}


@dataclass
class Tool:
    """一个可被 Agent 调用的工具：元信息 + 原函数 + 自动 schema。"""
    name: str
    description: str
    fn: Callable
    parameters: dict = field(default_factory=dict)

    def openai_schema(self) -> dict:
        """OpenAI function calling 的 function 定义格式。"""
        return {"name": self.name, "description": self.description, "parameters": self.parameters}

    def invoke(self, arguments: dict, timeout: float = 30.0, max_result_chars: int = 4000) -> str:
        """受控执行：线程池超时 + 异常包装 + 结果截断。

        工具结果直接进上下文，必须限长——这就是 guard 的第一道闸。
        """
        try:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            # MINI-40：裸线程不继承 ContextVar——显式携带调用方上下文快照执行
            # 工具函数（委派转发缝 core._DELEGATION_SINK 等在工具内可读）。
            # 拷贝的是 submit 时的快照：超时被放弃的孤儿线程持有的也是这份快照
            # （不追踪调用方后续变化，语义与"放弃等待"一致）。
            ctx = contextvars.copy_context()
            future = pool.submit(ctx.run, partial(self.fn, **dict(arguments)))
            result = future.result(timeout=timeout)
        except ToolError:
            raise
        except concurrent.futures.TimeoutError as e:
            raise ToolError(f"工具 {self.name} 执行超时（>{timeout}s）") from e
        except TypeError as e:
            raise ToolError(f"工具 {self.name} 参数不合法: {e}") from e
        except Exception as e:
            raise ToolError(f"工具 {self.name} 执行失败: {type(e).__name__}: {e}") from e
        finally:
            # 不等待仍在跑的线程（线程无法强杀，只能放弃等待——已知限制）。
            # MINI-1 注记：超时后被放弃的线程会自然跑完（无协作式取消钩子），
            # 结果被丢弃、token 继续消耗——烧钱幅度由子 Agent 预算熔断兜底
            # （swarm budget_tokens）。父侧应经 AgentConfig.tool_timeouts 给
            # delegate 类长任务足够超时（swarm.delegate_tool_timeouts() 推荐
            # 300s），从源头减少孤儿产生；README「边界与已知限制」同步注记。
            pool.shutdown(wait=False, cancel_futures=True)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        if len(text) > max_result_chars:
            text = text[:max_result_chars] + f"\n…[结果已截断，原始长度 {len(text)} 字符]"
        return text


def tool(fn: Callable | None = None, *, name: str | None = None, description: str | None = None):
    """装饰器：把普通函数注册为 Tool。docstring 默认作为描述。"""
    def wrap(f: Callable) -> Tool:
        return Tool(
            name=name or f.__name__,
            description=description or inspect.getdoc(f) or "",
            fn=f,
            parameters=_build_parameters(f),
        )
    return wrap(fn) if fn else wrap


class ToolRegistry:
    """工具注册表：名字 → Tool。schema 输出与受控执行的唯一入口。"""

    def __init__(self, tools: list[Tool] | None = None):
        self._tools: dict[str, Tool] = {}
        for t in tools or []:
            self.register(t)

    def register(self, t: Tool) -> None:
        if t.name in self._tools:
            raise ToolError(f"工具重名: {t.name}")
        self._tools[t.name] = t

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise ToolError(f"未知工具: {name}，可用: {sorted(self._tools)}")
        return self._tools[name]

    def names(self) -> list[str]:
        return sorted(self._tools)

    def openai_schemas(self) -> list[dict]:
        return [t.openai_schema() for t in self._tools.values()]

    def render_prompt_menu(self) -> str:
        """react 模式用：把工具清单渲染进 system prompt 的文本菜单。"""
        lines = []
        for t in self._tools.values():
            props = ", ".join(t.parameters.get("properties", {})) or "无参数"
            lines.append(f"- {t.name}({props}): {t.description}")
        return "\n".join(lines)
