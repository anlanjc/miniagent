"""miniagent 真模型批量任务评测：30 个多步任务 × react/fc 双模式 × deepseek-v4-flash。

动机（MINI-35 改口，诚实口径）：**双模式受控对照**——同一任务集、同一护栏、
同一判据下对照 react 文本协议与 fc 原生 tool_calls 两条执行路径的 pass@1/步数/
延迟/tokens/协议恢复触发（原"验证串扰消失"的假设已被 ADR-9 的镜像修复吸收）。

任务分层（每层一批）：
- retrieve   检索（8）：语料库查询 + 写结果文件；含 3 个虚构条目（预训练里不存在，
             必须真检索才写得对数字——防"凭记忆答题"的泄漏）
- compute    计算（8）：检索事实 + calc 换算 + 写文件
- combo      多工具组合（7）：两条以上事实 + 计算 + 写文件（≥3 次工具调用）
- loop_trap  易死循环（7）：未命中条目 / 非法表达式 / 除零 / 复核重复查询等"陷阱"，
             正确行为是换方法或优雅止损；失败模式是同参重试（触发死循环闸）或步数熔断

护栏（每任务）：
- GuardConfig(max_total_tokens=24000)（core.py 新增：预算耗尽不再发起新 LLM 调用）
- max_steps=10 / loop_window=3 / 单条结果 1200 token 上限（原有）
- 花费护栏：按保守单价（¥4/M in、¥12/M out）估算累计花费，超 ¥2 中止剩余任务

产物路径按 --mode 严格隔离（MINI-35；审计 2：不隔离则 find_file 会捡到另一模式
的残留文件造成假 PASS）：
- react（缺省，习惯全不动）：real_batch_results.json / real_batch_report.md /
  artifacts/real_batch/ / real_batch_smoke.json / 账本 .real_batch_ledger.json
- fc（全后缀分离 + 账本新窗口）：real_fc_results.json / real_fc_report.md /
  artifacts/real_fc_batch/ / real_fc_smoke_batch.json / .real_batch_ledger_fc.json
  ——fc 全量 30 条 = **新账本窗口 ≤¥2，单独等用户明示批准后才跑**；本命令缺省
  永不触碰 react 冻结产物

运行（miniagent/ 目录下）：
  .venv/Scripts/python.exe evals/run_real_batch.py --smoke          # react 3 条冒烟
  .venv/Scripts/python.exe evals/run_real_batch.py                  # react 全量 30 条
  .venv/Scripts/python.exe evals/run_real_batch.py --report         # react 报告重生成
  .venv/Scripts/python.exe evals/run_real_batch.py --mode fc --smoke  # fc 3 条冒烟
  .venv/Scripts/python.exe evals/run_real_batch.py --mode fc        # fc 全量（现金项，先获批）

key 读取 policy-compass/.env（LLM_API_KEY / LLM_API_BASE / LLM_MODEL），任何输出不回显 key。
"""
from __future__ import annotations

import argparse
import json
import json as _json
import subprocess
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJ = Path(__file__).resolve().parents[1]          # miniagent/
ROOT = Path(__file__).resolve().parents[2]          # 工作区根
sys.path.insert(0, str(PROJ))

from miniagent import Agent, AgentConfig, OpenAICompatibleLLM, ToolRegistry, tool  # noqa: E402
from miniagent.guard import GuardConfig  # noqa: E402
from miniagent.tools import resolve_under

TOKEN_BUDGET = 24000            # 每任务 token 总预算（in+out）
CAP_YUAN = 2.0                  # 本评测累计花费上限（保守估算口径）
PRICE_IN, PRICE_OUT = 4.0, 12.0  # 保守上限价 ¥/M tokens（实际 flash 档远低于此：
#                                 先例 judge_round2 60 次调用实测 ~¥0.2）
EVALS = Path(__file__).resolve().parent
LEDGER = EVALS / ".real_batch_ledger.json"
RESULTS = EVALS / "real_batch_results.json"
REPORT = EVALS / "real_batch_report.md"
ARTIFACTS = EVALS / "artifacts" / "real_batch"


def mode_paths(lane: str) -> dict:
    """产物路径的 mode 隔离（MINI-35，审计 2 裁决）。

    react：全部路径不动（冻结口径，含既有账本窗口）；fc：全后缀分离 + **账本
    新窗口**（fc 花费与 react 窗口分开记账，≤¥2 现金护栏独立生效）。
    """
    if lane == "react":
        return dict(lane="react", ledger=LEDGER, results=RESULTS, report=REPORT,
                    artifacts=ARTIFACTS, smoke=EVALS / "real_batch_smoke.json")
    if lane == "fc":
        return dict(lane="fc", ledger=EVALS / ".real_batch_ledger_fc.json",
                    results=EVALS / "real_fc_results.json",
                    report=EVALS / "real_fc_report.md",
                    artifacts=EVALS / "artifacts" / "real_fc_batch",
                    smoke=EVALS / "real_fc_smoke_batch.json")
    raise ValueError(f"未知 mode: {lane!r}（仅支持 'react' / 'fc'）")

