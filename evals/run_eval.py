"""miniagent 任务评测（全确定性 mock，可离线复现）。

三种对照条件 × 12 个多步任务：
- A 无预算上限（baseline）
- B 滚动摘要压缩（allow_compression=True，小预算强制触发）
- C 硬截断（allow_compression=False，同预算）

其中 2 个任务的成功判据依赖"早期步骤查到的事实仍可被最终回答引用"——
这正是截断会丢、压缩（带信息保留检查）能保的信息。模拟模型在上下文
缺失该事实时给出退化答案（ContextAwareMockLLM）。

运行：python evals/run_eval.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent import Agent, AgentConfig, LLMResponse, MockLLM, ToolRegistry, tool
from miniagent.context import ContextConfig
from miniagent.tools import resolve_under
from tests.conftest import react_final, react_step

# ---------------------------------------------------------------- 工具集

CORPUS = {
    "富士山": "富士山海拔 3776 米",
    "珠穆朗玛峰": "珠穆朗玛峰海拔 8848 米",
    "太湖": "太湖面积约 2400 平方公里",
    "青海湖": "青海湖面积约 4600 平方公里",
    "长江": "长江全长约 6300 公里",
    "黄河": "黄河全长约 5464 公里",
}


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
            p = resolve_under(tmp, path)   # MA-9：路径包含校验（模型可控参数）
        except ValueError as e:
            return f"[拒绝] {e}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"已写入 {path}（{len(content)} 字符）"

    return ToolRegistry([search, calc, write_file])


# ---------------------------------------------------------------- 条件感知 MockLLM

class ContextAwareMockLLM(MockLLM):
    """最后一步回答前检查上下文里是否还有 required_fact。

    模拟真实模型行为：信息还在上下文里就能引用，被丢了就只能编/答不知道。
    """

    def __init__(self, script, required_fact: str | None, degraded_final: str):
        super().__init__(script)
        self.required_fact = required_fact
        self.degraded_final = degraded_final

    def complete(self, messages, tools=None):
        if self.required_fact and len(self._script) == 1:
            context_text = "\n".join(m.get("content") or "" for m in messages)
            if self.required_fact not in context_text:
                self._script[-1] = LLMResponse(content=f"Final Answer: {self.degraded_final}")
        return super().complete(messages, tools)


# ---------------------------------------------------------------- 任务集

def task_script(fact_query: str, fact: str, expr: str, result: str, filename: str,
                depends_on_fact: bool) -> tuple[list[LLMResponse], str | None, str]:
    """构造一个 3 步任务的脚本：检索 → 换算 → 写文件。

    depends_on_fact=True 时最终答案必须引用检索事实（压缩保留检查的对象）。
    """
    key = fact_query
    number = next((tok for tok in fact.split() if tok.replace(".", "", 1).isdigit()), fact)
    script = [
        react_step(f"先检索 {key}", "search", {"query": key}),
        react_step("按公式换算", "calc", {"expression": expr}),
        react_step("写入结果", "write_file", {"path": filename, "content": f"{key}: {result}"}),
        react_final(f"{key} 的换算结果为 {result}（原始数据：{fact}）"),
    ]
    required = number if depends_on_fact else None
    degraded = f"{key} 的换算结果记不清了，原始数据已丢失"
    return script, required, degraded


class CannedSummarizer:
    """确定性摘要器：固定输出（包含关键事实，模拟一个合格的摘要 LLM）。

    独立于主循环 provider；累计摘要调用的真实 token 开销供总账使用。
    """

    def __init__(self, summary_text: str):
        self.summary_text = summary_text
        self.tokens_used = 0

    def complete(self, messages, tools=None):
        from miniagent.llm import estimate_tokens

        self.tokens_used += sum(estimate_tokens(m.get("content") or "") for m in messages)
        self.tokens_used += estimate_tokens(self.summary_text)
        return LLMResponse(content=self.summary_text)

    def stream(self, messages):
        yield self.summary_text


TASKS: list[dict] = [
    dict(name="t01_富士山英尺换算", fact_query="富士山", expr="3776*3.2808/1000", result="12.3887 千英尺", file="t01.txt", depends=False),
    dict(name="t02_珠峰英尺换算", fact_query="珠穆朗玛峰", expr="8848*3.2808", result="29027.08 英尺", file="t02.txt", depends=False),
    dict(name="t03_太湖青海湖面积差", fact_query="太湖", expr="4600-2400", result="2200 平方公里", file="t03.txt", depends=False),
    dict(name="t04_长江黄河长度差", fact_query="长江", expr="6300-5464", result="836 公里", file="t04.txt", depends=False),
    dict(name="t05_富士山米数引用", fact_query="富士山", expr="3776*2", result="7552 米", file="t05.txt", depends=True),
    dict(name="t06_太湖面积引用", fact_query="太湖", expr="2400/2", result="1200 平方公里", file="t06.txt", depends=False),
    dict(name="t07_珠峰米数引用", fact_query="珠穆朗玛峰", expr="8848/2", result="4424 米", file="t07.txt", depends=True),
    dict(name="t08_青海湖面积引用", fact_query="青海湖", expr="4600*2", result="9200 平方公里", file="t08.txt", depends=False),
    dict(name="t09_长江长度引用", fact_query="长江", expr="6300/3", result="2100 公里", file="t09.txt", depends=False),
    dict(name="t10_黄河长度引用", fact_query="黄河", expr="5464*3", result="16392 公里", file="t10.txt", depends=False),
    dict(name="t11_富士山再引用", fact_query="富士山", expr="3776+1000", result="4776 米", file="t11.txt", depends=False),
    dict(name="t12_青海湖减半", fact_query="青海湖", expr="4600/4", result="1150 平方公里", file="t12.txt", depends=False),
]


def make_llm(task: dict, pad_long_context: bool) -> MockLLM:
    fact = CORPUS[task["fact_query"]]
    script, required, degraded = task_script(
        task["fact_query"], fact, task["expr"], task["result"], task["file"], task["depends"]
    )
    if pad_long_context:
        # 把中间步骤的思考拉长，保证小预算下确实触发压缩/截断
        script = [
            LLMResponse(content=script[0].content + "\n（补充推理：" + "需要先取得权威数据，" * 30 + "）"),
            *script[1:],
        ]
    return ContextAwareMockLLM(script, required_fact=required, degraded_final=degraded)


def run_condition(label: str, cfg: ContextConfig, workdir: Path) -> dict:
    rows = []
    for task in TASKS:
        tmp = workdir / task["name"]
        tmp.mkdir(parents=True, exist_ok=True)
        fact = CORPUS[task["fact_query"]]
        summarizer = CannedSummarizer(f"摘要：已检索到 {fact}；换算与写入步骤已完成")
        agent = Agent(make_llm(task, pad_long_context=True), build_tools(tmp),
                      AgentConfig(mode="react", context=cfg), summarizer=summarizer)
        result = agent.run(f"检索并换算：{task['fact_query']}，结果写入 {task['file']}")
        written = (tmp / task["file"]).read_text(encoding="utf-8") if (tmp / task["file"]).exists() else ""
        expected = f"{task['fact_query']}: {task['result']}"
        # 依赖事实的任务：检查最终答案里是否保留了原始数据；独立任务：检查文件内容
        if task["depends"]:
            ok = bool(result.final) and fact in result.final
        else:
            ok = written.strip() == expected
        compressed = any(e.type == "compression" for e in result.events)
        rows.append(dict(task=task["name"], ok=ok, tokens_in=result.tokens_in,
                         summary_tokens=summarizer.tokens_used,
                         steps=result.steps, compressed=compressed))
    n_ok = sum(r["ok"] for r in rows)
    return dict(condition=label, success=f"{n_ok}/{len(rows)}", success_rate=round(n_ok / len(rows), 4),
                total_tokens_in=sum(r["tokens_in"] for r in rows),
                summary_tokens=sum(r["summary_tokens"] for r in rows),
                compression_fired=sum(r["compressed"] for r in rows), rows=rows)


def main() -> None:
    workdir = Path(__file__).resolve().parent / "artifacts"
    workdir.mkdir(exist_ok=True)
    results = [
        run_condition("A_无预算上限", ContextConfig(max_tokens=10**9, keep_recent=4), workdir),
        run_condition("B_滚动摘要压缩", ContextConfig(max_tokens=260, keep_recent=2), workdir),
        run_condition("C_硬截断", ContextConfig(max_tokens=260, keep_recent=2, allow_compression=False), workdir),
    ]
    summary = [{k: v for k, v in r.items() if k != "rows"} for r in results]
    out = Path(__file__).resolve().parent / "eval_results.json"
    out.write_text(json.dumps({"summary": summary, "detail": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n明细已写入 {out}")


if __name__ == "__main__":
    main()
