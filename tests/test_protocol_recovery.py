"""协议恢复回归测试（MA-2，2026-10-29 真模型评测 6 失败的定向修复）。

修复① FC/react 协议串扰容错：react 模式输出原生 tool_calls JSON 时直接解析执行
（旧机制报格式错重试，模型固执重发直到熔断——c4/c7/m3/m5/m6 的失败模式）。
修复② 幻觉 Observation 防御：模型自行生成 Observation / 声称已写入但工具未执行时，
与事件流写后校验（m4 的失败模式）。
"""
import json

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolCallReq, ToolRegistry, tool
from miniagent.core import (
    CLAIM_VERIFY_HINT,
    FC_RECOVERY_NOTE,
    HALLUC_OBS_NOTE,
    _extract_fc_json_calls,
    _unbacked_write_claims,
    AgentEvent,
)
from miniagent.tools import resolve_under
from tests.conftest import assert_fc_pairs_valid, react_final, react_step


def fs_registry(tmp_path):
    @tool
    def write_file(path: str, content: str) -> str:
        """把内容写入结果文件（相对路径；越界/绝对路径/.. 会被拒绝——MA-9 同款守卫）"""
        try:
            p = resolve_under(tmp_path, path)
        except ValueError as e:
            return f"[拒绝] {e}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"已写入 {path}（{len(content)} 字符）"

    return ToolRegistry([write_file])


def run(llm, registry, config=None):
    return Agent(llm, registry, config).run("测试任务")


def recovery_events(result):
    return [e for e in result.events if e.type == "recovery"]


# ---------- 修复①：FC JSON 串扰容错 ----------

def test_fc_json_crosstalk_recovered(registry):
    # 纯 FC JSON 输出（c4/m6 的实际形态）：直接解析执行，不再报格式错
    llm = MockLLM([
        LLMResponse(content='{"tool_calls": [{"name": "add", "arguments": {"a": 1, "b": 2}}]}'),
        react_final("结果是 3"),
    ])
    result = run(llm, registry)
    assert result.final == "结果是 3" and result.stopped_reason == "completed"
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("3" in o for o in obs)
    rec = recovery_events(result)
    assert len(rec) == 1 and "协议串扰容错" in rec[0].payload
    # 回注的 Observation 里带协议恢复提示，引导模型回到文本协议
    assert any(FC_RECOVERY_NOTE.strip() in (m.get("content") or "") for m in llm.calls[1])


def test_fc_json_openai_function_shape(registry):
    # OpenAI 完整形态：function.name + arguments 为 JSON 字符串
    inner = json.dumps({"a": 2, "b": 40})
    text = json.dumps({"tool_calls": [
        {"id": "call_1", "type": "function",
         "function": {"name": "add", "arguments": inner}}]}, ensure_ascii=False)
    llm = MockLLM([LLMResponse(content=text), react_final("42")])
    result = run(llm, registry)
    assert result.final == "42" and result.stopped_reason == "completed"


def test_fc_json_embedded_in_prose(registry):
    # JSON 混在叙述文字中间也能提取
    obj = json.dumps({"tool_calls": [{"name": "echo", "arguments": {"text": "hi"}}]},
                     ensure_ascii=False)
    llm = MockLLM([LLMResponse(content=f"我需要调用工具：{obj} 马上执行。"), react_final("done")])
    result = run(llm, registry)
    assert result.final == "done" and result.stopped_reason == "completed"


def test_fc_json_invalid_falls_back_to_format_retry(registry):
    # tool_calls 不是 list → 不是合法串扰，走原有格式重试路径（3 次熔断）
    llm = MockLLM([LLMResponse(content='{"tool_calls": "not a list"}')] * 5)
    result = run(llm, registry)
    assert result.final is None and result.stopped_reason == "llm_error"
    assert recovery_events(result) == []
    assert any("不符合协议" in (m.get("content") or "") for m in llm.calls[1])


def test_extract_fc_json_calls_unit():
    assert _extract_fc_json_calls(
        '{"tool_calls": [{"name": "calc", "arguments": {"expression": "6300-5464"}}]}'
    ) is not None
    # 参数含嵌套 JSON 字符串 / 无 tool_calls 键 / 非法 JSON 都正确归类
    assert _extract_fc_json_calls('{"a": {"tool_calls": 1}}') is None
    assert _extract_fc_json_calls('{"tool_calls": [{"name": "x"}]}') is None  # 缺 arguments
    assert _extract_fc_json_calls("普通 Thought/Action 文本") is None


