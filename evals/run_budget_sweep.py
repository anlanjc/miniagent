"""实验 1（TAKEOVER §2 军令状）：预算敏感性扫描——压缩/硬截断 × 预算点网格。

复用 run_eval 的 run_condition/TASKS（全 mock 确定性，离线可复现）：
- 顶层 import + sys.path 先插 ROOT/EVALS（mini-3 同名包遮蔽教训：
  绝不写 `from evals.run_eval import ...`，任何 sys.path 状态下独立复现）
- 每个预算点独立 workdir 且跑完即删——低预算失败不写文件，防跨预算点残留假 PASS
- 产物独立 artifacts/budget_sweep.json，绝不触碰 eval_results.json 冻结口径
- 全 mock 零现金；n=12 任务，结论不外推（局限见 docs/experiments.md）

扫描语义：预算从 150 扫到 1000，每点跑 B（滚动摘要压缩）与 C（硬截断）两条件
——"压缩不划算"的阈值区间 = C 追平 B（成功率相等）且 B 仍在付摘要开销的预算段。

运行：python evals/run_budget_sweep.py
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(PROJ))

from run_eval import run_condition  # noqa: E402  顶层 import（遮蔽教训）

from miniagent.context import ContextConfig  # noqa: E402

OUT = PROJ / "evals" / "artifacts" / "budget_sweep.json"
BUDGET_POINTS = [150, 200, 260, 320, 400, 500, 700, 1000]


def sweep() -> list[dict]:
    rows: list[dict] = []
    for budget in BUDGET_POINTS:
        workdir = PROJ / "evals" / "artifacts" / "budget_sweep_work" / f"b{budget}"
        try:
            comp = run_condition("B_滚动摘要压缩",
                                 ContextConfig(max_tokens=budget, keep_recent=2),
                                 workdir / "compression")
            trunc = run_condition("C_硬截断",
                                  ContextConfig(max_tokens=budget, keep_recent=2,
                                                allow_compression=False),
                                  workdir / "truncate")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)   # 独立 workdir 用完即删
        strip = lambda d: {k: v for k, v in d.items() if k != "rows"}  # noqa: E731
        rows.append({"budget": budget,
                     "compression": strip(comp),
                     "truncate": strip(trunc)})
        c, t = rows[-1]["compression"], rows[-1]["truncate"]
        print(f"budget={budget:>5}  压缩 {c['success']}（摘要开销 {c['summary_tokens']:>5}，"
              f"触发 {c['compression_fired']}）  截断 {t['success']}")
    return rows


def derive_thresholds(rows: list[dict]) -> dict:
    """从扫描结果推导阈值区间（诚实口径：n=12 的区间，不是普适常数）。"""
    catchup = [r["budget"] for r in rows
               if r["truncate"]["success_rate"] >= r["compression"]["success_rate"]]
    comp_alone = [r["budget"] for r in rows
                  if r["compression"]["success_rate"] > r["truncate"]["success_rate"]]
    return {
        "截断追平压缩的预算点": catchup,
        "压缩严格占优的预算点": comp_alone,
        "压缩全程占优": len(comp_alone) > 0 and not catchup,
    }


def main() -> int:
    rows = sweep()
    out = {
        "meta": {
            "points": BUDGET_POINTS,
            "tasks_per_condition": 12,
            "note": "全 mock 确定性口径；n=12，结论仅适用本任务集（不外推）；"
                    "两条件均 keep_recent=2，压缩条件=ContextConfig 缺省开压缩，"
                    "截断条件=allow_compression=False",
        },
        "rows": rows,
        "thresholds": derive_thresholds(rows),
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n产物已写入 {OUT}（eval_results.json 冻结口径未触碰）")
    print(f"阈值区间：{json.dumps(out['thresholds'], ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
