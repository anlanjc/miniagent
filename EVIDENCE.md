# miniagent EVIDENCE.md（去 demo 化证据册 · SM-1 会话 2026-10-29）

## 1. 做了什么 / 没做什么

**做了**
- 任务级 token 预算护栏：`GuardConfig.max_total_tokens`（循环顶检查，预算耗尽不再发起新 LLM 调用，
  已到手的 Final Answer 不被砍），3 个新测试，ADR-7。全量 99 测试绿。
- 真模型批量任务评测：30 任务 × 4 层（检索 8 / 计算 8 / 多工具组合 7 / 易死循环 7），
  语料 6 条真实 + **6 条虚构条目**（防预训练泄漏）；3 条冒烟通过后全量；
  `evals/real_batch_report.md`：pass@1 **24/30 = 80%**、延迟 P50 14.6s / P95 69.7s、
  tokens 总量 P50 2943 / P95 6027、6 个失败逐条归因。
- 并行工具执行（真工程扩展）：`parallel.py`（asyncio.gather + 信号量 + 单工具超时隔离）+
  core.py fc 多工具批接线（默认关闭零行为变化）+ 6 个测试 + ADR-8。
- git 仓库初始化（分批提交）+ evidence/ 归档。

**没做（并说明为什么）**
- react 模式对 FC JSON 的兼容解析：真模型评测识别出的头号失败模式（5/6 失败），修复只差
  一个 fallback 解析分支——留给下一版是因为"改解析器"与"测解析器"应一起做，本窗口优先
  交付评测结论而非打补丁；且 fc 模式本就是框架的官方替代路径。
- 整个 Agent 循环 async 化：与 SSE 线程模型（ADR-5）冲突，只在批内用 asyncio.run 桥接（ADR-8）。
- 真模型 fc 模式对照实验（验证 FC 串扰在 fc 模式下是否消失）：预算与时间窗口内未排上，
  是护栏扩展后最值得做的下一个实验。

## 2. 三个关键决策

1. **token 护栏放循环顶而不是响应后**：预算耗尽后不再"发起新调用"，但已收到的响应
   （含 Final Answer）正常处理——语义是"没有余量再问一次"，不是"作废刚收到的答案"。
2. **评测任务集掺虚构条目**：青鸾湖/雾隐峰/星槎江/白泽湖/赤霄峰/澜山——预训练不可能见过，
   检索批 3 条虚构全过 = 必须真检索；防"凭参数记忆答题"把检索评测变成背诵评测。
3. **并行执行只做批内桥接，不动循环架构**：`asyncio.run` 按批调用，事件列表只在主循环
   线程操作（拆出无事件的 `_invoke_tool`），权限拒绝以 (观察值, 事件类型) 二元组带回——
   permission_denied 事件类型在并行路径不丢失（test_permissions 断言保护）。

## 3. 三个真实 bug（本窗口发现/修复）

1. **FC/react 协议串扰（模型行为缺陷，5/6 失败）**：deepseek-v4-flash 在 react 模式下偶发
   输出原生 `{"tool_calls": [...]}` JSON，全部发生在检索成功后的计算/写文件步骤；
   回灌纠错提示 ×2 无效（模型固执重发同一 JSON），3 次后熔断；且串扰时参数本身正确。
   事件流留痕使归因可靠：`格式错（FC JSON 串扰）`。
2. **幻觉 Observation（m4）**：模型把 `Observation: 文件写入成功。` 写进自己的回复并直接
   Final Answer——声称写入但工具从未执行。文件内容校验使失败可判，归因 `幻觉写入`。
3. **金标自错（过程 bug，2 处）**：c2 的换算 8848×3.2808 我算成 29027（正确 29028.5184，
   模型是对的）；l1 的止损表述清单漏了"未检索到"（模型答对了）。由此建立 `--recheck`
   离线重判机制（不调 LLM 按已落盘产物重判），补跑与重判只触碰目标任务。

## 4. 评测表（mock 与 real 严格分开）

