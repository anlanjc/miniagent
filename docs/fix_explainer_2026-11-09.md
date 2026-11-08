# 评审 2.0 修复讲解手册（MA-1~MA-12，S9-MA 车道 2026-11-09）

> 每节 = 现象/危害 → 根因（file+函数）→ 修法（含被否替代方案）→ 回归测试断言 →
> 面试 30 秒讲法 → 关联八股。每条修复一个独立 commit（先复现跑红再修绿），
> 基线 115 passed → **142 passed**（零新增依赖）。评审原文：`interview/reviews/review_report_2.md` §5。

---

## MA-1 并行工具超时的"墙钟"不成立：asyncio.run 收尾 join 被弃线程

**现象/危害**：`ParallelToolConfig(timeout=2)` + 一个 sleep(40) 的工具：2 秒就产出超时占位，
但整个批次要等 ≈30 秒才真正返回（内层 Tool.invoke 固定 30s 超时）。宣称的"超时即弃即走"
在墙钟上不成立；timeout 配 60（>30）时 wait_for 永不触发且 timed_out=False。

**根因**：
1. `miniagent/parallel.py::execute_tools_async` 用 `asyncio.wait_for(asyncio.to_thread(invoke))`——
   wait_for 超时只是"不再等结果"，被弃线程跑在 **asyncio 默认执行器**里；
2. `asyncio.run()` 收尾会调 `shutdown_default_executor`（Python 3.12 默认最多 join 300s），
   忙线程不结束，asyncio.run 不返回；
3. `miniagent/core.py::Agent._invoke_tool` 调 `tool.invoke(req.arguments)` **没把 config.timeout
   透传**给内层（固定 30s 兜底），被困线程的实际寿命由 30s 决定。

**修法**（commit 6b0c060）：
- 批次改用**专用 `ThreadPoolExecutor`**（`run_in_executor` 替代 `to_thread`），gather 后
  `pool.shutdown(wait=False, cancel_futures=True)`——被弃线程不进默认执行器，
  asyncio.run 收尾不再 join 忙线程；
- `_invoke_tool(req, timeout=None)` 把 `parallel_tools.timeout` 透传给内层
  `tool.invoke(arguments, timeout=...)`——被困线程被内层同额超时兜住（≈timeout 即结束）。
- **被否替代方案**：①常驻全局线程池——要管理生命周期与跨批污染，per-batch 池已够；
  ②子进程隔离（可真杀）——要序列化通信，重，仍是 ADR-4 记录的后续扩展；③只透传不换池——
  默认执行器仍可能被无关工作拖住，墙钟保证不干净。

**回归断言**（tests/test_parallel.py）：
- `test_timeout_wall_clock_not_blocked_by_abandoned_thread`：timeout=0.2 + invoke 睡 1.0s，
  断言 `wall < 0.8s` 且 fast 工具结果完好（修复前 wall≈1.0s 红）；
- `test_agent_parallel_timeout_passes_through_wall_clock`：Agent 级 fc 批 + 慢工具睡 1.0s +
  timeout=0.3，断言 `wall < 0.7s`（修复前内层按 30s 兜底、墙钟≈1.0s 红）。

**面试 30 秒讲法**："并行超时不是 wait_for 一包就完事——超时只放弃'等结果'，被弃线程还在
默认执行器里跑，asyncio.run 收尾会 join 它，墙钟照样被拖住。我做了两件事：批次用专用线程池
shutdown(wait=False)，被弃线程不挡收尾；再把 timeout 透传给内层 Tool.invoke，被困线程被同一
超时兜住。测试断言的是墙钟，不是'有没有抛超时'——这是我踩过假超时坑后的纪律。"

**关联八股**：asyncio.run 的 executor 收尾语义；`to_thread` 与 `run_in_executor` 的差别
（前者固定用默认执行器）；`shutdown(wait=False, cancel_futures=True)` 只取消未启动任务、
停不了运行中的线程；Python 线程不可强杀 → "放弃等待"的诚实边界；测试要断言墙钟。

---

## MA-2 supervisor run_many 假并发 + 公开 run() 记账无锁

**现象/危害**：`run_many` 提交线程池后，每个任务线程全程阻塞在 `_parallel_lock` 上——
4 个任务各睡 1s、max_parallel=4，墙钟 ≈4s 而非 ≈1s：宣称"线程池并发派发"实为严格串行。
另外公开 `run()` 被多线程直接调用时 `self.spent[worker] += used` 读改写无锁，并发下可丢更新，
sum(spent) 偏小 → 聚合预算闸漏判。

**根因**：`miniagent/supervisor.py::_run_locked` 把锁包住 `route + agent.run` 全程
（LLM/工具 IO 也在锁内）；账目读写没有独立的临界区。