# ---------- 修复②：幻觉 Observation / 幻觉写入防御 ----------

def test_hallucinated_observation_action_executed(registry):
    # m4 复现：模型自造 Observation 并给 Final Answer，Action 被截断吞掉 → 真实执行它
    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 现在需要回显。\nAction: echo\nAction Input: {\"text\": \"hi\"}\n"
            "Observation: 文件写入成功。\nFinal Answer: 已完成写入。")),
        react_final("真实完成"),
    ])
    result = run(llm, registry)
    assert result.final == "真实完成"  # 被污染的 final 未被接受
    assert not any(e.type == "final" and "已完成写入" in e.payload for e in result.events)
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("hi" in o for o in obs)  # echo 真实执行
    rec = recovery_events(result)
    assert len(rec) == 1 and "幻觉 Observation 防御" in rec[0].payload
    assert any(HALLUC_OBS_NOTE.strip() in (m.get("content") or "") for m in llm.calls[1])


def test_hallucinated_observation_narrative_not_triggered(registry):
    # Thought 里叙述式引用上一步 Observation（在 Action 之前）不触发防御
    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 我看到上一步 Observation: 42，现在复核一遍。\n"
            "Action: echo\nAction Input: {\"text\": \"x\"}")),
        react_final("done"),
    ])
    result = run(llm, registry)
    assert result.final == "done" and result.stopped_reason == "completed"
    assert recovery_events(result) == []


def test_unbacked_write_claim_intercepted_then_recovered(tmp_path):
    # final 声称已写入但事件流无凭证 → 拦截回灌 → 真实写入 → 复验通过
    reg = fs_registry(tmp_path)
    llm = MockLLM([
        LLMResponse(content="Thought: 完成\nFinal Answer: 结果已写入 result.txt，内容是 42。"),
        react_step("真正写入", "write_file", {"path": "result.txt", "content": "42"}),
        LLMResponse(content="Thought: 已真实写入\nFinal Answer: 已把 42 写入 result.txt。"),
    ])
    result = run(llm, reg)
    assert result.final and "已把 42 写入" in result.final
    assert result.stopped_reason == "completed"
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "42"
    rec = recovery_events(result)
    assert len(rec) == 1 and "写后校验拦截" in rec[0].payload
    assert any("写后校验未通过" in (m.get("content") or "") for m in llm.calls[1])
    assert any(CLAIM_VERIFY_HINT.format(paths="result.txt") in (m.get("content") or "")
               for m in llm.calls[1])


def test_unbacked_write_claim_cap_accepts_with_error(tmp_path):
    # 拦截 2 次后模型仍声称写入 → 按原样接受 final + error 事件留痕（诚实交由文件判分）
    reg = fs_registry(tmp_path)
    bad = LLMResponse(content="Thought: 完成\nFinal Answer: 已写入 out.txt。")
    llm = MockLLM([bad, bad, bad])
    result = run(llm, reg)
    assert result.stopped_reason == "completed" and "已写入 out.txt" in result.final
    assert not (tmp_path / "out.txt").exists()
    assert len(recovery_events(result)) == 2
    assert any("写后校验重试超限" in e.payload for e in result.events if e.type == "error")


def test_legit_write_claim_passes_silently(tmp_path):
    # 真实写入后的 final 声称 → 有凭证，静默通过，零额外调用
    reg = fs_registry(tmp_path)
    llm = MockLLM([
        react_step("写入", "write_file", {"path": "ok.txt", "content": "7"}),
        LLMResponse(content="Thought: 完成\nFinal Answer: 已写入 ok.txt，内容 7。"),
    ])
    result = run(llm, reg)
    assert result.stopped_reason == "completed" and len(llm.calls) == 2
    assert recovery_events(result) == []


