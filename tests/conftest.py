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


def assert_fc_pairs_valid(messages: list[dict]) -> None:
    """严格 fc 协议配对不变量：每个 assistant.tool_calls 之后必须紧邻与之一一
    对应的 role:"tool" 响应（id 集合相等、数量相等）；不允许孤儿 tool 响应。
    供严格协议与压缩原子性的测试共用（MINI-14）。"""
    i = 0
    while i < len(messages):
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = [c["id"] for c in m["tool_calls"]]
            j = i + 1
            got: list[str] = []
            while j < len(messages) and messages[j].get("role") == "tool":
                got.append(messages[j].get("tool_call_id"))
                j += 1
            assert got == ids, f"tool 响应与 tool_calls 不配对: {ids} vs {got}"
            i = j
        else:
            assert m.get("role") != "tool", "孤儿 tool 响应（前面没有配对的调用头）"
            i += 1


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