**修法**（commit d279be3）：
- 锁只护账目三段：入口锁内读 `spent_before` 快照 → **路由与执行全程无锁** → 结束后锁内
  `spent[worker] += used` + 取聚合总额；
- 聚合超预算判定改为"锁内累加后的实际总额 > total_budget"（并发派发下包含其他任务的真实
  开销，比旧公式更诚实）；删除 `_run_locked`，run_many 直接提交 `self.run`。
- **被否替代方案**：①预扣预留额+回填差额——worker 实耗无法预知，预留多少都是猜，还要处理
  回填与退配，复杂度不成比例；②每 worker 一把锁——锁粒度碎且仍护住了执行段；③串行派发如实
  改文档——那是把 bug 固化成契约。

**回归断言**（tests/test_supervisor.py）：
- `test_run_many_true_concurrency_overlap`：Barrier(2) 门控 LLM——双方 LLM 调用必须**重叠**
  才能同时到齐（修复前第一方在 Barrier 上等满 3s → BrokenBarrierError → 双双 dispatch_error 红）；
  另断言墙钟 < 2.5s；
- `test_run_many_parallel_two_workers` 的聚合断言改为完成序无关：`max(spent_total) == sum(tokens)`
  （真并发下完成序不再绑定入参序）。

**面试 30 秒讲法**："锁的粒度决定并发是不是真的。我把 supervisor 的锁从'包住路由+执行全程'
缩到'只包账目的读改写'——执行段是纯 IO，持锁串行等于假并发。证明方式是 Barrier：两个任务
的 LLM 调用必须重叠到齐才放行，串行实现当场超时爆 Barrier。聚合预算判定也改成锁内累加后的
实际总额，并发下不再丢账。"

**关联八股**：锁粒度与吞吐（IO 持锁=串行化）；check-then-act / RMW 的原子性（GIL 不保证
`dict[k] += v`）；Barrier/Event 做并发性证明的测试手法；"事后记账 vs 事前预留"两种预算闸
的取舍。

---

## MA-3 记忆单例锁只护创建不护使用：并发 remember 重复落库

**现象/危害**：两个线程（并行工具路径 / API 每请求一线程）并发 remember 同一事实：
两边都拿到空快照 → 都判 ADD → 同一事实落两行，recall 返回重复记忆；UPDATE(supersede) 与
ADD 交错可产生两条互不相识的"最新"记忆。

**根因**：`miniagent/memory_tool.py` 的 `_get_store` 单例锁只护创建；`remember` 的
list_active→decide→apply_ops 是无锁 check-then-act。**关键细化**：memomind 侧 MM-5 修复在
单个 MemoChat 实例内加了写锁，但每次 `make_memory_tools` 都**新建 MemoChat**——实例级锁
不跨实例，跨实例并发（如同一 db_path 建两套工具）竞态仍在。

**修法**（commit 394de52）：
- 新增 `_get_ops_lock(db_path)`：操作锁与 store 单例**同 key（按解析后路径共享）**，
  remember/recall 全程（快照判定+落库/读）在同一临界区——跨 make_memory_tools 实例也互斥；
- `sqlite3.OperationalError` 转可读工具错误 `[记忆库忙] ...`（跨进程写锁竞争如实上报，
  不裸栈）；store.py 的"单写者=安全"注释已由 memomind 所有者勘误（不越仓改动）。
- **被否替代方案**：①下沉到 memomind store 的 BEGIN IMMEDIATE 单事务——那是 memomind 仓
  的车道（其 MM-2/MM-5 已做），miniagent 只能修自己的缝；②单模块全局一把锁——不同 db_path
  的库互相挡，锁粒度无谓变粗；③乐观重校验（apply 前再 list 一次）——仍是 check-then-act，
  只是窗口更小。

**回归断言**（tests/test_memory_tool.py）：
- `test_concurrent_remember_no_duplicate_rows`：**两个工具实例**共享同一库，Barrier 同步 +
  monkeypatch 给 `MemoryStore.list_active` 加 50ms 放大 TOCTOU 窗口；断言按谓词计数无重复
  （修复前红：`target_role` 落 2 行）且输出恰一"新增"一"确认已有"。

**面试 30 秒讲法**："单例锁只解决'别建两个 store'，不解决'两个线程同时用同一个 store'。
更深一层：依赖库的写锁是实例级的，而我的工具工厂每次调用都新建实例——锁不跨实例。
所以我在框架层按 db_path 共享一把操作锁，把'快照判定→落库'整个圈进临界区，
跨实例也互斥；跨进程冲突转成人话报错。"

