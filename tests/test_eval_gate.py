"""评测门禁的失败路径单测（MINI-21）：门禁必须证明自己会红——

假门禁的教训来自 askbi 评审："评测失败若只当报告数字，CI 恒绿"。
本文件用故障注入验证三个 check 在口径劣化时必须记失败、main 必须退出非零。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.eval_gate as gate


def test_run_eval_check_flags_drift():
    """成功率偏离冻结口径（如 B 掉到 11/12）必须记失败。"""
    gate.FAILURES.clear()
    fake = {"summary": [
        {"condition": "A_无预算上限", "success_rate": 1.0},
        {"condition": "B_滚动摘要压缩", "success_rate": 11 / 12},   # 劣化
        {"condition": "C_硬截断", "success_rate": round(10 / 12, 4)},
    ]}
    orig = json.loads
    json.loads = lambda *a, **k: fake   # noqa: N806 测试内就地打桩
    try:
        gate.check_eval_results()
    finally:
        json.loads = orig
    assert any("B_滚动摘要压缩" in f for f in gate.FAILURES), gate.FAILURES


def test_run_eval_check_flags_unknown_condition():
    gate.FAILURES.clear()
    fake = {"summary": [{"condition": "X_不存在的条件", "success_rate": 1.0}]}
    orig = json.loads
    json.loads = lambda *a, **k: fake
    try:
        gate.check_eval_results()
    finally:
        json.loads = orig
    assert any("未知条件" in f for f in gate.FAILURES)


def test_compress_fidelity_check_flags_tail_bucket(tmp_path):
    """tail 桶是 MINI-12 修复的对象桶——回退必须单独点名。"""
    gate.FAILURES.clear()
    p = tmp_path / "fidelity.json"
    p.write_text(json.dumps({"overall_retention": 0.98,
                             "buckets": {"summary/tail": {"retention": 0.6}}}),
                 encoding="utf-8")
    gate.check_compress_fidelity(p)
    assert any("overall_retention" in f for f in gate.FAILURES)
    assert any("tail" in f for f in gate.FAILURES)


def test_trajectory_check_flags_partial_pass():
    gate.FAILURES.clear()
    orig = json.loads
    json.loads = lambda *a, **k: {"summary": {"pass": "13/14", "gate": False}}
    try:
        gate.check_trajectory()
    finally:
        json.loads = orig
    assert any("轨迹评测" in f for f in gate.FAILURES)


def test_green_path_records_no_failures(tmp_path):
    """绿路径口径（冻结值逐项相等）不记失败——防止门禁误伤。"""
    gate.FAILURES.clear()
    p = tmp_path / "fidelity.json"
    p.write_text(json.dumps({"overall_retention": 1.0,
                             "buckets": {"summary/tail": {"retention": 1.0}}}),
                 encoding="utf-8")
    fake = {"summary": [
        {"condition": "A_无预算上限", "success_rate": 1.0},
        {"condition": "B_滚动摘要压缩", "success_rate": 1.0},
        {"condition": "C_硬截断", "success_rate": round(10 / 12, 4)},
    ]}
    orig = json.loads
    json.loads = lambda *a, **k: fake
    try:
        gate.check_eval_results()
    finally:
        json.loads = orig
    gate.check_compress_fidelity(p)
    assert gate.FAILURES == [], gate.FAILURES
