# PROJECT BOOK · miniagent 自研 mini Agent 框架 / Harness

> 配套：[README](../README.md)（架构图+评测数字）｜[TAKEOVER](TAKEOVER.md)（重写清单与实验）｜[evals/run_eval.py](../evals/run_eval.py)（三条件对照评测）
> 本书的代码引用一律用「模块 + 函数/类名」锚点（如 `Agent.run()`、`compress_messages`），**不写行号**——行号会随演进漂移（评审 4.0 MINI-5：旧版行号锚点曾系统性漂移 5~160 行，"逐一核对"承诺不成立，故从根上废除行号引用）；按符号用编辑器检索即可直达。
> **快照日期：2026-11-30**（六批 MINI-33~44 同步：委派闸继承——工具三入口覆盖面闭合/轨迹评测 15 条/TAKEOVER §2 实验清账/真模型双模式隔离/GET /runs 历史列表/委派子过程可观测/runs 记录 task+mode 列/子 Agent token 真实账目/控制台历史面板；测试总数 280 以实跑为准，分项见 [EVIDENCE.md](../EVIDENCE.md)）。

---

## 0. 一页定位

**是什么**：一个 ~3200 行的 Agent 运行时（Harness，14 个模块）：ReAct/Function Calling 双模式循环（严格 role:"tool" 回填）、类型注解自动生成工具 schema、预算制上下文压缩（压缩与 fc 配对原子性正交）、checkpoint 断点续跑、死循环护栏、子 Agent 委派、**零依赖 MCP Host**（远端工具同链路受控）、步级耗时归因、运行记录持久化——**零 Agent 框架依赖**（仅 httpx/pydantic/fastapi/uvicorn）。

**回答哪道面试必答题**：Kimi Code JD（2026-08-05）原文要求 "Agent Loop、Tool Use、Context Engineering"；字节 2026-09 真题 "Harness 概念？上下文压缩丢信息怎么最小化？子 Agent 递归怎么不挤爆 token？工具调用死循环怎么办？"——这个仓库是这四道题的**可运行答案**，每道题都能指到具体函数。

**组合叙事**：检索增强（policy-compass）→ 工具编排（askbi）→ **底层引擎（本仓库）** → 评测量化（agenteval）→ 认知记忆（memomind）。miniagent 让你从"框架使用者"升级为"知道框架底下是什么的人"。

**简历一句话版**：不依赖任何 Agent 框架自研 Agent Runtime（268 项测试，实跑口径）：双模式循环（fc 严格 role:"tool" 协议）、@tool 自动 schema、滚动摘要压缩+信息保留检查（对照实验压缩 12/12 vs 硬截断 10/12）、checkpoint 恢复、死循环三道闸、子 Agent 独立预算硬熔断委派（委派路径权限闸继承+子过程事件可观测）、零依赖 MCP Host（远端工具同权限闸/超时/护栏链路，跨仓接入真实 MCP server）、步级耗时+token 双归因（/runs/{id}/trace）、异步人工审批（挂起-决议-恢复，危险工具治理）、运行记录 SQLite 持久化（GET /runs 历史列表）；另有长期记忆集成/权限分级+动态判级/supervisor 拓扑三个扩展（见 docs/ 各 ADR）。

---

## 1. 技术栈全景（每一层"选了什么、为什么、放弃了什么"）