def test_failed_write_is_not_evidence(tmp_path):
    # 工具执行失败（[工具错误]）不算写入凭证：final 声称仍被拦截
    @tool
    def bad_write(path: str, content: str) -> str:
        """总是失败的写入"""
        raise ValueError("磁盘已满")

    reg = ToolRegistry([bad_write])
    llm = MockLLM([
        react_step("写入", "bad_write", {"path": "x.txt", "content": "1"}),
        LLMResponse(content="Thought: 完成\nFinal Answer: 已写入 x.txt。"),
        react_final("如实说明：写入失败，磁盘已满"),
    ])
    result = run(llm, reg)
    assert "写入失败" in result.final
    assert len(recovery_events(result)) == 1 and "写后校验拦截" in recovery_events(result)[0].payload


def test_fc_mode_claim_verification_too(tmp_path):
    # fc 模式同样做写后校验：content 里声称写入但无工具调用 → 拦截
    reg = fs_registry(tmp_path)
    llm = MockLLM([
        LLMResponse(content="已写入 out.txt，完成。"),
        LLMResponse(content="尚未写入任何文件，这是如实的说明。"),
    ])
    result = run(llm, reg, AgentConfig(mode="fc"))
    assert "尚未写入任何文件" in result.final
    assert len(recovery_events(result)) == 1 and "写后校验拦截" in recovery_events(result)[0].payload


# ---------- 单元：写后校验判据 ----------

def _ev(etype, payload):
    return AgentEvent(type=etype, payload=payload, step=0)


def test_unbacked_write_claims_unit():
    events = [
        _ev("tool_call", 'write_file {"path": "m4.txt", "content": "11764"}'),
        _ev("observation", "已写入 m4.txt（5 字符）"),
        _ev("tool_call", 'write_file {"path": "bad.txt", "content": "x"}'),
        _ev("observation", "[工具错误] 工具 write_file 执行失败: ValueError: 磁盘满"),
    ]
    assert _unbacked_write_claims("已写入 m4.txt", events) == []
    # 每个写入动词只捕获紧邻文件名（"和 bad.txt" 不算声称）
    assert _unbacked_write_claims("已写入 m4.txt 和 bad.txt", events) == []
    assert _unbacked_write_claims("已写入 bad.txt", events) == ["bad.txt"]
    assert _unbacked_write_claims("已写入 ghost.txt", events) == ["ghost.txt"]
    assert _unbacked_write_claims("纯文本答案 42", events) == []


# ---------- ADR-9 补记：react 消息镜像改为模型真实文本 ----------

def _assistant_contents(messages):
    return [m.get("content") or "" for m in messages if m.get("role") == "assistant"]


def test_react_mirrors_model_text_not_fc_json(registry):
    # react 模式回灌模型真实文本（Thought/Action），不再合成 FC JSON assistant 消息
    llm = MockLLM([
        react_step("需要计算", "add", {"a": 1, "b": 2}),
        react_final("3"),
    ])
    result = run(llm, registry)
    assert result.final == "3"
    assistants = _assistant_contents(llm.calls[1])
    assert len(assistants) == 1
    assert "Action: add" in assistants[0] and "Thought: 需要计算" in assistants[0]
    assert not any('"tool_calls"' in c for c in assistants)


def test_hallucination_mirror_sanitized(registry):
    # 幻觉样本不回灌：镜像截断到自造 Observation 之前（无 fake Observation / 无 Final Answer）
    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 现在需要回显。\nAction: echo\nAction Input: {\"text\": \"hi\"}\n"
            "Observation: 文件写入成功。\nFinal Answer: 已完成写入。")),
        react_final("真实完成"),
    ])
    run(llm, registry)
    assistants = _assistant_contents(llm.calls[1])
    assert len(assistants) == 1
    assert "Observation:" not in assistants[0]
    assert "Final Answer" not in assistants[0]
    assert "Action: echo" in assistants[0]


