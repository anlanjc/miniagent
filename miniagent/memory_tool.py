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

并发修订（评审 2.0 MA-3）：单例锁只护 store 创建不护使用——并行工具路径（to_thread）
与 API 每请求一线程都会多线程共用同一 MemoryStore，list_active→decide→apply_ops 是
check-then-act，并发 remember 同义事实会重复落库。memomind 侧 MM-5 修复在单个
MemoChat 实例内有写锁，但每次 make_memory_tools 都新建 MemoChat（锁不跨实例，
跨实例并发仍竞态）——所以本模块按 **db_path 维护共享操作锁**（与 store 单例同
key 策略），串行化同库所有 remember/recall 的"快照判定+落库/读"临界区；
跨进程写锁竞争（busy_timeout 耗尽后的 OperationalError）转可读工具错误。
"""
from __future__ import annotations

import sqlite3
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
    # MINI-3（评审 4.0）：append 而非 insert(0)——memomind 仓库自带 tests/ 等与
    # 宿主同名的顶层目录，插到最前会在"收集期先探测、后收集的测试模块"里把
    # tests.conftest 等导入劫持到 memomind 仓库（单文件子集运行即炸收集）。
    # 追加到尾部：宿主 rootdir 的同名顶层包优先，import memomind 仍可解析。
    sys.path.append(inserted)
    try:
        import memomind  # noqa: F401
    except ImportError as e:
        sys.path.remove(inserted)   # 回滚，不留失效路径
        raise MemoryDependencyError(
            "memomind 包已找到但其依赖缺失：请在当前环境安装 "
            "networkx（pip install -i https://pypi.org/simple/ networkx）。"
            f"原始错误：{e}") from e


def memomind_available() -> bool:
    """MINI-3（评审 4.0）：memomind 是否可用——记忆集成测试 skip 守卫的依据。

    主方案是 CI 拉取姊妹仓（ci.yml checkout memomind 到 parents[2]/memomind），
    11 项集成测试在 CI 真跑；守卫兜底：独立环境/干净 checkout 缺姊妹仓时，
    test_memory_tool.py 整模块跳过而非误红（badge 与 CI 实际状态口径一致）。
    """
    try:
        _ensure_memomind_importable()
        return True
    except MemoryDependencyError:
        return False


_STORE_CACHE: dict[str, object] = {}
_OPS_LOCKS: dict[str, threading.Lock] = {}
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


def _get_ops_lock(db_path: Path) -> threading.Lock:
    """按解析后路径取共享操作锁（评审 2.0 MA-3）。

    锁必须与 store 单例同 key：make_memory_tools 每次调用都新建 MemoChat，
    memomind 的实例级写锁不跨实例——两个工具实例并发操作同一库时，
    check-then-act（list_active 快照→决策→落库）仍会重复落库。
    """
    key = str(db_path.resolve())
    with _STORE_LOCK:
        lock = _OPS_LOCKS.get(key)
        if lock is None:
            lock = _OPS_LOCKS[key] = threading.Lock()
        return lock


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
    db_path = Path(db_path)
    store = _get_store(db_path)
    # MA-3：与 store 单例同 key 的共享操作锁——跨 make_memory_tools 实例也互斥
    _ops_lock = _get_ops_lock(db_path)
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

    # MA-3：进程内按库串行化"快照判定→落库"——remember 的 check-then-act
    # （list_active 快照 → 决策 → apply_ops）与 recall 的读都必须与对方的写互斥，
    # 否则并发 remember 同义事实两边都判 ADD → 同一事实落两行。
    # 锁粒度=单次工具调用（SQLite 操作短暂持锁）；锁本体按 db_path 共享（跨实例互斥）。
    def remember(fact: str) -> str:
        """把关于用户的重要事实写入长期记忆（走抽取→决策→落库全链路）。"""
        try:
            with _ops_lock:
                result = chat.handle(session_id, fact)
        except sqlite3.OperationalError as e:
            # 跨进程写锁竞争（本进程已被 _ops_lock 串行化；多进程由
            # store 的 busy_timeout 兜 5s，仍冲突则如实上报而非裸栈）
            return f"[记忆库忙] SQLite 写锁冲突，请稍后重试（{e}）"
        if not result.ops:
            return "没有从这句话里识别出可记录的新记忆（疑问句或闲聊不落库）。"
        return f"已写入长期记忆（{len(result.ops)} 条操作）：{_human_ops_summary(result)}"

    def recall(query: str) -> str:
        """按语义检索长期记忆，返回带来源与时效标注的记忆块。"""
        try:
            with _ops_lock:
                now = clock() if clock else None
                scored = chat.retriever.retrieve(query, now)
                block = chat.retriever.render_block(scored, now)
        except sqlite3.OperationalError as e:
            return f"[记忆库忙] SQLite 读冲突，请稍后重试（{e}）"
        return block if block else "（无相关长期记忆）"

    return [
        tool(remember, name="remember",
             description="把用户陈述的重要事实写入长期记忆（姓名/目标岗位/投递进展/偏好等）。"
                         "适合在用户自我介绍、表达偏好、汇报进展时调用。"),
        tool(recall, name="recall",
             description="按查询检索长期记忆，返回相关事实（含时效标注）。"
                         "回答'我的名字/目标岗位/投递进展/偏好'类问题前应先调用。"),
    ]