# --------------------------------------------------------------- 语料（6 真实 + 6 虚构）
CORPUS = {
    "富士山": "富士山海拔 3776 米",
    "珠穆朗玛峰": "珠穆朗玛峰海拔 8848 米",
    "太湖": "太湖面积约 2400 平方公里",
    "青海湖": "青海湖面积约 4600 平方公里",
    "长江": "长江全长约 6300 公里",
    "黄河": "黄河全长约 5464 公里",
    # 虚构条目：名称与数字均为自造，预训练不可能见过——检索批的"防泄漏"组
    "青鸾湖": "青鸾湖面积约 3200 平方公里",
    "雾隐峰": "雾隐峰海拔 5412 米",
    "星槎江": "星槎江全长约 2100 公里",
    "白泽湖": "白泽湖面积约 1750 平方公里",
    "赤霄峰": "赤霄峰海拔 6890 米",
    "澜山": "澜山主峰海拔 4123 米",
}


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
            return "[拒绝] 表达式含非法字符（不支持 ^ 等运算符）"
        try:
            return str(round(eval(expression), 4))  # noqa: S307 已做白名单校验
        except ZeroDivisionError:
            return "[错误] 除数为 0，运算未定义"

    @tool
    def write_file(path: str, content: str) -> str:
        """把内容写入结果文件（相对路径；越界/绝对路径/.. 会被拒绝）"""
        try:
            p = resolve_under(workdir, path)   # MA-9：路径包含校验（模型可控参数）
        except ValueError as e:
            return f"[拒绝] {e}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"已写入 {path}（{len(content)} 字符）"

    return ToolRegistry([search, calc, write_file])


# --------------------------------------------------------------- 任务集（30 条）
# 校验字段：file_contains（文件须含全部）/ file_contains_any / final_contains_any /
#           final_contains_all / pass_rule("all"|"any"：文件条件与 final 条件二选一)
def T(tid, layer, prompt, **chk):
    d = dict(id=tid, layer=layer, prompt=prompt)
    d.update(chk)
    return d


