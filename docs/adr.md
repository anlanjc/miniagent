# miniagent 设计决策记录（ADR）

> 本项目是我为回答"Harness/上下文工程/Agent Loop"三连问自研的运行时，每条决策都可指到源码。

## ADR-1 为什么双模式（ReAct 文本协议 + 原生 FC）走同一条主循环

- **背景**：面试必考"ReAct 循环怎么实现/FC 原理是什么/两者优劣"——只实现一种就答不透。
- **决策**：core.py 的 run() 是唯一主循环；模式差异只体现在两处：给不给 tools schema（fc 给）、模型输出怎么解析（react 用 _parse_react 正则，fc 读 tool_calls）。
- **备选与放弃**：①只写 FC 版——任何模型都能跑的文本协议就没人实现了，而且看不到"协议解析失败怎么救"；②只写 ReAct——真实生产模型都支持 FC，纯文本协议是退步。
- **后果**：解析失败回灌纠错（PARSE_RETRY_HINT 最多 2 次）只存在于 react 模式——这本身就是两种模式可靠性差异的活教材。

## ADR-2 为什么 token 估算用字符比例粗估而不用 tiktoken

- **背景**：上下文预算控制需要知道"这段多大"，但离线环境拉 BPE 词表不现实。
- **决策**：estimate_tokens：CJK 每字 1 token、ASCII 每 4 字符 1 token（llm.py:41）。
- **备选与放弃**：①tiktoken——精确但要下载词表文件，且只对 OpenAI 系准确（DashScope 的分词不同）；②按消息条数估——太粗，压缩触发会失真。
- **后果**：阈值是"量级正确"而非"精确计费"——压缩触发点可能偏差 ±20%，对策略验证（12/12 vs 10/12）无影响；精确化列为扩展（接 tiktoken 是增强不是重构）。

## ADR-3 为什么压缩要做"信息保留检查"

- **背景**：摘要压缩最大的风险是静默丢关键信息——任务跑到第 10 步发现第 1 步查的数字没了。
- **决策**：压缩后把被丢弃内容里的关键词（数字/专名/路径）机械检查是否仍在摘要里，丢失项写入 CompressionEvent.dropped_keys，上层可重试或降级。
- **备选与放弃**：①只信任摘要质量——mock 摘要器/真实 LLM 都可能漏；②压缩后全量回查原文——那等于没压缩。
- **后果**：保留检查是机械兜底不是语义保证（同义改写查不出）——但把"丢信息"从不可见变成可观测，评测里它就是压缩 12/12 vs 截断 10/12 的分水岭。

## ADR-4 为什么工具超时用线程池"放弃等待"而不是强杀

- **背景**：工具可能挂死（网络/死循环），必须有时间上限。
- **决策**：future.result(timeout) + shutdown(wait=False, cancel_futures=True)；超时后不再等待线程。
- **备选与放弃**：①强杀——Python 线程做不到（无安全终止点）；②子进程隔离——能真杀但要序列化通信，列为扩展；③asyncio 超时——工具是同步函数。
- **后果**：被放弃的线程仍在后台跑到自然结束——**资源泄漏的边界**，生产应配子进程池；这个"假超时"还是我踩过的真 bug（with 块退出会 shutdown(wait=True) 等满全程），测试用墙钟断言才抓到。

## ADR-5 SSE：从"跑完回放"升级为"队列驱动真流式"（2026-10-28，A14）

- **背景**：api.py 要给前端流式事件。初版选择"跑完回放"（语义正确+可测优先），技术债声明为下一版第一优先级。
- **升级后决策**：Agent 在后台线程执行，tracer 把事件**发生即推入 queue**，生成器边收边推——首事件在 Agent 结束前到达客户端（门控 LLM 测试验证：Agent 阻塞在最终答案前时，thought/tool_call 事件已可被消费）。
- **实现要点**：①worker 线程异常转 `__error__` 帧（不崩连接）；②done 帧负责把 runs/tokens 记账落册（结果对象经队列传递）；③哨兵 `(kind, obj)` 元组区分事件/完成/错误。
- **教训**：技术债不可怕，可怕的是没有"偿还路径"——初版把 tracer/事件结构设计对了，升级只动了 api.py 一层，core 零改动。