| 口径 | 内容 | 数字 |
|---|---|---|
| mock（历史，`evals/run_eval.py`，确定性） | 12 任务 × 3 上下文条件（无预算/压缩/硬截断） | `eval_results.json`（A/B/C 条件对照，与本次无关） |
| **real（本次，`evals/run_real_batch.py`）** | 30 任务 × 4 层，deepseek-v4-flash-0731 | pass@1 24/30=80%（检索 8/8、计算 6/8、组合 3/7、陷阱 7/7）；死循环闸 0 触发 |
| 花费（real） | 33 任务次（3 冒烟 + 30 全量 + 2 补跑），74k in / 35k out 实测 usage | est **¥0.72**（保守单价 ¥4/M in、¥12/M out），上限 ¥2 未触发 |

失败归因分布：FC JSON 串扰 ×5（c4/c7/m3/m5/m6）、幻觉写入 ×1（m4）；loop_detected /
max_steps / token_budget 均 0 次。

## 5. 复现命令

```bash
cd miniagent
.venv/Scripts/python.exe -m pytest -q                     # 99 passed
.venv/Scripts/python.exe evals/run_eval.py                # mock 条件对照（历史）
.venv/Scripts/python.exe evals/run_real_batch.py --smoke  # 3 条冒烟（需 key：policy-compass/.env）
.venv/Scripts/python.exe evals/run_real_batch.py          # 全量 30 任务
.venv/Scripts/python.exe evals/run_real_batch.py --recheck  # 金标修正后离线重判（不调 LLM）
```

## 6. 已知边界

- n=30 小样本、单次运行；temperature 未显式设置（服务端默认）；协议串扰已由解析容错吸收
  （MA-2 修复，见下），但串扰率本身未变——根治需改 react 消息镜像格式（ADR-9 备选②未实施）。
- 传输层：本机 Python OpenSSL 到 DashScope 的完整 HTTP 被中间设备 RST（WinError 10054），
  评测脚本借 Windows curl(schannel) 做传输（每次调用 +0.1-0.2s 子进程开销）——
  延迟数字含此开销；库代码零改动。
- 死循环闸本批 0 触发是"对这个模型不是瓶颈"的证据，不是护栏无用——护栏语义由单测保证。
- 花费为保守估算而非账单值（API usage 实测 token 数 × 假设单价）。

## 7. 评测驱动修复（MA-2 会话 2026-10-29 续）

- **修复①** FC/react 串扰解析容错（ADR-9）：react 输出 tool_calls JSON 直接解析执行 +
  协议恢复提示——基线 5/6 失败（c4/c7/m3/m5/m6）的根因是"报错重试对固执重发无效"。
- **修复②** 幻觉 Observation 两层防御：自造 Observation 夹带未执行 Action 时真实执行；
  final 写后校验（声称写入须有事件流成功凭证，拦截上限 2 次），react/fc 通用。
- **复测**：30 条全量重跑 **30/30=100%**（基线 80%，组合层 42.9%→100%），6 条原失败任务
  两次独立运行均 PASS；探针证据：串扰容错在原失败任务上触发 8 次全部吸收，幻觉防御零误拦截。
- **质量**：13 新回归测试，全量 **112 绿**（99 基线零破坏）；会话花费增量 est ¥0.73 ≤ ¥1。
- **追加加固（MA-2 续）**：串扰率未降触发 ADR-9 备选②——react 消息镜像改为模型真实文本
  （幻觉样本截断净化；fc 不变）：真模型 10 条（冒烟 3+组合层 7 全 PASS）**串扰 0 次**
  （对照修复前组合层每条 ≥1 次）；m7 幻觉防御（写后校验）首次真实触发并成功恢复。
  全量 **115 绿**；会话累计 est ¥0.89 ≤¥1。留档 real_batch_probe_mirror.json + ADR-9 补记。
- **产物**：evals/real_batch_report.md 修复前后对比节+镜像加固节、real_batch_results_prefix.json
  （基线留档）、real_batch_probe6.json / real_batch_probe_mirror.json（探针明细）、docs/adr.md ADR-9+补记。

## 8. 对抗性评审 2.0 修复批（S9-MA 会话 2026-11-09）

- **范围**：review_report_2.md 的 miniagent 条目 MA-1~MA-10（代码）+ MA-11/MA-12（文档），
  10 笔独立 commit（先复现跑红再修绿，基线 115 passed → 修复后 **142 passed**，零新增依赖）。
