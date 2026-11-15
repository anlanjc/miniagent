"""MINI-3（评审 4.0）：memomind 依赖守卫单测——记忆集成测试 skip 的依据逻辑。

主方案：CI 拉取 memomind（ci.yml checkout 姊妹仓到 parents[2]/memomind），
11 项记忆集成测试在 CI 真跑。守卫兜底：独立环境/干净 checkout 缺姊妹仓时，
test_memory_tool.py 整模块跳过（allow_module_level）而非 11 连红。

本文件不依赖 memomind 本体（测试的恰是"不可用"分支），任何环境恒可跑。
"""
import pytest

import miniagent.memory_tool as mt
from miniagent.memory_tool import MemoryDependencyError


@pytest.mark.skipif(
    not mt.memomind_available(),
    reason="本环境无 memomind 姊妹仓（CI 主路径拉取后才可验 True 分支）——真分支环境相关，跳过而非误红",
)
def test_memomind_available_true_when_importable():
    """本机/CI（已拉取 memomind）形态：守卫放行，11 项集成测试正常收集。"""
    assert mt.memomind_available() is True


def test_memomind_available_false_on_dependency_error(monkeypatch):
    """干净 checkout 形态：_ensure 抛 MemoryDependencyError → 守卫判 False → skip。"""

    def raise_missing():
        raise MemoryDependencyError("找不到 memomind 包：本项目设计为与同工作区的 memomind/ 协同运行。")

    monkeypatch.setattr(mt, "_ensure_memomind_importable", raise_missing)
    assert mt.memomind_available() is False
