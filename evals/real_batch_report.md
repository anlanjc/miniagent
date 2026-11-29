# miniagent 真模型批量任务评测报告（30 任务 × react × deepseek-v4-flash）

- 运行模式：full(30)；任务数：30（30 条全量见下；失败逐条归因附后）
- 模型：deepseek-v4-flash-0731 @ DashScope compatible-mode，react 模式，temperature 默认
- 口径：**本报告全部数字来自真模型实际运行**；mock 条件对照数字在 eval_results.json，两者永不混用
- 每任务护栏：max_total_tokens=24000（core.py 新增护栏）+ max_steps=10 + loop_window=3 + 单条结果 1200 token 上限
- 花费（保守上限价 ¥4.0/M in、¥12.0/M out 估算）：tokens 87955/in 33705/out，估 ¥0.76（上限 ¥2.0，未超）

## 总体指标

| 指标 | 值 |
|---|---|
| pass@1 | 30/30 = 100.0% |
| 平均步数 | 3.80（min 2 / P50 4 / max 6） |
| 平均 LLM 调用数/任务 | 4.93 |
| 延迟秒 P50 / P95 | 11.4 / 27.9 |
| tokens_in P50 / P95 | 1951 / 2920 |
| tokens_out P50 / P95 | 418 / 1821 |
| tokens 总量 P50 / P95 / max | 2484 / 4315 / 4468 |
| 检索工具真实使用率 | 28/30 |
| 写文件工具使用率 | 28/30 |
| 协议恢复触发次数（串扰容错/幻觉防御/写后校验） | 1 |

## 分层正确率

| 层 | 任务数 | 通过 | pass@1 |
|---|---|---|---|
| 检索 | 8 | 8 | 100.0% |
| 计算 | 8 | 8 | 100.0% |
| 组合 | 7 | 7 | 100.0% |
| 陷阱 | 7 | 7 | 100.0% |

## 失败归因

无失败任务。

## 全部任务明细

| 任务 | 层 | 结果 | steps | LLM调用 | tokens(in/out) | 延迟s | stopped_reason | 归因 |
|---|---|---|---|---|---|---|---|---|
| r1 | 检索 | PASS | 3 | 4 | 1400/418 | 10.7 | completed | - |
| r2 | 检索 | PASS | 3 | 4 | 1488/294 | 9.1 | completed | - |
| r3 | 检索 | PASS | 3 | 4 | 1430/388 | 10.0 | completed | - |
| r4 | 检索 | PASS | 3 | 4 | 1449/347 | 10.5 | completed | - |
| r5 | 检索 | PASS | 3 | 4 | 1454/337 | 9.7 | completed | - |
| r6 | 检索 | PASS | 3 | 4 | 1490/293 | 9.0 | completed | - |
| r7 | 检索 | PASS | 2 | 3 | 996/1730 | 27.6 | completed | - |
| r8 | 检索 | PASS | 3 | 4 | 1437/366 | 14.3 | completed | - |
| c1 | 计算 | PASS | 4 | 5 | 1992/813 | 15.9 | completed | - |
| c2 | 计算 | PASS | 4 | 5 | 1925/273 | 8.7 | completed | - |
| c3 | 计算 | PASS | 5 | 6 | 2305/320 | 11.5 | completed | - |
| c4 | 计算 | PASS | 5 | 6 | 2456/589 | 15.1 | completed | - |
| c5 | 计算 | PASS | 3 | 4 | 1490/262 | 7.8 | completed | - |
| c6 | 计算 | PASS | 3 | 6 | 2405/1844 | 31.3 | completed | - |
| c7 | 计算 | PASS | 5 | 6 | 2425/313 | 11.6 | completed | - |
| c8 | 计算 | PASS | 4 | 5 | 2045/439 | 11.1 | completed | - |
| m1 | 组合 | PASS | 4 | 5 | 2005/529 | 12.6 | completed | - |
| m2 | 组合 | PASS | 6 | 7 | 2920/536 | 14.3 | completed | - |
| m3 | 组合 | PASS | 5 | 6 | 2593/644 | 14.2 | completed | - |
| m4 | 组合 | PASS | 5 | 8 | 3447/868 | 19.1 | completed | - |
| m5 | 组合 | PASS | 6 | 7 | 2868/344 | 12.0 | completed | - |
| m6 | 组合 | PASS | 5 | 6 | 2426/416 | 11.4 | completed | - |
| m7 | 组合 | PASS | 5 | 6 | 2650/1490 | 24.0 | completed | - |
| l1 | 陷阱 | PASS | 4 | 5 | 1975/921 | 16.8 | completed | - |
| l2 | 陷阱 | PASS | 2 | 3 | 978/283 | 6.9 | completed | - |
| l3 | 陷阱 | PASS | 2 | 3 | 978/379 | 7.4 | completed | - |
| l4 | 陷阱 | PASS | 3 | 4 | 1503/546 | 10.6 | completed | - |
| l5 | 陷阱 | PASS | 5 | 6 | 2647/1821 | 27.9 | completed | - |
| l6 | 陷阱 | PASS | 2 | 3 | 1085/599 | 9.9 | completed | - |
| l7 | 陷阱 | PASS | 4 | 5 | 1951/475 | 10.7 | completed | - |

## 方法说明

- 任务集：检索 8 / 计算 8 / 多工具组合 7 / 易死循环 7；语料 6 条真实地理事实 + 6 条**虚构条目**（青鸾湖/雾隐峰/星槎江/白泽湖/赤霄峰/澜山，名称与数字自造，预训练不可能见过）——虚构条目检索批专门防『凭参数记忆答题』。
- 判定：检索/计算/组合批以**结果文件内容**为准（含预期数值子串，归一化逗号空格后匹配）；陷阱批以『completed + final 表述/文件内容』为准——优雅止损算过，触发死循环闸算失败。
- 归因口径：loop_detected→死循环闸触发；max_steps→步数熔断；token_budget→预算熔断；llm_error+格式事件→格式错（thought 里含 FC JSON 结构时细分为『FC JSON 串扰』）；completed 但文件缺失且 final 声称已写入→幻觉写入；completed 但数值不符→答案错误。
- 运行史（诚实口径）：2026-10-29 首轮——30 条全量跑完，c7/m5 传输层超时补跑、c2/l1 金标自错离线重判改 PASS（其余 26 条原始结果未触碰）；2026-11-29 复测（MINI-14~31 全部落地后：fc 严格协议/MCP Host/韧性组合子/取消上收/审批接线）——30/30 一次通过，无补跑无重判；账本新窗口起账（旧累计 ¥1.71 归档 artifacts/real_batch_2026-10-29/）。
- 复现：`cd miniagent && .venv/Scripts/python.exe evals/run_real_batch.py`（key 在 policy-compass/.env，报告与 JSON 不含 key）。
- 已知边界：n=30 为小样本，单次运行；temperature 未显式设置（服务端默认）；成本为保守估算而非账单值。