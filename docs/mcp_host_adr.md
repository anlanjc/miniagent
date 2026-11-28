# MCP Host：零依赖最小客户端 + 同链路工具桥接（MINI-14/15 批次车道 3，2026-11-28）

> 对应 `miniagent/mcp_client.py`、`tests/fixtures/echo_mcp_server.py`、
> `tests/test_mcp.py`、`examples/demo_mcp.py`。

## 背景

74 条 Agent 岗 JD 实测里 **MCP 占 30%**（职责级列举项），而 miniagent 此前零覆盖——
MCP 缺口是三个项目里唯一"JD 高频词完全空白"的点。同时生态侧已有真实 server：
askbi 的 FastMCP stdio 数据服务（list_metrics / describe_schema / query_metric，
DuckDB 沙箱 + 口径约束）。缺的是一个客户端。

## 决策

**1. 手写协议，不拉 SDK。** MCP stdio 传输本质是 newline-delimited JSON-RPC 2.0，
协议面只有 4 个方法（initialize / notifications/initialized / tools/list /
tools/call）。与 llm.py 用 httpx 直连而非 openai SDK 是同一论证：拉 SDK 学不到
协议——"请求-响应按 id 配对、通知无 id、服务端反向请求要应答"这三个协议核心，
30 行手写才看得到。代价是不支持 sampling/roots 等 Host 高级能力——诚实边界：
对服务端反向请求按 JSON-RPC 规范回 -32601 而不是装死等超时，对话可继续。

**2. 远端工具与本地工具同一条受控链路（本决策的核心卖点）。** MCP 工具桥接进
同一个 `ToolRegistry` 后，权限闸判级（默认 READ；危险操作交 DynamicRule 按参数
升级）、双层超时（内层 recv 超时 + 外层 Tool.invoke 线程池超时）、cap 限长、
事件流留痕、死循环护栏**一个都不缺**。"接了 MCP" 不是新增一条旁路，而是接入
宿主已有的安全面——这正是 Harness 相对"裸调 server"的价值。

**3. schema 权威倒转。** 本地工具的 schema 由类型注解手写生成（教学透明）；
MCP 桥接工具直接采用远端 inputSchema——远端是权威，`_build_parameters` 在这里
让位。两套 schema 来源在注册表层面无差别（OpenAI tools 与 MCP inputSchema
同为 JSON Schema）。

**4. stdio 集成的死锁防线。** stderr 独立线程持续排空（只留尾部 20 行用于错误
归因）——不排空会在 server 大量打日志时把管道写满、反压把 server 卡死，这是
stdio 集成的经典坑；测试 `test_stdio_deadlock_guard_stderr_drained` 用 2 万行
stderr 输出的夹具钉住。

## 跨仓闭环（生态叙事）

`examples/demo_mcp.py`：miniagent（零依赖客户端）↔ askbi（`python -m app.mcp.server`，
askbi 侧 venv 提供 mcp SDK）。react 循环真实调用 list_metrics（指标字典）→
query_metric（DSL→SQL→DuckDB 沙箱）→ final；权限审计同链路留痕。自研 Harness
未加任何依赖接入真实 MCP 数据服务——与 askbi→agentgateway 的纯 config 生态
闭环互为对偶（一个是网关侧，一个是 Harness 侧）。

## 意外收获：demo 驱动的解析器真缺陷（MINI-16）

demo 脚本的 `Action Input: {..., "time": {"mode": "all"}, ...}` 暴露 react 解析器
缺陷：`_REACT_ACTION` 的非贪婪 `\\{.*?\\}` 截到第一个 `}`，嵌套对象合法 JSON 沦为
解析失败 → 格式重试白烧两轮。修复：参数体改 `json.JSONDecoder().raw_decode`
平衡匹配（从 `{` 起解析第一个完整 JSON 值，模型自造的尾部文本天然忽略）。
详见 `adr.md` ADR-10。

## 备选与放弃

1. **mcp 官方 SDK**——破坏零依赖人设且屏蔽协议细节（学习目标下是负资产，
   同 llm.py 论证）；SDK 的 ClientSession 对本项目的三方法需求是 20 倍体积。
2. **HTTP(SSE) 传输**——stdio 是本地集成的默认形态（Claude Desktop 同款），
   HTTP 传输留给真有远程需求时再扩展（Transport 协议抽象已留好接缝）。
3. **远端工具重名时静默改名（加前缀）**——注册表唯一性契约不该被桥接层破坏；
   重名抛 ToolError，调用方显式用 name_prefix。

## 后果与验证

- 全量 **195 绿**（179 + 14 新增 + 2 解析器回归，其中 2 个真子进程 stdio 往返、
  1 个 stderr 死锁防线）；存量 179 零破坏。
- MCP 能力完全离线可验：FakeTransport 覆盖协议形态断言（握手三件套/通知无 id/
  isError/迟到响应/反向请求 -32601/超时），真实往返用仓内零依赖夹具 server。
- 代价：`connect_stdio` 的子进程生命周期（close 时 terminate→wait→kill 三段式）；
  半双工单请求锁意味着 Host 内不并发调用远端工具（fc 批内多个 MCP 工具按序
  执行——受控链路的串行化是刻意保守）。