**关联八股**：check-then-act / TOCTOU；锁必须覆盖"判定所依赖的状态"而不只是资源句柄；
实例级锁 vs 进程级共享锁；SQLite busy_timeout 与 OperationalError；monkeypatch 放大竞态窗口
的红绿演示手法。

---

## MA-4 SSE 同步生成器阻塞线程池：40 token 池被慢流占满即全站饿死

**现象/危害**：`gen()` 是同步生成器，阻塞在无超时 `q.get()`——Starlette 会把同步生成器丢进
anyio 线程池（默认 40 token）逐块拉取；41 条慢 SSE 就占满线程池，第 41 个请求与所有普通
GET 排队，整个服务无响应。附带：runs/tokens 双字典永不淘汰、Queue 无界、断连后 daemon
线程白烧 LLM 费用。

**根因**：`miniagent/api.py::create_app.run_agent` 的 `gen()` 是 `def`（同步）生成器，
`q.get()` 无超时阻塞；没有并发上限；记录册无界。

**修法**（commit 7cc3a0d）：
- `gen()` 改 **async 生成器**：worker 线程经 `loop.call_soon_threadsafe(aq.put_nowait, ...)`
  投递 asyncio.Queue——事件循环直接拉流，不再占任何线程池 token；
- `threading.Semaphore(max_concurrent_agents=8)` 非阻塞 acquire，打满 **429 背压**；
- 新增 `RunRecordStore`：LRU 上限 + TTL 懒清扫（worker 写/事件循环读，锁内操作）；
- 断连协作式取消：`CancellableLLM` 包装——流被取消（gen finally）置标志，worker 的
  **下一次 LLM 调用前**抛 LLMError 止损，在飞调用自然跑完（线程不可强杀的诚实边界）。
- **被否替代方案**：①gen 保持同步但加大线程池——治标，40 条改 400 条还是会满；
  ②worker 直接操作 asyncio.Queue——worker 在别的线程，asyncio.Queue 非线程安全，
  必须经 call_soon_threadsafe；③限流中间件——管的是请求速率，管不住"单请求长时间
  占线程池 token"这个结构性问题。

**回归断言**（tests/test_api.py）：
- `test_concurrent_agent_backpressure_429_and_release`：max_concurrent_agents=1，占槽流开着时
  第二个 POST 得 429；流结束轮询后槽位释放、新请求 200（修复前无 429 红）；
- `test_run_records_lru_eviction` / `test_run_records_ttl_expiry`：超上限淘汰最旧、TTL 过期即清；
- 既有真流式测试（`test_true_streaming_events_arrive_before_completion`）零改动通过——
  线格式没变。

**面试 30 秒讲法**："同步 SSE 生成器每条占一个线程池 token，慢 LLM 的流把池占满，
连 /health 都排不进去——这是'单请求拖死全站'的结构性问题。修法是生成器 async 化：
worker 线程用 call_soon_threadsafe 把事件投进 asyncio.Queue，事件循环直接拉，
线程池归位；再加信号量 429 背压限并发 Agent 数、记录册 LRU+TTL 防内存无界、
断连置协作式取消标志停止额烧 token。"

**关联八股**：Starlette 对 sync/async iterable 的不同处理路径（iterate_in_threadpool）；
anyio CapacityLimiter(40)；asyncio.Queue 的线程安全性（必须 call_soon_threadsafe 过桥）；
背压设计（429 vs 排队）；线程不可强杀 → 协作式取消（在标志点检查）。

---

## MA-5 并行超时观察值绕过写后校验：幻觉写入防御被旁路

**现象/危害**：fc + parallel_tools(timeout=2) + write_file 内 sleep(10)：2s 回灌
「[工具超时] …」且 event_type 仍是 observation → `_unbacked_write_claims` 把它当
**成功凭证** → final 声称"已写入 x.txt"被静默放行。串行同场景产出
「[工具错误]…执行超时」不算凭证——**串/并行写后校验结论分叉**，第二层幻觉防御在并行
路径形同虚设。

**根因**：`miniagent/core.py::_unbacked_write_claims` 的成功判据只排除
`[工具错误]` / `[权限拒绝]` 前缀；`parallel.py` 的超时占位前缀是 `[工具超时]`，
core 发射时按原样 emit（`core.py` 并行 emit 循环直接用 `oc.observation`）。

**修法**（commit 7208f4d）：
- 新增 `core._normalize_outcome(oc)`：发射前按 `ToolOutcome.timed_out / error` **归一前缀**——
  失败观察值统一挂 `[工具错误]`（剥掉旧占位前缀），事件发射与消息回灌都用归一后的文本；
