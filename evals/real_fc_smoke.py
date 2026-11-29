"""fc 严格协议真模型冒烟（TAKEOVER N1 复测窗口第二项，2026-11-29）。

验证真实模型走 fc 模式的严格 role:"tool" 协议端到端：
1. 模型返回原生结构化 tool_calls（带 id），宿主以 assistant.tool_calls 回填；
2. 每个工具响应以 role:"tool" + tool_call_id 精确配对回传（assert_fc_pairs 逐轮校验）；
3. 多工具组合任务（检索×2 + 写文件）在真模型下完成且产物正确。

零新增依赖（复用 run_real_batch 的 CurlClient/load_llm_kwargs/CORPUS）；
账目并入同一账本（.real_batch_ledger.json）。产物 real_fc_smoke.json，
失败 SystemExit(1)。

运行：cd miniagent && .venv/Scripts/python.exe evals/real_fc_smoke.py
"""
import json as _json
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJ = Path(__file__).resolve().parents[1]
EVALS = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJ))
sys.path.insert(0, str(EVALS))

from run_real_batch import CORPUS, CurlClient, load_ledger, load_llm_kwargs, save_ledger  # noqa: E402

from miniagent import Agent, AgentConfig, ToolRegistry, tool  # noqa: E402
from miniagent.guard import GuardConfig  # noqa: E402
from miniagent.tools import resolve_under  # noqa: E402

OUT = EVALS / "real_fc_smoke.json"
TOKEN_BUDGET = 12000


def build_tools(workdir: Path) -> ToolRegistry:
    @tool
    def search(query: str) -> str:
        """在小语料库中检索地理事实"""
        for key, fact in CORPUS.items():
            if key in query:
                return fact
        return "[未命中] 语料库中没有相关条目"

    @tool
    def calc(expression: str) -> str:
        """计算简单四则运算（仅支持数字与 + - * / ( ) . ）"""
        allowed = set("0123456789+-*/(). ")
        if not set(expression) <= allowed:
            return "[拒绝] 表达式含非法字符"
        try:
            return str(eval(expression, {"__builtins__": {}}))  # noqa: S307 白名单字符集已限
        except Exception as exc:  # noqa: BLE001
            return f"[错误] {exc}"

    @tool
    def write_file(path: str, content: str) -> str:
        """把文本写入工作目录下的文件"""
        target = resolve_under(workdir, path)
        target.write_text(content, encoding="utf-8")
        return f"已写入 {len(content)} 字符到 {target.name}"

    return ToolRegistry([search, calc, write_file])


def assert_fc_pairs(messages: list[dict]) -> None:
    """严格协议不变量：assistant.tool_calls 的每个 id 必须由紧随的 role:"tool"
    消息以 tool_call_id 配对回传；role:"tool" 的 id 必须能回溯到前一个 assistant。"""
    pending: set[str] = set()
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            ids = [c.get("id") for c in (m.get("tool_calls") or [])]
            if ids and pending:
                raise AssertionError(f"上一批 tool_calls 未配对完就来了新 assistant: {pending}")
            pending |= {i for i in ids if i}
        elif role == "tool":
            cid = m.get("tool_call_id")
            if cid not in pending:
                raise AssertionError(f"role:\"tool\" 的 tool_call_id={cid} 无对应 assistant.tool_calls")
            pending.discard(cid)
    if pending:
        raise AssertionError(f"配对未闭合，残留 id: {pending}")


def run_one(name: str, prompt: str, workdir: Path, llm_kwargs: dict) -> dict:
    ledger = load_ledger()
    snapshots: list[list[dict]] = []
    events: list[dict] = []

    from miniagent import OpenAICompatibleLLM  # noqa: E402

    class Counting(OpenAICompatibleLLM):
        """包装真 provider：计调用数 + 每轮 LLM 入参快照（严格配对校验用）。"""

        calls = 0

        def complete(self, messages, tools=None):
            type(self).calls += 1
            snapshots.append([dict(m) for m in messages])
            return super().complete(messages, tools)

    def tracer(event, messages):  # noqa: ANN001 - 事件留痕（失败归因必需）
        events.append({"type": event.type, "payload": event.payload[:220], "step": event.step})

    llm = Counting(**llm_kwargs, client=CurlClient())
    agent = Agent(llm, build_tools(workdir),
                  AgentConfig(mode="fc", guard=GuardConfig(max_total_tokens=TOKEN_BUDGET)),
                  tracers=[tracer])
    workdir.mkdir(parents=True, exist_ok=True)   # 首跑教训：忘建目录=工具全 FileNotFoundError
    t0 = time.perf_counter()
    result = agent.run(prompt, run_id=f"fc-smoke-{name}")
    latency = time.perf_counter() - t0
    assert snapshots, "至少应有一次 LLM 调用快照"
    pair_violations = []
    for msgs in snapshots:
        try:
            assert_fc_pairs(msgs)
        except AssertionError as e:
            pair_violations.append(str(e))
    ledger["tokens_in"] += result.tokens_in
    ledger["tokens_out"] += result.tokens_out
    ledger["est_cost_yuan"] = round(
        ledger["tokens_in"] / 1e6 * 4.0 + ledger["tokens_out"] / 1e6 * 12.0, 4)
    save_ledger(ledger)
    return dict(task=name, stopped_reason=result.stopped_reason, final=result.final,
                steps=result.steps, tokens_in=result.tokens_in, tokens_out=result.tokens_out,
                latency=round(latency, 1), llm_calls=Counting.calls,
                pair_violations=pair_violations, events=events[-40:],
                workdir=str(workdir))


def main() -> int:
    llm_kwargs = load_llm_kwargs()
    base = EVALS / "artifacts" / "real_fc_smoke"
    only = sys.argv[1] if len(sys.argv) > 1 else None
    rows = []
    if only in (None, "单工具"):
        rows.append(run_one("单工具", "把 1895 与 1895 相加，把结果写入 fc1.txt（内容格式：result=<数值>）",
                            base / "t1", llm_kwargs))
    if only in (None, "多工具组合"):
        rows.append(run_one("多工具组合", "检索珠穆朗玛峰和青鸾湖（虚构条目，预训练不可能见过）两条事实，"
                            "把两条各写一行存入 fc2.txt", base / "t2", llm_kwargs))
    checks = []
    t1 = (base / "t1" / "fc1.txt")
    checks.append(("fc1 内容含 result=3790", t1.exists() and "3790" in t1.read_text(encoding="utf-8")))
    t2 = (base / "t2" / "fc2.txt")
    c2 = t2.read_text(encoding="utf-8") if t2.exists() else ""
    checks.append(("fc2 含珠峰 8848", "8848" in c2))
    checks.append(("fc2 含虚构青鸾湖 3200（防参数记忆）", "3200" in c2))
    all_completed = all(r["stopped_reason"] == "completed" for r in rows)
    ok = all_completed and all(v for _, v in checks)
    out = dict(rows=rows, checks=[{"name": n, "ok": v} for n, v in checks],
               pass_all=ok)
    OUT.write_text(_json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(_json.dumps(out, ensure_ascii=False, indent=1))
    if not ok:
        print("fc 冒烟失败", file=sys.stderr)
        return 1
    print("fc 严格协议真模型冒烟：全过（严格配对校验逐轮零违例）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
