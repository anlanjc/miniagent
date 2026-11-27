# runs 记录持久化：SQLite 写穿透（MINI-15，2026-11-28）

> 对应 `miniagent/api.py` 的 `RunArchive` / `create_app(record_db_path=...)`。
> TAKEOVER §3 候选 N2 的交付（原候选文本含"断连取消端到端测试"，一并交付）。

## 背景

运行记录此前只存内存（`RunRecordStore`，LRU+TTL）——重启进程后 `GET /runs/{id}`
全部 404。对单机 demo 无伤，但"状态持久化"是 Harness 的份内事（腾讯 Agent Harness
岗 JD 原文关键词之一），且与 checkpoint 构成对偶能力：checkpoint 管"**单个任务**
从哪一步继续"，run 册子管"**历史运行**查得到"。评测/排障场景（"昨天那条失败的
run 事件长什么样"）都需要后者。

## 决策

- **写穿透 + 内存优先**：worker 落册时同步写 SQLite（`RunArchive.put`）；
  `GET /runs/{id}` 先查内存（LRU+TTL 语义原样），查不到回库读取并**回填热缓存**
  （回填条目重新获得完整 TTL 窗口）。`record_db_path` 缺省 None——纯内存路径
  零行为变化，存量测试口径不动。
- **重启清扫**：档案层启动时把 `status='running'` 的库内记录统一改判 `error`。
  重启即中断——上次进程的在跑任务已随进程死去，谎报 running 比 404 更糟；
  事件原样保留可归因。
- **上限即诚实**：库行数 FIFO 上限（默认 1000），持久化 ≠ 无限留存——内存
  LRU/TTL 的"资源有界"哲学延伸到磁盘层。

## 顺带修掉的语义缺陷（本车道最有价值的发现）

测试驱动发现：**worker 把 `agent.run()` 正常返回一律记 `completed`**——但
run() 对协作式取消（断连）、死循环、步数熔断、token 预算熔断都是"内部捕获
error 事件后正常返回"（stopped_reason 记录细因）。也就是说取消/熔断的运行
在 run 册子里全部谎报 completed，真相只在 tokens 账目的 stopped_reason 字段里。

修复：status 按 `stopped_reason == "completed"` 落册，非完成态一律 `error`。
粗判看 status、细因看 stopped_reason 的两层语义才是诚实的。断连取消端到端
测试同时钉住三件事：status=error、事件里无 final、**LLM 只被实际调用 2 次**
（止损发生在第 3 次调用入口——协作式取消的"不白烧 token"第一次有了数字断言）。

## 备选与放弃

1. **SQLite 全托管（内存层删除，读写都走库）**——LRU/TTL/running 豁免的语义
   重写一遍且每次 GET 落库，复杂度换不来收益；内存层行为已有 6 个测试钉着，
   保留它零回归。
2. **WAL/异步批量写**——单机 demo 量级（≤1000 行）写穿透足够，异步队列引入
   "记录还没落盘进程就死了"的窗口，与本车道"重启可查"的目标背道而驰。
3. **复用 CheckpointStore 的表**——checkpoint 是 (run_id, step) 快照语义，
   run 册子是状态机语义，同库不同表也互不依赖；强行合表会把两个生命周期
   （任务现场 vs 运行历史）耦死。

## 后果与验证

- 全量 **179 绿**（175 + 4 新增：重启可查/running 清扫/FIFO 上限/断连取消
  端到端），存量 API 测试零改动全绿。
- 代价：每 run 一次 SQLite 写（worker 线程内，微秒级）；record_db_path 未配置
  时为零成本。
- 诚实边界留在模块 docstring：进程级硬死时最后一条记录可能停在 running，
  由下一次启动清扫收口。
