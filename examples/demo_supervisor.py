"""Demo：Supervisor 多 Agent 拓扑（中心路由 + 能力化 worker + 聚合预算）。

三个场景（零网络：MockLLM + rule 关键词路由）：
① 路由命中——math / search 两个 worker 各接一单（对照：无命中 → RoutingError 可见，不静默回退）；
② 聚合预算——total_budget 打小，worker 实耗超限 → 产出"部分结果 + over_budget"标记，
   再派一单展示跨 worker 聚合记账（rt.spent 累计）；
③ 部分结果——worker 脚本为空（llm_error），stopped_reason 透传归因。
每单打印逐事件账目与 token 账目（tracer 旁路记录，不进模型上下文）。

运行：.venv/Scripts/python examples/demo_supervisor.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry, tool
from miniagent.supervisor import RoutingError, SupervisorRuntime, Worker
from tests.conftest import react_final, react_step


def make_worker(name: str, keywords: tuple[str, ...], script: list,
                tools: list, event_log: list) -> Worker:
    """构造 worker：agent_factory 内挂旁路 tracer，把事件流抄送进 event_log。"""
    llm = MockLLM(script)

    def factory() -> Agent:
        agent = Agent(llm, ToolRegistry(tools), AgentConfig(mode="react"))
        agent.tracers.append(lambda ev, msgs: event_log.append(ev))
        return agent

    return Worker(name=name, description=f"{name} worker", keywords=keywords,
                  agent_factory=factory)


def print_run(rt: SupervisorRuntime, log: list, start: int, out: dict) -> None:
    """打印一单的结果：逐事件账目 + token 账目 + 聚合状态。"""
    for ev in log[start:]:
        print(f"    [{ev.type}] {ev.payload[:70]}")
    print(f"  → 路由={out['worker']}｜本单 {out['tokens']} tok / {out['events']} 事件｜"
          f"累计 {out['spent_total']} tok｜stopped_reason={out['stopped_reason']}"
          f"{'｜⚠ over_budget（部分结果）' if out['over_budget'] else ''}")
    print(f"  → 最终: {out['final']}")


def main() -> None:
    @tool
    def add(a: int, b: int) -> str:
        """两数相加"""
        return str(a + b)

    @tool
    def search(query: str) -> str:
        """模拟检索"""
        return f"找到 3 条关于「{query}」的结果（模拟）"

    print("=" * 74)
    print("场景 ①：路由命中——关键词规则路由，math 与 search 各接一单（路由决策在宿主代码里，"
          "不进模型上下文）")
    log1: list = []
    math_w = make_worker("math", ("计算", "加", "乘"),
                         [react_step("需要计算", "add", {"a": 23, "b": 19}),
                          react_final("23 + 19 = 42")], [add], log1)
    search_w = make_worker("search", ("搜索", "查"),
                           [react_step("需要检索", "search", {"query": "Agent 面试题"}),
                            react_final("Agent 面试高频：Harness / 评测 / 上下文工程")],
                           [search], log1)
    rt1 = SupervisorRuntime(MockLLM([]), [math_w, search_w], total_budget_tokens=6000)
    for task in ("帮我计算 23+19", "帮我搜索 Agent 面试题"):
        print(f"\n  任务: {task}")
        print_run(rt1, log1, len(log1), rt1.run(task))
    print("\n  (对照) 无关键词命中的任务 → RoutingError 显式抛出（路由错误必须可见）：")
    try:
        rt1.route("写一首诗")
    except RoutingError as e:
        print(f"    RoutingError: {e}")

    print("\n" + "=" * 74)
    print("场景 ②：聚合预算——total=150 tok，实耗超限 → 本单即标「部分结果 + over_budget」；"
          "再派一单展示跨 worker 聚合记账")
    log2: list = []
    big_w = make_worker("big", ("长任务",),
                        [react_step(f"第 {i} 步推进{'占位' * 80}", "add", {"a": i, "b": i})
                         for i in range(2)] + [react_final("长任务做完了")], [add], log2)
    light_w = make_worker("light", ("小任务",), [react_final("小任务完成")], [add], log2)
    rt2 = SupervisorRuntime(MockLLM([]), [big_w, light_w], total_budget_tokens=150)
    for task in ("跑一个长任务", "跑一个小任务"):
        print(f"\n  任务: {task}")
        print_run(rt2, log2, len(log2), rt2.run(task))
    print(f"  → 聚合账目 rt.spent = {rt2.spent}（合计 {sum(rt2.spent.values())} tok / 预算 150）")

    print("\n" + "=" * 74)
    print("场景 ③：部分结果——worker 脚本为空（第一次 LLM 调用即 llm_error），"
          "stopped_reason 透传到聚合结果")
    log3: list = []
    broken_w = make_worker("broken", ("必挂",), [], [add], log3)
    rt3 = SupervisorRuntime(MockLLM([]), [broken_w], total_budget_tokens=6000)
    print("\n  任务: 这个任务必挂")
    print_run(rt3, log3, len(log3), rt3.run("这个任务必挂"))

    print("\n" + "=" * 74)
    print("要点：路由在宿主代码（护栏在模型控制之外）｜聚合预算跨 worker 记账、超限=部分结果｜"
          "worker 失败带 stopped_reason 归因——与 miniagent 事件账目体系一脉相承")


if __name__ == "__main__":
    main()
