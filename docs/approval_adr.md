# 异步人工审批：挂起-决议-恢复（MINI-27/28，2026-11-29）

> 对应 miniagent/approvals.py + permissions.py 的 confirmer verdict 扩展 +
> api.py 的审批接线；TAKEOVER §3 候选 N4 的交付。

## 背景

权限闸（permissions.py）的 human-in-the-loop 此前只有**同步 confirmer 回调**：
DANGEROUS 工具执行前 `gate.check` 调 `confirmer(tool, arguments)`，返回 bool，
False 即拒绝——确认逻辑被折叠进回调内部的阻塞式提问（如终端 y/n），`check`
永远即时返回。这在进程内 CLI 场景够用，但服务化场景下"人工"在另一条线程/
另一个浏览器里，同步回调给不出**挂起等待决议**的语义；服务层（api.py）此前
甚至没接 gate。同时"confirmer 拒绝理由"是固定字符串，具体原因（谁拒的/为何拒）
到不了模型——模型被拒后只能瞎猜怎么改道。

## 决策

**审批 = confirmer 缝的异步实现**，三个不动：ToolGate.check 二态签名不动、
Agent 主循环零逻辑改动、visible_tools 语义不动（有 confirmer 时 DANGEROUS
工具可见，挂起自然发生）。改动只有三处：

1. **permissions.py**：confirmer 出口扩为 `bool | str`——True 放行（原样）；
   False 走原通用文案"人工确认未通过，已拒绝"（**旧语义逐字保留**，存量
   confirmer 零感知）；str 作为具体拒绝理由透传进审计与 `permission_denied`
   事件——模型下一轮看到真实原因，可以改道。
2. **approvals.py（新模块，~130 行）**：`ApprovalHub` per-run 实例——
   `confirm(tool, arguments)` 兼容 confirmer 签名，在执行线程内挂起等待；
   三种唤醒源优先级 **决议 > 取消 > 超时**（超时默认拒绝，理由含时限；
   cancel_event 置位即"运行已取消，待审批自动拒绝"）；`resolve(key, approved,
   reason)` 从任意线程决议（未知 key/迟到决议返回 False，不抛错如实丢弃）；
   `pending()` 未决快照；`log` 全量审计（key/tool/arguments/approved/reason/
   waited_ms）。
3. **api.py**：`create_app(approval_timeout=..., permission_config=...)` 两参
   都缺省 None = 零行为变化。给定 approval_timeout 即挂审批通道：per-run hub
   注册表（锁 + worker 收尾清理）、`hub.on_request` 借 `_post` 发 SSE
   `event: approval` 帧、`GET/POST /runs/{id}/approvals[/{key}]` 两端点、
   hub 审计随 tokens 键落册（GET /runs/{id} 自动带出）。

拒绝语义的立场：**拒绝不是终止**——理由作为 `[权限拒绝]` 观察值回灌，模型
改道安全工具收尾（traj14 轨迹钉住这条：purge 被拒 → 改 search → 完成）。
终止另有专属机制（cancel_event），三者语义正交：超时=默认拒绝（安全侧），
取消=不再发起新调用，审批=单次调用的放行决定。

## 与取消/超时的正交性（面试追问点）

| 机制 | 挂起点 | 唤醒源 | 终态 | 谁受益 |
|---|---|---|---|---|
| 协作式取消（MINI-23） | 循环顶 + 工具执行前 | cancel_event | stopped_reason=cancelled | 整个 run 止损 |
| 工具超时（MA-1/MINI-1） | tool.invoke 外层 | 墙钟到点 | 超时占位观察值 | 单次调用兜底 |
| 异步审批（MINI-27） | gate.check 内（confirmer） | 决议/取消/超时 | 放行或理由化拒绝 | 单个危险调用治理 |

三者在工具边界叠加不互斥：取消能把挂起中的审批唤醒为拒绝（hub 监听
cancel_event），审批超时后工具若在并行批中还会被工具超时兜住。

## 备选与放弃

- **check 改三态（allow/deny/ask）**：签名变更波及全部存量 confirmer 用例与
  visible_tools 判定；且"挂起"不是闸的**判定结果**而是**确认通道的实现方式**
  ——把实现方式抬进判定枚举是概念错位。
- **core.py 工具边界加审批检查点（batch 前置）**：要动 720 行主循环，还要
  决议缓存防 _invoke_tool 二次 confirm；232 绿的回归风险大于收益。confirmer
  缝方案主循环零改动。
- **hub 审计写进 result.events**：审批发生在权限闸层（tracer 之下），要改
  record 序列化路径；log 随 tokens 落册已满足"审计可回放"。
- **审批决议持久化（重启后仍可决议）**：进程死了 worker 线程就没了，决议
  无处送达——checkpoint 续跑会重放该步 LLM 调用，工具请求重新发起审批，
  语义自洽（幂等性由工具语义负责），不值得为此建跨进程决议表。

## 后果与验证

- 测试：test_approvals 13 例（三出口/迟到决议/取消唤醒/pending 快照/审计/Agent
  端到端批准与拒绝改道/fc 并行批各发各决/并行批审批等待计入工具超时的诚实
  边界）+ test_api 4 例（流内第二连接 POST 决议全程/拒绝理由回灌/404 契约与
  注册表封闭/缺省零行为变化）；全量 253 绿（第三批当时口径，现 268）。
- 轨迹评测 14/14（当时口径；现 15/15，MINI-33 增委派闸继承轨迹 traj15）：traj13
  审批批准（副作用落地 + hub 审计核验）、traj14 拒绝改道（理由回灌 + 副作用不落地）
  进 CI 门禁。
- 诚实边界三条（README/ADR-13 同步）：
  1. 并行批中审批等待计入 ParallelToolConfig.timeout 的工具超时窗口——审批
     超时应设小于工具超时；否则工具先超时（MA-5 归一为 [工具错误] 占位），
     审批随后自行超时关闭，迟到决议被 resolve 丢弃。
  2. 审批挂起占用执行线程（与 cancel 同款 ADR-4 边界）：进程退出会等待挂起
     线程，生产环境应把审批超时设小。
  3. 进程重启后未决审批不复活（见备选第 4 条）。
- 零网络演示：`python examples/demo_approval.py`（三场景）。