| 层 | 选型 | 为什么 | 被否掉的方案及原因 |
|---|---|---|---|
| LLM 接入 | httpx 直连 OpenAI 兼容接口（llm.py 的 `OpenAICompatibleLLM`） | 零 SDK 依赖；SSE 流式解析亲手写一遍（llm.py 的 `OpenAICompatibleLLM.stream`）才懂协议 | `openai` 官方 SDK（屏蔽了协议细节，学习目标下是负资产）、LiteLLM（多供应商路由，本项目只需一个 provider 抽象） |
| 测试/演示确定性 | MockLLM 脚本队列（llm.py 的 `MockLLM`） | `calls` 记录收到的 messages，可断言"上下文里到底有什么"；注入 `ContextAwareMockLLM`（evals/run_eval.py）还能模拟"信息丢失后模型答错" | 直接调真模型评测（贵、不可复现、CI 不可跑） |
| 工具 schema | 签名+`typing.get_type_hints` 手写生成（tools.py 的 `_build_parameters`） | 40 行看懂 FC 的 schema 从哪来；支持默认值→required 推导 | pydantic 自动 schema（askbi 已用 pydantic，这里手写是为了教学透明；代价是复杂类型支持有限——`_schema_for` 未知注解回退 string） |
| 循环编排 | 单循环双模式（core.py 的 `Agent.run`） | react（文本协议）/fc（原生 tool_calls）走同一主循环，核心三模块 ~1100 行全部行为可审计（全仓 ~3300 行） | LangGraph StateGraph（能力全但行为黑盒；多节点复杂编排的需求 askbi 已覆盖） |
| 上下文管理 | 字符比例粗估 token（llm.py 的 `estimate_tokens`：CJK 1/字、ASCII 4/字符）+ 滚动摘要压缩（context.py 的 `compress_messages`） | 无离线 tokenizer 依赖；预算控制只需量级正确 | tiktoken（精确但要拉 BPE 词表文件，离线不可用）；文档化误差说明见 `estimate_tokens` 的 docstring |
| 压缩对照组 | `allow_compression=False` 硬截断模式（`compress_messages` 内分支） | 让"压缩 vs 截断"成为同一代码路径的 A/B 对照，评测才有说服力 | 只实现压缩不实现对照（数字就无从谈起） |
| checkpoint | SQLite 单表 (run_id, step)→state JSON（memory.py 的 `CheckpointStore`） | 每步快照、按 step 取最新即恢复点；语义透明 | LangGraph checkpointer（serde 生态强但黑盒）、纯 JSON 文件（无 run 索引） |
| 工具执行隔离 | 线程池 + `future.result(timeout)` + `shutdown(wait=False, cancel_futures=True)`（tools.py 的 `Tool.invoke`） | 简单可靠；**诚实边界：线程无法强杀，只能放弃等待** | asyncio（工具都是同步函数，收益为零）、子进程沙箱（重，列为扩展） |
| 服务层 | FastAPI SSE 真流式（api.py，ADR-5 队列驱动；评审 2.0 MA-4 升级 async 生成器 + 并发信号量 429 背压 + 记录 LRU/TTL） | tracer 发生即推，首事件先于 Agent 结束到达；慢流不占线程池 token | WebSocket（单向流式用不上） |
| MCP 接入 | 手写 newline-delimited JSON-RPC 客户端（mcp_client.py，MINI-17） | stdio 传输协议面只有 4 个方法，30 行手写才看得到"按 id 配对/通知无 id/反向请求要应答"；远端工具桥进同一 ToolRegistry 走同一权限闸/超时/护栏——不是旁路而是接入宿主安全面 | mcp 官方 SDK（屏蔽协议细节，20 倍体积换三方法，学习目标下是负资产——同 llm.py 论证） |
| 运行观测 | 步级耗时三段实测（MINI-18，perf_counter）+ /runs/{id}/trace 归因端点；运行记录 SQLite 写穿透（MINI-15） | Windows time.time() 粒度 ~15ms 量不了单次调用，必须 perf_counter；重启可查是 Harness 份内事（腾讯 Agent Harness JD 原文"状态持久化"） | 事件 ts 差分（粒度不够）、OTel SDK（单机框架"观测货币自定义"的人设，加 SDK 是增重不是增明） |
| provider 韧性 | 两个组合子（MINI-22）：RetryingLLM 指数退避 + FallbackLLM 跨供应商切换，错误分类挂 LLMError.retryable | 供应商挂了/限流怎么办是高频追问；重试管抖动、切换管故障是两个时间尺度，一个大类装不下 | tenacity 类重试库（零依赖人设 + 错误分类语义贴 LLMError） |
| 取消语义 | Agent.cancel_event 双检查点（MINI-23）：LLM 发起前 / 工具执行前，stopped_reason=cancelled + checkpoint 可续跑 | 协作式取消从 API 层包装上收为本体能力；线程不可强杀的诚实边界不动（子进程强杀 = N3 投递后） | asyncio 强杀/子进程沙箱（重，投递后项） |

