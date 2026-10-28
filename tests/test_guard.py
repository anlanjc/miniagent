"""护栏测试：死循环检测、token 限长、步数配置。"""
import pytest

from miniagent.guard import GuardConfig, LoopGuard, cap_tool_result
from miniagent.llm import estimate_tokens


def test_loop_guard_no_false_positive():
    g = LoopGuard(window=3)
    assert g.record("search", {"q": "a"}) is False
    assert g.record("search", {"q": "b"}) is False
    assert g.record("calc", {"q": "a"}) is False


def test_loop_guard_detects_repeats():
    g = LoopGuard(window=3)
    g.record("search", {"q": "a"})
    g.record("search", {"q": "a"})
    assert g.record("search", {"q": "a"}) is True


def test_loop_guard_window_slides():
    g = LoopGuard(window=3)
    for _ in range(3):
        g.record("search", {"q": "a"})
    # 换参数后窗口清出
    assert g.record("search", {"q": "b"}) is False


def test_cap_tool_result_noop():
    text, truncated = cap_tool_result("short", 100)
    assert text == "short" and truncated is False


def test_cap_tool_result_truncates():
    text = "字" * 5000
    out, truncated = cap_tool_result(text, 100)
    assert truncated is True
    assert estimate_tokens(out) <= 150        # 截断标记占用少量额外 token
    assert "截断" in out


def test_guard_config_defaults():
    cfg = GuardConfig()
    assert cfg.max_steps == 10 and cfg.loop_window == 3 and cfg.single_result_token_cap == 1200