## ADR-6 为什么子 Agent 预算统计只算事件负载

- **背景**：swarm.py 需要回答"递归怎么不挤爆 token"。
- **决策**：tracer 累计事件 payload 的 token 数作为实耗口径。
- **备选与放弃**：①完整口径（含每次 LLM 输入）——需要侵入 provider 层记账，第一版先交付机制（独立上下文+独立预算+摘要回传）；②不限预算——递归爆炸。
- **后果**：账目偏小（漏了输入侧）——**我自己指出的技术债**，完整账目是下一版要修的。

## ADR-7 为什么批量评测需要任务级 token 预算护栏（2026-10-28，SM-1）

- **背景**：30 任务真模型批量评测要求"每任务设 token 上限"——原护栏只有步数/死循环/单结果限长，
  没有花费维度的闸。步数上限 ×长上下文仍可能烧很多 token（推理模型单步 tokens_out 可达 5k+）。
- **决策**：`GuardConfig.max_total_tokens`（默认 None=不限，零行为变化）；循环顶部检查
  `tokens_in+tokens_out >= cap` 则不再发起新 LLM 调用，`stopped_reason="token_budget"`。
- **语义细节**：检查放循环顶而不是响应后——已收到的 Final Answer 永不被砍掉；
  "预算耗尽"的含义是"没有余量再问一次"，而不是"作废刚收到的答案"。
- **备选与放弃**：①在 provider 层记账——侵入所有 provider，评测脚本只需要 Agent 级闸；
  ②评测脚本自查——拿不到循环中途的累计账，只能事后算，起不到护栏作用。
- **后果**：批量评测花费可控（本次实测 est ¥0.72/30 任务，上限 ¥2 未触发）；
  3 个新测试（触发/不误伤 final/默认关闭回归）。

## ADR-8 为什么并行工具执行用 asyncio.gather + 信号量，而不是把整个循环改 async（2026-10-29，SM-1）

- **背景**：fc 模式一条响应可携带多个 tool_calls，串行执行时慢工具拖住整批。扩展目标：
  批内并发、并发度可控、单工具超时不拖垮同批。
- **决策**：新增 `parallel.py`（`execute_tools_async`：gather + Semaphore + 每任务
  wait_for(to_thread)），`AgentConfig.parallel_tools=None` 默认关闭零行为变化；开启且
  批内 >1 请求时，循环内对该批 `asyncio.run(...)` 并行执行。
- **备选与放弃**：①整个 Agent 循环 async 化——LLM provider/SSE/tracer 全是同步栈，
  改造面大且 SSE 已用线程模型（ADR-5），两套 async 会打架，列为后续；②线程池
  ThreadPoolExecutor 直提——能并发但拿不到 asyncio 的超时/取消语义组合，且题目
  场景（批量评测的门控）本就是"批"粒度。
- **关键细节**：①`_execute_tool` 拆出无事件的 `_invoke_tool` 供并发线程复用——事件列表
  只能在主循环线程操作；权限拒绝用 (观察值, 事件类型) 二元组带回，permission_denied
  事件类型在并行路径不丢；②死循环护栏仍按请求顺序先行检查，触发即整批不执行
  （与串行的触发点一致）；③并行批的 tool_call 事件先成组、observation 后成组——
  事件序与串行交错序不同，但消息序列的 (assistant, observation) 配对不变。
- **后果**：单工具超时以超时观察值回灌（线程按 ADR-4 语义自然跑完，不强杀）；
  6 个新测试覆盖顺序保持/信号量峰值/超时隔离/Agent 端到端/限并发/默认串行回归，
  全量 99 测试绿。

## ADR-9 为什么协议恢复选择"解析容错+写后校验"，而不是更好的纠错提示词（2026-10-29，MA-2）

