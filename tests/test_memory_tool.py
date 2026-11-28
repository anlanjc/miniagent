"""记忆层集成测试：跨项目（miniagent × memomind）的 remember/recall 全链路。"""
import sys

import pytest

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry
from miniagent.memory_tool import MemoryDependencyError, make_memory_tools, memomind_available
from tests.conftest import react_final, react_step

# MINI-3（评审 4.0）兜底守卫：干净 checkout / 独立环境缺 memomind 姊妹仓时，
# 整模块跳过而非 11 连红。主方案是 ci.yml 自动 checkout memomind 到
# parents[2]/memomind，CI 上这 11 项集成测试真跑。
if not memomind_available():
    pytest.skip(
        "memomind 依赖缺失：记忆集成测试需同工作区 memomind/ 姊妹仓"
        "（CI 由 ci.yml 自动拉取；独立环境请安装 memomind 或跳过）——MINI-3 守卫",
        allow_module_level=True,
    )


@pytest.fixture
def mem_tools(tmp_path):
    return make_memory_tools(db_path=tmp_path / "mem.db", session_id="s1")


def test_remember_persists_facts(mem_tools):
    out = mem_tools[0].fn("我叫李雷，我主要投后端开发")
    assert "已写入" in out


def test_recall_hits_by_intent(mem_tools):
    mem_tools[0].fn("我叫李雷")
    out = mem_tools[1].fn("我叫什么名字？")
    assert "李雷" in out


def test_cross_session_recall(tmp_path):
    """换会话、换工具实例，长期记忆仍然共享（与聊天窗口的本质区别）。"""
    t1 = make_memory_tools(db_path=tmp_path / "mem.db", session_id="会话A")
    t1[0].fn("我叫李雷")
    t2 = make_memory_tools(db_path=tmp_path / "mem.db", session_id="会话B")
    assert "李雷" in t2[1].fn("我叫什么名字？")


def test_conflict_update_supersedes(mem_tools, tmp_path):
    """functional 域冲突：改投新岗位 → 新事实生效、旧事实 superseded 留痕。"""
    from memomind.schema import MemoryStatus
    from memomind.store import MemoryStore

    remember, recall = mem_tools[0].fn, mem_tools[1].fn
    remember("我主要投后端开发")
    remember("我改投 Agent 开发")

    out = recall("我的目标岗位是什么")
    assert "Agent" in out

    store = MemoryStore(str(tmp_path / "mem.db"))
    superseded = store.list(status=MemoryStatus.SUPERSEDED.value)
    assert any(r.predicate == "target_role" for r in superseded)


def test_status_update_chain(mem_tools):
    remember, recall = mem_tools[0].fn, mem_tools[1].fn
    remember("我投递了字节跳动")
    remember("字节跳动的流程结束了")
    out = recall("字节跳动的进展如何")
    assert "字节" in out


def test_unrelated_query_no_false_hit(mem_tools):
    mem_tools[0].fn("我叫李雷")
    assert "无相关长期记忆" in mem_tools[1].fn("法国大革命的背景是什么")


def test_question_not_stored(mem_tools):
    out = mem_tools[0].fn("我叫什么名字？")
    assert "没有" in out  # 疑问句守门：不落库


def test_graceful_degradation_when_memomind_missing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "memomind", None)  # 强制导入失败
    with pytest.raises(MemoryDependencyError, match="networkx"):
        make_memory_tools(db_path=tmp_path / "x.db")


def test_coexists_with_regular_tools(mem_tools):
    from miniagent import tool as tool_decorator

    @tool_decorator
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    registry = ToolRegistry([add, *mem_tools])
    assert registry.get("add").invoke({"a": 1, "b": 2}) == "3"
    registry.get("remember").invoke({"fact": "我叫李雷"})
    assert "李雷" in registry.get("recall").invoke({"query": "我叫什么名字"})


def test_agent_loop_uses_recall(mem_tools):
    """react 循环集成：Agent 先 recall 再作答，答案来自记忆。"""
    mem_tools[0].fn("我叫李雷")
    llm = MockLLM([
        react_step("查记忆", "recall", {"query": "我叫什么名字"}),
        react_final("根据长期记忆，你叫李雷。"),
    ])
    agent = Agent(llm, ToolRegistry(mem_tools), AgentConfig(mode="react"))
    result = agent.run("你知道我叫什么吗？")
    assert result.final and "李雷" in result.final
    assert any(e.type == "tool_call" and "recall" in e.payload for e in result.events)


# ---------- 评审 2.0 MA-3：并发 remember 的 check-then-act 串行化 ----------

def test_concurrent_remember_no_duplicate_rows(tmp_path, monkeypatch):
    """两个工具实例并发 remember 同一事实（跨实例共享同一库）：同一事实只落一行。

    修复前：单例锁只护 store 创建不护使用；memomind 侧的写锁是 MemoChat 实例级的
    （每次 make_memory_tools 都新建实例，锁不跨实例）——check-then-act
    （list_active 快照→决策→apply_ops）竞态下两边都拿到空快照 → 都判 ADD → 重复落库。
    """
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    tools_a = make_memory_tools(db_path=tmp_path / "mem.db", session_id="race-a")
    tools_b = make_memory_tools(db_path=tmp_path / "mem.db", session_id="race-b")

    # memomind 的 sys.path 注入发生在 make_memory_tools 内部——工厂调用后再导入
    from memomind.store import MemoryStore

    orig_list_active = MemoryStore.list_active

    def slow_list_active(self, *a, **k):
        time.sleep(0.05)   # 放大 TOCTOU 窗口：修复前两线程都拿到空快照 → 各落一行
        return orig_list_active(self, *a, **k)

    monkeypatch.setattr(MemoryStore, "list_active", slow_list_active)

    barrier = threading.Barrier(2)

    def worker(remember):
        barrier.wait(timeout=5)
        return remember("我叫李雷，我主要投后端开发")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outs = list(pool.map(worker, [tools_a[0].fn, tools_b[0].fn]))

    store = MemoryStore(str(tmp_path / "mem.db"))
    # 这句话抽两个事实（name=李雷 / target_role=后端开发）——按谓词各 1 行才是去重口径
    by_pred: dict[str, int] = {}
    for r in store.list_active():
        by_pred[r.predicate] = by_pred.get(r.predicate, 0) + 1
    dup = {p: n for p, n in by_pred.items() if n > 1}
    assert not dup, f"同一事实重复落库（check-then-act 竞态）: {dup}"
    assert any("新增" in o for o in outs) and any("确认已有" in o for o in outs)
