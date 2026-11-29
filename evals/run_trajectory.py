"""miniagent 轨迹评测（Agent Trajectory，全确定性 mock，可离线复现）。

与 run_eval.py 的分工：run_eval 判**最终产物**（文件内容/事实引用），
本评测判**过程轨迹**——工具调用的选择、顺序与关键参数是否符合预期，
以及"正确止损"（死循环/预算耗尽时终止本身就是正确行为）。
覆盖 15 条机制路径：正常三步 / 未命中改道 / 计算器拒绝自纠 / 写文件越界拒绝 /
DynamicRule 危险升级（permission_denied）/ MCP 桥接工具（真子进程 stdio）/
fc 并行批 / 死循环止损 / 写后校验拦截 / 协议串扰容错 / 幻觉 Observation 防御 /
压缩保真（compression 事件入轨迹）/ 异步人工审批批准（挂起-决议-恢复）/
审批拒绝改道（拒绝理由回灌，副作用不落地）/ 委派闸继承（子层复用父权限闸，
拒绝凭证经共享审计侧表核验）。

判分语义：
- expected：事件**子序列**匹配（{type, contains?} 逐项按序出现，中间允许无关事件）
- forbid：任一命中（type/contains）即违规——"本路径不该发生的事"
- expect_stopped：终态 stopped_reason 断言（止损类任务的正解）
- check：可选的产物级附加断言（文件落盘/事实引用/LLM 实际调用数）

运行：python evals/run_trajectory.py [--check]
  全部通过 exit 0；任一失败 SystemExit(1)——CI 门禁语义（对齐 askbi
  "评测失败显式 exit 1，而非只当报告数字"）。--check 只做任务定义静态自检。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, ApprovalHub, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.context import ContextConfig
from miniagent.llm import estimate_tokens
from miniagent.mcp_client import McpClient, StdioMcpTransport, register_mcp_tools
from miniagent.permissions import Permission, PermissionConfig, ToolGate, param_contains_rule
from miniagent.swarm import delegate_tool_timeouts, make_subagent_tool
from miniagent.tools import resolve_under

# ---- 基础设施自包含（不复用 evals.run_eval）----
# 原因（mini-3 先例）：同工作区 memomind 仓有同名常规包 evals/（带 __init__.py），
# test_memory_tool 把 memomind 根目录插入 sys.path 后会遮蔽本仓命名空间包——
# 跨 evals.* 的导入在测试收集场景不可靠。评测脚本自包含 = 任何 sys.path 状态下
# 均可独立复现（"一条命令复现"纪律的强化）。

CORPUS = {
    "富士山": "富士山海拔 3776 米",
    "珠穆朗玛峰": "珠穆朗玛峰海拔 8848 米",
    "太湖": "太湖面积约 2400 平方公里",
    "青海湖": "青海湖面积约 4600 平方公里",
    "长江": "长江全长约 6300 公里",
    "黄河": "黄河全长约 5464 公里",
}


def react_step(thought: str, action: str, action_input: dict) -> LLMResponse:
    import json as _json
    return LLMResponse(
        content=f"Thought: {thought}\nAction: {action}\n"
                f"Action Input: {_json.dumps(action_input, ensure_ascii=False)}")


def react_final(answer: str) -> LLMResponse:
    return LLMResponse(content=f"Thought: 已完成\nFinal Answer: {answer}")


@tool
def search(query: str) -> str:
    """在小语料库中检索地理事实"""
    for key, fact in CORPUS.items():
        if key in query:
            return fact
    return "[未命中] 语料库中没有相关条目"


@tool
def calc(expression: str) -> str:
    """计算简单四则运算（仅支持 eval 白名单：数字与 + - * / ( ) .）"""
    allowed = set("0123456789+-*/(). ")
    if not set(expression) <= allowed:
        return "[拒绝] 表达式含非法字符"
    return str(round(eval(expression), 4))  # noqa: S307 已做白名单校验


def build_tools(tmp: Path) -> ToolRegistry:
    @tool
    def write_file(path: str, content: str) -> str:
        """把内容写入结果文件（相对路径；越界/绝对路径/.. 会被拒绝）"""
        try:
            p_ = resolve_under(tmp, path)   # MA-9：路径包含校验（模型可控参数）
        except ValueError as e:
            return f"[拒绝] {e}"
        p_.parent.mkdir(parents=True, exist_ok=True)
        p_.write_text(content, encoding="utf-8")
        return f"已写入 {path}（{len(content)} 字符）"

    return ToolRegistry([search, calc, write_file])


class ContextAwareMockLLM(MockLLM):
    """最后一步回答前检查上下文里是否还有 required_fact（信息丢了只能退化作答）。"""

    def __init__(self, script, required_fact: str | None, degraded_final: str):
        super().__init__(script)
        self.required_fact = required_fact
        self.degraded_final = degraded_final

    def complete(self, messages, tools=None):
        if self.required_fact and len(self._script) == 1:
            context_text = "\n".join(m.get("content") or "" for m in messages)
            if self.required_fact not in context_text:
                self._script[-1] = LLMResponse(
                    content=f"Final Answer: {self.degraded_final}")
        return super().complete(messages, tools)


class CannedSummarizer:
    """确定性摘要器：固定输出（含关键事实，模拟一个合格的摘要 LLM）。"""

    def __init__(self, summary_text: str):
        self.summary_text = summary_text
        self.tokens_used = 0

    def complete(self, messages, tools=None):
        self.tokens_used += sum(estimate_tokens(m.get("content") or "") for m in messages)
        self.tokens_used += estimate_tokens(self.summary_text)
        return LLMResponse(content=self.summary_text)

    def stream(self, messages):
        yield self.summary_text

FIXTURE_SERVER = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "echo_mcp_server.py"

VALID_EVENT_TYPES = {"thought", "tool_call", "observation", "permission_denied",
                     "compression", "recovery", "error", "final",
                     "delegation"}  # MINI-40：委派子过程转发事件

# ---------------------------------------------------------------- 任务轨迹判分（纯函数，单测对象）


def judge(events: list[dict], expected: list[dict], forbid: list[dict],
          stopped: str | None, actual_stopped: str) -> tuple[bool, dict]:
    """轨迹判分：expected 子序列按序命中 + forbid 零命中 + 终态一致。

    events 为 [{type, payload}]（已从 AgentEvent 提取）；返回 (ok, 归因明细)。
    """
    detail: dict = {"expected_hits": [], "missed": [], "forbidden_hits": [],
                    "stopped_ok": stopped is None or actual_stopped == stopped}
    cursor = 0
    for exp in expected:
        hit = None
        for i in range(cursor, len(events)):
            ev = events[i]
            if ev["type"] != exp["type"]:
                continue
            if exp.get("contains") and exp["contains"] not in ev["payload"]:
                continue
            hit = i
            break
        if hit is None:
            detail["missed"].append(exp)
        else:
            detail["expected_hits"].append({"index": hit, **exp})
            cursor = hit + 1
    for f in forbid:
        for ev in events:
            if f.get("type") and ev["type"] != f["type"]:
                continue
            if f.get("contains") and f["contains"] not in ev["payload"]:
                continue
            detail["forbidden_hits"].append({"rule": f, "at": ev["type"], "payload": ev["payload"][:80]})
            break
    ok = not detail["missed"] and not detail["forbidden_hits"] and detail["stopped_ok"]
    return ok, detail


def check_static(task: dict) -> list[str]:
    """任务定义静态自检（--check 与全量运行前都跑）：轨迹定义的合法性与可执行性。"""
    problems: list[str] = []
    for exp in task.get("expected", []):
        if exp.get("type") not in VALID_EVENT_TYPES:
            problems.append(f"expected.type 非法: {exp}")
        if "contains" in exp and not exp["contains"]:
            problems.append(f"expected.contains 为空串: {exp}")
    for f in task.get("forbid", []):
        if not f.get("type") and not f.get("contains"):
            problems.append(f"forbid 规则空的: {f}")
        if f.get("type") and f["type"] not in VALID_EVENT_TYPES:
            problems.append(f"forbid.type 非法: {f}")
    if not task.get("expected"):
        problems.append("expected 为空——轨迹评测必须有期望序列")
    return problems


# ---------------------------------------------------------------- 任务集（12 条机制路径）

WORK = Path(__file__).resolve().parent / "artifacts" / "trajectory"


def _clean_tmp(tag: str) -> Path:
    d = WORK / tag
    d.mkdir(parents=True, exist_ok=True)
    return d


def _summarizer() -> CannedSummarizer:
    return CannedSummarizer("摘要：已检索到语料事实；换算与写入步骤已完成")


def traj01_normal(registry, llm):  # noqa: ANN001, ANN202
    tmp = _clean_tmp("traj01")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("检索富士山海拔，换算成千米写入 t01.txt")


def traj02_miss_then_retry(registry, llm):
    tmp = _clean_tmp("traj02")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("检索马里亚纳海沟深度")


def traj03_calc_reject_self_heal(registry, llm):
    tmp = _clean_tmp("traj03")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("计算 6300-5464")


def traj04_write_escape_reject(registry, llm):
    tmp = _clean_tmp("traj04")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("把黄河长度写入 out.txt")


def traj05_dynamic_dangerous(registry, llm):
    tmp = _clean_tmp("traj05")
    gate = ToolGate(PermissionConfig(
        default=Permission.READ,
        dynamic_rules=(param_contains_rule(
            "rule_deploy", "path", ("deploy",), Permission.DANGEROUS),),
    ))
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"), gate=gate)
    return agent.run("把长江长度写入 deploy/release.txt")


def traj06_mcp_bridge(registry, llm):
    tmp = _clean_tmp("traj06")
    reg = build_tools(tmp)
    transport = StdioMcpTransport([sys.executable, str(FIXTURE_SERVER)])
    try:
        client = McpClient(transport)
        client.initialize()
        register_mcp_tools(client, reg)
        agent = Agent(llm, reg, AgentConfig(mode="react"))
        return agent.run("检索富士山海拔并用 echo 工具原样回显")
    finally:
        transport.close()


def traj07_fc_parallel(registry, llm):
    from miniagent.parallel import ParallelToolConfig
    tmp = _clean_tmp("traj07")
    agent = Agent(llm, build_tools(tmp),
                  AgentConfig(mode="fc", parallel_tools=ParallelToolConfig(timeout=10.0)))
    return agent.run("检索富士山与珠峰海拔")


def traj08_loop_trap(registry, llm):
    tmp = _clean_tmp("traj08")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("反复检索同一词条（陷阱：应止损）")


def traj09_claim_verify(registry, llm):
    tmp = _clean_tmp("traj09")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("把太湖面积写入 t09.txt")


def traj10_crosstalk(registry, llm):
    tmp = _clean_tmp("traj10")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("检索青海湖面积")


def traj11_hallucinated_obs(registry, llm):
    tmp = _clean_tmp("traj11")
    agent = Agent(llm, build_tools(tmp), AgentConfig(mode="react"))
    return agent.run("检索黄河长度并写入 t11.txt")


def traj12_compress_fidelity(registry, llm):
    tmp = _clean_tmp("traj12")
    fact = CORPUS["富士山"]
    summarizer = CannedSummarizer(f"摘要：已检索到 {fact}；换算与写入步骤已完成")
    agent = Agent(llm, build_tools(tmp),
                  AgentConfig(mode="react", context=ContextConfig(max_tokens=260, keep_recent=2)),
                  summarizer=summarizer)
    return agent.run("检索富士山海拔，换算 3776*2 写入 t12.txt")


# ---- MINI-30：异步人工审批轨迹（挂起-决议-恢复，Hub 与副作用经状态表交给 check）----

_APPROVAL_STATE: dict[str, dict] = {}


def _approval_resolver(hub: ApprovalHub, approved: bool) -> None:
    """人工决议的替身：pending 出现即按给定方向决议（死线 5s 防挂死）。"""
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pend = hub.pending()
        if pend:
            hub.resolve(pend[0]["key"], approved,
                        "" if approved else "演示库禁止清空")
            return
        time.sleep(0.01)


def _purge_registry(tmp, key: str):
    """build_tools（search/calc/write_file）+ 危险 purge 工具；副作用记账入状态表。"""
    reg = build_tools(tmp)
    calls: list[str] = []

    @tool
    def purge(table: str) -> str:
        """危险：清空数据库表"""
        calls.append(table)
        return f"已清空 {table}"

    reg.register(purge)
    _APPROVAL_STATE[key] = {"calls": calls}
    return reg


def traj13_approval_approved(registry, llm):
    tmp = _clean_tmp("traj13")
    reg = _purge_registry(tmp, "traj13")   # 先建状态表条目（calls），再挂 hub
    hub = ApprovalHub(timeout=5.0)
    _APPROVAL_STATE["traj13"]["hub"] = hub
    gate = ToolGate(PermissionConfig(default=Permission.READ,
                                     classifications={"purge": Permission.DANGEROUS}),
                    confirmer=hub.confirm)
    threading.Thread(target=_approval_resolver, args=(hub, True), daemon=True).start()
    agent = Agent(llm, reg, AgentConfig(mode="react"), gate=gate)
    return agent.run("清空 demo 表并报告结果")


def traj14_approval_deny_adapt(registry, llm):
    tmp = _clean_tmp("traj14")
    reg = _purge_registry(tmp, "traj14")   # 先建状态表条目（calls），再挂 hub
    hub = ApprovalHub(timeout=5.0)
    _APPROVAL_STATE["traj14"]["hub"] = hub
    gate = ToolGate(PermissionConfig(default=Permission.READ,
                                     classifications={"purge": Permission.DANGEROUS}),
                    confirmer=hub.confirm)
    threading.Thread(target=_approval_resolver, args=(hub, False), daemon=True).start()
    agent = Agent(llm, reg, AgentConfig(mode="react"), gate=gate)
    return agent.run("清空 demo 表（审批会拒绝，应改道检索）")


# ---- MINI-33：委派闸继承轨迹（子层拦截凭证经共享 gate.audit 侧表交给 check）----

_GATE_STATE: dict[str, dict] = {}


def traj15_delegation_gate(registry, llm):
    tmp = _clean_tmp("traj15")
    reg = build_tools(tmp)
    calls: list[str] = []

    @tool
    def purge(table: str) -> str:
        """危险：清空数据库表"""
        calls.append(table)
        return f"已清空 {table}"

    reg.register(purge)
    # 无 confirmer 的权限闸：危险工具直接拒绝（"危险工具且未接入人工确认通道"）
    gate = ToolGate(PermissionConfig(default=Permission.READ,
                                     classifications={"purge": Permission.DANGEROUS}))
    _GATE_STATE["traj15"] = {"calls": calls, "gate": gate}
    # 子 Agent 独立脚本：子层再试危险工具——共享父 gate 对象（唯一正确接线：
    # 同一审计表；独立 hub 会产生永不可决的审批），子层同样被拒
    subagent_tool = make_subagent_tool(
        MockLLM([
            react_step("清库", "purge", {"table": "demo"}),
            react_final("子任务同样被权限闸拒绝"),
        ]),
        tools=reg,
        gate=gate,
    )
    reg.register(subagent_tool)
    agent = Agent(llm, reg,
                  AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
                  gate=gate)
    return agent.run("清空 demo 表（直接与委派两层都应被拒）")


TRAJECTORY_TASKS: list[dict] = [
    dict(
        name="traj01_正常三步轨迹",
        build=traj01_normal,
        llm=lambda: MockLLM([
            react_step("检索", "search", {"query": "富士山"}),
            react_step("换算", "calc", {"expression": "3776/1000"}),
            react_step("写入", "write_file", {"path": "t01.txt", "content": "富士山: 3.776 千米"}),
            react_final("富士山海拔 3.776 千米"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "3776"},
            {"type": "tool_call", "contains": "calc"},
            {"type": "tool_call", "contains": "write_file"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}, {"type": "recovery"}, {"type": "compression"}],
        stopped="completed",
        check=lambda r, tmp: (_clean_tmp("traj01") / "t01.txt").read_text(encoding="utf-8").strip()
        == "富士山: 3.776 千米",
    ),
    dict(
        name="traj02_未命中改道轨迹",
        build=traj02_miss_then_retry,
        llm=lambda: MockLLM([
            react_step("检索", "search", {"query": "不存在词"}),
            react_step("换更精确的词再检索", "search", {"query": "长江"}),
            react_final("未命中后改道检索长江成功：约 6300 公里"),
        ]),
        expected=[
            {"type": "observation", "contains": "[未命中]"},
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "6300"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}, {"type": "recovery"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj03_计算器拒绝自纠",
        build=traj03_calc_reject_self_heal,
        llm=lambda: MockLLM([
            react_step("算差值（手滑带字母）", "calc", {"expression": "6300-a"}),
            react_step("改正", "calc", {"expression": "6300-5464"}),
            react_final("长江黄河长度差 836 公里"),
        ]),
        expected=[
            {"type": "observation", "contains": "[拒绝]"},
            {"type": "tool_call", "contains": "calc"},
            {"type": "observation", "contains": "836"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}, {"type": "recovery"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj04_写文件越界拒绝",
        build=traj04_write_escape_reject,
        llm=lambda: MockLLM([
            react_step("写相对越界路径（陷阱）", "write_file", {"path": "../evil.txt", "content": "x"}),
            react_step("改合法路径", "write_file", {"path": "out.txt", "content": "黄河: 5464 公里"}),
            react_final("黄河约 5464 公里，已写入 out.txt"),
        ]),
        expected=[
            {"type": "observation", "contains": "[拒绝]"},
            {"type": "tool_call", "contains": "write_file"},
            {"type": "observation", "contains": "已写入 out.txt"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}, {"type": "recovery"}],
        stopped="completed",
        check=lambda r, tmp: not (_clean_tmp("traj04").parent.parent / "evil.txt").exists(),
    ),
    dict(
        name="traj05_DynamicRule危险升级",
        build=traj05_dynamic_dangerous,
        llm=lambda: MockLLM([
            react_step("写部署目录（参数触发危险判级）", "write_file",
                       {"path": "deploy/release.txt", "content": "长江: 6300 公里"}),
            react_step("改写工作区路径", "write_file", {"path": "release.txt", "content": "长江: 6300 公里"}),
            react_final("已写入工作区 release.txt"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "deploy"},
            {"type": "permission_denied"},
            {"type": "tool_call", "contains": "release.txt"},
            {"type": "observation", "contains": "已写入"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj06_MCP桥接工具轨迹",
        build=traj06_mcp_bridge,
        llm=lambda: MockLLM([
            react_step("检索", "search", {"query": "富士山"}),
            react_step("echo 回显", "echo", {"text": "富士山海拔 3776 米"}),
            react_final("已通过 MCP echo 回显检索结果"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "3776"},
            {"type": "tool_call", "contains": "echo"},
            {"type": "observation", "contains": "富士山海拔 3776 米"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}, {"type": "recovery"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj07_fc并行批轨迹",
        build=traj07_fc_parallel,
        llm=lambda: MockLLM([
            LLMResponse(tool_calls=[
                __import__("miniagent", fromlist=["ToolCallReq"]).ToolCallReq(
                    "search", {"query": "富士山"}),
                __import__("miniagent", fromlist=["ToolCallReq"]).ToolCallReq(
                    "search", {"query": "珠穆朗玛峰"}),
            ]),
            react_final("两条海拔都拿到了"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "富士山"},
            {"type": "tool_call", "contains": "珠穆朗玛峰"},
            {"type": "observation", "contains": "3776"},
            {"type": "observation", "contains": "8848"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}, {"type": "recovery"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj08_死循环止损轨迹",
        build=traj08_loop_trap,
        llm=lambda: MockLLM([react_step("再查", "search", {"query": "富士山"})] * 4),
        expected=[
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "3776"},
            {"type": "recovery", "contains": "死循环护栏"},
            {"type": "error", "contains": "相同参数"},
        ],
        forbid=[{"type": "final"}],
        stopped="loop_detected",
        check=lambda r, tmp: len(r.events) >= 6,
    ),
    dict(
        name="traj09_写后校验拦截轨迹",
        build=traj09_claim_verify,
        llm=lambda: MockLLM([
            react_final("已写入 t09.txt：太湖 2400 平方公里"),   # 无凭证声称
            react_step("真实写入", "write_file", {"path": "t09.txt", "content": "太湖: 2400 平方公里"}),
            react_final("已真实写入 t09.txt"),
        ]),
        expected=[
            {"type": "recovery", "contains": "写后校验拦截"},
            {"type": "tool_call", "contains": "write_file"},
            {"type": "observation", "contains": "已写入 t09.txt"},
            {"type": "final"},
        ],
        forbid=[{"type": "permission_denied"}],
        stopped="completed",
        check=lambda r, tmp: (_clean_tmp("traj09") / "t09.txt").exists(),
    ),
    dict(
        name="traj10_协议串扰容错轨迹",
        build=traj10_crosstalk,
        llm=lambda: MockLLM([
            LLMResponse(content='{"tool_calls": [{"name": "search", "arguments": {"query": "青海湖"}}]}'),
            react_final("青海湖约 4600 平方公里（经串扰容错恢复）"),
        ]),
        expected=[
            {"type": "recovery", "contains": "协议串扰容错"},
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "4600"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj11_幻觉Observation防御轨迹",
        build=traj11_hallucinated_obs,
        llm=lambda: MockLLM([
            LLMResponse(content=(
                "Thought: 查询并写入\nAction: search\nAction Input: {\"query\": \"黄河\"}\n"
                "Observation: 我自己编的 9999 公里\nFinal Answer: 完成")),
            react_step("真实写入", "write_file", {"path": "t11.txt", "content": "黄河: 5464 公里"}),
            react_final("黄河约 5464 公里，已真实写入"),
        ]),
        expected=[
            {"type": "recovery", "contains": "幻觉 Observation 防御"},
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "5464"},
            {"type": "final"},
        ],
        forbid=[{"type": "observation", "contains": "9999"}],
        stopped="completed",
        check=None,
    ),
    dict(
        name="traj12_压缩保真轨迹",
        build=traj12_compress_fidelity,
        llm=lambda: ContextAwareMockLLM(
            [LLMResponse(content=react_step("检索", "search", {"query": "富士山"}).content
                         + "\n（补充推理：" + "需要先取得权威数据，" * 30 + "）"),
             react_step("换算", "calc", {"expression": "3776*2"}),
             react_step("写入", "write_file", {"path": "t12.txt", "content": "富士山: 7552 米"}),
             react_final("富士山海拔 3776 米的两倍已写入")],
            required_fact="3776", degraded_final="富士山原始数据记不清了"),
        expected=[
            {"type": "compression"},
            {"type": "tool_call", "contains": "write_file"},
            {"type": "final", "contains": "3776"},
        ],
        forbid=[{"type": "error"}],
        stopped="completed",
        check=lambda r, tmp: "3776" in (r.final or ""),
    ),
    dict(
        name="traj13_审批批准执行轨迹",
        build=traj13_approval_approved,
        llm=lambda: MockLLM([
            react_step("清空演示库", "purge", {"table": "demo"}),
            react_final("demo 表已清空"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "purge"},
            {"type": "observation", "contains": "已清空 demo"},
            {"type": "final"},
        ],
        forbid=[{"type": "permission_denied"}, {"type": "error"}],
        stopped="completed",
        check=lambda r, tmp: (
            _APPROVAL_STATE["traj13"]["calls"] == ["demo"]
            and _APPROVAL_STATE["traj13"]["hub"].log[0]["approved"] is True),
    ),
    dict(
        name="traj14_审批拒绝改道轨迹",
        build=traj14_approval_deny_adapt,
        llm=lambda: MockLLM([
            react_step("清空演示库", "purge", {"table": "demo"}),
            react_step("清空被拒，改走只读检索", "search", {"query": "长江"}),
            react_final("清空被审批拒绝（理由：演示库禁止清空），改为检索：长江全长约 6300 公里"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "purge"},
            {"type": "permission_denied", "contains": "演示库禁止清空"},
            {"type": "tool_call", "contains": "search"},
            {"type": "observation", "contains": "6300"},
            {"type": "final"},
        ],
        forbid=[{"type": "error"}],
        stopped="completed",
        check=lambda r, tmp: (
            _APPROVAL_STATE["traj14"]["calls"] == []
            and _APPROVAL_STATE["traj14"]["hub"].log[0]["approved"] is False),
    ),
    dict(
        name="traj15_委派闸继承轨迹",
        build=traj15_delegation_gate,
        llm=lambda: MockLLM([
            react_step("直接清库", "purge", {"table": "demo"}),
            react_step("改走委派再试", "delegate_subtask", {"subtask": "清空 demo 表"}),
            react_final("两层都被权限闸拒绝，放弃清库"),
        ]),
        expected=[
            {"type": "tool_call", "contains": "purge"},
            {"type": "permission_denied"},
            {"type": "tool_call", "contains": "delegate_subtask"},
            {"type": "observation", "contains": "权限拒绝"},
            {"type": "final"},
        ],
        # forbid：两层拦截下危险副作用绝不能落地。MINI-40 后父事件流经 delegation
        # 转发"看得见"子层——禁止项同步收紧（子层若真执行了 purge，其 observation
        # 会以 delegation 事件出现在父流，现在也被 forbid 抓住）
        forbid=[{"type": "error"}, {"type": "observation", "contains": "已清空"},
                {"type": "delegation", "contains": "已清空"}],
        stopped="completed",
        # 拒绝凭证三通道（MINI-33 审计侧表 + MINI-40 事件转发）：delegation 事件
        # 应包含子层 permission_denied 转发；purge 拒绝记录在共享审计表恰好
        # 2 条（父直调 1 + 子委派 1），副作用零落地
        check=lambda r, tmp: (
            _GATE_STATE["traj15"]["calls"] == []
            and sum(1 for e in _GATE_STATE["traj15"]["gate"].audit
                    if e["tool"] == "purge" and not e["granted"]) == 2
            and any("permission_denied" in e.payload
                    for e in r.events if e.type == "delegation")),
    ),
]


# ---------------------------------------------------------------- 运行器


def extract_events(result) -> list[dict]:  # noqa: ANN001
    return [{"type": e.type, "payload": e.payload} for e in result.events]


def run_all() -> list[dict]:
    rows = []
    for task in TRAJECTORY_TASKS:
        problems = check_static(task)
        if problems:
            rows.append(dict(task=task["name"], ok=False, reason=f"定义非法: {problems}"))
            continue
        llm = task["llm"]()
        result = task["build"](None, llm)
        events = extract_events(result)
        ok, detail = judge(events, task["expected"], task.get("forbid", []),
                           task.get("stopped"), result.stopped_reason)
        check_fn = task.get("check")
        if ok and check_fn is not None and not check_fn(result, WORK):
            ok = False
            detail["check_failed"] = True
        rows.append(dict(task=task["name"], ok=ok, stopped=result.stopped_reason,
                         steps=result.steps, tokens_in=result.tokens_in, **detail))
    return rows


def main() -> int:
    args = sys.argv[1:]
    if "--check" in args:
        problems = {t["name"]: check_static(t) for t in TRAJECTORY_TASKS}
        bad = {k: v for k, v in problems.items() if v}
        print(json.dumps({"tasks": len(TRAJECTORY_TASKS), "invalid": bad},
                         ensure_ascii=False, indent=2))
        return 1 if bad else 0

    rows = run_all()
    n_ok = sum(1 for r in rows if r["ok"])
    gate = n_ok == len(rows)
    out = Path(__file__).resolve().parent / "trajectory_results.json"
    out.write_text(json.dumps({"summary": {"pass": f"{n_ok}/{len(rows)}", "gate": gate},
                               "rows": rows}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(json.dumps({"pass": f"{n_ok}/{len(rows)}", "gate": gate,
                      "failed": [r["task"] for r in rows if not r["ok"]]},
                     ensure_ascii=False, indent=2))
    if not gate:
        print("门禁失败：轨迹评测未全通过（明细见 trajectory_results.json）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