- **背景**：30 任务真模型批量评测（real_batch_report.md）6 失败中 5 个是 FC/react 协议串扰
  （react 模式模型输出原生 `{"tool_calls": [...]}` JSON，参数全对，回灌纠错提示无效——
  模型固执重发同一 JSON 直到 3 次熔断），1 个是幻觉 Observation（模型在自己回复里写
  `Observation: 文件写入成功。` + Final Answer，`_parse_react` 先匹配 Final Answer 把
  前面的 Action 静默吞掉，写文件从未执行）。串扰的深层根因：react 循环把每个 Action
  镜像成 FC JSON 形态的 assistant 消息回灌（消息史本身在"教"模型 FC 格式），步数越多的
  层串扰越多（组合层 42.9% vs 检索层 100%）。
- **决策**：两层机制，都是"承认现实、核对事实"，而不是继续说服模型——
  ①**解析容错**（串扰）：react 输出检测到 tool_calls JSON 时直接解析执行（`_extract_fc_json_calls`：
  扫描前 20 个 `{` 逐个 raw_decode 取平衡 JSON，兼容 OpenAI function 形态与字符串参数），
  回注 Observation 时附带一次性协议恢复提示引导回文本协议；
  ②**幻觉防御**（两层嵌套）：第一层，模型回复含 Observation 且其后夹带未执行 Action 时
  真实执行该 Action、不接受被污染的 final（m4 直接修复）；第二层，final 验收前写后校验——
  声称写入的文件名必须在事件流里有对应成功工具调用凭证（tool_call 参数含该文件名 +
  紧随观察非错误），无凭证拦截回灌（上限 2 次，超限如实放行并留 error 事件，交由结果
  文件判分），react/fc 两模式通用。
- **备选与放弃**：①重写恢复提示词——评测已证明提示对固执重发无效，且治标不治本；
  ②react 模式改用原生 assistant 文本镜像（从源头消灭 FC 样式消息史）——会改变所有
  通过任务的消息序列，回归面太大，列为后续候选（若串扰率仍高再启用）；
  ③对 deepseek-v4-flash 直接切 fc 模式——框架双模式的价值就是 react 可作为任何模型的
  兜底，兜底本身必须可靠；④幻觉校验硬编码 write_file 语义——core 对工具保持无知，
  用"声称文件名 ∉ 成功工具调用参数"的通用判据。
- **关键细节**：①串扰解析对每条 tool_call 校验（name 非空 str + arguments 为 dict），
  非法整体回退到原格式重试路径，不猜测；②第一层防御触发条件收紧为 Observation 在
  Action 块之后（Thought 里叙述式引用上一步观察不误触发）；③写后校验的"成功凭证"
  排除 [工具错误]/[权限拒绝] 的调用；④新事件类型 recovery 全程留痕，评测报告统计
  recovery_count——恢复不是静默魔法，是可观测的行为。
- **后果**：13 个新回归测试（串扰容错 5 + 幻觉防御 8），全量 112 绿；真模型复测
  结果见 real_batch_report.md 修复前后对比节。代价：串扰/幻觉发生时每步多一次
  LLM 调用与少量 token（上限受既有 parse/claim 重试与 token 预算护栏约束）。

### ADR-9 补记：备选②已启用——react 消息镜像改为模型真实文本（2026-10-29，MA-2 续）

- **触发条件命中**：探针数据显示串扰率仍高（修复前组合层 6 条任务触发串扰容错 8 次，
  全量 30 条协议恢复 37 次）——容错只是止血，消息史仍在"教"模型 FC 格式。
- **改动**：react 模式执行工具后回灌的 assistant 消息从合成的
  `{"tool_calls": [...]}` 改为模型本轮真实文本（Thought/Action 原文）；fc 模式保持
  合成 JSON（与原生 tool_calls 语义一致，模型通常无 content 可镜像）。幻觉防御第一层
  触发时镜像**截断净化**——只保留自造 Observation 之前的干净 Thought/Action 区段，
  幻觉文本不进历史（不强化坏样本）。
