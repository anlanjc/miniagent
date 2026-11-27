# fc 消息回填改严格 role:"tool" 协议（MINI-14，2026-11-28）

> 对应 `miniagent/core.py` 的 `_assistant_tool_calls_msg` / `_call_ids`、
> `miniagent/context.py` 的 `_group_spans` / `_split_keep_recent`、
> `miniagent/llm.py` 的 `ToolCallReq.id`。这是 PROJECT_BOOK §6"下一版三条"
> 的最后一项（①），TAKEOVER §3 候选 N1 的交付。

## 背景

fc 模式执行完工具后，消息史里怎么"回填"这次调用，旧实现是**简化约定**：
assistant 侧逐条回灌合成 JSON 文本（`{"role": "assistant", "content": "{\"tool_calls\": [...]}"}`），
工具结果以 `user` 角色回灌 `Observation: ...` 文本。对 OpenAI 兼容端点"多数情况下有效"，
但三个真实问题：

1. **违反 OpenAI 规范形态**：规范要求 assistant 消息携带结构化 `tool_calls` 字段
   （每项含 id/type/function），工具结果以 `role:"tool"` + `tool_call_id` 原样配对回传。
   严格端点（及部分模型的严格模式）会直接 400 或把 user 角色的 "Observation:" 当
   用户发言，模型产生"是谁在说话"的混乱。
2. **多请求批产生重复 assistant 消息**：旧串行分支每执行一个请求就追加一条
   assistant JSON（内容还是**累积**的调用清单）——2 个请求 = 2 条重复调用头 +
   2 条 user 观察，序列形态双重不规范。
3. **无 id 配对**：规范按 `tool_call_id` 把响应与请求配对；合成文本没有任何 id，
   并行批内多个结果与多个请求的对应关系只能靠顺序猜。

## 决策

- **assistant 侧**：每步一条 `_assistant_tool_calls_msg`——`content` 取模型本响应的
  content（tool_calls 响应通常为 None）、`tool_calls` 数组含 id/type/function 三件套，
  arguments 以 JSON 字符串承载（规范要求）。
- **工具结果侧**：每请求一条 `{"role": "tool", "tool_call_id": <id>, "content": <观察值>}`，
  串行/并行/死循环提醒三条路径统一。
- **id 来源**：优先用模型自带的 id（llm.py `_parse` 现在透传 `c.get("id")`）；
  MockLLM 脚本与部分端点不返回 id 时合成确定性 id `call_<run_id>_<step>_<序号>`
  ——测试断言可复现，重跑不漂移。
- **react 模式一行不动**：文本镜像（ADR-9 补记）是 react 串扰修复的根因解，
  两模式的回填策略从此正式分叉——react 镜像"模型真实文本"，fc 走规范结构。

## 与上下文压缩的正交性（本决策最重要的隐蔽代价）

严格协议进消息史后，`compress_messages` 的两个动作都可能**拆开配对**，而拆开的
序列会被严格端点 400：

- 近窗切分（`keep_recent` 按条数切）：切点落在"assistant.tool_calls + N 条 tool 响应"
  组中间 → 近窗以孤儿 tool 响应开头。
- 兜底硬丢（`_fit_to_budget` ①丢最旧）：只丢调用头不丢响应（或反向）→ 孤儿。

处置：把组变成**压缩原子单位**——`_group_spans` 识别组区间，`_split_keep_recent`
切点落组内时扩到组头之前（整组进近窗），`_fit_to_budget` 丢组成员时整组丢
（逐条留痕进 dropped_keys）。另两处配套：

- `estimate_message_tokens`：assistant 动作在 `tool_calls` 结构里（content 为 None），
  只按 content 估算会把动作消息当"免费"——预算账目失真，压缩触发点漂移。
- `_transcript` 渲染调用清单：摘要器必须看到"做过什么动作"，否则被压缩掉的
  调用历史对摘要是不可见的。

## 备选与放弃

1. **保持简化约定，只修多请求批的重复消息**——规范形态问题依旧，且"对严格端点
   会不会 400"永远是个没测过的赌注；N1 的验收标准（fc 回归全绿 + 真模型冒烟）
   本来就要求动这一层。
2. **整段历史改"规范化视图"**（发给模型前临时把简化史转规范形）——两套形态并存
   的映射维护成本高于单一规范形，且 checkpoint 里的史仍是旧的，排查问题时
   "存的"和"发的"不一致是坑。
3. **压缩时把 tool 响应压成 user 文本**——破坏配对同前；把组整体转摘要文本再
   丢原始消息会让"回灌"语义丢失（tool 响应是协议角色，不是对话内容）。

## 后果与验证

- 全量 **175 绿**（170 存量 + 5 新增：严格形态/模型 id 回传/批单头有序响应/
  死循环提醒配对/压缩原子性），react 路径零改动零回归；`test_fc_mode_mirror_unchanged`
  的旧形态断言由 `test_fc_mode_strict_tool_protocol` 等五例取代。
- `assert_fc_pairs_valid`（tests/conftest.py）作为配对不变量的共享裁判——fc 模式
  任何产生消息史的路径（含压缩、checkpoint 恢复、死循环提醒）都可一键校验。
- 代价：消息史里 assistant 动作从文本变结构，token 估算与 checkpoint 快照尺寸
  略有变化（估算已配套）；真模型冒烟验收见 EVIDENCE 复测节。