- **代码修复**：MA-1 并行超时墙钟（专用线程池+超时透传）、MA-2 supervisor 真并发+账目锁、
  MA-3 记忆操作锁按 db_path 共享（跨 MemoChat 实例互斥）、MA-4 SSE async 生成器+信号量 429
  背压+记录 LRU/TTL+断连协作式取消、MA-5 超时观察值归一 [工具错误] 前缀（写后校验凭证
  串/并行一致）、MA-6 协议解析异常收敛 LLMError、MA-7 压缩收敛保证+摘要指纹 memo+开销入
  预算账、MA-8 子 Agent 预算硬熔断+防自委派、MA-9 resolve_under 路径包含守卫接入三处
  write_file、MA-10 运行记账移入 worker+占位 running+未知 run 404。
- **mock 评测复跑口径**（run_eval.py，冻结产物不落盘重写）：A 12/12（23,150，ADR-9 镜像
  改造后的存档口径）、B 12/12（主循环 11,629 / 摘要 3,871——memo 消灭重复摘要，修复前同
  条件摘要 8,718）、C 10/12（11,274）；**结论不变：压缩 12/12 vs 硬截断 10/12**。
- **文档修正**：README 测试数四处口径统一 142（badge/快速开始/目录树/两个扩展节）；
  PROJECT_BOOK 加快照日期、"真流式/并行/supervisor/记忆/权限"从扩展项改已完成、测试数
  86→142；TAKEOVER §3 改交付实录+新候选 N1~N3。
- **诚实边界**：MA-3 的重复落库在当前 memomind 侧已被 MM-5 修复部分吸收（单个 MemoChat
  实例内有写锁）；miniagent 层的缺口在**跨实例**（每次 make_memory_tools 新建实例），
  红绿演示以跨实例并发 + TOCTOU 窗口放大完成（红：target_role 落 2 行；绿：1 行）。
- **逐条讲解**：docs/fix_explainer_2026-11-09.md（现象/根因/修法/回归/面试讲法/关联八股）。

## 9. 压缩保真度评测+评测驱动修复批（[1B4-SM] 会话 2026-11-18）

- **MINI-11 评测落地**：`evals/compress_fidelity.jsonl`（20 组长对话 × 4 事实点 = 80 点，
  `scripts/build_compress_fidelity.py` 确定性生成 + 7 项构建期自检）；
  `scripts/eval_compress.py` 抽取式摘要模拟器（对齐 SUMMARY_PROMPT 保留口径）+
  抽取式作答金标判分。**基线 mock 口径：压缩后总体保留率 75.00%**（压缩前 100%），
  桶归因 summary/tail **0%（0/20）** vs head/mid/recent 100% 对照；保留检查误报 20 条。
  报告：`docs/compress_fidelity.md`（丢失模式三归因）。
- **MINI-12 评测驱动修复**（4 项回归先红后绿）：①`_transcript` 无条件 [:500] 截断 →
  `transcript_head=420/transcript_tail=140` 头尾开窗（长工具结果尾部关键事实对摘要器
  可见，tail 桶 0%→100%）；②保留检查补看近窗（近窗原文已保关键词不再误报
  dropped_keys，20→0）。**postfix：总体保留率 100.00%（80/80）**，20 组分档全部
  中→优；③预算压力归因为潜伏项（本配置未兑现，报告§五诚实注记）。
- **终态**：全量 **171 passed**（167 基线零破坏）；README/PROJECT_BOOK 测试数口径
  167→171 同步（实跑为准，续 MINI-4/MINI-10 先例）。

## 10. 丰富度提升批（升第二主力整备，2026-11-28）

> 背景：74 条 JD 实测（askbi/Agent开发岗位情报与主力项目决策_2026-11.md）定 miniagent
> 为面试第二主力；本批补 Harness 纵深与 JD 高频词缺口（MCP 30%/状态持久化/可观测归因），
> 不抄 AskBI 广度。四个提交：ff6b2a5 / 982ab2f / 77d03ce / 58509b7。

- **MINI-14 fc 严格 role:"tool" 协议**（TAKEOVER N1，PROJECT_BOOK §6 最后一项遗留）：
  assistant 侧单条结构化 tool_calls（id/type/function）+ 工具结果 role:"tool"+
  tool_call_id 配对回传，串行/并行/死循环提醒三路径统一；react 文本镜像不动（ADR-9）。
  **压缩正交性**：_group_spans 把 tool_calls↔tool 组变成压缩原子单位（近窗切分与
  兜底丢弃整组处理），estimate_message_tokens 把结构化动作计入预算账目。ADR:
  docs/fc_protocol_adr.md。