def test_fc_mode_strict_tool_protocol(registry):
    # MINI-14（TAKEOVER N1）：fc 回填改严格 role:"tool" 协议——单条 assistant.tool_calls
    # （id/type/function 结构）+ 配对的 role:"tool" 响应，替代旧的合成 JSON 文本约定
    llm = MockLLM([
        LLMResponse(tool_calls=[ToolCallReq(name="add", arguments={"a": 1, "b": 2})]),
        LLMResponse(content="3"),
    ])
    result = run(llm, registry, AgentConfig(mode="fc"))
    assert result.final == "3"
    history = llm.calls[1]
    assert_fc_pairs_valid(history)
    heads = [m for m in history if m.get("role") == "assistant" and m.get("tool_calls")]
    assert len(heads) == 1
    call = heads[0]["tool_calls"][0]
    assert call["type"] == "function"
    assert call["function"]["name"] == "add"
    assert json.loads(call["function"]["arguments"]) == {"a": 1, "b": 2}
    tool_msgs = [m for m in history if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == call["id"]
    assert tool_msgs[0]["content"] == "3"
    # fc 模式不再有 "Observation: " 文本约定（react 模式保留，ADR-9 结论不动）
    assert not any("Observation:" in (m.get("content") or "") for m in history)


def test_fc_mode_model_call_id_roundtrips(registry):
    # 模型自带 id 时必须原样回传（严格端点按 tool_call_id 配对）
    llm = MockLLM([
        LLMResponse(tool_calls=[ToolCallReq(name="add", arguments={"a": 1, "b": 2},
                                            id="call_model_42")]),
        LLMResponse(content="3"),
    ])
    run(llm, registry, AgentConfig(mode="fc"))
    tool_msgs = [m for m in llm.calls[1] if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "call_model_42"


def test_fc_batch_single_head_ordered_tool_results(registry):
    # 一条响应携带 2 个 tool_calls：单条 assistant 调用头 + 按序 2 条 tool 响应
    # （旧约定会产生 2 条重复 assistant 消息）
    llm = MockLLM([
        LLMResponse(tool_calls=[
            ToolCallReq(name="add", arguments={"a": 1, "b": 2}),
            ToolCallReq(name="echo", arguments={"text": "hi"}),
        ]),
        LLMResponse(content="完成"),
    ])
    run(llm, registry, AgentConfig(mode="fc"))
    history = llm.calls[1]
    assert_fc_pairs_valid(history)
    heads = [m for m in history if m.get("role") == "assistant" and m.get("tool_calls")]
    assert len(heads) == 1 and len(heads[0]["tool_calls"]) == 2
    tool_contents = [m["content"] for m in history if m.get("role") == "tool"]
    assert tool_contents == ["3", "hi"]


def test_fc_loop_reminder_stage1_keeps_pairing(registry):
    # 两段式护栏第一阶段（fc 模式）：未执行的请求也要有配对的 tool 响应
    # （裸 assistant.tool_calls 后接 user 提醒会被严格端点 400）
    from miniagent.guard import GuardConfig

    step = LLMResponse(tool_calls=[ToolCallReq(name="echo", arguments={"text": "x"})])
    llm = MockLLM([step, step, step, LLMResponse(content="改对了")])
    cfg = AgentConfig(mode="fc", guard=GuardConfig(loop_window=3, max_steps=10))
    result = Agent(llm, registry, cfg).run("测试任务")
    assert result.final == "改对了"
    # 提醒轮（第 4 次调用收到的现场）配对完整，且 tool 响应说明"未执行"
    reminder_view = llm.calls[3]
    assert_fc_pairs_valid(reminder_view)
    tool_contents = [m["content"] for m in reminder_view if m.get("role") == "tool"]
    assert any("未执行" in c for c in tool_contents)
    assert any("连续" in (m.get("content") or "") and m.get("role") == "user"
               for m in reminder_view)


def test_fc_compression_preserves_pair_atomicity():
    # 严格协议 × 上下文压缩的正交性：压缩切分近窗、兜底丢弃都不得拆开原子组
    # （compress_messages 直接测——core 集成路径由上面配对断言覆盖）
    from miniagent import ContextConfig
    from miniagent.context import compress_messages

    def pair(step_no: int, body: str) -> list[dict]:
        return [
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": f"call_{step_no}", "type": "function",
                             "function": {"name": "search",
                                          "arguments": json.dumps({"q": body[:8]})}}]},
            {"role": "tool", "tool_call_id": f"call_{step_no}", "content": body},
        ]

    long_body = "检索结果：" + "、".join(f"事实{i}甲" for i in range(60))
    messages = (
        [{"role": "system", "content": "sys"}]
        + [{"role": "user", "content": "任务"}]
        + pair(1, long_body) + pair(2, long_body)
        + [{"role": "user", "content": "继续"}]
        + pair(3, long_body) + pair(4, long_body)
    )
    summarizer = MockLLM([LLMResponse(content="[历史摘要] 已完成前两步检索")])
    cfg = ContextConfig(max_tokens=900, keep_recent=2)
    new_messages, event = compress_messages(messages, summarizer, cfg)
    assert event is not None and event.summarized_count >= 1
    assert_fc_pairs_valid(new_messages)
    # 压缩确实发生了（消息数变少 / 出现历史摘要），且 tool 事实没有以孤儿形态残留
    assert any((m.get("content") or "").startswith("[历史摘要]") for m in new_messages)
    assert_fc_pairs_valid(messages)  # 入参不被修改


