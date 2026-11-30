# 接手指南 · miniagent

> 目标：1-2 周内把"AI 辅助建的项目"变成"你的项目"。方法与 AskBI 的 STUDY_GUIDE 一致：
> 白板重写 → 必做实验 → 原创扩展，每一步都有测试当裁判。

## 1. 白板重写清单（不看书手写，跑通对应测试才算过）

| 优先级 | 模块 | 验收标准 |
|---|---|---|
| A | `core.py` 的 run 主循环 + `_parse_react` | test_core.py 全绿（蒙住参考实现重写，允许看测试） |
| A | `context.py` 的 compress_messages | test_context.py 全绿 |
| A | `guard.py` 的 LoopGuard + cap_tool_result | test_guard.py 全绿 |
| B | `tools.py` 的 @tool schema 生成 | test_tools.py::test_schema_from_type_hints |
| B | `memory.py` checkpoint | test_swarm_memory.py 恢复用例 |
| C | `swarm.py` 子 Agent 工厂 | 讲清"预算继承"三机制即可 |

## 2. 必做实验 5 个 → 已全部清账（2026-11-29，MINI-34；完成方式与产物指针见 [experiments.md](experiments.md)）

1. **预算敏感性 ✅**：`evals/run_budget_sweep.py` 扫 {150…1000}×12 任务×压缩/截断两条件——阈值区间：压缩严格占优 [150,260]、截断追平 [320,1000]，260→320 是分水岭；产物 `evals/artifacts/budget_sweep.json`（冻结口径未触碰）。
2. **破坏-修复（死循环护栏）✅**：`evals/loopguard_probe.py` 进程内 monkeypatch（record 打桩恒 False，finally 恢复，零文件污染）——有闸 4 次调用 loop_detected 止损 vs 无闸白烧 6 次 +599 tokens 被 max_steps 兜底。破坏对象用运行时打桩而非注释代码（可复跑、可反演）；护栏行为测试实名在 `test_guard.py`（test_loop_guard_detects_repeats 等 6 项）。
3. **截断 vs 压缩的丢信息定位 ✅（指针）**：已被 MINI-11/12 系统化覆盖——`compress_fidelity.md` 80 点按位置分桶归因（tail 桶 0%→修复 100%），C 条件 2 失败任务即同构机制，不重复做弱版本。
4. **保留检查的敏感性 ✅（局限并入）**：同义词漏报局限作为 experiments.md 实验一"局限"段记录（check_preserved 是机械兜底非语义保证；语义化判分的已有实现 = compress_fidelity 评测器的金标可见性口径），不另做换词演示。
5. **真模型冒烟 ✅（超额）**：已交付 30 任务批量双轮口径（10-29 冻结 30/30 + 11-29 复测一次通过）+ fc 严格协议真模型冒烟零违例——见 README「真模型结果」节与 EVIDENCE §10/§12/§13。

## 3. 原创扩展（快照 2026-11-09：E1/E2/E3 已全部交付——以下为交付实录与接手后的新候选）

> 状态同步（评审 2.0 MA-11）：本节原为"三选一候选"，三项均已实现并有 ADR 与测试钉住，直接写进简历即可。

