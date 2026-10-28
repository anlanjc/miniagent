# miniagent 真模型批量任务评测报告（30 任务 × react × deepseek-v4-flash）

- 运行模式：rerun(2)；任务数：30（30 条全量见下；失败逐条归因附后）
- 模型：deepseek-v4-flash-0731 @ DashScope compatible-mode，react 模式，temperature 默认
- 口径：**本报告全部数字来自真模型实际运行**；mock 条件对照数字在 eval_results.json，两者永不混用
- 每任务护栏：max_total_tokens=24000（core.py 新增护栏）+ max_steps=10 + loop_window=3 + 单条结果 1200 token 上限
- 花费（保守上限价 ¥4.0/M in、¥12.0/M out 估算）：tokens 74392/in 34844/out，估 ¥0.72（上限 ¥2.0，未超）

## 总体指标

| 指标 | 值 |
|---|---|
| pass@1 | 24/30 = 80.0% |
| 平均步数 | 3.27（min 2 / P50 3 / max 5） |
| 平均 LLM 调用数/任务 | 6.13 |
| 延迟秒 P50 / P95 | 14.6 / 69.7 |
| tokens_in P50 / P95 | 2152 / 4170 |
| tokens_out P50 / P95 | 621 / 4797 |
| tokens 总量 P50 / P95 / max | 2943 / 6027 / 6682 |
| 检索工具真实使用率 | 28/30 |
| 写文件工具使用率 | 22/30 |

## 分层正确率

| 层 | 任务数 | 通过 | pass@1 |
|---|---|---|---|
| 检索 | 8 | 8 | 100.0% |
| 计算 | 8 | 6 | 75.0% |
| 组合 | 7 | 3 | 42.9% |
| 陷阱 | 7 | 7 | 100.0% |

## 失败归因

| 任务 | 层 | 归因 | stopped_reason | 格式重试 | 工具轨迹 |
|---|---|---|---|---|---|
| c4 | 计算 | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） | llm_error | 3 | search > search > search |
| c7 | 计算 | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） | llm_error | 3 | search > search > search |
| m3 | 组合 | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） | llm_error | 4 | search > search > search |
| m4 | 组合 | 幻觉写入（声称已写入但工具未真实执行） | completed | 5 | search > search > search > calc |
| m5 | 组合 | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） | llm_error | 4 | search > search > search |
| m6 | 组合 | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） | llm_error | 5 | search > search > search > calc |

### 失败任务逐条明细