# ---------- 评审 2.0 MA-5：并行超时观察值不得充当写后校验凭证 ----------

def test_parallel_timeout_observation_is_not_write_evidence(tmp_path):
    """并行批内 write 超时 → 观察值按失败前缀归一；final 声称写入必须被拦截。

    修复前：并行路径超时产出「[工具超时] …」且 event_type 仍为 observation，
    _unbacked_write_claims 只排除「[工具错误]/[权限拒绝]」→ 超时被误判为成功凭证，
    final 的幻觉写入被静默放行（串行同场景则为「[工具错误]…执行超时」，结论分叉）。
    """
    import time as _time

    from miniagent import AgentConfig
    from miniagent.parallel import ParallelToolConfig

    @tool
    def slow_write(path: str, content: str) -> str:
        """很慢的写入（超时场景）"""
        _time.sleep(1.0)
        (tmp_path / path).write_text(content, encoding="utf-8")
        return f"已写入 {path}"

    @tool
    def fast() -> str:
        """很快的工具"""
        return "ok"

    llm = MockLLM([
        LLMResponse(tool_calls=[
            ToolCallReq("slow_write", {"path": "x.txt", "content": "1"}),
            ToolCallReq("fast", {}),
        ]),
        LLMResponse(content="已写入 x.txt，任务完成。"),   # 幻觉声称（写入实际超时）
        LLMResponse(content="如实说明：写入超时未完成。"),
    ])
    cfg = AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(timeout=0.3))
    result = Agent(llm, ToolRegistry([slow_write, fast]), cfg).run("写文件")

    # 超时观察值归一为失败前缀（串/并行凭证判据一致）
    timeout_obs = [e.payload for e in result.events
                   if e.type == "observation" and "超时" in e.payload]
    assert timeout_obs and timeout_obs[0].startswith("[工具错误]")
    # 幻觉声称被写后校验拦截，final 是如实的第二版
    assert "如实说明" in (result.final or "")
    rec = recovery_events(result)
    assert len(rec) == 1 and "写后校验拦截" in rec[0].payload


# ---------- MINI-16：react Action Input 嵌套 JSON 平衡解析（demo_mcp 驱动） ----------

def test_react_nested_action_input_parses():
    """嵌套对象参数不再被非贪婪正则截到第一个 '}'（旧形态：合法 JSON 沦为
    解析失败 → 格式重试 → 白烧两轮）。"""
    from miniagent import LLMResponse as R
    from tests.conftest import react_final

    @tool
    def query(mode_cfg: dict, name: str) -> str:
        """嵌套参数工具（demo_mcp 的 time:{mode:all} 形态）"""
        return f"{name}:{mode_cfg['mode']}:{mode_cfg['inner']['deep']}"

    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 查询\nAction: query\n"
            "Action Input: {\"mode_cfg\": {\"mode\": \"all\", \"inner\": {\"deep\": 3}}, "
            "\"name\": \"订单\"}")),
        react_final("嵌套参数执行成功"),
    ])
    result = Agent(llm, ToolRegistry([query])).run("嵌套参数")
    assert result.final == "嵌套参数执行成功"
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any("订单:all:3" in o for o in obs)


def test_react_action_input_trailing_text_ignored(registry):
    """raw_decode 只取平衡 JSON——模型在参数后自造的 Observation 文本不进参数。"""
    from tests.conftest import react_final

    llm = MockLLM([
        LLMResponse(content=(
            "Thought: 查询\nAction: echo\nAction Input: {\"text\": \"真参数\"}\n"
            "Observation: 我自己编的结果")),
        react_final("干净参数"),
    ])
    result = run(llm, registry)
    obs = [e.payload for e in result.events if e.type == "observation"]
    assert any(o == "真参数" for o in obs), f"参数应为干净 JSON 解析结果: {obs}"
    assert not any("我自己编" in o for o in obs)