- **验证**：3 个新回归测试（真实文本镜像/幻觉净化/fc 零变化），全量 **115 绿**；
  真模型验证 10 条（冒烟 3 + 组合层 m1-m7 全 PASS）**串扰容错 0 次触发**——对照修复前
  组合层每条 ≥1 次；且 m7 出现幻觉防御（写后校验）首次真实触发并成功恢复
  （拦截"声称已写入 m7.txt"→回灌→真实写入→PASS），两层防御与镜像修复协同闭环。
- **代价**：消息史里 Thought 全文回灌使单任务 tokens 略增（组合层均值约 +200 token），
  换来串扰根因消除；若未来换用对上下文长度极敏感的模型，可评估只回灌 Action 区段。

## ADR-10 为什么 react 的 Action Input 用 raw_decode 平衡匹配而非非贪婪正则（2026-11-28，MINI-16）

- **背景**：demo_mcp 的真实形态 `Action Input: {"metric": ..., "time": {"mode": "all"}}`
  暴露解析缺陷——`_REACT_ACTION` 的非贪婪 `\{.*?\}` 截到**第一个** `}`（内层对象的
  闭合），`json.loads` 对残缺 JSON 必然失败，走"格式不合法"重试路径：白烧 2 次纠错
  调用后熔断。合法输入被解析器冤枉。
- **决策**：正则只匹配 Action 头（`Action: name\nAction Input: `），参数体交给
  `json.JSONDecoder().raw_decode` 从 `{` 起做平衡匹配——解析第一个完整 JSON 值，
  尾部多余文本（模型自造的 Observation 行）天然忽略；非 dict / 解析失败仍回
  None 走既有纠错路径（判据不变，只修提取方式）。
- **备选与放弃**：①把嵌套 JSON 在 prompt 里禁掉——模型输出形态不可靠约，解析器
  该扛住合法输入而不是要求世界配合；②换完整 JSON 模式提示词——影响面大；
  ③正则 `\{.*\}` 贪婪版——会在"参数后跟自造 Observation（含别的花括号）"时吞多。
- **后果**：2 个回归测试（嵌套对象执行成功 / 尾部自造文本不进参数），全量 195 绿；
  react 解析器对嵌套参数与串扰 JSON 的行为对齐（`_extract_fc_json_calls` 本就用
  raw_decode）。发现渠道本身是个好故事：跨仓 demo 的真实数据形态当测试用例。

## ADR-11 为什么耗时归因用步级实测三段而不是事件时间戳差分（2026-11-28，MINI-18）

- **背景**：面试六连答 #6 "长程任务变慢怎么归因"此前只有叙事（"看事件时间线分清
  工具慢还是 LLM 慢"）没有实现——事件带 ts，但 Windows 上 time.time() 粒度
  ~15ms，单次 LLM 调用几百 ms 才勉强可测，一次工具调用几十 ms 直接淹没在粒度里。
- **决策**：主循环每次 LLM 迭代产生一张 timings 记录：compress_ms / llm_ms /
  tools_ms 三段用 time.perf_counter 实测（纳秒级单调时钟），outcome 标注迭代
  结局（tools / final / parse_retry / claim_verify / loop_reminder /
  loop_detected / token_budget / llm_error / max_steps / parse_exhausted）。
  AgentResult.timings 进 tokens 账目 → SQLite 持久化 → `GET /runs/{id}/trace`
  端点输出归因三段 + 占比 + bottleneck 结论 + 截断 timeline。
- **备选与放弃**：①事件 ts 差分——粒度不够（见上）且事件类型与"嫌疑"不是一一
  映射（thought 事件不是 LLM 耗时的全部，压缩调用藏在 compression 事件之间）；
  ②接 OTel 全家桶——单机自研框架的人设是"观测货币自己定义"（AgentEvent），
  加 SDK 是增重不是增明；③只做 totals 不做 per-iteration——找不到"哪一步慢"，
  归因退化成账单。
- **后果**：8 个新测试（记录结构/outcome 全语义/归因有效性确定性证明/API 端点
  /404 契约/持久化存活），全量 203 绿；trace 归因顺带成为 API 层 status 语义
  修正（MINI-15）后的第二个"诚实账目"能力——耗时不撒谎，结局也不撒谎。

