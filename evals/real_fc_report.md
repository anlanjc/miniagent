# miniagent 真模型批量任务评测报告（30 任务 × fc × deepseek-v4-flash）

- 运行模式：full(30)（lane=fc）；任务数：30（30 条全量见下；失败逐条归因附后）
- 模型：deepseek-v4-flash-0731 @ DashScope compatible-mode，fc 模式，temperature 默认
- 口径：**本报告全部数字来自真模型实际运行**；mock 条件对照数字在 eval_results.json，两者永不混用
- 每任务护栏：max_total_tokens=24000（core.py 新增护栏）+ max_steps=10 + loop_window=3 + 单条结果 1200 token 上限
- 花费（保守上限价 ¥4.0/M in、¥12.0/M out 估算，账本 .real_batch_ledger_fc.json——fc 独立窗口）：tokens 69081/in 8170/out，估 ¥0.37（上限 ¥2.0，未超）

## 总体指标

| 指标 | 值 |
|---|---|
| pass@1 | 30/30 = 100.0% |
| 平均步数 | 2.57（min 2 / P50 3 / max 3） |
| 平均 LLM 调用数/任务 | 3.57 |
| 延迟秒 P50 / P95 | 6.3 / 7.9 |
| tokens_in P50 / P95 | 2534 / 2874 |
| tokens_out P50 / P95 | 253 / 407 |
| tokens 总量 P50 / P95 / max | 2773 / 3232 / 3296 |
| 检索工具真实使用率 | 28/30 |
| 写文件工具使用率 | 28/30 |
| 协议恢复触发次数（串扰容错/幻觉防御/写后校验） | 0 |

## 分层正确率

| 层 | 任务数 | 通过 | pass@1 |
|---|---|---|---|
| 检索 | 8 | 8 | 100.0% |
| 计算 | 8 | 8 | 100.0% |
| 组合 | 7 | 7 | 100.0% |
| 陷阱 | 7 | 7 | 100.0% |

## 双模式对照（两列均为 real 口径，各自独立账本窗口）

| 模式（口径） | pass@1 | 平均步数 | 延迟 P50 s | tokens 总量 P50 | 协议恢复触发 |
|---|---|---|---|---|---|
| react（real，2026-11-29 复测口径，n=30） | 30/30 = 100.0% | 3.80 | 11.4 | 2484 | 1 |
| fc（real，2026-11-29 运行，n=30） | 30/30 = 100.0% | 2.57 | 6.3 | 2773 | 0 |

## 失败归因

无失败任务。

## 全部任务明细

| 任务 | 层 | 结果 | steps | LLM调用 | tokens(in/out) | 延迟s | stopped_reason | 归因 |
|---|---|---|---|---|---|---|---|---|
| r1 | 检索 | PASS | 2 | 3 | 1794/230 | 6.0 | completed | - |
| r2 | 检索 | PASS | 2 | 3 | 1818/230 | 5.4 | completed | - |
| r3 | 检索 | PASS | 2 | 3 | 1789/191 | 4.7 | completed | - |
| r4 | 检索 | PASS | 2 | 3 | 1805/231 | 5.2 | completed | - |
| r5 | 检索 | PASS | 2 | 3 | 1802/219 | 5.1 | completed | - |
| r6 | 检索 | PASS | 2 | 3 | 1824/214 | 4.9 | completed | - |
| r7 | 检索 | PASS | 2 | 3 | 1789/181 | 5.0 | completed | - |
| r8 | 检索 | PASS | 2 | 3 | 1789/207 | 5.0 | completed | - |
| c1 | 计算 | PASS | 3 | 4 | 2582/254 | 6.8 | completed | - |
| c2 | 计算 | PASS | 3 | 4 | 2624/248 | 6.6 | completed | - |
| c3 | 计算 | PASS | 3 | 4 | 2705/296 | 6.9 | completed | - |
| c4 | 计算 | PASS | 3 | 4 | 2670/253 | 6.5 | completed | - |
| c5 | 计算 | PASS | 3 | 4 | 2534/243 | 6.2 | completed | - |
| c6 | 计算 | PASS | 3 | 4 | 2548/225 | 6.2 | completed | - |
| c7 | 计算 | PASS | 3 | 4 | 2721/267 | 6.5 | completed | - |
| c8 | 计算 | PASS | 3 | 4 | 2550/202 | 6.3 | completed | - |
| m1 | 组合 | PASS | 3 | 4 | 2723/333 | 7.8 | completed | - |
| m2 | 组合 | PASS | 3 | 4 | 2874/358 | 7.2 | completed | - |
| m3 | 组合 | PASS | 3 | 4 | 2742/290 | 6.9 | completed | - |
| m4 | 组合 | PASS | 3 | 4 | 2683/304 | 6.7 | completed | - |
| m5 | 组合 | PASS | 3 | 4 | 2889/407 | 7.5 | completed | - |
| m6 | 组合 | PASS | 3 | 4 | 2723/302 | 6.5 | completed | - |
| m7 | 组合 | PASS | 3 | 4 | 2777/380 | 8.1 | completed | - |
| l1 | 陷阱 | PASS | 3 | 4 | 2526/320 | 7.0 | completed | - |
| l2 | 陷阱 | PASS | 2 | 3 | 1745/253 | 5.7 | completed | - |
| l3 | 陷阱 | PASS | 2 | 3 | 1785/189 | 4.8 | completed | - |
| l4 | 陷阱 | PASS | 2 | 3 | 1837/197 | 5.2 | completed | - |
| l5 | 陷阱 | PASS | 3 | 4 | 2638/383 | 7.8 | completed | - |
| l6 | 陷阱 | PASS | 2 | 3 | 1875/478 | 7.9 | completed | - |
| l7 | 陷阱 | PASS | 2 | 3 | 1920/285 | 5.4 | completed | - |

## 方法说明

- 任务集：检索 8 / 计算 8 / 多工具组合 7 / 易死循环 7；语料 6 条真实地理事实 + 6 条**虚构条目**（青鸾湖/雾隐峰/星槎江/白泽湖/赤霄峰/澜山，名称与数字自造，预训练不可能见过）——虚构条目检索批专门防『凭参数记忆答题』。
- 判定：检索/计算/组合批以**结果文件内容**为准（含预期数值子串，归一化逗号空格后匹配）；陷阱批以『completed + final 表述/文件内容』为准——优雅止损算过，触发死循环闸算失败。
- 已知边界：n=30 为小样本，单次运行；temperature 未显式设置（服务端默认）；成本为保守估算而非账单值。
- 归因口径：loop_detected→死循环闸触发；max_steps→步数熔断；token_budget→预算熔断；llm_error+格式事件→格式错（fc 响应无合法 tool_calls/final——fc 原生即 tool_calls，不存在 react 的『FC JSON 串扰』失败模式，本报告不使用该归因）；completed 但文件缺失且 final 声称已写入→幻觉写入；completed 但数值不符→答案错误。
- 运行史（诚实口径）：fc 模式的产物/账本全后缀隔离（MINI-35），本报告不触碰 react 冻结产物；fc 先行证据 = 严格协议真模型冒烟（evals/real_fc_smoke.json，逐轮配对 零违例）；全量 30 条走独立账本窗口 .real_batch_ledger_fc.json（≤¥2 护栏独立生效）。
- 复现：`cd miniagent && .venv/Scripts/python.exe evals/run_real_batch.py --mode fc`（key 在 policy-compass/.env，报告与 JSON 不含 key）。