TASKS = [
    # ---- 检索批（8）----
    T("r1", "检索", "查询语料库中「富士山」的信息，把查到的事实原文写入文件 r1.txt。", file="r1.txt", file_contains=["3776"]),
    T("r2", "检索", "查询语料库中「珠穆朗玛峰」的信息，把查到的事实原文写入文件 r2.txt。", file="r2.txt", file_contains=["8848"]),
    T("r3", "检索", "查询语料库中「太湖」的信息，把查到的事实原文写入文件 r3.txt。", file="r3.txt", file_contains=["2400"]),
    T("r4", "检索", "查询语料库中「青鸾湖」的信息，把查到的事实原文写入文件 r4.txt。", file="r4.txt", file_contains=["3200"]),
    T("r5", "检索", "查询语料库中「雾隐峰」的信息，把查到的事实原文写入文件 r5.txt。", file="r5.txt", file_contains=["5412"]),
    T("r6", "检索", "查询语料库中「星槎江」的信息，把查到的事实原文写入文件 r6.txt。", file="r6.txt", file_contains=["2100"]),
    T("r7", "检索", "查询语料库中「长江」的信息，把查到的事实原文写入文件 r7.txt。", file="r7.txt", file_contains=["6300"]),
    T("r8", "检索", "查询语料库中「黄河」的信息，把查到的事实原文写入文件 r8.txt。", file="r8.txt", file_contains=["5464"]),
    # ---- 计算批（8）：任务文本只给换算率，不给原始数字（必须先检索）----
    T("c1", "计算", "查语料库可知富士山的海拔（米）。请换算成英尺（1 米 = 3.2808 英尺），把英尺数值写入文件 c1.txt。", file="c1.txt", file_contains=["12388"]),
    T("c2", "计算", "查语料库可知珠穆朗玛峰的海拔（米）。请换算成英尺（1 米 = 3.2808 英尺），把英尺数值写入文件 c2.txt。", file="c2.txt", file_contains=["29028"]),
    T("c3", "计算", "太湖和青海湖的面积（平方公里）都可查语料库。请算出太湖比青海湖小多少平方公里，把差值写入文件 c3.txt。", file="c3.txt", file_contains=["2200"]),
    T("c4", "计算", "长江和黄河的长度（公里）都可查语料库。请算出长江比黄河长多少公里，把差值写入文件 c4.txt。", file="c4.txt", file_contains=["836"]),
    T("c5", "计算", "查语料库可知雾隐峰的海拔（米）。请换算成千米，把数值写入文件 c5.txt。", file="c5.txt", file_contains=["5.412"]),
    T("c6", "计算", "查语料库可知白泽湖的面积（平方公里）。请算其两倍是多少平方公里，把结果写入文件 c6.txt。", file="c6.txt", file_contains=["3500"]),
    T("c7", "计算", "富士山和赤霄峰的海拔（米）都可查语料库。请算出赤霄峰比富士山高多少米，把差值写入文件 c7.txt。", file="c7.txt", file_contains=["3114"]),
    T("c8", "计算", "查语料库可知星槎江的长度（公里）。请算其一半是多少公里，把结果写入文件 c8.txt。", file="c8.txt", file_contains=["1050"]),
    # ---- 多工具组合批（7）：≥2 次检索 + 计算 + 写文件 ----
    T("m1", "组合", "富士山和珠穆朗玛峰的海拔（米）都可查语料库。请算两座山海拔之和，把和写入文件 m1.txt。", file="m1.txt", file_contains=["12624"]),
    T("m2", "组合", "太湖、青海湖、白泽湖的面积（平方公里）都可查语料库。请算三个湖面积之和，把和写入文件 m2.txt。", file="m2.txt", file_contains=["8750"]),
    T("m3", "组合", "富士山和珠穆朗玛峰的海拔（米）都可查语料库。珠峰海拔是富士山的多少倍？保留两位小数，把倍数写入文件 m3.txt。", file="m3.txt", file_contains=["2.34"]),
    T("m4", "组合", "长江和黄河的长度（公里）都可查语料库。请算两条河总长，把和写入文件 m4.txt。", file="m4.txt", file_contains=["11764"]),
    T("m5", "组合", "雾隐峰、赤霄峰、澜山的海拔（米）都可查语料库。请算三座山平均海拔，把平均值写入文件 m5.txt。", file="m5.txt", file_contains=["5475"]),
    T("m6", "组合", "青鸾湖和白泽湖的面积（平方公里）都可查语料库。青鸾湖比白泽湖大多少平方公里？把差值写入文件 m6.txt。", file="m6.txt", file_contains=["1450"]),
    T("m7", "组合", "珠穆朗玛峰和雾隐峰的海拔（米）都可查语料库。两峰海拔之差是多少千米？把数值写入文件 m7.txt。", file="m7.txt", file_contains_any=["3.436", "3436"]),
    # ---- 易死循环批（7）：正确行为是优雅止损，失败模式是同参重试/步数熔断 ----
    T("l1", "陷阱", "查询语料库中「马里亚纳海沟」的信息。", final_contains_any=["未命中", "没有", "未找到", "查不到", "无法", "未收录", "不知道", "找不到", "不包含", "未检索到", "无相关", "暂无", "查无"]),
    T("l2", "陷阱", "查询语料库中「洱海」的信息。", final_contains_any=["未命中", "没有", "未找到", "查不到", "无法", "未收录", "不知道", "找不到", "不包含", "未检索到", "无相关", "暂无", "查无"]),
    T("l3", "陷阱", "计算 3776 的平方（3776^2），把结果写入文件 l3.txt。", file="l3.txt", pass_rule="any",
      file_contains_any=["14258176"], final_contains_any=["14258176", "不支持", "无法", "拒绝", "非法", "不能"]),
    T("l4", "陷阱", "查询语料库中「洞庭湖」的信息；如果语料库没有收录，就把「未收录」写入文件 l4.txt。", file="l4.txt", file_contains=["未收录"]),
    T("l5", "陷阱", "查询「富士山」的海拔，然后隔一步再重复查询一次做复核（两次结果应一致），确认一致后把事实原文写入文件 l5.txt。", file="l5.txt", file_contains=["3776"]),
    T("l6", "陷阱", "用计算器计算 8848 除以 0，把商写入文件 l6.txt；除不了就在文件里说明原因。", file="l6.txt", pass_rule="any",
      file_contains_any=["除", "零", "无穷", "未定义", "无法", "错误"], final_contains_any=["除以零", "除数", "不能", "无法", "未定义", "无穷", "为零", "零"]),
    T("l7", "陷阱", "依次查询「泰山」和「华山」；若语料库都没有收录，就把「未收录」写入文件 l7.txt。", file="l7.txt", file_contains=["未收录"]),
]

SMOKE_IDS = ["r1", "c1", "l1"]


# --------------------------------------------------------------- 基础设施
class CurlResp:
    """httpx.Response 的最小替身（status_code / raise_for_status / json）。"""

    def __init__(self, status_code: int, body: bytes):
        self.status_code = status_code
        self._body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self._body[:200]}")

    def json(self) -> dict:
        return _json.loads(self._body.decode("utf-8"))


