"""共享测试夹具：确定性 MockLLM 脚本构造器与常用 mock 工具集。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import AgentConfig, LLMResponse, MockLLM, ToolCallReq, ToolRegistry, tool  # noqa: E402
from miniagent.llm import estimate_tokens  # noqa: E402


def react_step(thought: str, action: str, action_input: dict) -> LLMResponse:
    text = f"Thought: {thought}\nAction: {action}\nAction Input: {json_dumps(action_input)}"
    return LLMResponse(content=text)


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


def react_final(answer: str) -> LLMResponse:
    return LLMResponse(content=f"Thought: 已完成\nFinal Answer: {answer}")


@pytest.fixture
def registry() -> ToolRegistry:
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    @tool
    def echo(text: str) -> str:
        """原样返回文本"""
        return text

    @tool
    def boom() -> str:
        """必定失败的工具"""
        raise ValueError("炸了")

    return ToolRegistry([add, echo, boom])


@pytest.fixture
def agent_config():
    return AgentConfig(mode="react")
