"""长期记忆工具：把 memomind（同工作区的记忆系统项目）接进 miniagent。

这是我自己的两个项目的集成：Agent 循环通过 remember/recall 两个工具获得
跨会话记忆——remember 走 memomind 的完整五层管线（抽取→决策→落库），
recall 走混合检索（词面+意图映射+图邻域）并渲染成注入块。

依赖方向刻意单向：miniagent → memomind（记忆系统保持对 Agent 框架零感知，
它自己可以被任何 host 使用）。memomind 不可用时优雅降级：工具工厂抛出带
安装指引的 MemoryDependencyError，Agent 其余功能完全不受影响。

评审修订（2026-10-28，见 docs/memory_adr.md §7）：
- store 按解析后 db_path 单例（SQLite 单写者：多实例并发写同一文件会锁库）
- 失败文案区分"缺 memomind 包"与"缺依赖"两种情况；sys.path 注入失败即回滚
- remember 返回人话摘要（不再暴露 UPDATE:supersede 等内部术语给模型）
- 默认 db 落 ~/.miniagent/memory.db（与安装布局解耦）
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Callable

from .tools import Tool, tool


class MemoryDependencyError(RuntimeError):
    """memomind 或其依赖不可用。"""


def _ensure_memomind_importable() -> None:
    """尝试导入 memomind；失败则把同工作区的 memomind/ 目录加入 sys.path 重试。

    评审 B1 修订：注入失败即回滚（不永久污染 sys.path）；两种失败给出
    不同的指引（缺包 vs 缺依赖）。
    """
    try:
        import memomind  # noqa: F401
        return
    except ImportError:
        pass
    candidate = Path(__file__).resolve().parents[2] / "memomind"
    if not candidate.exists():
        raise MemoryDependencyError(
            "找不到 memomind 包：本项目设计为与同工作区的 memomind/ 协同运行。"
            "若在独立环境使用，请先安装 memomind 包本身。")
    inserted = str(candidate)
    sys.path.insert(0, inserted)
    try:
        import memomind  # noqa: F401
    except ImportError as e:
        sys.path.remove(inserted)   # 回滚，不留失效路径
        raise MemoryDependencyError(
            "memomind 包已找到但其依赖缺失：请在当前环境安装 "
            "networkx（pip install -i https://pypi.org/simple/ networkx）。"
            f"原始错误：{e}") from e


_STORE_CACHE: dict[str, object] = {}
_STORE_LOCK = threading.Lock()


def _get_store(db_path: Path):
    """按解析后路径单例（评审 B2：SQLite 单写者——每进程每库一个 store）。"""
    from memomind.store import MemoryStore

    key = str(db_path.resolve())
    with _STORE_LOCK:
        if key not in _STORE_CACHE:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            _STORE_CACHE[key] = MemoryStore(key)
        return _STORE_CACHE[key]


def make_memory_tools(
    db_path: str | Path | None = None,
    session_id: str = "miniagent",
    clock: Callable[[], float] | None = None,
) -> list[Tool]:
    """构造 remember / recall 两个工具（全部确定性组件，测试与 demo 零网络）。"""
    _ensure_memomind_importable()

    from memomind.chat import MemoChat
    from memomind.extract import RuleExtractor
    from memomind.ops import RuleOpsDecider
    from memomind.retrieve import Retriever
    from memomind.store import MemoryStore  # noqa: F401  保证依赖完整后再取单例

    if db_path is None:
        default_dir = Path.home() / ".miniagent"
        db_path = default_dir / "memory.db"      # 评审 B4：与安装布局解耦
    store = _get_store(Path(db_path))
    chat = MemoChat(
        store,
        RuleExtractor(),
        ops_decider=RuleOpsDecider(),
        retriever=Retriever(store, clock=clock),
        clock=clock,
    )

    def _human_ops_summary(result) -> str:
        """评审 B3：把 ops_log 翻译成人话（内部术语不进模型上下文）。"""
        kind_map = {"ADD": "新增", "UPDATE": "更新", "DELETE": "删除", "NOOP": "确认已有"}
        parts = []
        for entry in result.ops_log:
            op = str(entry.get("op", "")).upper()
            target = str(entry.get("target_id", "") or entry.get("reason", "") or "")[:24]
            parts.append(f"{kind_map.get(op, op)}({target})")
        return "，".join(parts) if parts else "无变化"

    def remember(fact: str) -> str:
        """把关于用户的重要事实写入长期记忆（走抽取→决策→落库全链路）。"""
        result = chat.handle(session_id, fact)
        if not result.ops:
            return "没有从这句话里识别出可记录的新记忆（疑问句或闲聊不落库）。"
        return f"已写入长期记忆（{len(result.ops)} 条操作）：{_human_ops_summary(result)}"

    def recall(query: str) -> str:
        """按语义检索长期记忆，返回带来源与时效标注的记忆块。"""
        now = clock() if clock else None
        scored = chat.retriever.retrieve(query, now)
        block = chat.retriever.render_block(scored, now)
        return block if block else "（无相关长期记忆）"

    return [
        tool(remember, name="remember",
             description="把用户陈述的重要事实写入长期记忆（姓名/目标岗位/投递进展/偏好等）。"
                         "适合在用户自我介绍、表达偏好、汇报进展时调用。"),
        tool(recall, name="recall",
             description="按查询检索长期记忆，返回相关事实（含时效标注）。"
                         "回答'我的名字/目标岗位/投递进展/偏好'类问题前应先调用。"),
    ]
