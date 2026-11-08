# ADR：Supervisor 多 Agent 拓扑

> 状态：已实现（2026-10-28）｜实现：miniagent/supervisor.py + tests/test_supervisor.py（9 项）
> 全量测试 82 项全绿（73 既有 + 9 新增）

## 1. 与 swarm 的分工（为什么两个都要）

swarm.py 是"父 Agent 手动委派"——模型决定什么时候派、派什么；supervisor 是"宿主按能力自动路由"——路由决策不进模型上下文。面试标准答案"多 Agent 协作模式"里两者对应 handoff 和 supervisor 两种模式，我两种都实现了，取舍能讲到代码级。

## 2. 设计决策

### 2.1 路由在宿主代码里，两档可切
- rule：worker 声明关键词，命中即路由——确定性、零成本，测试与演示全靠它。
- llm：路由模型按 worker 描述选人（只回名字）——语义路由，名字不合法抛 RoutingError（不静默回退默认 worker，路由错误必须可见）。

### 2.2 聚合预算：多 Agent 成本控制的答案
- 单 worker 有独立预算（swarm 语义），supervisor 再加一层**聚合预算**：所有 worker 实耗之和超 total_budget → 后续派发产出"部分结果 + over_budget 标记"。面试题"多 Agent 并发怎么控成本"从这里答。

### 2.3 worker 失败 = 部分结果
- worker 的 stopped_reason（llm_error/max_steps/loop_detected）透传到聚合结果，"未完成"有明确归因——与 miniagent 的事件账目体系一脉相承。

## 3. 边界
- 并发派发见 §5（A11 已实现 run_many）；单任务 run() 由调用方自行并发（账目锁保护，见 §5 修订）。
- rule 路由的关键词表是显式维护面（与 memomind 意图映射同款取舍）。
- supervisor 自身不做二次规划（拆子任务）——那是 deep research 类长任务的需求，列为扩展。


## 5. 并发派发（A11，2026-10-28）

`run_many(tasks)`：线程池并发派发——每任务独立路由/独立 worker 实例/共享聚合预算；结果按入参顺序返回，单任务失败不拖垮整批（dispatch_error 归因）。**并发前提：worker 的 agent_factory 必须返回独立实例**——共享 MockLLM 脚本队列的工厂在第二次派发时脚本耗尽（测试当场抓出后修正 make_worker）。测试 12 项（全量 89 绿）。

### §5 修订（评审 2.0 MA-2，2026-11-09）

初版实现把 `_run_locked` 的锁包住了 route+LLM/工具执行**全程**——"并发派发"实际严格串行（4 任务睡 1s 的墙钟≈4s 而非≈1s）。修复后**锁只护聚合账目**（入口快照、结束累加、聚合判定三段），路由与执行真并发；公开 `run()` 被多线程直接调用时 `spent` 读改写同样在锁内，不丢更新。聚合超预算判定改为"锁内累加后的实际总额 > total_budget"（并发派发下包含其他任务的真实开销）。回归：Barrier 双方到齐才放行的重叠测试 + 完成序无关的聚合账目断言。