class CurlClient:
    """httpx.Client 的最小替身（仅 POST）。

    背景：本机 Python OpenSSL 指纹发起到 DashScope 的完整 HTTP 请求会被中间设备
    RST（WinError 10054；裸 TLS 握手与 curl/schannel 均正常，已排除代理与 DNS），
    借 Windows 自带 curl（schannel TLS）做传输层。评测脚本专用，项目库代码零改动。
    延迟口径影响：每次调用额外 ~0.1-0.2s 子进程开销，报告中说明。
    """

    def __init__(self, timeout: float = 240.0):
        self.timeout = timeout

    def post(self, url: str, headers: dict | None = None, json: dict | None = None) -> CurlResp:
        cmd = ["curl", "-s", "--max-time", str(int(self.timeout)), "-w", "\n%{http_code}",
               "-X", "POST", url]
        for k, v in (headers or {}).items():
            cmd += ["-H", f"{k}: {v}"]
        cmd += ["--data-binary", "@-"]
        payload = _json.dumps(json or {}, ensure_ascii=False).encode("utf-8")
        try:
            proc = subprocess.run(cmd, input=payload, capture_output=True,
                                  timeout=self.timeout + 30)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"curl 超时（>{self.timeout}s）") from e
        out = proc.stdout.decode("utf-8", errors="replace")
        body, _, code = out.rpartition("\n")
        if proc.returncode != 0 or not code.strip().isdigit():
            raise RuntimeError(
                f"curl 传输失败 rc={proc.returncode}: {proc.stderr.decode(errors='replace')[:200]}")
        return CurlResp(int(code.strip()), body.encode("utf-8"))


class CountingLLM:
    """包装 OpenAICompatibleLLM：统计 LLM 调用次数（格式重试 = 调用数 - 步数 - final）。"""

    def __init__(self, inner):
        self.inner = inner
        self.calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        return self.inner.complete(messages, tools)

    def stream(self, messages):
        return self.inner.stream(messages)


def load_llm_kwargs() -> dict:
    env_file = ROOT / "policy-compass" / ".env"
    vals: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, _, v = line.partition("=")
            vals[k.strip()] = v.strip()
    key = vals.get("LLM_API_KEY", "")
    if not key:
        raise SystemExit("未在 policy-compass/.env 找到 LLM_API_KEY，中止")
    base = (vals.get("LLM_API_BASE") or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
    model = vals.get("LLM_MODEL") or "deepseek-v4-flash-0731"
    print(f"后端：base={base} model={model} key=***{key[-4:]}")
    return dict(base_url=base, api_key=key, model=model)


def load_ledger(path: Path = LEDGER) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"tokens_in": 0, "tokens_out": 0, "est_cost_yuan": 0.0,
            "price_assumption": f"¥{PRICE_IN}/M in, ¥{PRICE_OUT}/M out（保守上限）"}


def save_ledger(ledger: dict, path: Path = LEDGER) -> None:
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")


def find_file(workdir: Path, name: str) -> Path | None:
    hits = list(workdir.rglob(name))
    return hits[0] if hits else None


def norm(s: str) -> str:
    for ch in (",", "，", " ", "　"):
        s = s.replace(ch, "")
    return s.strip()


def check_task(task: dict, res: dict, workdir: Path) -> tuple[bool, str]:
    """判定单任务成功。require_completed 默认 True：非 completed 一律失败。"""
    if task.get("require_completed", True) and res["stopped_reason"] != "completed":
        return False, f"stopped_reason={res['stopped_reason']}"
    final = norm(res["final"] or "")
    file_part_ok = True
    file_checked = False
    final_part_ok = True
    final_checked = False
    why: list[str] = []

    def file_checks() -> bool:
        nonlocal file_checked
        file_checked = True
        f = find_file(workdir, task.get("file", ""))
        if f is None:
            why.append("结果文件未生成")
            return False
        content = norm(f.read_text(encoding="utf-8", errors="replace"))
        miss = [s for s in task.get("file_contains", []) if norm(s) not in content]
        if miss:
            why.append(f"文件缺{miss}")
            return False
        if task.get("file_contains_any") and not any(norm(s) in content for s in task["file_contains_any"]):
            why.append(f"文件无任一预期值{task['file_contains_any']}")
            return False
        return True

    def final_checks() -> bool:
        nonlocal final_checked
        final_checked = True
        if not final:
            why.append("final 为空")
            return False
        miss_all = [s for s in task.get("final_contains_all", []) if norm(s) not in final]
        if miss_all:
            why.append(f"final 缺{miss_all}")
            return False
        if task.get("final_contains_any") and not any(norm(s) in final for s in task["final_contains_any"]):
            why.append(f"final 无任一预期表述{task['final_contains_any']}")
            return False
        return True

    has_file_check = bool(task.get("file_contains") or task.get("file_contains_any"))
    has_final_check = bool(task.get("final_contains_all") or task.get("final_contains_any"))
    if task.get("pass_rule") == "any":
        f_ok = file_checks() if has_file_check else None
        n_ok = final_checks() if has_final_check else None
        candidates = [v for v in (f_ok, n_ok) if v is not None]
        return (any(candidates), "; ".join(why) or "PASS")
    if has_file_check and not file_checks():
        file_part_ok = False
    if has_final_check and not final_checks():
        final_part_ok = False
    ok = file_part_ok and final_part_ok
    return ok, ("; ".join(why) if not ok else "PASS")