**额度限制下的显式取舍声明**：无 embedding 配额 → 记忆/检索类实验全部用词面/图方法（在 memomind 详述）；本项目 token 估算不用真 tokenizer → 压缩阈值是"量级正确"而非"精确计费"。

---

## 2. JD 要求映射表（JD 原文 → 代码位置 → 数字）

| JD/真题原文（来源：interview/mianjing/00 §2-3） | 对应实现 | 面试指路一句话 |
|---|---|---|
| Kimi Code JD："**Agent Loop**" | core.py 的 `Agent.run()` 主循环 + `_parse_react` 协议解析 | "我的循环主干是一个 while 循环（core.py 全模块 ~730 行，含协议解析/串扰容错/写后校验/步级归因账目）：压缩→调用→解析→护栏→执行→回填→checkpoint，每步一个事件" |
| Kimi Code JD："**Tool Use**" | tools.py 的 `@tool` 装饰器 → `_build_parameters` schema 生成 → `Tool.invoke` 受控执行 | "模型只看到 schema，执行权在宿主：超时/截断/异常包装三道处理" |
| Kimi Code JD："**Context Engineering**" | context.py 的 `compress_messages` + `check_preserved` | "三层保留+压缩后关键词保留检查，丢失项进事件可重试" |
| 字节 09-27 真题："Harness 概念" | 整个仓库 = 最小 Harness；core.py 的 AgentEvent 是观测货币 | "模型之外的循环调度/工具执行/上下文管理/错误恢复/观测五件事" |
| 字节 09-27 真题："长程任务 5 分钟变 15-20 分钟如何归因" | AgentEvent 事件带 ts + AgentResult token 账目 + api.py 的 `/runs/{id}` | "先看事件时间线分清工具慢还是 LLM 慢，再看压缩频率是否异常" |
| 字节 09-27 真题："上下文压缩丢信息怎么最小化" | context.py 的 `SUMMARY_PROMPT` 摘要约束（强制保留四类内容）+ `check_preserved` 保留检查 + 对照实验 | "机械兜底（保留检查）+语义保障（摘要约束）+数字（12/12 vs 10/12）" |
| 字节 09-19 真题："子 Agent 递归如何不挤爆 token" | swarm.py 的 `make_subagent_tool`：独立上下文+独立预算+摘要回传 | "子过程细节不进父窗口，报告头部带预算账目" |
| 字节 09-19 真题："工具调用死循环怎么处理" | guard.py 的 `LoopGuard.record` 滑动窗口 + core.py 主循环熔断 + `Tool.invoke` 结果截断 | "三道闸：重复检测/步数熔断/单结果上限；终止带 stopped_reason 归因" |
| 凡尔康 JD："上下文工程、记忆管理" | context.py + memory.py 的 `CheckpointStore` | "窗口/摘要/checkpoint 三层管理" |
| （评测）"优化多少怎么测" | evals/run_eval.py：12 任务 × A/B/C 三条件 | "同预算压缩 12/12 vs 截断 10/12，摘要开销 2148 token 真实入账" |
| （JD 词频实测 74 条）"MCP" 占 30% | mcp_client.py 零依赖 Host + register_mcp_tools 同链路桥接 | "stdio 就是逐行 JSON-RPC：握手三件套/按 id 配对/通知无 id；远端工具过同一权限闸" |
| 腾讯 Agent Harness JD 原文"状态持久化" | api.py RunArchive SQLite 写穿透 + 重启清扫 running→error | "checkpoint 管单任务续跑，run 册子管历史可查；重启即在跑改判 error，不谎报" |
| 字节真题"长程任务变慢怎么归因" | /runs/{id}/trace：压缩/LLM/工具三段实测 + bottleneck | "LLM 慢还是工具慢看占比；为什么不用事件 ts 差分——Windows 粒度 15ms" |
| （JD 词频实测）"沙箱/安全治理"类（10%+人审核高频追问） | approvals.py ApprovalHub + permissions.py confirmer verdict + api.py approval_timeout 接线 | "危险工具执行前挂起，POST 决议放行/拒绝；超时默认拒绝（fail-safe 不 fail-open）；拒绝理由回灌模型改道；check 二态签名不动、主循环零改动" |
| （可观测追问）"token 花在哪一步" | timings rec tokens 四键（llm/comp 两笔账）+ trace 端点聚合 | "耗时归因和 token 归因同一张表；压缩是'为了省 token 花的 token'，必须单列" |

