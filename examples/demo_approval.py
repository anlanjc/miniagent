"""Demo：异步人工审批（挂起-决议-恢复，MINI-27/28）。

三个场景（零网络：MockLLM；决议方用后台线程模拟"人工点批准/拒绝"）：
① 无确认通道——DANGEROUS 工具无 confirmer：拦截在执行闸（未接通道一律拒绝；
   fc 模式下还会从 schema 菜单裁剪，react 菜单保留全量文本——硬调同样被闸拦下，
   permission_denied 可见，不静默）；
② 审批批准——ApprovalHub 挂起 → 决议线程"批准" → 危险工具真执行，
   hub.log 留痕（key/tool/waited_ms）；
③ 审批拒绝——理由回灌（permission_denied 携带"生产表禁止清空"），模型改道
   只读工具收尾，被拒工具副作用不落地。
每场景打印逐事件账目 + hub 审计，与 run 循环事件账目体系一脉相承。

运行：.venv/Scripts/python examples/demo_approval.py
"""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, ApprovalHub, MockLLM, ToolRegistry, tool
from miniagent.permissions import Permission, PermissionConfig, ToolGate
from tests.conftest import react_final, react_step


def make_tools(calls: list):
    """危险 purge（记账副作用）+ 只读 lookup。"""

    @tool
    def purge(table: str) -> str:
        """危险：清空数据库表"""
        calls.append(table)
        return f"已清空 {table}"

    @tool
    def lookup(query: str) -> str:
        """只读查询"""
        return f"命中:{query}"

    return ToolRegistry([purge, lookup])


def dangerous_gate(confirmer):
    return ToolGate(PermissionConfig(classifications={"purge": Permission.DANGEROUS}),
                    confirmer=confirmer)


def spawn_resolver(hub: ApprovalHub, approved: bool, reason: str = "") -> None:
    """决议线程：pending 出现即决议（模拟人工在另一条线程/浏览器里点按钮）。"""

    def _run():
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            pend = hub.pending()
            if pend:
                hub.resolve(pend[0]["key"], approved, reason)
                return
            time.sleep(0.01)

    threading.Thread(target=_run, daemon=True).start()


def print_run(log: list, start: int, result) -> None:
    for ev in log[start:]:
        print(f"    [{ev.type}] {ev.payload[:70]}")
    print(f"  → stopped_reason={result.stopped_reason}｜最终: {result.final}")


def main() -> None:
    print("=" * 74)
    print("场景 ①：无确认通道——DANGEROUS 工具被执行闸拒绝（fc 模式另裁剪 schema 菜单；"
          "react 菜单全量保留，硬调同样被拦——护栏在模型控制之外）")
    calls: list = []
    llm1 = MockLLM([react_step("清理", "purge", {"table": "users"}), react_final("不会到这里")])
    log: list = []
    agent1 = Agent(llm1, make_tools(calls), AgentConfig(mode="react"),
                   gate=dangerous_gate(None))
    agent1.tracers.append(lambda ev, msgs: log.append(ev))
    print("\n  任务: 清空 users 表（无 confirmer）")
    print_run(log, 0, agent1.run("清空 users 表"))
    print(f"  → purge 副作用落地次数: {len(calls)}（0 = 拒绝生效）")

    print("\n" + "=" * 74)
    print("场景 ②：审批批准——hub.confirm 挂起 worker，决议线程批准后放行；"
          "hub.log 留痕（key/tool/waited_ms）")
    calls2: list = []
    hub2 = ApprovalHub(timeout=5.0)
    llm2 = MockLLM([react_step("清理", "purge", {"table": "users"}), react_final("清完了")])
    log2: list = []
    agent2 = Agent(llm2, make_tools(calls2), AgentConfig(mode="react"),
                   gate=dangerous_gate(hub2.confirm))
    agent2.tracers.append(lambda ev, msgs: log2.append(ev))
    spawn_resolver(hub2, True)
    print("\n  任务: 清空 users 表（人工批准）")
    print_run(log2, 0, agent2.run("清空 users 表"))
    print(f"  → purge 副作用: {calls2}｜hub 审计: {hub2.log[0]['key']}/"
          f"{hub2.log[0]['tool']}/approved={hub2.log[0]['approved']}"

          f"/waited={hub2.log[0]['waited_ms']}ms")

    print("\n" + "=" * 74)
    print("场景 ③：审批拒绝——拒绝理由回灌（permission_denied 携带具体原因），"
          "模型改道只读工具收尾，被拒工具副作用不落地")
    calls3: list = []
    hub3 = ApprovalHub(timeout=5.0)
    llm3 = MockLLM([
        react_step("清理", "purge", {"table": "users"}),
        react_step("清空被拒，改走只读查询", "lookup", {"query": "users"}),
        react_final("清空被人工拒绝，已改为只读查询"),
    ])
    log3: list = []
    agent3 = Agent(llm3, make_tools(calls3), AgentConfig(mode="react"),
                   gate=dangerous_gate(hub3.confirm))
    agent3.tracers.append(lambda ev, msgs: log3.append(ev))
    spawn_resolver(hub3, False, reason="生产表禁止清空")
    print("\n  任务: 清空 users 表（人工拒绝）")
    print_run(log3, 0, agent3.run("清空 users 表"))
    print(f"  → purge 副作用落地次数: {len(calls3)}（0 = 拒绝生效）｜"
          f"hub 审计 reason={hub3.log[0]['reason']}")

    print("\n" + "=" * 74)
    print("要点：审批 = confirmer 缝的异步实现（ToolGate.check 二态签名不动、主循环零改动）｜"
          "拒绝不是终止——理由回灌给模型改道｜决议/超时/取消三种唤醒源全留痕于 hub.log｜"
          "服务层接线见 api.py approval_timeout 参数与 POST /runs/{id}/approvals/{key}")


if __name__ == "__main__":
    main()
