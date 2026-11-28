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

## 2. 必做实验 5 个（每个都要有前后数字）

1. **预算敏感性**：把 evals 的 max_tokens 从 260 扫到 1000，记录成功率与摘要开销曲线——找出"压缩不划算"的阈值区间。
2. **破坏-修复（死循环护栏）**：注释掉 LoopGuard 的 record 调用，跑 test_loop_guard_fuse 观察失败模式；恢复。写下"没有这道闸时模型行为是什么样"。
3. **截断 vs 压缩的丢信息定位**：跑 C 条件，对失败的 2 个任务打印事件流，指出事实是在第几步、哪次压缩中丢失的。
4. **保留检查的敏感性**：把 check_preserved 的关键词换成同义词（"高度"vs"海拔"），观察误报——理解关键词检查的局限，思考 embedding 相似度怎么补。
5. **真模型冒烟**：配 DashScope key 跑 examples/real_smoke.py，对比 MockLLM 路径，记录真实模型在 react 协议上的格式违反率（纠错重试触发了几次）。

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
    （MINI-29）✅、轨迹评测 +2 审批路径 14/14（MINI-30）✅。

## 4. 讲述脚本（3 分钟版）

1. 为什么自研（30s）：要回答"Harness/上下文工程"这些面试题，用框架等于背答案——把循环、压缩、护栏写成 300 行可审计代码，每个行为可预测。
2. 架构与对照实验（90s）：三层保留+保留检查的压缩策略；12 任务 × 3 条件——压缩 100% vs 截断 83.3%，代价是摘要 token；结论是"预算紧时压缩，预算宽时别动"。
3. 踩坑（60s）：静默回退吞类型信息 / 线程池假超时——两个都是测试抓出来的，讲"测试是守门员"的工程观。
