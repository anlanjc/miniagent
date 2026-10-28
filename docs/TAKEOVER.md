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

## 3. 原创扩展（三选一，写进简历）

- **E1 多 Agent 协作拓扑**：supervisor 模式——父 Agent 维护 worker 注册表按能力路由；验收：新增测试 + 一条评测维度。
- **E2 与 memomind 打通**：给 Agent 挂长期记忆工具（读同工作区 memomind/），实现"跨会话记住用户偏好"；验收：跨会话测试用例。
- **E3 工具权限系统**：工具分级（只读/写入/危险），危险工具需二次确认事件；验收：权限测试 + API 展示。

## 4. 讲述脚本（3 分钟版）

1. 为什么自研（30s）：要回答"Harness/上下文工程"这些面试题，用框架等于背答案——把循环、压缩、护栏写成 300 行可审计代码，每个行为可预测。
2. 架构与对照实验（90s）：三层保留+保留检查的压缩策略；12 任务 × 3 条件——压缩 100% vs 截断 83.3%，代价是摘要 token；结论是"预算紧时压缩，预算宽时别动"。
3. 踩坑（60s）：静默回退吞类型信息 / 线程池假超时——两个都是测试抓出来的，讲"测试是守门员"的工程观。
