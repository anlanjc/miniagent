# ADR：工具权限分级与人工确认（human-in-the-loop）

> 状态：已实现（2026-10-28）｜实现：miniagent/permissions.py + core.py 权限闸接线 + tests/test_permissions.py（9 项）
> 全量测试 73 项全绿（64 既有 + 9 新增）

## 1. 我为什么做权限分级

面试真题"Agent 权限与安全体系怎么设计"的标准答案里有两条我特别认同：**工具分级（只读/写入/危险）**与**高危动作人工确认**。写这个模块就是把这两条变成可运行的机制，并验证一个关键原则——**权限判定必须在宿主代码里，不能在 prompt 里**（模型无法绕过它控制之外的闸）。

## 2. 设计决策

### 2.1 三级分类 + 默认只读
- READ（查询/检索类，默认级）/ WRITE（落库/改文件，放行但审计）/ DANGEROUS（删除/外发/资金类，**默认拒绝**）。
- 未声明的工具默认 READ——开发体验友好；但**危险类的分类必须显式声明**，宁可漏配成只读也不静默放行。

### 2.2 危险工具的"隐藏"与"确认"
- `require_confirmation=True` 且**未接入 confirmer 回调**时，危险工具直接从模型可见菜单里隐藏（`visible_tools`）——模型根本不知道有这个工具，比"告诉它但拒绝"更安全（不给提示注入留话术入口）。
- 接入 confirmer 后：模型可以发起调用，执行前宿主回调人工确认——**这就是 human-in-the-loop 的挂起点**（生产里 confirmer 是弹窗/审批流；测试里是 lambda）。

### 2.3 审计即事件
- 每个判定（放行/拒绝/理由/参数快照）进 audit 列表——与 AgentEvent 流互补：audit 回答"谁在什么时候想干什么"，事件流回答"系统实际做了什么"。

### 2.4 接线的最小侵入
- core.py 的 `_execute_tool` 只加了一段：`gate is not None` 时先 check，拒绝 → 产出 `[权限拒绝]` 观察值回灌模型（模型能自行调整，整个循环不崩）+ `permission_denied` 事件。`gate=None`（默认）时行为与之前**逐字节一致**——既有 64 项测试零改动全绿是证明。

## 3. 我自己踩的坑：断言的事件类型写错

拒绝路径发出的是 `permission_denied` **事件**（observation 列表里当然没有"[权限拒绝]"）——我最初断言写错位置，三个测试全红。逐事件打印才发现。教训：**新增事件类型时，测试断言要按事件语义写，不要默认一切产物都是 observation**。

## 4. 边界与扩展

- ~~分类是静态声明~~ **已实现（2026-10-28，A8）**：`DynamicRule` 动态判级钩子——按"工具+参数"升级级别（顺序敏感，先命中先生效），内置 `param_contains_rule` 构造器（如 write_file 的 path 含 deploy/prod → WRITE 升级 DANGEROUS）。回归测试 3 项（含顺序敏感性与审计级别），全量 86 绿。
- confirmer 是同步回调——生产接审批流时应改为挂起+恢复（与 checkpoint 机制天然契合：确认期间落盘，批准后续跑）。
- `visible_tools` 的隐藏只影响模型可见性——直接 API 调用者仍可经 registry 拿到工具（部署边界：API 层要另外鉴权）。

## 5. 契约：权限闸覆盖全部执行路径（MINI-33，2026-11-29）

工具进入执行只有三条入口，权限闸必须逐条覆盖——这是本文档对 `ToolGate` 的**契约
声明**（此前 §1~§4 只论证了入口一，入口三曾存在缺口，已闭合）：

| 入口 | 接线 | 覆盖凭证 |
|---|---|---|
| ① 本地注册工具 | `Agent(gate=...)`——`_invoke_tool` 在执行前过 `gate.check` | test_permissions 13 项 |
| ② MCP 桥接远端工具 | 桥进**同一个** ToolRegistry，同走入口一的闸（非旁路） | test_mcp + traj05 |
| ③ 子 Agent 委派 | `make_subagent_tool(gate=父gate)` / `SupervisorRuntime(gate=...)`——子 Agent 与宿主共享**同一个 gate 对象**（同一审计表 + 同一 confirmer/hub，子层审批请求由父侧端点决议） | test_gate_inheritance 10 项 + traj15 |

- **缺口实录（诚实留痕）**：MINI-33 之前，swarm/supervisor 构造子 Agent 不传 gate
  ——委派出的子 Agent 绕过权限闸，连"父层藏起来的危险工具"都全量可见可执行，
  违反本契约。修复 = 委派路径 gate 透传；唯一正确接线是**共享父 gate 对象**——
  给子 Agent 新建独立 hub 会产生永不可决的审批（无外部决议通道，fail-safe 超时
  默认拒绝）。
- **拒绝可见性**：MINI-33 起两个补偿通道——delegate 摘要头带"权限拒绝 N 次"
  计数（共享审计表窗口统计）+ 共享 gate.audit 侧表（traj15 判分凭此核验恰好
  2 条拒绝）；MINI-40 增第三通道——子层事件以 type="delegation" 转发进父事件流
  （"看得见但不进父窗口"：可观测与上下文不污染并存，子层 permission_denied
  载荷对父可见，父流内不存在裸 permission_denied 类型的子层事件）。traj15
  forbid 同步收紧：子层若真执行了危险工具，其 delegation 转发也被禁止项抓住。
- **仍在闸外（如实声明）**：supervisor 的 llm 路由是"选 worker"的编排决策，不执行
  工具，不受闸约束（worker 的执行面受闸）；工厂产物显式自带的 gate 不被运行时
  覆盖（`agent.gate = agent.gate or self.gate`，工厂自担）。