- parallel.py 的占位文案保持不变（直接调用 execute_tools_async 的用户仍拿到信息量更大的
  「[工具超时]」占位 + timed_out 标志），归一发生在 Agent 事件边界。
- **被否替代方案**：①在 `_unbacked_write_claims` 里加判 `[工具超时]`——判据从前缀表膨胀成
  前缀枚举，未来新增失败形态还会漏；②把 parallel 的占位直接改成 [工具错误]——下游调用方
  丢失 timed_out 的语义信息，且与 `ToolOutcome.timed_out` 字段重复表达。

**回归断言**（tests/test_protocol_recovery.py）：
- `test_parallel_timeout_observation_is_not_write_evidence`：Agent 级——并行批内慢 write 超时 +
  final 声称写入：断言超时观察值以 `[工具错误]` 开头、`写后校验拦截` recovery 事件存在、
  final 是如实的第二版（修复前：声称被静默放行、零 recovery 红）。

**面试 30 秒讲法**："写后校验的判据是'final 声称的文件必须有成功工具调用的凭证'，
凭证=观察值不带失败前缀。并行路径的超时占位用了另一个前缀 [工具超时]，
不在失败前缀表里——同一次写入失败，串行算失败、并行算成功，防御被旁路。
修法是把'归一'放在事件发射边界：按 ToolOutcome 的结构化字段（timed_out/error）定前缀，
而不是靠每个生产者自觉写对字符串。"

**关联八股**：判据单一出口（normalization boundary）；字符串协议 vs 结构化字段；
防回归的"契约分叉"测试（串/并行同断言）；事件即账目（审计流的可信度依赖发射一致性）。

---

## MA-6 协议解析异常逃逸 LLMError 契约：截断参数穿透 Agent.run

**现象/危害**：端点返回 `tool_calls[].function.arguments = "{bad json"`（真模型
finish_reason=length 截断长参数即此形态）→ `json.loads` 裸抛 JSONDecodeError，不被
`core.run` 的 `except LLMError` 捕获，直接穿透 Agent.run——按文档 catch LLMError 的
使用者崩溃，SSE 错误帧退化为任意异常字符串。

**根因**：`miniagent/llm.py::OpenAICompatibleLLM._parse` 里 `msg/finish` 在 try 内，
但 **calls 推导**（`c["function"]["name"]`、`json.loads(arguments)`）在 try 外；
`complete()` 里 `resp.json()` 也在 try 外——docstring 声称 LLMError 是
"网络/配置/协议解析"统一异常，实现漏了两段。

**修法**（commit 3ecc668）：
- calls 推导移进 try，`except (KeyError, IndexError, TypeError, json.JSONDecodeError)` →
  `LLMError("响应协议不符合 OpenAI 格式")`；usage 的 `int()` 转换单独兜
  TypeError/ValueError → `LLMError("usage 字段非法")`；
- `complete()` 的 `resp.json()` 包 `except ValueError` → `LLMError("非 JSON 响应体")`
  （200 + HTML/截断体）。
- **被否替代方案**：①坏 arguments 静默丢工具调用（当没有 tool_calls 处理）——掩盖协议
  问题，评测归因失真；②在 core 里加宽 except（捕一切异常）——把 bug 挡在框架里，
  使用者拿到的是框架级错误而非可读的协议错误；③逐字段 try——碎片化，一处漏就漏。

**回归断言**（tests/test_llm.py，MockTransport 无网络）：坏 arguments / 缺 function 键 /
非 JSON 响应体 / 坏 usage 四态，全部断言 `pytest.raises(LLMError)`（修复前分别裸抛
JSONDecodeError/KeyError/ValueError 红）。

**面试 30 秒讲法**："异常契约的价值在于调用方 catch 一类就能兜住全部。我的 docstring
说 LLMError 覆盖'网络/配置/协议解析'，但 calls 推导和 resp.json() 在 try 外——真模型
finish_reason=length 截断长参数是常态，一段坏 JSON 就能穿透整个 Agent.run。
修法是补齐 try 边界并把每类解析失败映射成带上下文的 LLMError。"

**关联八股**：异常契约/统一信封设计；JSONDecodeError 是 ValueError 子类；
finish_reason=length 的真实含义（截断 ≠ 错误，但产物可能坏）；异常翻译层（下层类型 →
上层语义）。

---

## MA-7 上下文压缩无收敛保证：每步重复摘要且开销不入预算账

**现象/危害**：默认 max_tokens=4000 < keep_recent 4×单条上限 1200——近 4 条就可能超预算，
压缩后仍超 → 每步都执行一次摘要 LLM 调用（成本翻倍），且上一步的「[历史摘要]」消息本身
被再次送摘要；摘要调用的 token 不进 tokens_in/out → **绕过 max_total_tokens 熔断**，
真模型下花费失控。