- **MINI-15 runs 持久化**（TAKEOVER N2）：RunArchive SQLite 写穿透（FIFO 行数上限），
  GET /runs 内存优先回库回填；重启清扫 running→error（谎报 running 比 404 更糟）。
  **顺带修掉语义谎报**：worker 把 run() 正常返回一律记 completed——协作式取消/死循环/
  步数/预算熔断全被谎报 completed；改按 stopped_reason 落册，断连取消端到端测试钉住
  status=error + 无 final + LLM 实际只调 2 次。ADR: docs/runs_persistence_adr.md。
- **MINI-17 MCP Host**（JD 30% 缺口，本批最大增量）：mcp_client.py 手写 newline-
  delimited JSON-RPC（零依赖，stdio 读线程+队列+stderr 排空防线）；register_mcp_tools
  桥进同一 ToolRegistry——**远端工具走与本地工具完全相同的受控链路**（权限闸判级/双层
  超时/cap 限长/事件流/死循环护栏），schema 权威倒转（远端 inputSchema 为准）。跨仓闭环：
  examples/demo_mcp.py ↔ askbi FastMCP server 真实往返（list_metrics→query_metric
  DSL→SQL→DuckDB 沙箱），自研 Harness 零新增依赖接入真实 MCP 数据服务。
  ADR: docs/mcp_host_adr.md。
- **MINI-16 解析器真缺陷**（demo_mcp 驱动）：react Action Input 非贪婪正则截断嵌套
  JSON（time:{mode:all} 截到第一个 }）→ 合法输入沦为解析失败白烧 2 轮重试；
  改 json.JSONDecoder().raw_decode 平衡匹配（尾部自造文本天然忽略）。ADR-10。
- **MINI-18 步级耗时归因**：core.run 每迭代一张 timings（compress/llm/tools 三段
  perf_counter 实测——事件 ts 在 Windows 粒度 ~15ms 量不了单次调用）+ outcome 十种
  迭代结局；/runs/{id}/trace 端点输出归因三段+占比+bottleneck+截断 timeline，timings
  进持久化重启可查。面试六连答 #6 从叙事变真实现。ADR-11。
- **终态**：全量 **203 passed**（171 基线零破坏，实跑 2026-11-28）；ruff 持平；
  evals/run_eval.py 复跑 **A 12/12（23,918）/ B 12/12（12,990+摘要 4,112）/
  C 10/12（11,578）——结论不变：压缩 12/12 vs 硬截断 10/12**。
  **账目漂移归因（实证）**：本批前 commit c9b6658 的 worktree 复跑与本批数字
  **逐位一致**（A 23,918 / B 12,990+4,112 / C 11,578）→ 本批（MINI-14~18）
  对 eval **零漂移**（react 历史无 tool_calls 结构消息，estimate_message_tokens
  对纯文本消息与旧估算等价）；README 引用的 11-09 账目（B 11,629/3,871、
  C 11,274）与本批无关——漂移源自 MINI-12（11-18 transcript 头尾开窗改摘要
  输入）之后 run_eval 一直未被复跑，本次为 MINI-12 后首跑，以上数字即新存档
  口径（README 口径注同步）。
- **真模型复测窗口**：N1 fc 严格协议真模型冒烟 + 30 任务 real batch 复跑 = **待批
  现金项**（历史口径 74k in/35k out ≈¥0.72），完成后本节回填新冻结口径。

## 11. 第二轮丰富度批（2026-11-28 续，MINI-20~24）

> 零现金六车道：简历回填 / 轨迹评测+CI 门禁 / provider 韧性组合子 / 取消上收 /
> trace 面板。五提交 da35ee2 / e3584e1 / 26285bd / 128f298 / a2a80ea。

