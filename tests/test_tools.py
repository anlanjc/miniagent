"""工具注册器测试：schema 生成、受控执行、超时、截断、异常包装。"""
import time

import pytest

from miniagent.tools import Tool, ToolError, ToolRegistry, tool


def test_schema_from_type_hints():
    @tool
    def search(q: str, top_k: int = 5, verbose: bool = False) -> str:
        """搜索文档"""
        return "ok"

    params = search.parameters
    assert params["type"] == "object"
    assert params["properties"]["q"]["type"] == "string"
    assert params["properties"]["top_k"]["type"] == "integer"
    assert params["properties"]["top_k"]["default"] == 5
    assert params["properties"]["verbose"]["type"] == "boolean"
    assert params["required"] == ["q"]


def test_docstring_becomes_description():
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    assert add.description == "两数相加"
    assert add.name == "add"


def test_openai_schema_format():
    @tool
    def get_city(city: str) -> str:
        """查询城市"""
        return city

    schema = get_city.openai_schema()
    assert schema["name"] == "get_city"
    assert "parameters" in schema and schema["parameters"]["type"] == "object"


def test_invoke_success_and_registry(registry):
    result = registry.get("add").invoke({"a": 2, "b": 40})
    assert result == "42"


def test_unknown_tool_raises():
    registry = ToolRegistry([])
    with pytest.raises(ToolError, match="未知工具"):
        registry.get("nope")


def test_duplicate_tool_name_rejected():
    @tool
    def same(x: int) -> str:
        """a"""
        return ""

    with pytest.raises(ToolError, match="重名"):
        ToolRegistry([same, same])


def test_tool_exception_wrapped_as_tool_error(registry):
    with pytest.raises(ToolError, match="炸了"):
        registry.get("boom").invoke({})


def test_bad_arguments_raise_tool_error(registry):
    with pytest.raises(ToolError, match="参数不合法"):
        registry.get("add").invoke({"a": "not-an-int"})


def test_timeout_enforced():
    @tool
    def slow() -> str:
        """睡 2 秒"""
        time.sleep(2)
        return "done"

    start = time.monotonic()
    with pytest.raises(ToolError, match="超时"):
        slow.invoke({}, timeout=0.3)
    assert time.monotonic() - start < 1.5


def test_long_result_truncated():
    @tool
    def big() -> str:
        """返回超长结果"""
        return "x" * 10000

    out = big.invoke({}, max_result_chars=100)
    assert out.startswith("x" * 100)
    assert "已截断" in out
    assert len(out) < 200


def test_non_string_result_serialized():
    @tool
    def data() -> dict:
        """返回 dict"""
        return {"k": "v"}

    import json
    assert json.loads(data.invoke({})) == {"k": "v"}
