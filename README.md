# miniagent —— 自研 mini Agent 框架 / Harness

> 零 Agent 框架依赖（不用 LangChain/LangGraph），纯 Python 实现 Agent 循环、工具注册、
> 上下文工程、checkpoint 恢复、死循环护栏与子 Agent 委派。
> **142 项 pytest 全绿（全 mock 无网络，2026-11-09 实跑口径）｜12 任务 × 3 条件对照评测数字见下文。**
>
> [![CI](https://github.com/anlanjc/miniagent/actions/workflows/ci.yml/badge.svg)](https://github.com/anlanjc/miniagent/actions/workflows/ci.yml) [![tests](https://img.shields.io/badge/pytest-142%20passed-brightgreen)]() [![deps](https://img.shields.io/badge/依赖-零框架·纯实现-blue)]() [![评测](https://img.shields.io/badge/对照评测-12任务×3条件-blue)]()

## 架构总览

```mermaid
flowchart LR
    U[用户] --> LOOP{{Agent Loop<br/>LLM 调用 ↔ 工具执行}}
    LOOP --> TOOLS[工具注册表<br/>三级权限·危险确认]
    LOOP --> CTX[上下文工程<br/>压缩/checkpoint/死循环护栏]
    LOOP --> SUB[子 Agent 委派<br/>Supervisor 拓扑·聚合预算]
    LOOP --> REC{{协议恢复<br/>真实文本镜像·串扰=0}}
    SUB --> LOOP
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
    E[结构化事件流 AgentEvent] -.-> API[FastAPI SSE 真流式 + 控制台]
```

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -i https://pypi.org/simple/ -r requirements.txt
.venv/Scripts/python -m pytest -q                      # 142 passed（评审2.0 MA-12：总数以实跑为准，分项见 EVIDENCE）
.venv/Scripts/python examples/demo_tools.py            # 多工具任务
.venv/Scripts/python examples/demo_context.py          # 触发上下文压缩
.venv/Scripts/python examples/demo_swarm.py            # 子 Agent 委派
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

> 口径注（评审2.0 MA-7 修复后，2026-11-09 复跑）：压缩修复（收敛保证+摘要 memo+开销入账）
> 改变了 B/C 条件的 token 账目——B 主循环 11,629 / 摘要开销 3,871（重复摘要被 memo 消灭，
> 修复前同条件摘要开销 8,718）、C 11,274（硬截断分支同样收敛）。**结论不变：压缩 12/12 vs
> 硬截断 10/12**。上表数字为 2026-10-28 首跑存档（A 条件 23,150 系 ADR-9 消息镜像改造后的
> 存档口径），复跑命令 `python evals/run_eval.py`。

## 与 LangChain/LangGraph 的取舍（什么时候自研）

| 维度 | LangGraph | miniagent |
|---|---|---|
| 循环与条件边 | StateGraph 通用状态机，能力全 | 单循环 + 显式护栏，约 300 行看得见全部行为 |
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
   独立预算；父窗口只收摘要报告（swarm.py 头部注释就是答案）。
4. **"工具调用死循环怎么办？"** —— 滑动窗口死循环检测（连续 K 次同工具同参数）→
   注入提醒给最后一次机会 → 仍循环则终止（stopped_reason=loop_detected）；
   外加步数熔断与单条结果 token 上限三道闸。
5. **"ReAct 循环怎么实现？"** —— 见 core.py：Thought/Action/Action Input 文本协议解析
   （_parse_react）与原生 function calling 双模式走同一条主循环；格式不合法回灌纠错
   提示最多 2 次。
6. **"长程任务变慢怎么归因？"** —— 每步事件带 ts 与 token 账目（AgentEvent/AgentResult），
   API 暴露 /runs/{id}；先看事件时间线分清是工具慢还是 LLM 慢，再看压缩频率是否
   异常（压缩本身有成本）。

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
├── miniagent/          # 包：llm/tools/core/context/guard/memory/swarm/api
├── tests/              # 142 项测试（全 mock，无网络）
├── examples/           # 3 个确定性 demo + real_smoke.py（配 key 跑真模型）
├── evals/              # 12 任务 × 3 条件对照评测 + eval_results.json
├── static/             # 单文件控制台页（SSE 流式渲染）
└── docs/TAKEOVER.md    # 接手指南：白板重写清单/必做实验/原创扩展
```

## 边界与已知限制（诚实声明）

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
- fc 模式的消息回填用简化的 Observation 文本约定（对 OpenAI 兼容端点有效），
  严格的 role:"tool" 协议列为 TAKEOVER 扩展项。

## 长期记忆集成（miniagent × memomind，原创）

Agent 通过 `remember` / `recall` 两个工具获得跨会话记忆（接入同工作区 memomind 项目：抽取→操作决策→时序图→混合检索→衰减全链路）。跨会话 demo：第一轮自我介绍、第二轮全新会话即可召回——`python examples/demo_memory.py`。10 项集成测试（含冲突消解 supersede 留痕、疑问句守门、缺依赖降级）；依赖方向单向（memomind 对框架零感知），缺失时抛带指引的 MemoryDependencyError。CI 由 ci.yml 自动 checkout memomind 姊妹仓到仓库旁路——11 项集成测试在 CI 真跑；独立环境缺姊妹仓时这批测试整模块自动跳过（pytest 模块级守卫兜底，不误红，评审 4.0 MINI-3）。设计决策见 `docs/memory_adr.md`。

## 工具权限分级 + 人工确认（原创）

只读/写入/危险三级权限闸：未声明的工具默认只读；**危险类未接人工确认通道时对模型隐藏菜单**（不给提示注入留入口），接入 confirmer 后高危调用必须人工放行（human-in-the-loop 挂起点）。每个判定产生审计记录；拒绝以 `[权限拒绝]` 观察值回灌——模型自行调整、循环不崩。**支持 DynamicRule 按参数动态判级**（如写部署目录 → 升级危险）。13 项权限测试（全量 142 绿）；设计论证见 `docs/permissions_adr.md`。

## 真模型冒烟结果（deepseek-v4-flash，2026-10-28）

真实 DashScope 兼容端点跑通 react 循环（real_smoke.py）：protocol 兼容 ✓、工具往返 ✓、
富士山换算答案正确（12388.3 英尺）。有趣的观察：真模型一步直接心算正确未调计算器——
**协议兼容性与工具调用质量的冒烟通过**；更复杂任务的真模型评测数字待补（评测框架不动，
换 provider 即跑）。

## Supervisor 多 Agent 拓扑（原创）

中心路由 + 能力化 worker：rule 路由（关键词，确定性）/ llm 路由（路由模型选人，非法名抛 RoutingError）双档；**聚合预算**跨 worker 控成本（超限产出部分结果+over_budget 标记）；worker 失败透传 stopped_reason 归因；**run_many 并发派发**（线程池+聚合预算+按序返回；锁只护聚合账目，执行真并发——评审2.0 MA-2 修复）。14 项测试（全量 142 绿）；与 swarm（手动委派）的分工论证见 `docs/supervisor_adr.md`。零网络演示：`.venv/Scripts/python examples/demo_supervisor.py`——MockLLM + 两个关键词 worker 走三场景（路由命中含 RoutingError 可见 / 聚合预算超限=部分结果 / worker 失败归因），每单打印逐事件与跨 worker 聚合账目。