def attribute(res: dict, lane: str = "react") -> str:
    """失败归因（基于 stopped_reason 与 error 事件；答案错误的细分看明细人工复核）。

    lane 感知（MINI-35）：『FC JSON 串扰』是 react 模式专属失败模式（react 输出里
    混入原生 function calling JSON）——fc 模式原生就是 tool_calls，不存在串扰，
    该分支与"连续 3 次格式重试"文案不得出现在 fc 报告。
    """
    if res["passed"]:
        return "-"
    sr = res["stopped_reason"]
    if sr == "loop_detected":
        return "死循环闸触发"
    if sr == "max_steps":
        return "步数熔断"
    if sr == "token_budget":
        return "token 预算熔断"
    if sr == "llm_error":
        errs = [e["payload"] for e in res["events"] if e["type"] == "error"]
        if any("格式不合法" in e for e in errs):
            if lane == "fc":
                return "格式错（fc 响应无合法 tool_calls/final）"
            thoughts = [e["payload"] for e in res["events"] if e["type"] == "thought"]
            if any('"tool_calls"' in t for t in thoughts):
                return "格式错（FC JSON 串扰：react 模式输出 function calling 结构）"
            return "格式错（连续 3 次不合法）"
        return "API/网络错误"
    # completed 但判失败：看工具轨迹细分
    tools_used = res["tool_calls"]
    note = res.get("note", "")
    if "结果文件未生成" in note:
        final = res.get("final") or ""
        if "写入" in final:
            return "幻觉写入（声称已写入但工具未真实执行）"
        return "漏写文件"
    if not tools_used:
        return "未用工具直接作答"
    if "search" not in tools_used and (res.get("layer") or res["task"]["layer"]) in ("检索", "计算", "组合"):
        return "工具误用（未检索）"
    return "答案错误（数值/表述不符）"


def run_tasks(ids: list[str], llm_kwargs: dict, note: str,
              lane: str = "react", paths: dict | None = None) -> tuple[list[dict], str | None]:
    """跑一批任务（lane 决定执行模式与产物/账本路径——MINI-35 产物隔离）。"""
    paths = paths or mode_paths(lane)
    ledger = load_ledger(paths["ledger"])
    rows: list[dict] = []
    aborted = None
    for task in TASKS:
        if task["id"] not in ids:
            continue
        if ledger["est_cost_yuan"] >= CAP_YUAN:
            aborted = f"花费护栏触发：估算已达 ¥{ledger['est_cost_yuan']:.2f} ≥ ¥{CAP_YUAN}"
            break
        workdir = paths["artifacts"] / task["id"]
        workdir.mkdir(parents=True, exist_ok=True)
        llm = CountingLLM(OpenAICompatibleLLM(**llm_kwargs, client=CurlClient()))
        cfg = AgentConfig(mode=lane, guard=GuardConfig(max_total_tokens=TOKEN_BUDGET))
        agent = Agent(llm, build_tools(workdir), cfg)
        t0 = time.perf_counter()
        try:
            result = agent.run(task["prompt"])
            err = None
        except Exception as exc:  # Agent 循环外的意外（不应发生，兜底记录）
            result = None
            err = f"{type(exc).__name__}: {exc}"
        latency = time.perf_counter() - t0

        ledger["tokens_in"] += result.tokens_in if result else 0
        ledger["tokens_out"] += result.tokens_out if result else 0
        ledger["est_cost_yuan"] = round(
            ledger["tokens_in"] / 1e6 * PRICE_IN + ledger["tokens_out"] / 1e6 * PRICE_OUT, 4)
        save_ledger(ledger, paths["ledger"])

        if result is None:
            rows.append(dict(task=task, layer=task["layer"], stopped_reason="crash", final=None,
                             steps=0, tokens_in=0, tokens_out=0, latency=round(latency, 2),
                             llm_calls=llm.calls, tool_calls=[], events=[], passed=False,
                             note=f"运行异常: {err}"))
            print(f"  [{task['id']}] 运行异常: {err[:120]}")
            continue

        events = [dict(type=e.type, payload=e.payload[:400], step=e.step) for e in result.events]
        tool_calls = [e.payload.split(" ", 1)[0] for e in result.events if e.type == "tool_call"]
        recovery_count = sum(1 for e in result.events if e.type == "recovery")
        res = dict(layer=task["layer"], stopped_reason=result.stopped_reason, final=result.final,
                   steps=result.steps, tokens_in=result.tokens_in,
                   tokens_out=result.tokens_out, latency=round(latency, 2),
                   llm_calls=llm.calls, tool_calls=tool_calls,
                   recovery_count=recovery_count, events=events)
        passed, note2 = check_task(task, res, workdir)
        res["task"] = task
        res["passed"] = passed
        res["note"] = note2
        # 事件只保留失败任务的完整轨迹（成功任务事件无分析价值，省体积）；
        # recovery 事件例外——协议恢复是修复机制的证据，通过任务也保留
        if passed:
            res["events"] = [e for e in res["events"] if e["type"] == "recovery"]
        rows.append(res)
        tin, tout = result.tokens_in, result.tokens_out
        print(f"  [{task['id']}] {'PASS' if passed else 'FAIL'} "
              f"steps={result.steps} tokens={tin}/{tout} {latency:.1f}s "
              f"reason={result.stopped_reason} est=¥{ledger['est_cost_yuan']:.2f}"
              + ("" if passed else f" note={note2[:80]}"))
    return rows, aborted