---

## 3. 全流程实现走读（一次 `agent.run(task)` 的完整生命）

```mermaid
sequenceDiagram
    participant U as task 字符串
    participant R as Agent.run() core.py
    participant C as compress_messages context.py
    participant L as LLM（Mock/真模型）
    participant G as LoopGuard guard.py
    participant T as Tool.invoke tools.py
    participant K as CheckpointStore memory.py
    U->>R: task + run_id
    R->>K: load_latest(run_id) 续跑现场（有则跳过初始化）
    loop 每一步（≤ GuardConfig.max_steps）
        R->>C: 消息列表超预算？
        C-->>R: 原样 ｜ 摘要压缩 ｜ 硬截断（allow_compression=False）
        R->>L: complete(messages, tools=?)（react 不带 schema / fc 带）
        L-->>R: LLMResponse(content / tool_calls)
        alt final 答案
            R-->>U: AgentResult(stopped_reason=completed)
        else 工具请求
            R->>G: record(tool, args)（连续 3 次相同？）
            G-->>R: True → 终止 loop_detected
            R->>T: invoke(args)（超时/异常/截断）
            T-->>R: observation 文本
            R->>R: assistant+Observation 回填消息
            R->>K: save(run_id, step, 快照)
        end
    end
```

**逐步精读**（每步 = 模块+符号锚点 + 它防的坑）：

1. **恢复现场**（`Agent.run()` 开头调 `CheckpointStore.load_latest`）：同 run_id 有快照则恢复 messages 与 step——"中断续跑"不是重放事件而是恢复上下文快照，语义更简单。
2. **压缩前置**（每次循环开头调 `compress_messages`）：压缩发生在**调 LLM 之前**——省的就是这次调用的输入 token；压缩产出 CompressionEvent（context.py 的 `CompressionEvent`）带 saved_tokens/dropped_keys，经 `Agent._emit` 成 compression 事件。
3. **双模式分流**（`Agent.run()` 内双模式分流段）：fc 模式带 `ToolRegistry.openai_schemas()` 调 LLM，模型直接回 tool_calls；react 模式把 `ToolRegistry.render_prompt_menu()` 拼进 system，靠正则 `_REACT_ACTION`（core.py）解析。
4. **react 纠错**（`Agent.run()` 的格式纠错重试段）：解析失败 → 消息尾部追加 `PARSE_RETRY_HINT` 让模型自查，最多 2 次，仍失败 stopped_reason=llm_error——"格式错误也是可观察事件"。
5. **护栏**（`Agent.run()` 的护栏段）：每个工具请求先过 `guard.record()`——滑动窗口内连续 3 次同工具同参数即注入提醒并终止（loop_detected）；终止前事件流里有完整证据。
6. **受控执行**（core.py 的 `Agent._execute_tool`）：ToolError **不炸循环**，转成 `[工具错误]` 观察值回灌让模型自纠（test_core.py::test_tool_error_becomes_observation_not_crash 验证）；结果过 `cap_tool_result`（guard.py）防单条观察撑爆上下文。
7. **落盘**（每步后 `checkpoint.save`）：先落盘再查步数——进程被杀也能从上一步续跑。

---

## 4. 代码内化路线（按这个顺序读，每步带动手验证）

> 总原则：**测试即规格**——先读测试再看实现，阅读时始终开着 `python -m pytest` 当裁判。
> 与 [TAKEOVER.md](TAKEOVER.md) 的分工：本文管"怎么读"，TAKEOVER 管"怎么练"（重写清单/必做实验/原创扩展）。