- **MINI-20 轨迹评测**（evals/run_trajectory.py）：与 run_eval 分工——run_eval 判
  最终产物，本评测判**过程轨迹**（expected 事件子序列按序 + forbid 禁现 +
  expect_stopped 终态断言）；12 条机制路径（正常/改道/拒绝自纠/越界/DynamicRule
  permission_denied/MCP 真子进程/fc 并行批/死循环止损/写后校验/串扰容错/幻觉
  防御/压缩保真）；门禁 SystemExit(1) 对齐 askbi；判分器单测 6 项。
  **自包含设计**（mini-3 教训复用）：不跨 evals.* 导入——memomind 同名常规包
  遮蔽命名空间包；首版 inline build_tools 漏 import resolve_under，NameError 被
  工具错误观察值优雅承接、轨迹判分当场抓出（评测 own 它自己的 dogfood）。
- **MINI-21 CI 门禁**：ruff.toml 落地（E4/E7/E9/F/I/B，C408/SIM/UP 存量风格豁免
  注释留痕），全仓 **196 基线 → 0 告警**；ci.yml 两 job（ruff 钉 0.17.4 + test
  串联 pytest + scripts/eval_gate.py 三连）——三评测统一出口：run_eval 冻结口径
  逐条件精确匹配、压缩保真 overall+tail==1.0（MINI-12 对象桶单独点名）、轨迹
  12/12；失败路径单测 5 项（门禁必须证明自己会红）；跨仓 eval-gate 不设
  （agenteval 无 miniagent 基线，不硬造）。
- **MINI-22 provider 韧性组合子**：LLMError 加 status_code/retryable 三态分类
  （429/5xx/网络错误/200 包 HTML 可重试；401/400/协议解析确定性失败标 False）；
  RetryingLLM 指数退避 + FallbackLLM 跨供应商切换（switches 计数可观测）；
  Agent 主循环零感知（组合栈端到端测试）。诚实边界：stream 沿 primary 不静默
  切换（首块已发无法重来）。ADR-12。
- **MINI-23 取消上收**：Agent.cancel_event 双检查点（LLM 发起前/工具执行前），
  stopped_reason=cancelled 独立细因（此前混在 llm_error 里）+ checkpoint 落现场
  可续跑（取消≠丢弃）；api 层 CancellableLLM 包装退役；断连端到端测试升级细因
  断言。语义边界不动：线程不可强杀，在飞调用自然完成；子进程强杀仍是 N3。
- **MINI-24 trace 面板 + serve 入口**：static/index.html SSE 解析留住 run_id
  （此前被 if (ev.type) 丢弃）→ done 后渲染 /runs/{id}/trace（bottleneck + 三段
  占比条 + 逐迭代表）；examples/serve.py 补控制台演示启动命令（此前缺入口）。
  curl 链路验证：控制台页含渲染逻辑 / done 帧 run_id / trace 端点归因全通。
- **简历回填（车道 A，仓外）**：主简历 + 三变体 miniagent bullet 统一（口径分叉
  修复：171/115/115 三处不一致 → 同一版本），证据链.md 115→232；PDF Edge 无头
  重生成 + A4 一页核验 + 关键数字落版抽查全过。
- **终态**：全量 **232 passed**（203 基线零破坏，实跑 2026-11-28）；ruff 全仓
  **0 告警**；eval_gate 本地演练 exit 0；轨迹评测 12/12。
- **真模型复测窗口**：仍为**待批现金项**（≤¥2），EVIDENCE §10 挂账不变。

## 12. 第三批：异步人工审批 + token 步级归因（2026-11-29，MINI-27~30）

> 零现金五车道：ApprovalHub 核心 / API 审批接线 / token 归因 / 轨迹 +2 / 文档
> 素材。四提交 37207d2 / 546d72f / f5d88a9 / 2493b4a。JD 词频矩阵盘点后确认
> 多 Agent（supervisor+swarm）/记忆/MCP/fc/评测均有覆盖，真缝隙是"挂起式
> 人工审批"与"步级 token 归因"两块（沙箱治理 + 可观测纵深）。

- **MINI-27 ApprovalHub**（approvals.py 新模块）：审批 = 权限闸 confirmer 缝的
  异步实现——confirmer 出口扩为 bool|str（False 原文案**逐字保留**，str 拒绝
  理由透传进审计与 permission_denied）；confirm 在执行线程内挂起，唤醒源优先级
  **决议 > 取消 > 超时默认拒绝**；resolve 迟到决议如实丢弃（返回 False）；
  log 全量审计。ToolGate.check 二态签名不动、Agent 主循环零逻辑改动。
  顺带修毛刺：permissions.py 重复 @dataclass、AgentEvent 注释漏 permission_denied。
