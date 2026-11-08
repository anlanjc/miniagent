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


# ---------- 评审 2.0 MA-9：模型可控路径参数的包含校验 ----------

def test_resolve_under_accepts_relative_paths(tmp_path):
    from miniagent.tools import resolve_under

    ok = resolve_under(tmp_path, "a/b.txt")
    assert ok == (tmp_path / "a" / "b.txt").resolve()
    ok2 = resolve_under(tmp_path, "r1.txt")
    assert ok2 == (tmp_path / "r1.txt").resolve()


def test_resolve_under_rejects_escape_and_absolute(tmp_path):
    from miniagent.tools import resolve_under

    for bad in ("../evil.txt", "../../evil.py", "../../../evil.py", "a/../../b",
                "C:/Windows/evil.txt", "/etc/passwd", ""):
        with pytest.raises(ValueError, match="拒绝"):
            resolve_under(tmp_path, bad)
    assert not (tmp_path.parent / "evil.txt").exists()


def _load_eval_module(name: str):
    """按文件路径加载 evals 评测脚本模块。

    不能用 `import evals.xxx`：tests 里 memory_tool 会把同工作区 memomind/ 注入
    sys.path，而 memomind 仓有同名常规包 evals/（带 __init__.py），会遮蔽本仓的
    evals 命名空间包——按路径加载对 sys.path 状态免疫。
    """
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "evals" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_eval_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_evals_real_batch_write_file_contained(tmp_path):
    """evals/run_real_batch.py 的 write_file：模型可控 path 必须被限制在 workdir 内。"""
    reg = _load_eval_module("run_real_batch").build_tools(tmp_path)
    out = reg.get("write_file").invoke({"path": "ok/r1.txt", "content": "1"})
    assert "已写入" in out and (tmp_path / "ok" / "r1.txt").read_text(encoding="utf-8") == "1"
    for bad in ("../../../evil.py", "../evil.txt", "C:/Temp/evil.txt"):
        result = reg.get("write_file").invoke({"path": bad, "content": "x"})
        assert result.startswith("[拒绝]"), f"越界路径未被拒绝: {bad} -> {result}"
    assert not (tmp_path.parent / "evil.py").exists()
    assert not (tmp_path.parent / "evil.txt").exists()


def test_evals_run_eval_write_file_contained(tmp_path):
    """evals/run_eval.py 的 write_file：同款包含校验。"""
    reg = _load_eval_module("run_eval").build_tools(tmp_path)
    assert reg.get("write_file").invoke({"path": "t.txt", "content": "1"}) == "已写入 t.txt（1 字符）"
    assert reg.get("write_file").invoke({"path": "../evil.txt", "content": "x"}).startswith("[拒绝]")
    assert not (tmp_path.parent / "evil.txt").exists()