## ADR-12 为什么 provider 韧性做成"两个可组合子"而不是一个带开关的大类（2026-11-28，MINI-22）

- **背景**：面试高频追问"供应商挂了怎么办/限流怎么办"此前只有笔记没有实现；LLMProvider 协议只有 complete/stream 两个方法，Agent 主循环对网络层零感知——韧性加在哪一层是设计决策。
- **决策**：错误分类（LLMError.retryable/status_code，OpenAICompatibleLLM 按状态码标注：429/5xx/网络错误/200 包 HTML 可重试，401/400/协议解析不可重试）+ 两个单职责组合子——`RetryingLLM`（同供应商指数退避，解决抖动）与 `FallbackLLM`（跨供应商切换，解决故障），推荐栈 `FallbackLLM(RetryingLLM(primary), RetryingLLM(fallback))`。切换可观测（switches 计数 + last_provider）。
- **备选与放弃**：①塞进 OpenAICompatibleLLM 一个类里（重试/切换/退避参数堆一起，测试矩阵爆炸且无法给 MockLLM 复用）；②塞进 core.py 主循环（循环代码里已堆了护栏/预算/协议恢复，再叠网络韧性违反单职责，且 LLMProvider 抽象就白做了）；③tenacity 之类重试库——零依赖人设 + 错误分类语义必须贴 LLMError，库的装饰器模型接不上"哪些错误值得重试"的领域判断。
- **后果**：13 项韧性测试（分类 5 + 重试 4 + 切换 4 + 组合栈端到端 1），全量 227 绿；诚实边界：FallbackLLM 的 stream 沿 primary 不切换（流式首块已发无法重来），complete 才有切换语义。

## ADR-13 为什么异步人工审批走 confirmer 缝而不是把 check 改三态（2026-11-29，MINI-27/28）

- **背景**：权限闸的 human-in-the-loop 此前只有同步 confirmer 回调（DANGEROUS → 阻塞式提问），没有"挂起-决议-恢复"的异步流；服务层甚至没接 gate。"高危操作怎么管"是 Harness 岗标准面试题，但审批加在哪一层是设计决策：check 签名（二态 bool）、_invoke_tool 调用点、Agent 主循环三者都可能被动。
- **决策**：**confirmer 出口扩为 bool | str**（True 放行 / str=拒绝理由透传 / False 兜底原文案，旧语义逐字保留）+ 新 `approvals.py` 提供 `ApprovalHub`——`confirm` 兼容 confirmer 签名，在工具执行线程内挂起等待（决议 > 取消 > 超时三种唤醒源，超时默认拒绝），`resolve` 从任意线程决议，`log` 全量审计。API 层 `approval_timeout` 一参接线：per-run hub 注册表 + POST 决议端点 + SSE approval 帧。**ToolGate.check 二态签名不动、Agent 主循环零逻辑改动**——审批就是 confirmer 缝的一种异步实现，与 cancel_event 同款协作式语义。
- **备选与放弃**：①把 check 改三态（allow/deny/ask）——签名变更波及全部存量 confirmer 用例与 visible_tools 语义，且"挂起"本质不是闸的判定结果而是确认通道的实现方式；②在 core.py 工具边界加审批检查点（batch 前置审批）——要动 720 行主循环 + 决议缓存防二次 confirm，232 绿的回归风险大于收益；③hub 审计写进 result.events——审批发生在权限闸层（tracer 之下），混入事件流要改 record 序列化路径，log 随 tokens 落册（GET /runs/{id} 自动带出）已够。
- **后果**：test_approvals 13 例 + test_api 4 例（流内第二连接决议的全程用例），全量 253 绿（第三批当时口径，现 268）；轨迹评测 14/14（当时口径，现 15/15 含 MINI-33 委派闸继承轨迹）。诚实边界三条：并行批中审批等待计入工具超时窗口（审批超时应小于工具超时，否则工具先超时占位、迟到决议丢弃）；审批挂起占用执行线程（进程退出会等待，生产应设小超时）；进程重启后未决审批不复活（checkpoint 续跑重放该步，重新发起审批）。详见 docs/approval_adr.md。