**根因**：`miniagent/context.py::compress_messages` 只做"摘要替换"，不保证一次压缩后
total ≤ max_tokens；没有摘要缓存；`CompressionEvent` 不携带摘要调用开销，
`core.run` 也未入账。

**修法**（commit eb4bd20）：
- **收敛保证** `_fit_to_budget`：压缩产物仍超时按信息价值优先级兜底——①丢最旧的非摘要
  原文（`[历史摘要]` 是信息密度最高的已压缩产物，**最后动它**，否则保留检查保住的关键
  事实会随摘要一起蒸发）②只剩一条原文仍超 → 按剩余份额硬截断（保留头部）③仍超 →
  对最后一条截断（覆盖摘要/标记开销残余），最多 3 轮；所有丢弃写进 dropped_keys 留痕；
- **指纹 memo**：`hashlib.sha1(transcript)` 为 key 挂在 `ContextConfig.summary_cache`
  （FIFO 上限 32）——to_summarize 不变（格式重试/写后校验重试步）不再重复调摘要 LLM；
- **开销入账**：`summarize_history` 返回 (summary, tokens_in, tokens_out)，进
  `CompressionEvent.summary_tokens_*`，`core.run` 并入 tokens_in/out → 熔断覆盖压缩开销。
- **被否替代方案**：①把 kept_recent 单条上限调小来"凑"收敛——治标，观测值上限与预算是
  两个独立配置，仍可能被 prompt 撑爆；②摘要缓存全局共享——跨 Agent/任务可能串味，
  挂在 cfg 上随配置走；③丢最旧时不分摘要/原文——评测实锤会丢关键事实
  （t05/t07 从 12/12 掉到 10/12 的第一次实现教训，故改为"保摘要、丢原文旧条"）。

**回归断言**（tests/test_context.py + test_core.py）：
- 收敛：keep_recent 单条超预算的恶意配置下 `sum(est) <= max_tokens`；
- 留痕：`dropped_keys` 含 `[压缩兜底硬丢]/[压缩兜底截断]`；
- memo：同一输入压两次只调一次摘要 LLM（修复前第二次脚本耗尽抛 LLMError 红）；
- 入账：Agent 级——摘要器返回 2000 token 摘要 + 预算 450：熔断 `token_budget` 触发、
  主循环第 3 次调用前停下（修复前跑完全程红）。
- **评测护栏**：`evals/run_eval.py` 复跑验证冻结口径未破坏——A 12/12、B 12/12（摘要开销
  8718→3871，memo 生效）、C 10/12，结论"压缩 12/12 vs 截断 10/12"不变。

**面试 30 秒讲法**："压缩循环有个隐藏不收敛：压缩后若仍超预算，下一步再压缩——每次都是
一次真 LLM 调用，而且这笔开销不走预算账，熔断看不见它。我补了三件事：一次压缩后强制
fit 到预算内（丢最旧留痕、单条截断兜底）；摘要按内容指纹 memo，重试步不再重复调用；
摘要调用的 token 并入总账让熔断覆盖。有个反直觉的教训：fit 若先丢摘要，保留检查保住的
事实跟着蒸发——所以摘要最后动。"

**关联八股**：循环不变式与收敛性证明（"每次操作后必须更接近目标态"）；缓存键 = 输入指纹；
预算系统的完整性（所有开销源都要入账）；硬截断 vs 摘要的信息密度取舍。

---

## MA-8 子 Agent 预算只打标不熔断 + 可自委派无深度上限

**现象/危害**：子 Agent 只设 `ContextConfig(max_tokens)`——超预算只触发压缩，报告头打个
"超预算"标签继续跑：LLM 调用次数与花费**无熔断**（模块头宣称"预算耗尽返回部分结果而不是
溢出"）。且子 Agent 复用传入 registry：宿主把 delegate_subtask 注册进去时子层仍可见——
可逐层自委派树状膨胀，费用失控。

**根因**：`miniagent/swarm.py::make_subagent_tool` 构造子 Agent 时未设
`GuardConfig.max_total_tokens`（熔断已在 core 就位，没接线）；child registry 原样传入。

**修法**（commit 981b9e4）：
- 子 Agent 注入 `GuardConfig(max_total_tokens=budget_tokens, max_steps=max_steps)`——
  循环顶按**真实 tokens_in/out** 硬熔断，stopped_reason=token_budget，摘要回传部分结果；
- 子注册表剔除 `delegate_subtask`（`DELEGATE_TOOL_NAME` 常量）——委派树深度上限=1，
  结构上杜绝自委派；docstring/description 同步修正宣称口径。
