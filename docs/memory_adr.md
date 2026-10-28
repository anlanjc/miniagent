# ADR：记忆层集成（miniagent × memomind）

> 状态：已实现（2026-10-28）｜实现：memory_tool.py + 10 项测试 + examples/demo_memory.py
> 全量测试 64 项全绿（54 既有 + 10 新增）

## 1. 我为什么做这个集成

miniagent 回答"Harness"，memomind 回答"记忆机制"——但面试官会问："这两个项目有什么关系？只是并列摆放吗？"集成就是回答：**Agent 循环通过两个工具获得跨会话记忆**，这是我自己的两个项目之间的一次真实架构决策，不是简历上的并列排版。

## 2. 依赖方向为什么是 miniagent → memomind 单向

- **决策**：miniagent 的 memory_tool 导入 memomind；memomind 对 Agent 框架零感知。
- **理由**：记忆系统是"基础设施"，应该可以被任何 host（我的 Agent、别人的 Agent、纯 API 调用方）使用；如果反向依赖，memomind 就被绑死在某个框架上。这与 MCP 的设计哲学一致——能力层不知道消费者是谁。
- **代价**：miniagent 侧要做路径引导与降级处理（`_ensure_memomind_importable`：先直接 import，失败则把同工作区的 memomind/ 目录插进 sys.path 重试，仍失败抛带安装指引的 MemoryDependencyError）。

## 3. 为什么暴露成 remember/recall 两个窄工具，而不是一个自由文本"记忆"工具

- **决策**：两个语义明确的窄工具——remember（写：走 memomind 完整五层管线 抽取→决策→落库）、recall（读：混合检索→渲染注入块）。
- **备选与放弃**：①一个 `memory(action, content)` 万能工具——模型要自己拼 action 枚举，出错率高且描述冗长；②把记忆块自动注入 system prompt（MemGPT 风格）——每轮都注入会撑爆小任务上下文，且 Agent 失去"主动决定何时查记忆"的推理展示。
- **后果**：工具描述里写了"何时该调用"（自我介绍/表达偏好/汇报进展时 remember；回答用户画像类问题前 recall），模型的调用时机在 demo 里完全正确。

## 4. 确定性组件复用：为什么测试零网络还能全绿

memomind 的可注入设计（RuleExtractor/RuleOpsDecider/MockResponder）让集成测试完全确定：remember 走真实规则抽取与决策矩阵，recall 走真实 FTS+意图映射检索——**测的是真链路，只是把"模型"换成确定性实现**。10 项测试覆盖：落库、意图召回、跨会话共享、冲突消解（改投 Agent 后旧 target_role 被 supersede 留痕）、疑问句守门不落库、无关查询不误召回、缺依赖降级、与普通工具共存、react 循环端到端。

## 5. demo 的关键观察

examples/demo_memory.py 两轮会话之间**没有任何对话历史传递**，第二轮的 recall 观察值是：

```
# 相关长期记忆（按相关度排序，参考但不要编造）
- user name 李雷  [置信度0.99 | 来源:demo | 有效]
- user target_role Agent开发  [置信度0.…]
```

带置信度与时效标注的注入块——Agent 基于它作答，这就是"跨会话记忆"与"聊天历史窗口"的本质区别。

## 6. 边界与扩展

- 记忆库默认落 `miniagent_memory.db`（独立于 memomind 自演示库），可传 db_path 共享。
- memomind 缺依赖时降级为抛错（不是静默无记忆）——静默失败会让 Agent 变得"健忘"而无人知晓。
- 扩展候选：记忆工具接入 AGENT 的 system prompt 自动摘要（MemGPT 式 memory block 常驻）、memomind 接 embedding 后 recall 语义升级（接口已就位）。