- **MINI-28 服务层接线**：create_app 新参 approval_timeout/permission_config
  （缺省 None=零行为变化，存量口径不动）；per-run hub 注册表 + GET/POST
  /runs/{id}/approvals[/{key}] 两端点 + SSE approval 帧（payload 自带
  type=approval_request 旧客户端兼容）+ hub 审计随 tokens 落册；控制台批准/
  拒绝按钮直连决议端点。**服务层首次接权限闸**。
- **MINI-29 token 步级归因**：timings 记录扩 tokens 四键（llm_in/llm_out/
  comp_in/comp_out）——LLM 主调用与压缩摘要两笔账分开，trace 端点四键聚合，
  控制台展示；与 MINI-18 耗时归因同源同消费。
- **MINI-30 轨迹 +2**：traj13 审批批准（副作用落地+hub 审计核验）/traj14 拒绝
  改道（理由回灌+副作用不落地）→ 14/14 进门禁（期望值与红例 fixture 同步）；
  demo_approval.py 三场景零网络。**修一个真 flake**：并行批执行顺序取决于线程
  调度，顺序断言改顺序无关（前三轮全绿是运气，全量复跑当场抓出）。
- **终态**：全量 **253 passed**（232 基线零破坏，实跑 2026-11-29）；ruff 全仓
  **0 告警**；eval_gate exit 0（轨迹 14/14）；run_eval/compress 产物与本批前
  worktree 对照零漂移。
- **真模型复测窗口**：已于同日获用户批准并执行——30/30 一次通过 + fc 冒烟全过，见 §13。

## 13. 真模型复测窗口执行（2026-11-29，用户批准 ≤¥2）

> 账本窗口制：旧累计账 ¥1.71（2026-10-29 以来全部真模型窗口的累计）
> 归档 artifacts/real_batch_2026-10-29/，本窗口起账归零——¥2 上限只管本窗口。

- **30 任务 react 批量复测**：pass@1 **30/30 = 100%**，**一次通过**（无补跑无重判
  ——10-29 首轮曾有 c7/m5 传输超时补跑 + c2/l1 金标自错重判）；平均 3.80 步 /
  P50 延迟 11.4s / tokens P50 2,484 / 协议恢复仅触发 1 次（首轮为多次）。
  MINI-14~31 新增 7 个模块（fc 严格协议/MCP Host/韧性组合子/取消上收/审批/
  轨迹门禁/token 归因）全部落地后真模型表现不降反升——**复测即回归证据**。
- **fc 严格协议真模型冒烟**（新脚本 evals/real_fc_smoke.py，TAKEOVER N1 收尾项）：
  真模型原生 tool_calls 往返，严格 role:"tool"/tool_call_id 配对校验**逐轮零违例**；
  单工具（calc+写文件）与多工具组合（检索虚构条目×2+写文件）全对，虚构条目
  防参数记忆检查通过。首跑因探针脚本忘建工作目录烧了 ~¥0.02（模型侧行为全程
  正确，护栏顺带留证：绝对路径与 `..` 逃逸均被 resolve_under 拒绝）——如实入账，
  修 harness 后复跑全过。
- **花费**：本窗口 87,955 in / 33,705 out，保守上限价（¥4/M in、¥12/M out）估
  **¥0.76**（上限 ¥2 未超；真实 flash 档价远低于此）。key 自 policy-compass/.env
  读取，一切输出零回显。
- 产物：evals/real_batch_results.json + real_batch_report.md（运行史改双轮口径）+
  real_fc_smoke.json；10-29 冻结产物归档 artifacts/real_batch_2026-10-29/。
- 口径说明：简历"真模型 30 任务 30/30=100%"数字不变（两轮同值），现挂双轮复现
  口径——首次 2026-10-29（冻结），复测 2026-11-29（一次通过）。

## 14. 第四批：治理一致性 + 证据清账（2026-11-29，MINI-33~36，"提案→三审计→裁决"流程产出）

> 流程：提案 agent（发现 B1 委派闸缺口）→ 三审计（面试价值/工程风险/诚实口径）
> → 裁决合成 → 用户批准。零现金批次（fc 全量 30 任务 = 新窗口 ≤¥2 现金项，
> 代码隔离已落地，执行待用户单独批准）。