- **被否替代方案**：①保留 delegate 但加 max_depth 计数器——深度靠运行时检查，删工具是
  结构性杜绝（模型连菜单都看不到）；②预算预留（父预算切分扣减）——swarm 工具拿不到
  父循环的账本（账本在调用方手里），跨层预留需要新契约，列后续；③只改文档口径如实承认
  "软预算"——把护栏降级成记账。

**回归断言**（tests/test_swarm_memory.py）：
- `test_subagent_budget_fuse_stops_child`：budget=300 + 长子任务（首调上下文 400+ token）：
  断言报告头含 `token_budget` 且"子任务未完成"（修复前：状态 completed、只打标红）；
- `test_subagent_cannot_self_delegate`：宿主把 delegate 工具注册进子层可见 registry
  （评审原场景）：子层调用得到"未知工具"，外层照常拿到"父完成"（修复前：孙层吃掉脚本 →
  llm_error 红）。

**面试 30 秒讲法**："预算护栏有两种：事后打标和事前熔断——打标是记账，熔断才是护栏。
子 Agent 之前只有上下文压缩没有熔断，'独立预算'只是个数字；接上
GuardConfig.max_total_tokens 后，循环顶按真实 token 账目停止发起新调用。
自委派则是递归爆炸：子层能看见 delegate 工具就能无限套娃——直接从子注册表里删掉它，
结构上把委派树压到一层。"

**关联八股**：护栏 vs 记账（enforcement vs accounting）；递归深度控制的结构性手段
（能力裁剪优先于运行时检查）；熔断检查点放在循环顶的语义（"没有余量不再发起新调用"）。

---

## MA-9 评测 write_file 无路径包含校验：模型可控参数越界写盘

**现象/危害**：`evals/run_real_batch.py::build_tools` 的 write_file 直接
`p = workdir / path` 后写盘，path 是模型参数：`{"path": "../../../evil.py"}` 逃出
artifacts 覆盖仓库文件；绝对路径被 pathlib 整体替换，任意可写位置直写。30 任务批量评测
期间任一任务触发即可。同款工具散落三处（run_eval.py、协议恢复测试夹具）。

**根因**：三处 write_file 都只有"相对路径"的口头约定，没有 resolve + 包含断言；
`core.py` 只在有权限闸（gate）时判级，评测脚本未接 gate。

**修法**（commit 338dad1）：
- `miniagent/tools.py` 新增 `resolve_under(base, path)`：拒绝绝对路径/盘符（`^[A-Za-z]:`）、
  任何含 `..` 段、空串；其余 resolve 后断言 `is_relative_to(base.resolve())`
  （防符号链接逃逸）——失败抛 ValueError；
- 三处 write_file 统一接线：`except ValueError → 返回 "[拒绝] …"`（模型看到拒绝原因可自纠，
  循环不崩）。**评测集/金标/口径零改动**——只动了工具实现。
- **被否替代方案**：①只拒绝 ".." 不拒绝对路径——Windows 盘符/UNC 形态多，漏判率高；
  ②chdir 到 workdir 再相对写——全局 cwd 是进程级状态，多任务并行互踩；③在 core 强制
  所有工具过路径闸——core 对工具语义保持无知是设计原则，路径安全是工具自己的责任。

**回归断言**（tests/test_tools.py）：
- 守卫单测：合法相对路径放行并 resolve 到 base 内；`../`、多级 `..`、`C:/...`、`/etc/passwd`、
  空串全部 ValueError；
- 两处评测工具集成：`build_tools(tmp)` 后 invoke 越界路径断言 `[拒绝]` 前缀 + base 外确无
  文件落地。导入用 importlib 按文件路径加载——同工作区 memomind 仓有同名常规包 `evals/`
  （带 `__init__.py`）会遮蔽本仓命名空间包，按路径加载对 sys.path 状态免疫（这是修复过程
  中抓到的第二个坑）。

**面试 30 秒讲法**："模型输出的任何参数都是不可信输入，写盘工具的 path 尤其危险——
pathlib 的 `base / path` 遇到绝对路径会被整体替换，`../` 看层级。防御是 resolve 后断言
包含关系（is_relative_to），同时显式拒绝盘符和 `..` 段；拒绝以观察值回灌，模型能自纠。
这个守卫做在工具层一个函数里，三处 write_file 接同一个守卫，不散落三份手写校验。"

**关联八股**：CWE-22 路径穿越；pathlib 拼接的绝对路径覆盖语义；resolve + is_relative_to
的符号链接防御；"拒绝信息回灌"与 Agent 自纠循环的配合；测试里 importlib 按路径加载
规避包名遮蔽。

---

