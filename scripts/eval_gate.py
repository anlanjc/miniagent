"""评测门禁统一出口（MINI-21，对齐 askbi "评测失败显式 exit 1"语义）。

串三个 mock 确定性评测并校验冻结口径，任一劣化 SystemExit(1)：
1. run_eval.py        → A 12/12 / B 12/12 / C 10/12（压缩 12/12 vs 硬截断 10/12 的对照语义）
2. eval_compress.py   → overall_retention == 1.00（MINI-12 postfix 口径，tail 桶不再归零）
3. run_trajectory.py  → 15 条机制路径全过（脚本自身已 SystemExit 门禁，这里复核 JSON）

此前三个评测都只产报告不挡合并——CI 恒绿的假门禁。门禁阈值是冻结口径的
精确匹配（全 mock 无网络，确定性可复现），劣化即说明行为漂移，挡合并归因。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALS = ROOT / "evals"
ARTIFACTS = EVALS / "artifacts"

FAILURES: list[str] = []


def run_step(label: str, cmd: list[str]) -> None:
    print(f"\n===== {label} =====")
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300)
    tail = (proc.stdout or "").strip().splitlines()[-8:]
    print("\n".join(tail))
    if proc.returncode != 0:
        FAILURES.append(f"{label}: 退出码 {proc.returncode}\n{(proc.stderr or '')[-500:]}")
    return proc


def check_eval_results() -> None:
    data = json.loads((EVALS / "eval_results.json").read_text(encoding="utf-8"))
    # 期望值与产物同口径：eval_results.json 的 success_rate 经 round(., 4) 落盘，
    # 期望值必须同样取整（10/12 全精度 0.8333...3 ≠ 0.8333——门禁首演即自证会红）
    expect = {"A_无预算上限": 1.0, "B_滚动摘要压缩": 1.0,
              "C_硬截断": round(10 / 12, 4)}
    for cond in data["summary"]:
        name, rate = cond["condition"], cond["success_rate"]
        want = expect.get(name)
        if want is None:
            FAILURES.append(f"run_eval: 出现未知条件 {name}")
        elif abs(rate - want) > 1e-9:
            FAILURES.append(f"run_eval: {name} 成功率 {rate} != 冻结口径 {want}")


def check_compress_fidelity(out_path: Path) -> None:
    data = json.loads(out_path.read_text(encoding="utf-8"))
    ret = data.get("overall_retention")
    if ret != 1.0:
        FAILURES.append(f"压缩保真: overall_retention {ret} != 1.0（MINI-12 postfix 口径）")
    tail = (data.get("buckets") or {}).get("summary/tail", {}).get("retention")
    if tail != 1.0:
        FAILURES.append(f"压缩保真: tail 桶 {tail} != 1.0（MINI-12 修复的对象桶）")


def check_trajectory() -> None:
    data = json.loads((EVALS / "trajectory_results.json").read_text(encoding="utf-8"))
    summary = data.get("summary") or {}
    if not summary.get("gate") or summary.get("pass") != "15/15":
        FAILURES.append(f"轨迹评测: {summary.get('pass')} != 15/15")


def main() -> int:
    ARTIFACTS.mkdir(exist_ok=True)
    run_step("三条件对照评测", [sys.executable, "evals/run_eval.py"])
    check_eval_results()
    fidelity_out = ARTIFACTS / "compress_fidelity_ci.json"
    run_step("压缩保真度评测",
             [sys.executable, "scripts/eval_compress.py", "--tag", "ci",
              "--out", str(fidelity_out)])
    check_compress_fidelity(fidelity_out)
    run_step("轨迹评测", [sys.executable, "evals/run_trajectory.py"])
    check_trajectory()

    if FAILURES:
        print("\n===== 门禁失败 =====", file=sys.stderr)
        for f in FAILURES:
            print(f"- {f}", file=sys.stderr)
        return 1
    print("\n===== 评测门禁全过（三条件对照 + 压缩保真 + 轨迹）=====")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
