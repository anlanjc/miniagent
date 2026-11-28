"""轨迹评测判分逻辑单测（judge 纯函数 + 任务定义静态自检）。

评测脚本本体由 CI 门禁全量跑（evals/run_trajectory.py，失败 SystemExit(1)）；
这里只钉判分器的语义：子序列匹配（允许中间无关事件）、miss/forbid/终态归因。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 按文件路径加载（mini-3 教训：memomind 姊妹仓的同名常规包 evals/ 会遮蔽
# 本仓命名空间包——测试收集阶段 sys.path 已被污染，包导入不可靠）
import importlib.util as _ilu

_spec = _ilu.spec_from_file_location(
    "run_trajectory", Path(__file__).resolve().parents[1] / "evals" / "run_trajectory.py")
_mod = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
judge = _mod.judge
check_static = _mod.check_static
TRAJECTORY_TASKS = _mod.TRAJECTORY_TASKS


def _ev(etype: str, payload: str = "") -> dict:
    return {"type": etype, "payload": payload}


def test_subsequence_match_allows_unrelated_events():
    events = [_ev("thought", "x"), _ev("tool_call", "search {}"), _ev("noise？不存在的类型"),
              _ev("observation", "3776 米"), _ev("final", "答案")]
    ok, detail = judge(
        events,
        [{"type": "tool_call", "contains": "search"},
         {"type": "observation", "contains": "3776"},
         {"type": "final"}],
        [], "completed", "completed")
    assert ok, detail
    assert [h["index"] for h in detail["expected_hits"]] == [1, 3, 4]


def test_order_violation_is_miss():
    """expected 按序：观察在调用之前出现不算命中（轨迹顺序是判分对象）。"""
    events = [_ev("observation", "3776"), _ev("tool_call", "search"), _ev("final", "x")]
    ok, detail = judge(
        events,
        [{"type": "tool_call", "contains": "search"},
         {"type": "observation", "contains": "3776"}],
        [], "completed", "completed")
    assert not ok and detail["missed"] == [{"type": "observation", "contains": "3776"}]


def test_forbid_any_hit_fails():
    events = [_ev("tool_call", "search"), _ev("recovery", "协议串扰容错"), _ev("final", "x")]
    ok, detail = judge(events, [{"type": "final"}],
                       [{"type": "recovery", "contains": "串扰"}], "completed", "completed")
    assert not ok and detail["forbidden_hits"], "forbid 命中必须失败"


def test_stopped_reason_gate():
    events = [_ev("final", "x")]
    ok, _ = judge(events, [{"type": "final"}], [], "loop_detected", "completed")
    assert not ok, "终态不符（期望止损实际完成）必须失败"


def test_check_static_flags_bad_definitions():
    bad = {"expected": [{"type": "not_a_type"}], "forbid": [{}]}
    problems = check_static(bad)
    assert any("expected.type 非法" in p for p in problems)
    assert any("forbid 规则空" in p for p in problems)
    empty = {"expected": [], "forbid": []}
    assert any("expected 为空" in p for p in check_static(empty))


def test_all_task_definitions_pass_static_check():
    """12 条机制路径任务的定义必须全部通过静态自检（构建期守卫）。"""
    for task in TRAJECTORY_TASKS:
        assert check_static(task) == [], task["name"]