## MA-10 错误与断连运行记录永久丢失：GET /runs/{id} 恒空违背契约

**现象/危害**：记账只在 gen() 消费 `__done__` 时写——provider 非法响应导致的 SSE
done(error) 帧不落册（tracer 已收集的事件全丢）；客户端中途断连 gen 不再被消费，
成功运行的记录同样丢失。文档承诺"GET /runs/{id} → 完整事件与 token 账目"，实际对
任何 id 恒回 200+events:[]——不可证伪的假契约。

**根因**：`miniagent/api.py` 里记账写在 gen()（消费侧）而非 worker()（生产侧）；
get_run 对未知 id 也返回 200 空体。

**修法**（commit 27d49de）：
- 记账移入 worker：请求开始即占位 `status="running"`；完成 → completed（result.events 全量
  + token 账目）；异常 → error（tracer 收集到的事件快照）——**gen 只推帧**，断连与否
  不再影响落册；
- `GET /runs/{id}`：不存在/已过期 → **404**；命中返回 `{run_id, status, events, tokens...}`。
- **被否替代方案**：①错误帧也由 gen 记账——断连路径仍是死汇，换汤不换药；②GET 保留
  200+空体——"查不到"与"没记录"语义混淆，404 才是可证伪契约；③记录直接写 SQLite——
  是 TAKEOVER 新候选 N2（持久化），本轮先修"不丢"，存储升级单列。

**回归断言**（tests/test_api.py）：
- `test_disconnected_run_still_recorded`：流内读到观察帧（worker 已进入被门控的最后一次
  调用）后断开 → 轮询 GET 断言 status=completed + 完整事件序 + tokens>0（修复前记录丢失红）；
- `test_crashed_run_recorded_even_when_disconnected`：worker 抛非 LLMError 且客户端已断 →
  status=error 且 events 非空（错误事件账目留痕）；
- `test_get_unknown_run_404` / 旧 `test_get_unknown_run_empty` 改为 404 契约断言；
- `test_run_record_placeholder_running`：运行中 GET 得 status=running、events 空。

**面试 30 秒讲法**："记账挂在消费侧有个致命耦合：客户端断连，生成器不被消费，
记录就永远丢了——跑了 20 步烧了 token 但查无此事。修法是把'落册'移到生产侧 worker：
请求即占位 running，完成/异常统一写，生成器只管推帧；查询契约同时从恒 200 空体改成
404 可证伪。断连后 worker 是否继续跑由协作式取消决定（MA-4），但记录一定在。"

**关联八股**：生产者/消费者职责分离（记账跟生产者走）；契约的可证伪性（404 vs 200+空）；
SSE 断连的取消语义（GeneratorExit → finally）；状态机（running/completed/error）。

---

## MA-11 PROJECT_BOOK/TAKEOVER 把已交付能力写成未做（文档修正）

**现象/危害**：PROJECT_BOOK §1 服务层写"FastAPI SSE 回放…真·边跑边推列为扩展"、§5 写
"并行化是显式扩展项"、§6 把 supervisor/记忆/权限写成"原创扩展候选（接手后做）"，
测试数写 86——而 ADR-5（真流式）、ADR-8（并行）、supervisor/memory_tool/permissions
均已交付且有 ADR。公开读者对照 README"FastAPI SSE 真流式"得到相反契约；面试背旧数字
会被 EVIDENCE/README 反证。

**根因**：增量交付后文档没跟上——每次扩能力只更新了 README/EVIDENCE，PROJECT_BOOK 的
"边界与演进"清单和 TAKEOVER 的"三选一候选"停在交付前。

**修法**（commit 07b1fdf）：
- PROJECT_BOOK 顶部加快照日期声明（2026-11-09）；
- §1 服务层改"FastAPI SSE 真流式（ADR-5 队列驱动；MA-4 升级 async 生成器+背压+LRU）"；
- §4/§5 高危追问 4/5 改为已交付答法（子 Agent 硬熔断两层账目 / 并行执行+墙钟修复）；
- §6 原"下一版三条"标注进度（②③✅、仅剩①role:"tool" 协议增强）、"扩展候选"改
  "已全部交付"并附 MA-1~MA-10 修复批清单；测试数 86→142（两处）；
- TAKEOVER §3 改"交付实录"（E1/E2/E3 各附 ADR 与分项测试数）+ 接手新候选 N1~N3；
- EVIDENCE 追加 §8 修复批证据节（含诚实边界：MA-3 红绿演示的跨实例语境）。

**回归验证**：文档类无测试——验收=grep 全仓不再出现"真·边跑边推列为扩展 /
并行化是显式扩展项 / 接手后做"等过期主张，且 README/PROJECT_BOOK/EVIDENCE 三处
测试总数一致（142）。