- **MINI-33 委派闸继承（B1 契约缺陷修复）**：工具进入执行的三条入口（本地注册/
  MCP 桥接/子 Agent 委派）逐条核验——委派路径此前不传权限闸（子 Agent 绕过闸，
  连父层藏起来的危险工具都可见可执行）；现 `make_subagent_tool(gate=)` /
  `SupervisorRuntime(gate=)` 共享父 gate 对象（同一审计表+确认通道；独立 hub=
  永不可决审批，测试钉死反模式）；delegate 摘要头带权限拒绝计数（子层拦截凭证
  对父可见）；工厂产物 `agent.gate = agent.gate or self.gate`（不覆盖显式闸）。
  叙事修正："危险工具拦截在执行闸（fc 菜单裁剪），react 菜单全量保留"——
  此前"菜单隐藏"叙述不实（README/demo_approval 已改）。
- **MINI-34 TAKEOVER §2 实验清账**：预算敏感性扫描（run_budget_sweep.py，复用
  run_eval 冻结任务集；压缩严格占优 [150,260] / 截断追平 [320,1000]，260→320
  分水岭；260 点摘要开销 4112 与冻结口径逐位一致交叉验证）+ LoopGuard 破坏-修复
  对照（loopguard_probe.py 进程内打桩：有闸 4 次调用 loop_detected 止损 vs 无闸
  白烧 6 次 +599 tokens）+ 幽灵测试名修正 + experiments.md 新建（五军令状清账，
  n=12 不外推声明）。
- **MINI-35 真模型双模式隔离（零现金）**：run_real_batch `--mode {react,fc}`，
  fc 产物/账本全后缀分离（real_fc_* / .real_batch_ledger_fc.json 新窗口，五类
  产物断言零交集）；attribute/报告归因 lane 感知（fc 无『FC JSON 串扰』）；fc
  全量报告带 react 参照列（只读冻结产物）；动机改口"双模式受控对照"。
- **MINI-36 GET /runs 历史列表**：RunArchive.list_rows 只取元数据列（防列表页
  拖全表 JSON）；内存 LRU 在前 + 库内排除重复按 updated DESC——跨册时钟不可比
  （monotonic vs time.time）绝不排序合并，docstring 写明正确性论证；响应带
  archive_max_rows（持久化 ≠ 无限留存）；api.py 模块 docstring 既有承诺兑现。
- **MINI-37 文档口径清账（B3 扩大版）**："300 行"人设 4 处重构（→核心三模块
  ~1100 行可审计、全仓 3336 行）；PROJECT_BOOK 30 秒版重写（嵌入 30/30 双轮
  真模型王牌）；README 边界节三段式（①已修复声明②新边界③原边界）；
  permissions_adr.md 补"覆盖全部执行路径"契约节；"14 条轨迹"→15 全联动；
  简历四份+证据链 253→268 对齐 + PDF 重生成。
- **终态**：253→**268 passed**（+10 委派闸继承 +5 /runs 列表）；ruff 全仓 0；
  eval_gate exit 0（轨迹 **15/15**，eval_gate 期望同提交升级）；run_eval/
  compress 产物与批次前对照零漂移；react 真模型冻结产物未触碰。

## 15. fc 全量首跑——双模式受控对照落地（2026-11-29，用户批准 ≤¥2 新窗口）

> MINI-35 隔离代码 + 独立账本窗口（.real_batch_ledger_fc.json，与 react ¥0.76
> 窗口分开记账）获批后执行；react 冻结产物执行前后 SHA 逐位一致（零触碰）。

- **30 任务 fc 批量：pass@1 30/30 = 100%，一次通过**（无补跑无重判，30 条全部
  completed）；平均 2.57 步 / P50 延迟 6.3s / tokens 总量 P50 2,773 / **协议恢复
  0 次**（fc 原生 tool_calls 无 react 串扰形态——react 同日复测口径为 1 次）。
- **双模式对照表**（两列均 real、各自独立窗口，见 real_fc_report.md）：

| 模式 | pass@1 | 平均步数 | 延迟 P50 | tokens 总量 P50 | 协议恢复 |
|---|---|---|---|---|---|
| react（2026-11-29 复测） | 30/30 | 3.80 | 11.4s | 2,484 | 1 |
| fc（2026-11-29 首跑） | 30/30 | **2.57** | **6.3s** | 2,773 | **0** |

