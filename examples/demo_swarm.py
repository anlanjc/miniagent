"""Demo 3：父 Agent 委派子 Agent（独立上下文 + 独立 token 预算）。

场景 2（MINI-33）：委派闸继承——子 Agent 共享父权限闸，子层危险调用被拒后
拒绝计数随摘要头回传父层（审计链在委派层不断链）。
场景 3（MINI-40）：委派子过程可观测——子事件以 delegation 类型转发进父事件流
（"看得见但不进父窗口"：可观测与上下文不污染并存）。

python examples/demo_swarm.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry, tool
from miniagent.permissions import Permission, PermissionConfig, ToolGate
from miniagent.swarm import delegate_tool_timeouts, make_subagent_tool
from tests.conftest import react_final, react_step


def main() -> None:
    # ---- 场景 1：独立上下文 + 独立预算 ----
    print("=== 场景 1：委派与预算隔离 ===")
    # 子 Agent 有自己的 MockLLM 脚本与工具
    @tool
    def lookup(keyword: str) -> str:
        """子 Agent 的查询工具"""
        return "Python 由 Guido van Rossum 于 1991 年发布"

    child_llm = MockLLM([
        react_step("查询", "lookup", {"keyword": "python"}),
        react_final("Python 于 1991 年发布"),
    ])
    subagent_tool = make_subagent_tool(child_llm, tools=ToolRegistry([lookup]), budget_tokens=1200)

    # 父 Agent 把子任务委派出去，只拿回摘要。
    # MINI-1：delegate_subtask 一次调用 = 子 Agent 完整多步循环，工具超时须放行
    # 到推荐缺省 300s（否则真模型下 30s 必超时，孤儿线程继续烧 token）
    parent_llm = MockLLM([
        react_step("委派给子 Agent", "delegate_subtask", {"subtask": "查 Python 的发布年份"}),
        react_final("子 Agent 查到：Python 发布于 1991 年"),
    ])
    parent = Agent(parent_llm, ToolRegistry([subagent_tool]),
                   AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()))
    result = parent.run("查一下 Python 的发布年份")

    for ev in result.events:
        print(f"[{ev.type}] {ev.payload[:130]}")
    print("说明：子过程的事件与上下文留在子 Agent 内部，父窗口只收到摘要报告。")

    # ---- 场景 2（MINI-33）：委派闸继承 ----
    print("\n=== 场景 2：委派闸继承（子 Agent 共享父权限闸）===")
    calls: list = []

    @tool
    def purge(table: str) -> str:
        """危险：清空数据库表"""
        calls.append(table)
        return f"已清空 {table}"

    @tool
    def count_rows(table: str) -> str:
        """只读：统计表行数"""
        return f"{table} 表共 3 行"

    reg = ToolRegistry([count_rows, purge])
    # 无 confirmer：危险工具直接拒绝（不给提示注入留入口）
    gate = ToolGate(PermissionConfig(default=Permission.READ,
                                     classifications={"purge": Permission.DANGEROUS}))
    # 唯一正确接线：把父的同一个 gate 对象传给子（共享审计表与确认通道；
    # 给子新建独立 hub 会产生永不可决的审批）
    gated_subagent = make_subagent_tool(
        MockLLM([react_step("清库", "purge", {"table": "demo"}),
                 react_final("子任务同样被权限闸拒绝")]),
        tools=reg, gate=gate)
    reg.register(gated_subagent)
    gated_parent = Agent(
        MockLLM([react_step("委派清库", "delegate_subtask", {"subtask": "清空 demo 表"}),
                 react_final("子 Agent 报告清库被权限闸拒绝，未执行")]),
        reg, AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()),
        gate=gate)
    result2 = gated_parent.run("委派子 Agent 清空 demo 表")

    for ev in result2.events:
        print(f"[{ev.type}] {ev.payload[:130]}")
    print(f"\n副作用记账（calls 应为空）：{calls}")
    print("共享审计表（子层拒绝也留痕，委派层不断链）：")
    for e in gate.audit:
        print(f"  tool={e['tool']} granted={e['granted']} reason={e['reason']}")

    # ---- 场景 3（MINI-40）：委派子过程可观测——"看得见但不进父窗口" ----
    print("\n=== 场景 3：委派子过程事件转发（delegation 事件）===")
    obs_subagent = make_subagent_tool(
        MockLLM([react_step("查询", "lookup", {"keyword": "python"}),
                 react_final("子任务查到 1991")]),
        tools=ToolRegistry([lookup]), budget_tokens=1200)
    obs_parent = Agent(
        MockLLM([react_step("委派", "delegate_subtask", {"subtask": "查 Python 发布年份"}),
                 react_final("父收到摘要")]),
        ToolRegistry([obs_subagent]),
        AgentConfig(mode="react", tool_timeouts=delegate_tool_timeouts()))
    result3 = obs_parent.run("委派查询任务")

    print("父事件流（子过程事件以 [子Agent] 前缀的 delegation 类型转发进来）：")
    for ev in result3.events:
        print(f"  [{ev.type}] {ev.payload[:90]}")
    print("说明：子过程全程可观测（SSE/记录/trace 同链路可见），但子事件载荷")
    print("与子 thought 原文不进父模型窗口——只有摘要化的最终结果回传父上下文。")


if __name__ == "__main__":
    main()