**面试 30 秒讲法**："文档一致性是公开仓库的信誉问题：PROJECT_BOOK 说并行是扩展项，
README 说已交付——读者第一分钟就能证伪你。修法是给文档加快照日期、把能力主张收敛到
单一出处（ADR），'下一版清单'逐项标注进度而不是删掉——保留演进痕迹本身也是诚实。"

**关联八股**：单一事实来源（SSOT）原则；文档与代码的漂移治理（函数级锚点 vs 行号锚点）；
快照日期与历史存档的区分。

---

## MA-12 README 测试总数四处口径互相矛盾（文档修正）

**现象/危害**：README 同页 54 passed（:53 命令注释）/ 90 项（:138 目录树）/ 全量 86 绿
（:160、:171）与 badge 的 115 并存——四口径互相矛盾，且全部过时。这是公开后读者第一条
就会跑的命令，注释数字与实跑输出不一致最伤证据可信度。

**根因**：每轮扩测试只更新了部分文档位（badge 上一轮修过，其余三处停在各自历史时点），
没有"测试总数单一出处"的纪律。

**修法**（commit 2872f43）：
- 四处全部统一为 **142（实跑口径）**：badge/首行主张、快速开始命令注释、目录树、
  两个扩展节的分项数（permissions 13 / supervisor 14）；
- 命令注释加"总数以实跑为准，分项见 EVIDENCE"指向单一出处；
- 同 commit 附评测复跑口径注：MA-7 修复改变 B/C 条件 token 账目（B 摘要开销 8718→3871，
  memo 消灭重复摘要），结论"压缩 12/12 vs 硬截断 10/12"不变——表格数字保留为
  2026-10-28 存档并注明。

**回归验证**：`grep -c "def test_" tests/*.py` 合计 142 = `pytest --collect-only` 收集数 =
`pytest -q` 实跑通过数；文档中不再出现 54/86/90/115 的总数主张。

**面试 30 秒讲法**："测试总数必须只有一个出处：实跑。文档里每多写一个数字就多一个
漂移点——我在命令注释里直接写'以实跑为准 + 分项见 EVIDENCE'，把静态数字变成指向
动态事实的引用。评测表同理：历史数字保留存档身份，复跑差异用日期注说明而不是悄悄改。"

**关联八股**：文档即证据链（读者会亲手跑第一条命令）；计数口径（收集数 vs 通过数 vs
跳过数）；存档数字 vs 当前口径的标注纪律。

---

## 附：修复批总账

| 条目 | commit | 位置 | 一句话 |
|---|---|---|---|
| MA-1 | 6b0c060 | parallel.py / core.py `_invoke_tool` | 专用线程池+超时透传 → 超时墙钟成立 |
| MA-2 | d279be3 | supervisor.py `run/run_many` | 锁只护账目，Barrier 证明真并发 |
| MA-3 | 394de52 | memory_tool.py `_get_ops_lock` | 操作锁按 db_path 共享（跨实例互斥） |
| MA-4 | 7cc3a0d | api.py `run_agent/RunRecordStore` | async 生成器+429 背压+LRU/TTL+协作式取消 |
| MA-5 | 7208f4d | core.py `_normalize_outcome` | 失败观察值发射前归一前缀 |
| MA-6 | 3ecc668 | llm.py `_parse/complete` | 协议解析异常全部收敛 LLMError |
| MA-7 | eb4bd20 | context.py `_fit_to_budget/…` | 收敛+memo+开销入账（冻结口径复跑验证） |
| MA-8 | 981b9e4 | swarm.py `make_subagent_tool` | 硬熔断接线+剔除 delegate 防自委派 |
| MA-9 | 338dad1 | tools.py `resolve_under` + 三处 write_file | 路径包含守卫，拒绝越界/盘符/.. |
| MA-10 | 27d49de | api.py worker/get_run | 记账移生产侧+running 占位+404 |
| MA-11 | 07b1fdf | PROJECT_BOOK/TAKEOVER/EVIDENCE | 已交付能力对齐+快照日期 |
| MA-12 | 2872f43 | README | 测试数统一 142 实跑口径 |

**测试基线 → 终态**：115 passed（2026-11-09 开工实跑）→ **142 passed**
（新增 27 项回归：MA-1×2、MA-2×2、MA-3×1、MA-4×3、MA-5×1、MA-6×4、MA-7×4、MA-8×2、
MA-9×4、MA-10×4；其中 MA-2 各 1 项由旧断言改写/新增）。零新增第三方依赖；
冻结评测产物（evals/eval_results.json、real_batch_*）未改动，mock 口径复跑仅用于验证。
