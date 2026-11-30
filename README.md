# miniagent —— 自研 mini Agent 框架 / Harness

> 零 Agent 框架依赖（不用 LangChain/LangGraph），纯 Python 实现 Agent 循环、工具注册、
> 上下文工程、checkpoint 恢复、死循环护栏与子 Agent 委派。
> **268 项 pytest 全绿（全 mock 无网络，2026-11-29 实跑口径）｜12 任务 × 3 条件对照评测 + 15 条轨迹评测数字见下文。**
>
> [![CI](https://github.com/anlanjc/miniagent/actions/workflows/ci.yml/badge.svg)](https://github.com/anlanjc/miniagent/actions/workflows/ci.yml) [![tests](https://img.shields.io/badge/pytest-268%20passed-brightgreen)]() [![deps](https://img.shields.io/badge/依赖-零框架·纯实现-blue)]() [![评测](https://img.shields.io/badge/对照评测-12任务×3条件-blue)]() [![轨迹](https://img.shields.io/badge/轨迹评测-15条机制路径-blue)]() [![审批](https://img.shields.io/badge/审批-异步人工·挂起决议恢复-blue)]() [![MCP](https://img.shields.io/badge/MCP-零依赖Host·同链路受控-blue)]()

## 架构总览

```mermaid
flowchart LR
    U[用户] --> LOOP{{Agent Loop<br/>LLM 调用 ↔ 工具执行}}
    LOOP --> TOOLS[工具注册表<br/>三级权限·危险确认]
    LOOP --> CTX[上下文工程<br/>压缩/checkpoint/死循环护栏]
    LOOP --> SUB[子 Agent 委派<br/>Supervisor 拓扑·聚合预算]
    LOOP --> MCP[MCP Host<br/>零依赖客户端·远端工具同链路]
    LOOP --> REC{{协议恢复<br/>严格 fc 回填·串扰=0}}
    LOOP --> TR{{trace 归因<br/>LLM/工具/压缩三段实测}}
    SUB --> LOOP
    MCP --> LOOP
```

> 简历定位：回答 2026-09/10 面试真题的作品化证据——"Harness 概念？""Agent Loop 怎么实现？"
> "上下文压缩丢信息怎么最小化？""子 Agent 递归怎么不挤爆 token？""工具调用死循环怎么办？"
> （Kimi Code JD 原文关键词：Agent Loop / Tool Use / Context Engineering）

## 架构

```mermaid
flowchart TB
    subgraph Agent循环 core.py
        A[task] --> L[[LLM 调用 react/fc 双模式]] --> P{解析}
        P -->|final| F[最终答案]
        P -->|tool_calls| G{护栏 guard.py<br/>死循环检测/步数熔断}
        G --> PERM{权限闸 permissions.py<br/>三级分类/动态判级/人工确认}
        PERM -->|放行| T[工具受控执行 tools.py<br/>超时/截断/异常包装]
        PERM -->|拒绝| O2[权限拒绝观察值回灌]
        T --> O[Observation 回灌] --> C{上下文预算 context.py}
        C -->|超预算| S[滚动摘要压缩<br/>+信息保留检查]
        C -->|预算内| L
        S --> L
    end
    M[checkpoint memory.py<br/>每步落库可续跑] -.-> Agent循环
    W[子Agent委派 swarm.py<br/>独立上下文+继承token预算] -.-> Agent循环
    SV[supervisor.py<br/>能力路由+聚合预算<br/>rule/llm 双档] -.-> W
    MEM[memory_tool.py<br/>remember/recall<br/>接入 memomind 长期记忆] -.-> Agent循环
    MC[mcp_client.py<br/>零依赖 MCP Host<br/>远端工具同链路受控] -.-> Agent循环
    E[结构化事件流 AgentEvent<br/>+ 步级耗时归因 timings] -.-> API[FastAPI SSE 真流式<br/>runs SQLite 持久化<br/>/runs/{id}/trace]
```

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -i https://pypi.org/simple/ -r requirements.txt
.venv/Scripts/python -m pytest -q                      # 268 passed（总数以实跑为准，分项见 EVIDENCE）
.venv/Scripts/python examples/demo_tools.py            # 多工具任务
.venv/Scripts/python examples/demo_context.py          # 触发上下文压缩
.venv/Scripts/python examples/demo_swarm.py            # 子 Agent 委派
.venv/Scripts/python examples/demo_resilience.py       # 韧性组合子：重试/快速失败/故障切换
.venv/Scripts/python examples/demo_mcp.py              # 跨仓闭环：接 askbi 的真实 MCP server
.venv/Scripts/python serve.py                          # 控制台 + SSE 流式 + trace 归因 + 历史运行面板（浏览器演示，端口 8780）
.venv/Scripts/python evals/run_eval.py                 # 三条件对照评测
```

接真实模型（任选 DashScope/DeepSeek/GLM 的 OpenAI 兼容端点）：

```bash
set MINIAGENT_LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
set MINIAGENT_LLM_API_KEY=sk-xxx
set MINIAGENT_LLM_MODEL=deepseek-v4-flash-0731
.venv/Scripts/python examples/real_smoke.py
```

## 评测结果（确定性 mock，可一键复现）

`python evals/run_eval.py`：12 个多步任务（检索→换算→写文件），其中 2 个任务的
成功判据要求**最终回答仍能引用早期步骤查到的事实**。模拟模型行为：上下文里
信息还在就能引用，丢了就只能答"记不清"。

| 条件 | 预算 | 任务成功率 | 主循环 tokens | 摘要开销 | 说明 |
|---|---|---|---|---|---|
| A 无预算上限 | ∞ | **12/12** | 10,817 | 0 | baseline |
| B 滚动摘要压缩 | 260 | **12/12** | 10,379 | 2,148 | 压缩触发 12 次，**关键事实零丢失** |
| C 硬截断 | 260 | **10/12** | 10,010 | 0 | **2 个依赖早期事实的任务失败** |

**结论（面试可讲）**：同一预算下，带信息保留检查的滚动摘要压缩 100% vs 硬截断 83.3%；
代价是摘要调用的 token 开销（2148）——3 步短任务上不划算，但 A 条件在真实 API 下
根本无法在 260 预算内完成，**长任务上这是"能跑完且不丢信息"与"跑完但答案错了"的差别**。
诚实补一句：压缩收益随任务变长才显现，短任务上我反而推荐加大预算不压缩。

明细：`evals/eval_results.json`。

> 口径注（2026-11-28 复跑，当前存档口径）：**A 12/12（23,918）/ B 12/12（主循环
> 12,990 / 摘要 4,112）/ C 10/12（11,578）**——结论不变：压缩 12/12 vs 硬截断
> 10/12。账目较 11-09 存档（B 11,629/3,871、C 11,274）的漂移已实证归因：本批
> （MINI-14~18）worktree 对照逐位一致、零漂移，差值源自 MINI-12（11-18 transcript
> 头尾开窗改摘要输入）后 run_eval 首次复跑（EVIDENCE §10）。复跑命令
> `python evals/run_eval.py`。

## 与 LangChain/LangGraph 的取舍（什么时候自研）

| 维度 | LangGraph | miniagent |
|---|---|---|
| 循环与条件边 | StateGraph 通用状态机，能力全 | 单循环 + 显式护栏，核心三模块 ~1100 行看得见全部行为 |
| 上下文工程 | 需自己组装（trim/summarize 消息） | 内建预算-压缩-保留检查闭环，事件留痕 |
| checkpoint | 内建（serde 生态） | sqlite 单表，语义透明可手写 |
| 适合场景 | 多节点复杂编排、团队协作 | 需要完全掌控行为/排查问题/教学演示 |

**用框架的三个理由**（面试官可能反问）：生态与集成、复杂拓扑的可靠性、社区答案多。
**自研的三个理由**：行为可预测可审计（每个事件可见）、上下文策略可以按业务定制
（本项目就是例子）、面试时"讲得出每一行为什么存在"。

## 面试六连答（每题对应本仓库的实现）

1. **"Harness 是什么？"** —— 模型之外的整套工程外壳：循环调度（core）、工具执行
   （tools）、上下文管理（context）、错误恢复（checkpoint）、观测（事件流+API）。
   本仓库就是一个可运行的最小 Harness。
2. **"上下文压缩怎么不丢信息？"** —— 三层保留（system 全保/最近 N 轮原文/更早滚动摘要）
   + **压缩后信息保留检查**（check_preserved 机械验证关键词仍在摘要中，丢失项写入
   CompressionEvent 供上层决策）。评测对照证明：同预算下压缩 100% vs 截断 83.3%。
3. **"子 Agent 递归怎么不挤爆 token？"** —— 子 Agent 独立上下文从子任务重新开始；
   独立预算；父窗口只收摘要报告（swarm.py 头部注释就是答案）。**子过程仍全程可
   观测**（MINI-40：子事件以 delegation 类型转发进父事件流/trace/SSE，但子事件
   载荷与子 thought 原文不进父模型窗口——"看得见"与"不挤爆"并存）。
4. **"工具调用死循环怎么办？"** —— 滑动窗口死循环检测（连续 K 次同工具同参数）→
   注入提醒给最后一次机会 → 仍循环则终止（stopped_reason=loop_detected）；
   外加步数熔断与单条结果 token 上限三道闸。
5. **"ReAct 循环怎么实现？"** —— 见 core.py：Thought/Action/Action Input 文本协议解析
   （_parse_react）与原生 function calling 双模式走同一条主循环；格式不合法回灌纠错
   提示最多 2 次。
6. **"长程任务变慢怎么归因？"** —— 已真实现：每步迭代一张 timings 记录
   （压缩/LLM/工具三段 perf_counter 实测 + 迭代结局），`GET /runs/{id}/trace`
   直接输出归因三段、占比与 bottleneck 结论。为什么不用事件时间戳差分？
   Windows 上 time.time() 粒度 ~15ms，量不了单次调用（ADR-11）。

## 构建中真实踩的两个坑（STAR 素材）

1. **静默回退吞掉类型信息**：工具 schema 生成时把 `typing.get_type_hints` 误写成
   `inspect.get_type_hints`，又用 `except Exception: hints={}` 兜底——所有参数类型
   静默退化成 string，功能"看起来正常"。是测试断言 `integer` 类型才暴露的。
   **教训：回退分支必须留痕（日志/计数），关键路径上的 except 别静默吞。**
2. **线程池超时的假超时**：`with ThreadPoolExecutor()` 的 `__exit__` 会
   `shutdown(wait=True)`，`future.result(timeout=0.3)` 虽然准时抛了超时，
   但退出时仍等满 2 秒——"超时返回了但没快"。改为 `shutdown(wait=False,
   cancel_futures=True)` 并诚实注明线程无法强杀的限制。**教训：超时要测墙钟时间，
   不是只测有没有抛异常。**

## 目录结构

```
miniagent/
├── miniagent/          # 包：core/llm/tools/context/guard/memory/swarm/supervisor/
│                       #      permissions/parallel/api/memory_tool/mcp_client
├── tests/              # 268 项测试（全 mock，无网络；MCP 含真子进程 stdio 往返）
├── examples/           # 8 个确定性 demo + real_smoke.py（配 key 跑真模型）
├── evals/              # 12 任务 × 3 条件对照评测 + 压缩保真度评测 + eval_results.json
├── static/             # 单文件控制台页（SSE 流式渲染）
└── docs/TAKEOVER.md    # 接手指南：白板重写清单/必做实验/原创扩展
```

## 边界与已知限制（诚实声明）

- **①已修复（MINI-33/40，2026-11-29/30）**：权限闸覆盖面审计发现并闭合了委派层缺口——
  此前 swarm/supervisor 构造子 Agent 不传权限闸，子 Agent 连"父层藏起来的危险
  工具"都全量可见可执行，打破"远端工具走同一受控链路"承诺；现委派路径共享父
  gate（同一审计表与确认通道），轨迹 traj15 + 10 项继承测试钉住。**委派子过程
  可观测（MINI-40）**：子事件以 delegation 类型转发进父事件流（SSE/记录/trace
  同链路可见），"看得见但不进父窗口"——可观测与上下文不污染并存，子层若真执行
  危险工具其转发也被 traj15 禁止项抓住。**②仍不在闸
  管辖**（新边界，如实声明）：supervisor 的 llm 路由是"选 worker"的编排决策，
  不执行工具，不受权限闸约束（worker 执行面受闸）；工厂产物显式自带的 gate 不被
  运行时覆盖（工厂自担）；并发委派下共享审计表条目顺序跨线程交错（总账口径）。
  **③以下为原有边界**（继续有效）：
- 确定性评测验证的是**链路逻辑与策略正确性**，非真实模型的语义质量；接真模型
  用 `examples/real_smoke.py` 冒烟 + 同一套评测命令复测。
- 工具执行超时是"放弃等待"而非杀死线程（Python 线程不可强杀）。超时来源已可配
  （评审 4.0 MINI-1）：串行路径走 `AgentConfig.tool_timeout`（缺省 30s）+
  `tool_timeouts` 按工具名覆盖；`delegate_subtask` 一次调用 = 子 Agent 完整多步
  循环，注册时应采用 `swarm.delegate_tool_timeouts()` 推荐值（300s），否则真模型
  下几乎必然超时。**已知边界**：超时被放弃的线程（含子 Agent 孤儿循环）无协作式
  取消钩子，会自然跑完、结果被丢弃、token 继续消耗——烧钱幅度由子 Agent
  `budget_tokens` 熔断兜底（子预算上限 1500），协作式取消列为 TAKEOVER 扩展项。
- checkpoint 恢复按"快照重放上下文"实现，不承诺跨版本 schema 兼容。
- fc 模式的消息回填已升级为**严格 role:"tool" 协议**（2026-11-28，TAKEOVER N1
  交付）：assistant 侧结构化 tool_calls + tool_call_id 配对回传，react 文本镜像
  不动；与上下文压缩的正交性（配对原子性）见 docs/fc_protocol_adr.md。
- 协作式取消已上收 **Agent 本体**（MINI-23）：cancel_event 双检查点（LLM 发起前
  / 工具执行前），stopped_reason=cancelled 独立细因，checkpoint 落现场可续跑；
  线程不可强杀的边界不动（子进程强杀仍是 N3 投递后项）。
- provider 韧性组合子（MINI-22）：LLMError 错误分类（retryable 三态）+
  RetryingLLM 指数退避 + FallbackLLM 跨供应商切换（switches 计数可观测），
  推荐栈 FallbackLLM(RetryingLLM(p), RetryingLLM(f))——Agent 主循环零感知。

## 长期记忆集成（miniagent × memomind，原创）

Agent 通过 `remember` / `recall` 两个工具获得跨会话记忆（接入同工作区 memomind 项目：抽取→操作决策→时序图→混合检索→衰减全链路）。跨会话 demo：第一轮自我介绍、第二轮全新会话即可召回——`python examples/demo_memory.py`。11 项集成测试（含冲突消解 supersede 留痕、疑问句守门、缺依赖降级）；依赖方向单向（memomind 对框架零感知），缺失时抛带指引的 MemoryDependencyError。CI 由 ci.yml 自动 checkout memomind 姊妹仓到仓库旁路——11 项集成测试在 CI 真跑；独立环境缺姊妹仓时这批测试整模块自动跳过（pytest 模块级守卫兜底，不误红，评审 4.0 MINI-3）。设计决策见 `docs/memory_adr.md`。

## 工具权限分级 + 人工确认（原创）

只读/写入/危险三级权限闸：未声明的工具默认只读；**危险类的拦截在执行闸**（core 的
gate.check：未接人工确认通道时一律拒绝、不给提示注入留入口；接入 confirmer 后高危
调用必须人工放行——human-in-the-loop 挂起点）。fc 模式下危险工具还会从 schema 菜单
裁剪（visible_tools）；react 文本协议菜单保留全量——模型可以点名调用，执行时被闸
拦下并回灌 `[权限拒绝]` 观察值——模型自行调整、循环不崩（不静默）。**支持
DynamicRule 按参数动态判级**（如写部署目录 → 升级危险）。13 项权限测试；设计论证
见 `docs/permissions_adr.md`（覆盖全部执行路径的契约节见其 §契约）。

**异步人工审批（MINI-27/28，挂起-决议-恢复）**：confirmer 缝的异步实现——`ApprovalHub.confirm` 在工具执行线程内挂起，POST `/runs/{id}/approvals/{key}` 决议后放行/拒绝；三种唤醒源（决议 > 取消 > 超时默认拒绝）全留痕 hub 审计，迟到决议如实丢弃。拒绝不是终止：理由经 `permission_denied` 回灌，模型改道安全工具收尾。**ToolGate.check 二态签名不动、Agent 主循环零改动**——服务层 `create_app(approval_timeout=...)` 一参接入（SSE approval 帧 + 控制台批准/拒绝按钮）。零网络演示：`python examples/demo_approval.py`（无通道拒绝 / 批准执行 / 拒绝改道三场景）。设计论证见 `docs/approval_adr.md` 与 ADR-13。

## 真模型结果（deepseek-v4-flash @ DashScope compatible-mode）

- **30 任务批量评测（react，2026-11-29 复测口径）**：pass@1 **30/30 = 100%**，
  **一次通过**（无补跑无重判）；平均 3.80 步 / P50 延迟 11.4s / tokens P50 2,484；
  协议恢复仅触发 1 次。语料含 6 条虚构条目（青鸾湖/雾隐峰/星槎江等，名称与数字
  自造）专门防"凭参数记忆答题"。逐任务明细与失败归因见 `evals/real_batch_report.md`
  （mock 与 real 数字永不混用）。
- **30 任务批量评测（fc，2026-11-29 首跑口径）**：pass@1 **30/30 = 100%**，
  **一次通过**；平均 **2.57 步** / P50 延迟 **6.3s** / tokens P50 2,773 /
  **协议恢复 0 次**（原生 tool_calls 无串扰形态）。**双模式受控对照**：同一任务集
  同一判据，协议选择不改变正确性（两模式 100%），只改变步数/延迟/开销形态——
  对照表见 `evals/real_fc_report.md`；产物/账本与 react 全后缀隔离
  （`.real_batch_ledger_fc.json` 独立窗口）。
- **fc 严格协议真模型冒烟（2026-11-29）**：真模型走 fc 模式原生 tool_calls 往返，
  严格 role:"tool"/tool_call_id 配对校验**逐轮零违例**；虚构条目检索+写文件全对
  （`evals/real_fc_smoke.py`；模型尝试绝对路径与 `..` 逃逸均被 resolve_under 拒绝
  ——护栏留证）。
- **首轮史（2026-10-29 冻结口径）**：30/30，但有 c7/m5 传输超时补跑、c2/l1 金标
  自错离线重判；2026-11-29 在 MINI-14~31 全部落地（新增 7 个模块）后复测一次干净
  扫过——**复测即回归证据**。
- 花费：账本窗口制（保守上限价 ¥4/M in、¥12/M out 估算）——react 复测窗口 ¥0.76
  与 fc 首跑窗口 ¥0.37 各自独立起账（各自上限 ¥2 未超）；key 在
  policy-compass/.env，报告与 JSON 不含 key。

## Supervisor 多 Agent 拓扑（原创）

中心路由 + 能力化 worker：rule 路由（关键词，确定性）/ llm 路由（路由模型选人，非法名抛 RoutingError）双档；**聚合预算**跨 worker 控成本（超限产出部分结果+over_budget 标记）；worker 失败透传 stopped_reason 归因；**run_many 并发派发**（线程池+聚合预算+按序返回；锁只护聚合账目，执行真并发——评审2.0 MA-2 修复）。14 项测试（全量 268 绿）；与 swarm（手动委派）的分工论证见 `docs/supervisor_adr.md`。零网络演示：`.venv/Scripts/python examples/demo_supervisor.py`——MockLLM + 两个关键词 worker 走三场景（路由命中含 RoutingError 可见 / 聚合预算超限=部分结果 / worker 失败归因），每单打印逐事件与跨 worker 聚合账目。

## MCP Host：零依赖客户端 + 同链路受控（原创，2026-11-28）

MCP stdio 传输本质是 newline-delimited JSON-RPC 2.0，协议面只有 4 个方法——
`mcp_client.py`（~330 行）手写实现，不拉 SDK（与 llm.py httpx 直连同一论证：
拉 SDK 学不到协议）。`register_mcp_tools` 把远端工具桥进**同一个** ToolRegistry：
权限闸判级（默认只读级，危险操作交 DynamicRule 按参数升级）、双层超时（客户端
recv 超时 + 线程池超时）、cap 限长、事件流、死循环护栏**一个不少**——"接了 MCP"
不是新增旁路，而是接入宿主已有的安全面。

**跨仓生态闭环**（`examples/demo_mcp.py`）：自研 Harness（零新增依赖）↔ askbi 的
FastMCP 数据服务真实往返——initialize 握手 → list_metrics（指标字典）→
query_metric（DSL→SQL→DuckDB 沙箱）→ react 循环完整跑通，权限审计同链路留痕。
服务端反向请求按 JSON-RPC 规范回 -32601（诚实边界：不假装实现 sampling 等能力）。
设计论证见 `docs/mcp_host_adr.md`。

## 步级耗时归因 + runs 持久化（原创，2026-11-28）

- **归因**：每次 LLM 迭代一张 timings 记录（压缩/LLM/工具三段 perf_counter 实测
  + 迭代结局），`GET /runs/{id}/trace` 输出归因三段、占比与 bottleneck 结论。
  为什么不用事件时间戳差分？Windows 上 time.time() 粒度 ~15ms，量不了单次调用
  （ADR-11）。
- **持久化**：运行记录 SQLite 写穿透（`create_app(record_db_path=...)`）——重启
  进程后 `GET /runs/{id}` 仍可读；重启时在跑记录如实改判 error（谎报 running 比
  404 更糟）。checkpoint 管"单个任务从哪一步继续"，这里管"历史运行查得到"。
- **顺带修掉的语义谎报**（测试驱动发现）：worker 此前把 `agent.run()` 正常返回
  一律记 completed——协作式取消/死循环/步数/预算熔断全被谎报 completed；现按
  stopped_reason 落册，断连取消端到端测试钉住"LLM 实际只调 2 次"的止损数字。
- **token 步级归因**（MINI-29）：timings 记录扩至 LLM 主调用与压缩摘要两笔账
  （llm_in/llm_out/comp_in/comp_out 四键），`GET /runs/{id}/trace` 输出四键聚合
  ——哪段耗时慢与哪个 step 烧 token，同一张表看清。
- **子 Agent token 真实账目**（MINI-43）：委派终局经 delegation 缝发真实 usage
  事件，run 记录与 trace 聚合 `sub_tokens`（in/out/delegations）——多 Agent run
  的总账可拆分"父烧多少、子占多少"；无委派 run 如实缺席。

## 轨迹评测 + CI 门禁（原创，2026-11-28/29）

与 run_eval 判**产物**互补，轨迹评测判**过程**：15 条机制路径，每条断言
"工具调用的选择、顺序与关键参数"的事件子序列（expected 按序匹配 + forbid 禁现
+ 终态断言）——**死循环止损、审批拒绝改道、委派闸继承拦截这类"正确行为"也纳入
判分**（traj15：父直调危险工具被拒 → 委派子 Agent 子层共享父闸再拒，子层凭证
经共享审计侧表核验）。
`evals/run_trajectory.py` 全确定性 mock 离线复现；`scripts/eval_gate.py` 把
三条件对照 + 压缩保真 + 轨迹三评测串成统一门禁，任一劣化 SystemExit(1)
（"评测失败显式 exit 1，而非只当报告数字"），CI ruff+pytest+eval_gate 三连。
