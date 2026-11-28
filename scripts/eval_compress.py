"""压缩保真度评测：20 组长对话，压缩前后对同组事实问题作答，金标=关键事实保留率。

评测口径（mock only，确定性可复跑）：
- 被测对象：miniagent.context.compress_messages（生产压缩链路本体，非模拟）；
- 摘要器：ExtractiveSummarizerLLM——对齐 SUMMARY_PROMPT 保留口径（"必须保留关键事实
  （数字/路径/结论）"）的真实摘要模型模拟：只抽取转录中含事实标志（数字/路径/结论/
  错误/超时等）的句子，按原文顺序装进 summary_max_tokens 预算。摘要在"它看得见的
  转录"范围内工作——转录可见性由被测代码决定，这正是评测要测的保真度链条；
- 作答器：抽取式作答模拟——金标串在压缩后上下文（非 system 消息）可见即视为可答对
  （金标判分口径：压缩后答案仍含金标事实），缺失则判失。压缩前同题作答恒 100%
  （构建期自检保证），因此保留率 = 压缩后命中率；
- 配置：ContextConfig(max_tokens=800, keep_recent=2, summary_max_tokens=380)。

丢失模式归因桶（事实点在数据集内按位置冻结）：
- summary/head：任务陈述内（截断窗内，对照桶）
- summary/mid ：长工具结果中段（截断窗内，对照桶）
- summary/tail：长工具结果尾部（MINI-12 前 _transcript [:500] 截断窗外——真缺陷暴露桶，
  修复后落入 transcript_tail 尾窗）
- recent      ：近窗原文保留区（keep_recent，理论必保桶）

保留率分档：≥0.90 优 / 0.70~0.90 中 / <0.70 差（按组）。

运行：python scripts/eval_compress.py [--out evals/artifacts/compress_fidelity_baseline.json]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from miniagent.context import ContextConfig, compress_messages  # noqa: E402
from miniagent.llm import LLMResponse, estimate_tokens  # noqa: E402

DATASET = ROOT / "evals" / "compress_fidelity.jsonl"
DEFAULT_OUT = ROOT / "evals" / "artifacts" / "compress_fidelity_baseline.json"

CFG = ContextConfig(max_tokens=800, keep_recent=2, summary_max_tokens=380)
SUMMARY_LIMIT = CFG.summary_max_tokens

# 事实标志触发词（对齐 SUMMARY_PROMPT 的保留口径：数字/路径/结论）
SALIENT_RE = re.compile(r"[0-9]|[A-Za-z]{2,}-|/|状态|失败|超时|金额|结论|路径|错误|重试|配额|码")


class ExtractiveSummarizerLLM:
    """mock 摘要器：抽取式摘要模拟（确定性）。只抽含事实标志的句子，预算内按序装填。"""

    def __init__(self, limit: int):
        self.limit = limit

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        prompt = messages[0]["content"]
        marker = "直接输出摘要正文：\n\n"
        hist = prompt.split(marker, 1)[1] if marker in prompt else prompt
        sents = [s for s in re.split(r"(?<=[。！？；])", hist) if s.strip()]
        salient = [s.strip() for s in sents if SALIENT_RE.search(s)]
        kept: list[str] = []
        used = 0
        for s in salient:
            t = estimate_tokens(s)
            if used + t > self.limit:
                break  # 预算按序装填，装满即止（模拟真实摘要的顺序覆盖行为）
            kept.append(s)
            used += t
        body = "；".join(kept) if kept else hist[: self.limit]
        return LLMResponse(
            content=body,
            tokens_in=estimate_tokens(prompt),
            tokens_out=estimate_tokens(body),
        )

    def stream(self, messages: list[dict]):  # 协议占位
        yield ""


def answer_fact(gold: str, messages: list[dict]) -> str:
    """抽取式作答模拟：金标在压缩后上下文可见→答出金标；否则答缺失。"""
    ctx = "\n".join(m.get("content") or "" for m in messages if m.get("role") != "system")
    return gold if gold in ctx else "[上下文缺失]"


def bucket_of(fact: dict, n_messages: int) -> str:
    if fact["loc"] == "recent":
        return "recent"
    return f"summary/{fact['loc']}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--tag", default="baseline",
                    help="产物标签（baseline=修复前口径 / postfix=修复后口径）")
    args = ap.parse_args()

    groups = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    summarizer = ExtractiveSummarizerLLM(SUMMARY_LIMIT)

    per_group: list[dict] = []
    buckets: dict[str, dict] = {}
    # fit 兜底触发的归因收集口（报告节按需启用，当前口径未消费）
    fit_fallback_groups: list[str] = []  # noqa: F841
    dropped_keys_false_positives: list[dict] = []
    dropped_keys_missed: list[dict] = []
    n_facts = pre_hits = post_hits = 0

    for g in groups:
        golds = [f["gold"] for f in g["facts"]]
        messages = g["messages"]
        n_messages = len(messages)

        # 压缩前作答（应全对——数据集构建期已自检，此处复核）
        for f in g["facts"]:
            n_facts += 1
            if answer_fact(f["gold"], messages) == f["gold"]:
                pre_hits += 1
            else:
                raise AssertionError(f"{g['id']}/{f['key']} 压缩前不可答，数据集损坏")

        out, event = compress_messages(messages, summarizer, CFG, keywords=golds)
        assert event is not None, f"{g['id']} 预期内触发压缩，实际未触发"
        assert all("压缩兜底" not in k for k in event.dropped_keys), \
            f"{g['id']} 触发 fit 兜底硬丢，归因被污染（调大 max_tokens 或缩短对话）"

        # 压缩后作答与分桶
        hits = 0
        for f in g["facts"]:
            ok = answer_fact(f["gold"], out) == f["gold"]
            hits += ok
            post_hits += ok
            b = bucket_of(f, n_messages)
            stat = buckets.setdefault(b, {"total": 0, "hit": 0})
            stat["total"] += 1
            stat["hit"] += ok
            # 保留检查信号对账：dropped_keys 误报/漏报
            lost = f["gold"] in event.dropped_keys
            if lost and ok:
                dropped_keys_false_positives.append({"group": g["id"], "key": f["key"]})
            if (not lost) and (not ok):
                dropped_keys_missed.append({"group": g["id"], "key": f["key"]})
        per_group.append({
            "id": g["id"], "domain": g["domain"], "facts": len(g["facts"]),
            "retention": round(hits / len(g["facts"]), 4),
            "lost": [f["key"] for f in g["facts"]
                     if answer_fact(f["gold"], out) != f["gold"]],
            "dropped_keys_signal": list(event.dropped_keys),
            "tokens": {"before": event.before_tokens, "after": event.after_tokens,
                       "summary_in": event.summary_tokens_in, "summary_out": event.summary_tokens_out},
        })

    tiers = {"excellent>=0.90": 0, "mid_0.70-0.90": 0, "poor<0.70": 0}
    for pg in per_group:
        r = pg["retention"]
        tiers["excellent>=0.90" if r >= 0.9 else "mid_0.70-0.90" if r >= 0.7 else "poor<0.70"] += 1

    artifact = {
        "eval": "compress_fidelity",
        "tag": args.tag,
        "date": "2026-11-18",
        "caliber": (
            "mock only：被测对象为 compress_messages 生产链路本体；摘要器=抽取式摘要模拟"
            "（对齐 SUMMARY_PROMPT 保留口径，预算内按序抽取含事实标志句子）；作答器=抽取式"
            "作答模拟（金标串在压缩后上下文可见即判可答）；保留率=压缩后可答事实点占比。"
            "数字为 mock 模拟器口径，非真模型口径。"
        ),
        "config": {"max_tokens": CFG.max_tokens, "keep_recent": CFG.keep_recent,
                   "summary_max_tokens": CFG.summary_max_tokens},
        "groups": len(groups),
        "facts": n_facts,
        "pre_compression_retention": round(pre_hits / n_facts, 4),
        "overall_retention": round(post_hits / n_facts, 4),
        "buckets": {k: {"retention": round(v["hit"] / v["total"], 4), **v}
                    for k, v in sorted(buckets.items())},
        "tiers": tiers,
        "preserve_check_signal": {
            "false_positive_groups": len(dropped_keys_false_positives),
            "false_positives": dropped_keys_false_positives,
            "missed_groups": len(dropped_keys_missed),
            "missed": dropped_keys_missed,
        },
        "per_group": per_group,
    }
    Path(args.out).write_text(json.dumps(artifact, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")

    print(f"[compress_fidelity:{args.tag}] 组={len(groups)} 事实点={n_facts}")
    print(f"  压缩前保留率={artifact['pre_compression_retention']:.2%}（应 100%）")
    print(f"  压缩后总体保留率={artifact['overall_retention']:.2%}")
    for k, v in artifact["buckets"].items():
        print(f"  桶 {k}: {v['retention']:.2%}（{v['hit']}/{v['total']}）")
    print(f"  分档: {tiers}")
    print(f"  保留检查信号: 误报 {len(dropped_keys_false_positives)} 条 / 漏报 {len(dropped_keys_missed)} 条")
    print(f"  产物: {args.out}")


if __name__ == "__main__":
    main()