- 诚实解读：fc 步数更少/延迟更低（原生 tool_calls 免文本协议解析），单任务
  tokens 略高（system + schema 菜单开销）；两模式 100% 判据全过、护栏零触发
  ——**双模式受控对照成立：协议选择不改变正确性，只改变步数/延迟/开销形态**。
- **花费**：本 fc 窗口 69,081 in / 8,170 out，保守上限价估 **¥0.37**（上限 ¥2
  未超；react 窗口 ¥0.7563 未动）。key 自 policy-compass/.env 读取，输出零回显。
- 产物：evals/real_fc_results.json + real_fc_report.md（含 react 参照列）+
  artifacts/real_fc_batch/（逐任务结果文件）；判据与 react 同一 TASKS 表。

## 16. 第五批：可观测性补全 + 压力桶清账（2026-11-30，MINI-39~42，零现金）

- **MINI-40 委派子过程可观测**：core._DELEGATION_SINK ContextVar 缝（父工具执行
  窗口内 set/reset，finally 防泄漏）——子事件以 type="delegation" 转发进父
  事件流（SSE/记录/trace 免费获得）；三处上下文传播修复（tools.Tool.invoke 与
  parallel.run_in_executor 的裸线程不继承 ContextVar，显式 copy_context().run）。
  三个不变量钉死：子过程细节不进父模型窗口（events≠messages）/幻觉写入防御
  不受污染（_unbacked_write_claims 只认 tool_call）/零委派零新事件+无泄漏。
  契约升级：MINI-33"父不可见"→三通道；traj15 forbid 收紧；demo_swarm 场景 3。
- **MINI-41 runs 记录带任务上下文**：task/生效 mode 列（ALTER TABLE 幂等迁移，
  旧行如实 NULL）；record_put 4 调用点全传；GET /runs/{id} 与 GET /runs 带出，
  列表 task 截断 120。
- **MINI-39 压缩保真压力桶（窗口清账）**：eval_compress --summary-budgets 扫描
  （单跑路径重构后 SHA 对照零漂移）——380=100% 复现冻结口径；300/220 精确命中
  重 decoy 四组（各丢 1/2 点）；160 扩大到 6 组；check_preserved 信号漏报 0
  （"装不下"型丢失该信号可信，同义词盲区属语义型失败形态不混淆）。产物独立
  compress_fidelity_pressure.json，门禁路径未触碰。
- **MINI-42 demo_resilience.py**：RetryingLLM 退避 / 不可重试快速失败 /
  FallbackLLM 切换三场景零网络演示（demo 数 7→8）。
- **终态**：268→278 绿（+5 委派事件 +5 task/mode 列）；ruff 0；eval_gate exit 0
  （轨迹 15/15，forbid 收紧后复核）。

## 17. 第六批：子 Agent 账目闭环 + 控制台历史面板（2026-11-30，MINI-43~44，零现金）

- **MINI-43 子 Agent token 真实账目**：swarm 委派终局经 delegation 缝发 tokens
  事件（result.tokens_in/out 真实 usage 口径——摘要头"实耗"是事件负载估算口径，
  两笔账口径不同如实并存）；api worker 聚合 → tokens_record["sub_tokens"]
  {in,out,delegations}，GET /runs/{id} 与 /runs/{id}/trace 带出；解析失败静默
  跳过（账目以事件流为准，缺席不谎报 0）；无委派 run 如实缺席。
- **MINI-44 控制台历史运行面板**：static/index.html 单文件零依赖——GET /runs
  列表（run_id/状态着色/mode/任务/来源，note 带 FIFO 上限语义）+ 点击回放
  （清空日志按存储事件序渲染，含 delegation 子过程事件 + renderTrace 归因）；
  loadRun 设 runId 使回放 approval 帧可决议；escapeHtml 防注入；node --check
  + serve 起服冒烟。
- **终态**：278→280 绿（+2 子账目测试）；ruff 0；eval_gate exit 0（轨迹 15/15）。
- 挂账转正说明：batch-5 计划"明确不做"中的"子 Agent token 计入父 run 记录账目"
  在本批以事件流契约落地（不发新机制，复用 delegation 缝）。