### 第 1 步：tests/test_core.py（先读规格，125 行）
带着问题：一次 run 会产生哪些事件？什么情况停？停时 stopped_reason 是什么值？
**动手**：`python -m pytest tests/test_core.py -v`，对着输出找每个用例对应的事件序列断言。

### 第 2 步：core.py 的 `Agent.run()`（主循环，全场心脏）
只盯一件事：消息列表如何一步步长大（assistant 的 Action → user 的 Observation）。
**动手**：跑 `python examples/demo_tools.py`，对照输出事件序 `[thought, tool_call, observation, thought, final]` 读代码。
**自测题**：① 为什么压缩在调 LLM 之前而不是之后？② fc 模式一次返回两个 tool_calls 时主循环怎么处理？③ parse_retries 为什么限 2 次？

### 第 3 步：llm.py 的 MockLLM + estimate_tokens
看懂"确定性"怎么来的：脚本队列按次弹出、calls 记录入参。
**动手**：写一个 3 行脚本让 Agent 故意死循环，观察 `calls` 里消息怎么膨胀。
**自测题**：estimate_tokens 对 "abc你好" 返回多少？（答案：1+2=3，ASCII 3//4=0 但保底 1？——读 `estimate_tokens` 的实现与 docstring 确认边界，这题用来逼你真的去读）

### 第 4 步：tools.py 的 `_build_parameters` schema 生成 + `Tool.invoke`
带着问题：函数签名如何变成 JSON Schema？required 怎么推导？超时后线程去哪了？
**动手**：`python -m pytest tests/test_tools.py -v`，重点看 test_timeout_enforced 的墙钟断言。
**自测题**：① 为什么 `except Exception: hints = {}` 是危险写法（结合 README 踩坑 1）？② `shutdown(wait=False)` 之后那个还在跑的线程去哪了？

### 第 5 步：context.py 的 compress_messages
带着问题：三层保留各保什么？保留检查的关键词从哪来、盲区是什么？
**动手**：跑 `python examples/demo_context.py` 看 compression 事件；再跑 `python evals/run_eval.py` 对比 B/C 条件。
**自测题**：① 事件里 dropped_keys 非空时上层能做什么？② 为什么硬截断模式 event.summarized_count=0？

### 第 6 步：guard.py + swarm.py
swarm.py 回答了"递归不挤爆 token"的完整机制：独立上下文 + 硬熔断（MA-8：GuardConfig.max_total_tokens 接线）+ 摘要回传 + 防自委派（子注册表剔除 delegate_subtask）。
**动手**：`python examples/demo_swarm.py`，观察子 Agent 报告头部的预算账目。
**自测题**：① 预算熔断在哪一层生效（循环顶 vs 报告打标）？为什么前者才是"不挤爆"？② 子 Agent 为什么必须剔除 delegate_subtask？不剔除会怎样？

### 第 7 步：memory.py + api.py（10 分钟）
**动手**：`python -m pytest tests/test_swarm_memory.py tests/test_api.py -v`。

### 重写关卡（内化完成的硬验收）
进入 [TAKEOVER.md](TAKEOVER.md) §1：蒙住源码重写 A 级三模块（core 循环/context 压缩/guard），对应测试跑绿。
**内化完成验收标准**：① 白板画出 run() 全链路图（含失败分支）② 面试六连答（README §面试六连答）全部脱口而出 ③ A 级重写关卡全绿。

---

## 5. 面试讲法与追问防御

**30 秒版**："我自研了一个 ~3300 行、零框架依赖的 Agent 运行时/Harness（核心三模块 core/context/guard ~1100 行可审计）：ReAct 和 Function Calling 双模式走同一条循环，工具 schema 从类型注解自动生成，上下文超预算做滚动摘要压缩并做信息保留检查，外加 checkpoint 续跑、死循环三道闸、子 Agent 独立预算硬熔断委派（委派路径权限闸继承+子过程事件可观测）、零依赖 MCP Host、异步人工审批（挂起-决议-恢复）与步级耗时+token 双归因。268 项测试（实跑口径），12 任务对照实验证明同预算下压缩 12/12 vs 硬截断 10/12；**真模型 30 任务双轮 30/30**——首轮 2026-10-29 冻结口径，2026-11-29 在新增 7 个模块后复测一次通过，**复测即回归证据**；另有记忆工具、权限分级与 supervisor 拓扑三个扩展（各见 ADR）。"