- **E1 多 Agent 协作拓扑 ✅ 已交付**：supervisor.py（中心路由 + 能力化 worker + 聚合预算 + run_many 并发派发，锁只护账目）；论证见 [supervisor_adr.md](supervisor_adr.md)，测试 14 项。
- **E2 与 memomind 打通 ✅ 已交付**：memory_tool.py（remember/recall 挂长期记忆，跨会话 demo examples/demo_memory.py，缺依赖优雅降级）；论证见 [memory_adr.md](memory_adr.md)，测试 11 项。CI 口径（评审 4.0 MINI-3）：ci.yml 自动 checkout memomind 姊妹仓到 `parents[2]/memomind`（workspace 旁路），11 项集成测试在 CI 真跑；独立环境缺姊妹仓时 test_memory_tool.py 整模块 skip（模块级守卫兜底，不误红）。
- **E3 工具权限系统 ✅ 已交付**：permissions.py（只读/写入/危险三级 + DynamicRule 动态判级 + 人工确认通道 + 审计留痕）；论证见 [permissions_adr.md](permissions_adr.md)，测试 13 项。
- **接手后的新候选**（2026-11-29 状态更新：N1/N2/N4 已交付，N3 如实留档）：
  - **N1 fc 消息回填改严格 role:"tool" 协议 ✅ 已交付（MINI-14）**：assistant 侧结构化
    tool_calls + tool_call_id 配对回传，串行/并行/死循环提醒三路径统一；与上下文压缩的
    正交性（配对原子性）一并解决；fc 回归全绿，真模型冒烟并入复测窗口。见
    [fc_protocol_adr.md](fc_protocol_adr.md)。
  - **N2 runs 记录持久化 ✅ 已交付（MINI-15）**：SQLite 写穿透（重启可查）+ 启动清扫
    running→error + 断连协作式取消的端到端测试（LLM 实际调用次数断言）；顺带修掉
    "run() 正常返回一律记 completed"的语义谎报。见 [runs_persistence_adr.md](runs_persistence_adr.md)。
  - **N3 工具执行子进程沙箱 ⏸ 如实留档（投递后项）**：把 ADR-4 的"放弃等待"升级为
    可强杀（子进程隔离）；改动最重（Windows spawn + pickle 语义 + delegate 长任务
    超时矩阵），当前以"协作式取消（MINI-23 已上收 Agent 本体：cancel_event 双检查点
    + stopped_reason=cancelled + checkpoint 可续跑）+ 子预算熔断兜底 + 诚实边界声明"
    覆盖，验收 = 超时工具的墙钟断言 + 资源回收验证。
  - **N4 异步人工审批（挂起-决议-恢复）✅ 已交付（MINI-27/28）**：审批 = confirmer 缝的
    异步实现（check 二态签名不动、主循环零改动）；ApprovalHub 三唤醒源（决议>取消>
    超时默认拒绝）+ 迟到决议丢弃 + 全量审计；服务层 approval_timeout 一参接入
    （SSE approval 帧 + POST 决议端点 + 控制台按钮）；拒绝理由回灌模型改道。
    见 [approval_adr.md](approval_adr.md) 与 ADR-13。
  - **已交付的新扩展（丰富度批 2026-11-28，原计划外）**：零依赖 MCP Host（MINI-17，
    跨仓接 askbi 真实 server）✅、步级耗时归因 /runs/{id}/trace（MINI-18）✅、
    react Action Input 嵌套 JSON 平衡解析修复（MINI-16）✅、token 步级归因
    （MINI-29）✅、轨迹评测 +2 审批路径 14/14（MINI-30，当时口径；现 15 条含 MINI-33 委派闸继承轨迹）✅。
- **第四批（2026-11-29，MINI-33~36）✅**：委派闸继承——工具三入口（本地注册/MCP 桥接/
  子 Agent 委派）覆盖面闭合（swarm/supervisor 共享父 gate + traj15 + test_gate_inheritance
  10 项）✅、TAKEOVER §2 必做实验清账（预算敏感性扫描 run_budget_sweep.py + LoopGuard
  破坏-修复对照 loopguard_probe.py，见 [experiments.md](experiments.md)）✅、真模型双模式
  隔离（run_real_batch --mode fc，产物/账本全后缀分离；fc 全量 = 现金项待批）✅、
  GET /runs 历史列表端点（内存 LRU + 库内排除重复，跨册时钟不排序合并）✅。
- **第五批（2026-11-30，MINI-39~42）✅**：委派子过程可观测（delegation 事件转发，
  "看得见但不进父窗口"；ContextVar 缝 + 裸线程 copy_context 传播修复）✅、
  runs 记录 task/mode 列（ALTER 幂等迁移）✅、压缩保真压力桶（--summary-budgets
  扫描，归因③窗口清账，见 compress_fidelity.md §六）✅、demo_resilience 三场景
  （demo 数 7→8）✅。
- **第六批（2026-11-30，MINI-43~44）✅**：子 Agent token 真实账目闭环（委派终局
  tokens 事件 → run 记录/trace 聚合 sub_tokens，真实 usage 口径区别于摘要头估算）
  ✅、控制台历史运行面板（GET /runs 列表 + 点击回放明细与归因）✅。

## 4. 讲述脚本（3 分钟版）

1. 为什么自研（30s）：要回答"Harness/上下文工程"这些面试题，用框架等于背答案——把循环、压缩、护栏写成核心三模块 ~1100 行可审计代码（全仓 ~3300 行零框架依赖），每个行为可预测。
2. 架构与对照实验（90s）：三层保留+保留检查的压缩策略；12 任务 × 3 条件——压缩 100% vs 截断 83.3%，代价是摘要 token；结论是"预算紧时压缩，预算宽时别动"。
3. 踩坑（60s）：静默回退吞类型信息 / 线程池假超时——两个都是测试抓出来的，讲"测试是守门员"的工程观。