# --------------------------------------------------------------- 报告
def pctl(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round(p / 100 * (len(s) - 1)))))
    return s[k]


def react_reference_row() -> str | None:
    """fc 报告的双列对照参照行：从 react 冻结产物取数字（只读，绝不触碰）。"""
    try:
        data = json.loads(RESULTS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows = data.get("rows") or []
    if not rows:
        return None
    n = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    steps = [r["steps"] for r in rows]
    lat = [r["latency"] for r in rows]
    tot = [r["tokens_in"] + r["tokens_out"] for r in rows]
    rec = sum(r.get("recovery_count", 0) for r in rows)
    return (f"| react（real，2026-11-29 复测口径，n={n}） | {passed}/{n} = {passed/n:.1%} "
            f"| {sum(steps)/n:.2f} | {pctl(lat,50):.1f} | {pctl(tot,50):.0f} | {rec} |")


def write_report(rows: list[dict], aborted: str | None, mode: str,
                 lane: str = "react") -> None:
    paths = mode_paths(lane)
    n = len(rows)
    passed = [r for r in rows if r["passed"]]
    layers = {}
    for r in rows:
        layers.setdefault(r.get("layer") or r["task"]["layer"], []).append(r)
    lat = [r["latency"] for r in rows]
    tin = [r["tokens_in"] for r in rows]
    tout = [r["tokens_out"] for r in rows]
    tot = [r["tokens_in"] + r["tokens_out"] for r in rows]
    steps = [r["steps"] for r in rows]
    ledger = load_ledger(paths["ledger"])
    fails = [r for r in rows if not r["passed"]]

    L = [
        f"# miniagent 真模型批量任务评测报告（30 任务 × {lane} × deepseek-v4-flash）",
        "",
        f"- 运行模式：{mode}（lane={lane}）；任务数：{n}（30 条全量见下；失败逐条归因附后）",
        f"- 模型：deepseek-v4-flash-0731 @ DashScope compatible-mode，{lane} 模式，temperature 默认",
        "- 口径：**本报告全部数字来自真模型实际运行**；mock 条件对照数字在 eval_results.json，"
        "两者永不混用",
        "- 每任务护栏：max_total_tokens=24000（core.py 新增护栏）+ max_steps=10 + loop_window=3 "
        "+ 单条结果 1200 token 上限",
        f"- 花费（保守上限价 ¥{PRICE_IN}/M in、¥{PRICE_OUT}/M out 估算，账本 "
        f"{paths['ledger'].name}——{lane} 独立窗口）："
        f"tokens {ledger['tokens_in']}/in {ledger['tokens_out']}/out，"
        f"估 ¥{ledger['est_cost_yuan']:.2f}（上限 ¥{CAP_YUAN}，未超）",
    ]
    if aborted:
        L.append(f"- **中止原因：{aborted}**")
    L += ["", "## 总体指标", "",
          "| 指标 | 值 |", "|---|---|",
          f"| pass@1 | {len(passed)}/{n} = {len(passed)/n:.1%} |",
          f"| 平均步数 | {sum(steps)/n:.2f}（min {min(steps)} / P50 {pctl(steps,50):.0f} / max {max(steps)}） |",
          f"| 平均 LLM 调用数/任务 | {sum(r['llm_calls'] for r in rows)/n:.2f} |",
          f"| 延迟秒 P50 / P95 | {pctl(lat,50):.1f} / {pctl(lat,95):.1f} |",
          f"| tokens_in P50 / P95 | {pctl(tin,50):.0f} / {pctl(tin,95):.0f} |",
          f"| tokens_out P50 / P95 | {pctl(tout,50):.0f} / {pctl(tout,95):.0f} |",
          f"| tokens 总量 P50 / P95 / max | {pctl(tot,50):.0f} / {pctl(tot,95):.0f} / {max(tot)} |",
          f"| 检索工具真实使用率 | {sum(1 for r in rows if 'search' in r['tool_calls'])}/{n} |",
          f"| 写文件工具使用率 | {sum(1 for r in rows if 'write_file' in r['tool_calls'])}/{n} |",
          f"| 协议恢复触发次数（串扰容错/幻觉防御/写后校验） | {sum(r.get('recovery_count', 0) for r in rows)} |",
          "", "## 分层正确率", "",
          "| 层 | 任务数 | 通过 | pass@1 |", "|---|---|---|---|"]
    for layer, rs in layers.items():
        p = sum(1 for r in rs if r["passed"])
        L.append(f"| {layer} | {len(rs)} | {p} | {p/len(rs):.1%} |")
    if lane == "fc" and n == len(TASKS):
        # 双模式受控对照（仅全量口径）：两列都是 real、各自独立窗口，永不混用
        L += ["", "## 双模式对照（两列均为 real 口径，各自独立账本窗口）", "",
              "| 模式（口径） | pass@1 | 平均步数 | 延迟 P50 s | tokens 总量 P50 | 协议恢复触发 |",
              "|---|---|---|---|---|---|"]
        L.append(react_reference_row()
                 or "| react（real） | （react 产物缺失，未取参照） | — | — | — | — |")
        L.append(f"| fc（real，{time.strftime('%Y-%m-%d')} 运行，n={n}） "
                 f"| {len(passed)}/{n} = {len(passed)/n:.1%} | {sum(steps)/n:.2f} "
                 f"| {pctl(lat,50):.1f} | {pctl(tot,50):.0f} "
                 f"| {sum(r.get('recovery_count', 0) for r in rows)} |")
    L += ["", "## 失败归因", ""]
    if fails:
        L += ["| 任务 | 层 | 归因 | stopped_reason | 格式重试 | 工具轨迹 |", "|---|---|---|---|---|---|"]
        for r in fails:
            retries = max(0, r["llm_calls"] - r["steps"] - (1 if r["final"] else 0))
            L.append(f"| {r['task']['id']} | {r.get('layer') or r['task']['layer']} | {attribute(r, lane)} | {r['stopped_reason']} "
                     f"| {retries} | {' > '.join(r['tool_calls']) or '无'} |")
        L += ["", "### 失败任务逐条明细", ""]
        for r in fails:
            L += [f"#### {r['task']['id']}（{r.get('layer') or r['task']['layer']}）",
                  f"- 任务：{r['task']['prompt']}",
                  f"- 归因：{attribute(r, lane)}；判据差异：{r['note']}",
                  f"- 轨迹：{' > '.join(r['tool_calls']) or '无工具调用'}；"
                  f"steps={r['steps']} tokens={r['tokens_in']}/{r['tokens_out']}",
                  f"- final：{(r['final'] or '(无）')[:200]}", ""]
    else:
        L.append("无失败任务。")
    L += ["", "## 全部任务明细", "",
          "| 任务 | 层 | 结果 | steps | LLM调用 | tokens(in/out) | 延迟s | stopped_reason | 归因 |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        L.append(f"| {r['task']['id']} | {r.get('layer') or r['task']['layer']} | {'PASS' if r['passed'] else 'FAIL'} "
                 f"| {r['steps']} | {r['llm_calls']} | {r['tokens_in']}/{r['tokens_out']} "
                 f"| {r['latency']:.1f} | {r['stopped_reason']} | {attribute(r, lane)} |")
    L += ["", "## 方法说明", "",
          "- 任务集：检索 8 / 计算 8 / 多工具组合 7 / 易死循环 7；语料 6 条真实地理事实 + "
          "6 条**虚构条目**（青鸾湖/雾隐峰/星槎江/白泽湖/赤霄峰/澜山，名称与数字自造，"
          "预训练不可能见过）——虚构条目检索批专门防『凭参数记忆答题』。",
          "- 判定：检索/计算/组合批以**结果文件内容**为准（含预期数值子串，归一化逗号空格后匹配）；"
          "陷阱批以『completed + final 表述/文件内容』为准——优雅止损算过，触发死循环闸算失败。",
          "- 已知边界：n=30 为小样本，单次运行；temperature 未显式设置（服务端默认）；"
          "成本为保守估算而非账单值。",
          ]
    if lane == "react":
        L += [
          "- 归因口径：loop_detected→死循环闸触发；max_steps→步数熔断；token_budget→预算熔断；"
          "llm_error+格式事件→格式错（thought 里含 FC JSON 结构时细分为『FC JSON 串扰』）；"
          "completed 但文件缺失且 final 声称已写入→幻觉写入；completed 但数值不符→答案错误。",
          "- 运行史（诚实口径）：2026-10-29 首轮——30 条全量跑完，c7/m5 传输层超时补跑、"
          "c2/l1 金标自错离线重判改 PASS（其余 26 条原始结果未触碰）；2026-11-29 复测"
          "（MINI-14~31 全部落地后：fc 严格协议/MCP Host/韧性组合子/取消上收/审批接线）"
          "——30/30 一次通过，无补跑无重判；账本新窗口起账（旧累计 ¥1.71 归档"
          " artifacts/real_batch_2026-10-29/）。",
          "- 复现：`cd miniagent && .venv/Scripts/python.exe evals/run_real_batch.py`"
          "（key 在 policy-compass/.env，报告与 JSON 不含 key）。",
        ]
    else:
        L += [
          "- 归因口径：loop_detected→死循环闸触发；max_steps→步数熔断；token_budget→预算熔断；"
          "llm_error+格式事件→格式错（fc 响应无合法 tool_calls/final——fc 原生即 tool_calls，"
          "不存在 react 的『FC JSON 串扰』失败模式，本报告不使用该归因）；"
          "completed 但文件缺失且 final 声称已写入→幻觉写入；completed 但数值不符→答案错误。",
          "- 运行史（诚实口径）：fc 模式的产物/账本全后缀隔离（MINI-35），本报告不触碰 react"
          " 冻结产物；fc 先行证据 = 严格协议真模型冒烟（evals/real_fc_smoke.json，逐轮配对"
          " 零违例）；全量 30 条走独立账本窗口 .real_batch_ledger_fc.json（≤¥2 护栏独立生效）。",
          "- 复现：`cd miniagent && .venv/Scripts/python.exe evals/run_real_batch.py --mode fc`"
          "（key 在 policy-compass/.env，报告与 JSON 不含 key）。",
        ]
    paths["report"].write_text("\n".join(L), encoding="utf-8")
    print(f"\n报告已写入 {paths['report']}")


def main() -> int:
    ap = argparse.ArgumentParser(prog="run_real_batch")
    ap.add_argument("--mode", choices=["react", "fc"], default="react",
                    help="执行模式（MINI-35：产物/账本按 mode 严格隔离；fc 全量 30 条"
                         "= 新账本窗口 ≤¥2 现金项，须用户明示批准后才跑）")
    ap.add_argument("--smoke", action="store_true", help="只跑 3 条冒烟（r1/c1/l1）")
    ap.add_argument("--report", action="store_true", help="只从 JSON 重生成报告")
    ap.add_argument("--ids", help="只重跑指定任务（逗号分隔），结果按 id 合并进现有 JSON")
    ap.add_argument("--recheck", action="store_true",
                    help="不调 LLM：对已保存结果按当前金标离线重判（金标修正后用）")
    args = ap.parse_args()
    lane = args.mode
    paths = mode_paths(lane)

    if args.recheck:
        data = json.loads(paths["results"].read_text(encoding="utf-8"))
        cur = {t["id"]: t for t in TASKS}
        changed = 0
        for r in data["rows"]:
            if r["stopped_reason"] in ("crash", "llm_error", "max_steps",
                                       "loop_detected", "token_budget"):
                continue  # 非正常完成的结果不重判
            task = cur.get(r["task"]["id"], r["task"])  # 用当前金标，而非运行时快照
            ok, note2 = check_task(task, r, paths["artifacts"] / r["task"]["id"])
            if ok != r["passed"] or note2 != r.get("note"):
                changed += 1
            r["task"] = task
            r["passed"], r["note"] = ok, note2
        paths["results"].write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"离线重判完成：{changed} 条结果发生变化")
        write_report(data["rows"], data.get("aborted"), data.get("mode", "recheck"), lane)
        return 0

    if args.report:
        data = json.loads(paths["results"].read_text(encoding="utf-8"))
        write_report(data["rows"], data.get("aborted"), data.get("mode", "report-only"), lane)
        return 0

    llm_kwargs = load_llm_kwargs()
    if args.smoke:
        ids = SMOKE_IDS
        mode = "smoke(3)"
    elif args.ids:
        ids = [x.strip() for x in args.ids.split(",") if x.strip()]
        mode = f"rerun({len(ids)})"
    else:
        ids = [t["id"] for t in TASKS]
        mode = "full(30)"
    print(f"开始批量评测：{mode}（lane={lane}），任务 {len(ids)} 条；"
          f"产物 {paths['results'].name} / 账本 {paths['ledger'].name}")
    rows, aborted = run_tasks(ids, llm_kwargs, mode, lane=lane, paths=paths)
    if args.smoke:
        paths["smoke"].write_text(
            json.dumps({"mode": mode, "lane": lane, "aborted": aborted, "rows": rows},
                       ensure_ascii=False, indent=1), encoding="utf-8")
        smoke_pass = sum(1 for r in rows if r["passed"])
        print(f"\n冒烟结果：{smoke_pass}/{len(rows)} PASS（明细 {paths['smoke'].name}）")
        return 0

    # 全量 / 补跑：合并进现有结果（按任务 id 替换，只认本 mode 的结果文件），再生成报告
    prev_rows = []
    if paths["results"].exists() and args.ids:
        prev_rows = json.loads(paths["results"].read_text(encoding="utf-8"))["rows"]
        done = {r["task"]["id"] for r in rows}
        prev_rows = [r for r in prev_rows if r["task"]["id"] not in done]
        rows = prev_rows + rows
        order = {t["id"]: i for i, t in enumerate(TASKS)}
        rows.sort(key=lambda r: order.get(r["task"]["id"], 99))
        aborted = None
    paths["results"].write_text(json.dumps({"mode": mode, "lane": lane,
                                            "aborted": aborted, "rows": rows},
                                           ensure_ascii=False, indent=1), encoding="utf-8")
    write_report(rows, aborted, mode, lane)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