**3 分钟版**：README §面试六连答逐条展开，先 Harness 定义 → 压缩方案+数字 → 子 Agent 三机制 → 死循环三道闸 → 双模式取舍 → 归因方法。

**高危追问与答法**：
1. **"为什么不用 LangGraph？"** → 不是替代是理解：LangGraph 留在两个主项目用（复杂编排需要生态）；本项目要的是行为可预测可审计（核心三模块看得见每个分支）。给 README §取舍表。
2. **"你的压缩评测是 mock 的，真实模型会这样吗？"** → 诚实分层：确定性环境验证的是策略有效性（保留检查机制），真实模型的摘要质量需要配 key 复测——provider 可注入，框架不动。
3. **"token 估算不准怎么办？"** → 承认粗估（CJK 1/字 ASCII 4/字符），边界是量级正确；精确计费接 tiktoken 是增强不是重构。
4. **"子 Agent 预算统计漏了 LLM 输入侧？"** → 两层都已补齐（评审 2.0 MA-8）：swarm 子 Agent 注入 GuardConfig(max_total_tokens=budget)——循环顶按真实 tokens_in/out 硬熔断，超预算返回部分结果而不是继续烧；事件 payload 口径保留在报告头作展示账目。
5. **"多工具并发执行呢？"** → 已交付（ADR-8）：fc 批内 asyncio.gather + 信号量 + 单工具超时隔离（AgentConfig.parallel_tools，默认关闭零行为变化）；评审 2.0 MA-1 修复超时墙钟（专用线程池 + 超时透传内层 invoke——即弃即走在墙钟上成立）。

---

## 6. 边界与演进（诚实声明）

- 工具超时=放弃等待非强杀（Python 线程限制，协作式取消只在 LLM 调用边界生效）；token 估算为粗估；子 Agent 熔断按真实 token 账目（MA-8 已接线）。
- **原"下一版三条"全部清账**：②/agent/run 改真流式 ✅（ADR-5，2026-10-28）；③子 Agent 预算硬熔断 ✅（MA-8，2026-11-09）；①fc 消息回填改严格 role:"tool" 协议 ✅（MINI-14，2026-11-28，docs/fc_protocol_adr.md——含与上下文压缩的配对原子性）。
- **原创扩展已全部交付**：多 Agent 协作拓扑（supervisor.py）✅、接入 memomind 当记忆层（memory_tool.py）✅、工具权限分级+人工确认（permissions.py）✅；**丰富度批新三件**（2026-11-28）：零依赖 MCP Host（mcp_client.py，跨仓接 askbi 真实 server）✅、步级耗时归因（/runs/{id}/trace）✅、runs SQLite 持久化（重启可查）✅；**第三批新两件**（2026-11-29）：异步人工审批（approvals.py 挂起-决议-恢复，N4 ✅）✅、token 步级归因 ✅——TAKEOVER §3 候选仅 N3（子进程沙箱强杀）如实留档为投递后项。
- **评审 2.0 修复批（2026-11-09，MA-1~MA-10）**：并行超时墙钟（MA-1）、supervisor 真并发+账目锁（MA-2）、记忆跨实例串行化（MA-3）、SSE async 生成器+背压+记录 LRU（MA-4）、超时观察值凭证归一（MA-5）、协议解析异常收敛 LLMError（MA-6）、压缩收敛+memo+开销入账（MA-7）、子 Agent 熔断+防自委派（MA-8）、评测路径包含校验（MA-9）、运行记录不丢+404 契约（MA-10）——逐条教学讲解见 [fix_explainer_2026-11-09.md](fix_explainer_2026-11-09.md)。