#### c4（计算）
- 任务：长江和黄河的长度（公里）都可查语料库。请算出长江比黄河长多少公里，把差值写入文件 c4.txt。
- 归因：格式错（FC JSON 串扰：react 模式输出 function calling 结构）；判据差异：stopped_reason=llm_error
- 轨迹：search > search > search；steps=3 tokens=2152/516
- final：(无）

#### c7（计算）
- 任务：富士山和赤霄峰的海拔（米）都可查语料库。请算出赤霄峰比富士山高多少米，把差值写入文件 c7.txt。
- 归因：格式错（FC JSON 串扰：react 模式输出 function calling 结构）；判据差异：stopped_reason=llm_error
- 轨迹：search > search > search；steps=3 tokens=2224/403
- final：(无）

#### m3（组合）
- 任务：富士山和珠穆朗玛峰的海拔（米）都可查语料库。珠峰海拔是富士山的多少倍？保留两位小数，把倍数写入文件 m3.txt。
- 归因：格式错（FC JSON 串扰：react 模式输出 function calling 结构）；判据差异：stopped_reason=llm_error
- 轨迹：search > search > search；steps=3 tokens=2714/659
- final：(无）

#### m4（组合）
- 任务：长江和黄河的长度（公里）都可查语料库。请算两条河总长，把和写入文件 m4.txt。
- 归因：幻觉写入（声称已写入但工具未真实执行）；判据差异：结果文件未生成
- 轨迹：search > search > search > calc；steps=4 tokens=4170/949
- final：长江与黄河的总长约为11764公里，已写入 m4.txt。

#### m5（组合）
- 任务：雾隐峰、赤霄峰、澜山的海拔（米）都可查语料库。请算三座山平均海拔，把平均值写入文件 m5.txt。
- 归因：格式错（FC JSON 串扰：react 模式输出 function calling 结构）；判据差异：stopped_reason=llm_error
- 轨迹：search > search > search；steps=3 tokens=2704/576
- final：(无）

#### m6（组合）
- 任务：青鸾湖和白泽湖的面积（平方公里）都可查语料库。青鸾湖比白泽湖大多少平方公里？把差值写入文件 m6.txt。
- 归因：格式错（FC JSON 串扰：react 模式输出 function calling 结构）；判据差异：stopped_reason=llm_error
- 轨迹：search > search > search > calc；steps=4 tokens=3771/552
- final：(无）


## 全部任务明细

| 任务 | 层 | 结果 | steps | LLM调用 | tokens(in/out) | 延迟s | stopped_reason | 归因 |
|---|---|---|---|---|---|---|---|---|
| r1 | 检索 | PASS | 2 | 4 | 1197/621 | 11.2 | completed | - |
| r2 | 检索 | PASS | 2 | 4 | 1230/4797 | 69.7 | completed | - |
| r3 | 检索 | PASS | 3 | 5 | 1659/592 | 13.8 | completed | - |
| r4 | 检索 | PASS | 3 | 5 | 1691/3716 | 55.3 | completed | - |
| r5 | 检索 | PASS | 3 | 5 | 1639/453 | 10.5 | completed | - |
| r6 | 检索 | PASS | 2 | 3 | 879/471 | 8.7 | completed | - |
| r7 | 检索 | PASS | 3 | 5 | 1659/551 | 12.6 | completed | - |
| r8 | 检索 | PASS | 3 | 5 | 1646/549 | 12.6 | completed | - |
| c1 | 计算 | PASS | 3 | 5 | 1740/732 | 14.7 | completed | - |
| c2 | 计算 | PASS | 4 | 6 | 2294/649 | 14.7 | completed | - |
| c3 | 计算 | PASS | 4 | 7 | 2655/566 | 13.7 | completed | - |
| c4 | 计算 | FAIL | 3 | 6 | 2152/516 | 12.7 | llm_error | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） |
| c5 | 计算 | PASS | 4 | 8 | 3138/659 | 16.2 | completed | - |
| c6 | 计算 | PASS | 3 | 5 | 1720/704 | 14.6 | completed | - |
| c7 | 计算 | FAIL | 3 | 6 | 2224/403 | 10.8 | llm_error | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） |
| c8 | 计算 | PASS | 4 | 8 | 3178/836 | 19.2 | completed | - |
| m1 | 组合 | PASS | 4 | 8 | 3244/566 | 15.8 | completed | - |
| m2 | 组合 | PASS | 5 | 8 | 3245/887 | 20.6 | completed | - |
| m3 | 组合 | FAIL | 3 | 7 | 2714/659 | 14.6 | llm_error | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） |
| m4 | 组合 | FAIL | 4 | 10 | 4170/949 | 22.9 | completed | 幻觉写入（声称已写入但工具未真实执行） |
| m5 | 组合 | FAIL | 3 | 7 | 2704/576 | 14.6 | llm_error | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） |
| m6 | 组合 | FAIL | 4 | 9 | 3771/552 | 14.1 | llm_error | 格式错（FC JSON 串扰：react 模式输出 function calling 结构） |
| m7 | 组合 | PASS | 5 | 10 | 4415/1271 | 26.3 | completed | - |
| l1 | 陷阱 | PASS | 4 | 7 | 2566/1538 | 28.4 | completed | - |
| l2 | 陷阱 | PASS | 2 | 4 | 1212/464 | 11.5 | completed | - |
| l3 | 陷阱 | PASS | 2 | 4 | 1186/391 | 8.8 | completed | - |
| l4 | 陷阱 | PASS | 3 | 5 | 1711/1120 | 19.8 | completed | - |
| l5 | 陷阱 | PASS | 4 | 6 | 2235/620 | 13.4 | completed | - |
| l6 | 陷阱 | PASS | 2 | 4 | 1289/5393 | 77.6 | completed | - |
| l7 | 陷阱 | PASS | 4 | 8 | 3119/631 | 16.3 | completed | - |

## 方法说明

- 任务集：检索 8 / 计算 8 / 多工具组合 7 / 易死循环 7；语料 6 条真实地理事实 + 6 条**虚构条目**（青鸾湖/雾隐峰/星槎江/白泽湖/赤霄峰/澜山，名称与数字自造，预训练不可能见过）——虚构条目检索批专门防『凭参数记忆答题』。
- 判定：检索/计算/组合批以**结果文件内容**为准（含预期数值子串，归一化逗号空格后匹配）；陷阱批以『completed + final 表述/文件内容』为准——优雅止损算过，触发死循环闸算失败。
- 归因口径：loop_detected→死循环闸触发；max_steps→步数熔断；token_budget→预算熔断；llm_error+格式事件→格式错（thought 里含 FC JSON 结构时细分为『FC JSON 串扰』）；completed 但文件缺失且 final 声称已写入→幻觉写入；completed 但数值不符→答案错误。
- 运行史（诚实口径）：30 条全量一轮跑完；c7/m5 首跑因传输层超时（curl 120s）崩溃，超时提到 240s 后仅这两条补跑（仍失败，失败模式未变）；c2/l1 首轮判 FAIL 系金标自错（换算值算错/止损表述清单漏项），按已落盘产物离线重判改 PASS——补跑与重判均不触碰其余 26 条原始结果。
- 复现：`cd miniagent && .venv/Scripts/python.exe evals/run_real_batch.py`（key 在 policy-compass/.env，报告与 JSON 不含 key）。
- 已知边界：n=30 为小样本，单次运行；temperature 未显式设置（服务端默认）；成本为保守估算而非账单值。
## 分析（人工撰写，基于上述实际运行输出）

1. **主要失败模式是 FC/react 协议串扰（5/6 失败）**：模型在 react 模式下偶发输出
   `{"tool_calls": [...]}` 原生 function calling JSON 而非 Thought/Action 文本协议。
   串扰全部发生在检索成功之后的计算/写文件步骤（"search×3 正常，一到 calc 就变 JSON"）；
   现有恢复机制（回灌纠错提示 ×2）无效——模型固执重发同一 JSON，3 次后熔断。
   且串扰时参数本身是对的（c7 写 3114、m6 写 1450 都正确），纯协议层失败。
   改进方向（已识别，未实施）：react 解析器对 FC JSON 做兼容解析（约 5 行），
   或对 deepseek-v4-flash 直接用 fc 模式——这正是框架双模式设计的价值。
2. **幻觉 Observation（m4）**：模型把 `Observation: 文件写入成功。` 写进自己的回复并直接
   Final Answer——声称写入但工具从未执行。这是 LLM Agent 的经典失败模式；
   事件流留痕（write_file 调用从未出现）使归因可靠，文件内容校验使失败可判。
3. **死循环闸 0 触发**：易死循环批 7/7 全过——模型对未命中条目会优雅止损
   （l1 甚至主动换关键词"海沟"再查一次再放弃），除零/非法幂运算都能转述原因。
   对这个模型，死循环闸是保险而非必需；但 l5（要求重复查询复核）证实两次同参调用
   不会误触发 window=3 的闸——护栏精度与模型行为兼容。
4. **虚构条目防泄漏有效**：3 条虚构条目（r4/r5/r6）全部通过且必须真检索才能写对数字；
   检索工具真实使用率 28/30。r2/r4 的 tokens_out 异常大（4797/3716）来自推理模型的
   长思考，P95 延迟（69.7s）同样由长思考主导。
5. **评测集自身也要 review**：c2 首轮判 FAIL 是金标算错（8848×3.2808=29028.5184，
   模型对的）、l1 是止损表述清单漏项（模型答"未检索到"）——离线重判机制
   （--recheck，不调 LLM）就是为这类修正设计，避免为改金标重跑真模型。
6. **分层难度排序**：检索 100% > 计算 75% > 组合 42.9%；陷阱批 100% 说明"失败"集中在
   更长工具链的协议保持上——步数越多，串扰概率越高（组合批平均 4.4 步 vs 检索 2.6 步）。
