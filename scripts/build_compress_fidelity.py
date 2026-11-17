"""构建压缩保真度评测集 evals/compress_fidelity.jsonl（确定性生成，可复跑校验）。

20 组长对话 × 每组 4 个可问事实点（≥3 达标），事实点按位置分桶以支撑丢失模式归因：
- head：任务陈述内（消息头部 ≤120 字符处，任何截断口径都可见）
- mid ：长工具结果中段（250~420 字符处，现行 500 截断与修复后头部窗均可见）
- tail：长工具结果尾部（距消息末尾 ≤140 字符处，现行 _transcript [:500] 截断不可见
        ——本评测要暴露的真缺陷所在；修复后落入尾部窗）
- recent：最近两条消息内（keep_recent 原文保留区，理论上必保）

构建期自检（任何一条不过即拒绝写盘）：
1. 压缩前全部事实点在原始上下文可见（可问性成立）；
2. tail 事实点确实落在现行 [:500] 截断窗之外、且落在修复后尾部窗（≤140 字符）之内；
3. mid 事实点在 [250,420] 区间（两种口径下均可见，作为对照组）；
4. recent 事实点确实位于最后两条消息；
5. 组内金标互不为子串、且金标在其组消息全文中恰好出现一次（防误命中）；
6. 填充行不含数字/斜杠/状态类触发词（抽取式摘要模拟器的显著性口径依赖此约定）；
7. 每组总 token > 评测预算（确保压缩必然触发）。

运行：python scripts/build_compress_fidelity.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from miniagent.llm import estimate_tokens  # noqa: E402

OUT_PATH = ROOT / "evals" / "compress_fidelity.jsonl"

MAX_TOKENS = 800           # 评测统一预算（与 eval_compress.py 保持一致）
KEEP_RECENT = 2            # 评测统一近窗条数
TAIL_WINDOW = 140          # 修复后的尾部窗宽度（与 ContextConfig.transcript_tail 对齐）
SALIENT_RE = re.compile(r"[0-9]|[A-Za-z]{2,}-|/|状态|失败|超时|金额|结论|路径|错误|重试|配额|码")

# 填充行动词轮换（不含触发词，见自检 6）
_PAD_VERBS = ["巡检", "对账", "同步", "校验", "归档", "复核", "梳理", "汇总"]
# 中间校验点 decoy 行（含触发词"配额"，消耗摘要预算；中文序号避免 ASCII 数字混入金标）
_DECOY_CN = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
             "十一", "十二", "十三", "十四", "十五", "十六"]
_DECOY_FMT = ("中间校验点（第{cn}轮）：临时缓冲队列的配额已逐项核对完毕，"
              "重试通道保持空闲，缓存命中表现平稳，无需人工介入处理。")

# ---------------------------------------------------------------------------
# 20 组领域数据。字段：
#   tool_len  长工具结果目标字符数；decoys  预算压力 decoy 行数（插在 mid 之前）
#   mid_off   mid 金标目标字符位置；task 行自带 head 金标
#   facts.loc head/mid/tail/recent —— question 为"可问事实点"的问题原文
# ---------------------------------------------------------------------------
GROUPS: list[dict] = [
    dict(id="cf-01", domain="电商订单", obj="订单网关",
         system="你是电商订单系统的运维助手，负责核对订单支付链路状态。",
         task="先查订单 A-20394 的支付链路日志，再核对它的退款进度。",
         thought="收到任务，先拉取订单网关的支付链路日志，再核对退款子系统状态。",
         tool_len=900, mid_off=360, decoys=0,
         mid_line="网关侧记录：本笔支付金额 1,298.50，与收银台对账一致。",
         tail_line="链路末端回报：最终状态码 502，多次重复后仍失败，错误码 E-4471。",
         tool_short="退款子系统返回：流程已受理，等待财务侧复核完成。",
         recent_q="把处理结论整理给我，并附上这单的物流单号。",
         recent_a="处理结论已整理完毕；物流单号 SF-88231，包裹已在途。",
         facts=[
             dict(key="order_id", gold="A-20394", loc="head", question="本次处理的订单号是多少？"),
             dict(key="pay_amount", gold="1,298.50", loc="mid", question="网关记录的支付金额是多少？"),
             dict(key="err_code", gold="E-4471", loc="tail", question="链路末端回报的错误码是什么？"),
             dict(key="tracking_no", gold="SF-88231", loc="recent", question="这单的物流单号是多少？"),
         ]),
    dict(id="cf-02", domain="内容审核", obj="审核平台",
         system="你是内容审核平台的运营助手，负责追踪批次审核结果。",
         task="跟踪审核批次 217 的执行情况，重点看违规模型的拦截表现。",
         thought="收到任务，先取批次执行明细，再看模型拦截指标。",
         tool_len=1040, mid_off=330, decoys=0,
         mid_line="明细记录：违规模型版本 v2.3 拦截了本批次的主要违规类型。",
         tail_line="批次末端结论：最终驳回率 3.8%，较上一批次明显回落。",
         tool_short="模型侧补充：拦截明细已归档，可供后续复盘调用。",
         recent_q="整理这批次的处理纪要，并注明归档时间。",
         recent_a="纪要已整理；归档时间为 2026-11-17 23:00，可在后台查阅。",
         facts=[
             dict(key="batch_no", gold="批次 217", loc="head", question="本批次号是多少？"),
             dict(key="model_ver", gold="v2.3", loc="mid", question="拦截违规所用模型版本是什么？"),
             dict(key="reject_rate", gold="3.8%", loc="tail", question="批次末端的驳回率是多少？"),
             dict(key="archive_time", gold="23:00", loc="recent", question="归档时间是几点？"),
         ]),
    dict(id="cf-03", domain="支付网关", obj="支付渠道",
         system="你是支付网关的值班助手，负责渠道巡检与对账。",
         task="巡检渠道 PG-9912 的交易链路，并核对当日对账差额。",
         thought="收到任务，先拉渠道交易明细，再取对账文件核对差额。",
         tool_len=760, mid_off=300, decoys=0,
         mid_line="明细记录：本渠道平均延时 412ms，处于正常区间。",
         tail_line="对账末端结论：最终差额 -37.20 元，已挂账待复核。",
         tool_short="对账文件已下载，格式校验通过，等待入账处理。",
         recent_q="汇总巡检结果，并给我需要跟进的退款单。",
         recent_a="巡检结果已汇总；退款单 R-55210 需要你跟进确认。",
         facts=[
             dict(key="channel", gold="PG-9912", loc="head", question="巡检的渠道号是什么？"),
             dict(key="latency", gold="412ms", loc="mid", question="渠道平均延时是多少？"),
             dict(key="diff", gold="-37.20", loc="tail", question="当日对账差额是多少？"),
             dict(key="refund_no", gold="R-55210", loc="recent", question="待跟进的退款单号是什么？"),
         ]),
    dict(id="cf-04", domain="数据库变更", obj="数据库实例",
         system="你是数据库变更管理助手，负责变更窗口的执行与复核。",
         task="确认 db-shard-03 实例的变更执行情况，重点看连接池表现。",
         thought="收到任务，先取变更执行日志，再看实例连接池指标。",
         tool_len=1120, mid_off=380, decoys=0,
         mid_line="执行记录：连接池峰值 800，未触发拒绝连接。",
         tail_line="执行末端结论：最级行锁等待 2.4s，低于回滚阈值。",
         tool_short="变更日志已写入工单，等待 DBA 复核签字。",
         recent_q="给我变更复核要点，并注明变更单号。",
         recent_a="复核要点已列出；变更单 CHG-7741 待 DBA 签字归档。",
         facts=[
             dict(key="instance", gold="db-shard-03", loc="head", question="本次变更的实例名是什么？"),
             dict(key="pool", gold="800", loc="mid", question="连接池峰值是多少？"),
             dict(key="lock_wait", gold="2.4s", loc="tail", question="行锁等待最终是多少？"),
             dict(key="change_no", gold="CHG-7741", loc="recent", question="变更单号是什么？"),
         ]),
    dict(id="cf-05", domain="物流仓储", obj="仓储侧",
         system="你是仓储运营助手，负责库存盘点与波次执行跟踪。",
         task="盘点仓号 WH-12 的当日库存，并跟踪波次执行损耗。",
         thought="收到任务，先取库存盘点明细，再看波次执行记录。",
         tool_len=820, mid_off=310, decoys=0,
         mid_line="盘点记录：目标品类库存 4,320 件，账实相符。",
         tail_line="波次末端结论：最终损耗 0.7%，在可接受范围内。",
         tool_short="波次明细已同步至调度台，等待复核确认。",
         recent_q="把盘点结论发我，并附上执行的波次号。",
         recent_a="盘点结论已发送；波次 W-3391 已执行完毕。",
         facts=[
             dict(key="warehouse", gold="WH-12", loc="head", question="盘点的仓号是什么？"),
             dict(key="stock", gold="4,320", loc="mid", question="目标品类库存是多少件？"),
             dict(key="loss", gold="0.7%", loc="tail", question="波次执行损耗率是多少？"),
             dict(key="wave_no", gold="W-3391", loc="recent", question="执行的波次号是什么？"),
         ]),
    dict(id="cf-06", domain="客服工单", obj="客服平台",
         system="你是客服平台的质量助手，负责工单处理与满意度跟踪。",
         task="复核工单 T-90233 的处理记录，重点看用户等待表现。",
         thought="收到任务，先取工单处理明细，再看满意度回访记录。",
         tool_len=980, mid_off=350, decoys=2,
         mid_line="处理记录：用户累计等待时长 26 分钟，其中转接一次。",
         tail_line="回访末端结论：最终满意度 4.2 分，用户表示基本认可。",
         tool_short="回访录音已归档，质检抽样通过。",
         recent_q="给我这单的复盘摘要，并注明升级单状态。",
         recent_a="复盘摘要已给出；升级单 ESC-118 已关闭。",
         facts=[
             dict(key="ticket", gold="T-90233", loc="head", question="复核的工单号是什么？"),
             dict(key="wait_min", gold="26 分钟", loc="mid", question="用户累计等待时长是多少？"),
             dict(key="csat", gold="4.2 分", loc="tail", question="最终满意度评分是多少？"),
             dict(key="escalation", gold="ESC-118", loc="recent", question="升级单号是什么？"),
         ]),
    dict(id="cf-07", domain="风控审计", obj="风控引擎",
         system="你是风控审计助手，负责规则命中与误杀复核。",
         task="审计规则 R-1042 的命中情况，重点看误杀表现。",
         thought="收到任务，先取规则命中明细，再看人工复核记录。",
         tool_len=1300, mid_off=300, decoys=5,
         mid_line="命中记录：本周期规则命中 1,204 次，集中在夜间时段。",
         tail_line="复核末端结论：最终误杀率 6.3%，超出警戒线，需调参。",
         tool_short="复核样本已抽样完成，等待风控策略组确认。",
         recent_q="汇总审计结论，并给我处置单编号。",
         recent_a="审计结论已汇总；处置单 CT-77 已提交策略组。",
         facts=[
             dict(key="rule", gold="R-1042", loc="head", question="审计的规则号是什么？"),
             dict(key="hits", gold="1,204", loc="mid", question="本周期规则命中多少次？"),
             dict(key="false_rate", gold="6.3%", loc="tail", question="最终误杀率是多少？"),
             dict(key="case_no", gold="CT-77", loc="recent", question="处置单编号是什么？"),
         ]),
    dict(id="cf-08", domain="部署发布", obj="发布系统",
         system="你是发布系统助手，负责版本部署与线上表现跟踪。",
         task="跟踪服务 billing-api 的发布过程，重点看性能表现。",
         thought="收到任务，先取发布流水，再看发布后性能指标。",
         tool_len=880, mid_off=360, decoys=0,
         mid_line="流水记录：本次发布版本 2.14.6，灰度比例一成。",
         tail_line="发布末端结论：最终 P95 831ms，满足门禁要求。",
         tool_short="性能基线已对比完成，报告自动归档。",
         recent_q="给我发布摘要，并注明发布单状态。",
         recent_a="发布摘要已给出；发布单 REL-508 已全量完成。",
         facts=[
             dict(key="service", gold="billing-api", loc="head", question="发布的服务名是什么？"),
             dict(key="version", gold="2.14.6", loc="mid", question="发布的版本号是什么？"),
             dict(key="p95", gold="831ms", loc="tail", question="发布后 P95 延时是多少？"),
             dict(key="release_no", gold="REL-508", loc="recent", question="发布单号是什么？"),
         ]),
    dict(id="cf-09", domain="财务对账", obj="财务侧",
         system="你是财务对账助手，负责商户交易核对与凭证管理。",
         task="核对商户 M-30087 的当日交易，并处理手续费差异。",
         thought="收到任务，先取商户交易明细，再核对手续费口径。",
         tool_len=760, mid_off=300, decoys=0,
         mid_line="交易记录：本商户当日交易 9,812 笔，全部入账。",
         tail_line="核对末端结论：最终手续费 216.40 元，与计费单一致。",
         tool_short="计费单已生成，等待财务复核放行。",
         recent_q="给我对账结论，并注明凭证编号。",
         recent_a="对账结论已给出；凭证 V-6021 已登记入册。",
         facts=[
             dict(key="merchant", gold="M-30087", loc="head", question="核对的商户号是什么？"),
             dict(key="txn_cnt", gold="9,812", loc="mid", question="当日交易多少笔？"),
             dict(key="fee", gold="216.40", loc="tail", question="最终手续费是多少？"),
             dict(key="voucher", gold="V-6021", loc="recent", question="凭证编号是什么？"),
         ]),
    dict(id="cf-10", domain="监控告警", obj="监控台",
         system="你是监控值班助手，负责告警响应与恢复跟踪。",
         task="处理告警 AL-665 的主机 CPU 异常，跟踪恢复过程。",
         thought="收到任务，先取告警明细，再看主机恢复记录。",
         tool_len=1180, mid_off=370, decoys=2,
         mid_line="告警记录：主机 CPU 峰值 87%，触发高负载门禁。",
         tail_line="恢复末端结论：最终恢复用时 14 分钟，未达升级条件。",
         tool_short="告警快照已存档，供值班交接查阅。",
         recent_q="给我处置摘要，并注明当班值班组。",
         recent_a="处置摘要已给出；值班组 D-09 已完成交接。",
         facts=[
             dict(key="alert", gold="AL-665", loc="head", question="处理的告警号是什么？"),
             dict(key="cpu", gold="87%", loc="mid", question="CPU 峰值是多少？"),
             dict(key="recover_min", gold="14 分钟", loc="tail", question="最终恢复用时多少分钟？"),
             dict(key="duty_group", gold="D-09", loc="recent", question="当班值班组是什么？"),
         ]),
    dict(id="cf-11", domain="数据迁移", obj="迁移作业",
         system="你是数据迁移助手，负责迁移作业与回滚点管理。",
         task="跟踪迁移作业 MJ-2201 的执行进度，重点看校验差异。",
         thought="收到任务，先取迁移流水，再看数据校验报告。",
         tool_len=1240, mid_off=300, decoys=5,
         mid_line="进度记录：本作业已迁移 1.2 万行，速率平稳。",
         tail_line="校验末端结论：最终差异 18 条，均已登记待修复。",
         tool_short="差异清单已导出，等待数据组修复确认。",
         recent_q="给我迁移摘要，并注明回滚点。",
         recent_a="迁移摘要已给出；回滚点 RB-091 已保留。",
         facts=[
             dict(key="job", gold="MJ-2201", loc="head", question="迁移作业号是什么？"),
             dict(key="rows", gold="1.2 万行", loc="mid", question="已迁移多少数据？"),
             dict(key="diff_cnt", gold="18 条", loc="tail", question="最终校验差异多少条？"),
             dict(key="rollback", gold="RB-091", loc="recent", question="回滚点编号是什么？"),
         ]),
    dict(id="cf-12", domain="安全扫描", obj="安全扫描台",
         system="你是安全扫描助手，负责漏洞跟踪与修复验证。",
         task="复核扫描任务 S-883 的结果，重点看高危漏洞修复。",
         thought="收到任务，先取扫描报告，再看修复验证记录。",
         tool_len=860, mid_off=340, decoys=0,
         mid_line="报告记录：本次发现高危漏洞 5 个，均已派单。",
         tail_line="验证末端结论：最终修复率 82%，剩余项排期下周。",
         tool_short="扫描原始报告已加密归档，等待复扫。",
         recent_q="给我复核摘要，并注明报告编号。",
         recent_a="复核摘要已给出；报告编号 SEC-450 已归档。",
         facts=[
             dict(key="scan", gold="S-883", loc="head", question="扫描任务号是什么？"),
             dict(key="critical", gold="高危漏洞 5 个", loc="mid", question="发现多少个高危漏洞？"),
             dict(key="fix_rate", gold="82%", loc="tail", question="最终修复率是多少？"),
             dict(key="report_no", gold="SEC-450", loc="recent", question="报告编号是什么？"),
         ]),
    dict(id="cf-13", domain="配送调度", obj="配送站点",
         system="你是配送调度助手，负责站点运力与准点率跟踪。",
         task="巡查站点 ST-31 的运力配置，重点看准点表现。",
         thought="收到任务，先取站点配置，再看当日配送表现。",
         tool_len=940, mid_off=320, decoys=1,
         mid_line="配置记录：站点在线骑手 46 名，运力饱和度中等。",
         tail_line="调度末端结论：最终准点率 91.5%，高于站点基线。",
         tool_short="运力快照已同步调度台，等待班次复核。",
         recent_q="给我巡查摘要，并注明调度班次。",
         recent_a="巡查摘要已给出；调度班次 DS-77 已交接。",
         facts=[
             dict(key="station", gold="ST-31", loc="head", question="巡查的站点号是什么？"),
             dict(key="riders", gold="46 名", loc="mid", question="在线骑手多少名？"),
             dict(key="ontime", gold="91.5%", loc="tail", question="最终准点率是多少？"),
             dict(key="shift", gold="DS-77", loc="recent", question="调度班次是什么？"),
         ]),
    dict(id="cf-14", domain="会员营销", obj="营销活动",
         system="你是会员营销助手，负责活动执行与核销跟踪。",
         task="跟踪活动 CMP-29 的执行情况，重点看券核销表现。",
         thought="收到任务，先取活动流水，再看券核销明细。",
         tool_len=1060, mid_off=300, decoys=5,
         mid_line="执行记录：本活动券核销 3,204 张，集中在晚间时段。",
         tail_line="转化末端结论：最终转化率 5.6%，达成目标线。",
         tool_short="核销明细已导出，等待运营复盘。",
         recent_q="给我活动摘要，并注明审批号。",
         recent_a="活动摘要已给出；审批号 AP-312 已备案。",
         facts=[
             dict(key="campaign", gold="CMP-29", loc="head", question="跟踪的活动号是什么？"),
             dict(key="coupon", gold="3,204", loc="mid", question="券核销多少张？"),
             dict(key="cvr", gold="5.6%", loc="tail", question="最终转化率是多少？"),
             dict(key="approval", gold="AP-312", loc="recent", question="审批号是什么？"),
         ]),
    dict(id="cf-15", domain="直播运营", obj="直播平台",
         system="你是直播运营助手，负责场次复盘与画质跟踪。",
         task="复盘直播间 LV-77 的当晚表现，重点看画质指标。",
         thought="收到任务，先取场次流水，再看画质监控记录。",
         tool_len=900, mid_off=350, decoys=0,
         mid_line="场次记录：峰值在线 23,180 人，出现在节目高潮段。",
         tail_line="画质末端结论：最终掉帧率 1.9%，用户侧投诉为零。",
         tool_short="画质监控切片已归档，供复盘调阅。",
         recent_q="给我复盘摘要，并注明复盘单号。",
         recent_a="复盘摘要已给出；复盘单 RV-63 已提交。",
         facts=[
             dict(key="room", gold="LV-77", loc="head", question="复盘的直播间号是什么？"),
             dict(key="peak", gold="23,180", loc="mid", question="峰值在线人数是多少？"),
             dict(key="frame_drop", gold="1.9%", loc="tail", question="最终掉帧率是多少？"),
             dict(key="review_no", gold="RV-63", loc="recent", question="复盘单号是什么？"),
         ]),
    dict(id="cf-16", domain="供应链采购", obj="采购系统",
         system="你是供应链采购助手，负责订单跟踪与到货管理。",
         task="跟进供应商 SUP-4402 的采购订单，重点看到货表现。",
         thought="收到任务，先取采购订单，再看物流到货记录。",
         tool_len=840, mid_off=330, decoys=0,
         mid_line="订单记录：本次采购 6,500 件，分两批发运。",
         tail_line="物流末端结论：最终到货延迟 3 天，触发合同预警。",
         tool_short="到货签收单已回传，等待入库核对。",
         recent_q="给我跟进摘要，并注明采购订单号。",
         recent_a="跟进摘要已给出；采购订单 PO-9951 待结案。",
         facts=[
             dict(key="supplier", gold="SUP-4402", loc="head", question="跟进的供应商号是什么？"),
             dict(key="qty", gold="6,500", loc="mid", question="本次采购多少件？"),
             dict(key="delay_days", gold="到货延迟 3 天", loc="tail", question="到货延迟了几天？"),
             dict(key="po_no", gold="PO-9951", loc="recent", question="采购订单号是什么？"),
         ]),
    dict(id="cf-17", domain="系统巡检", obj="巡检系统",
         system="你是系统巡检助手，负责节点健康与资源水位跟踪。",
         task="巡检节点 ND-15 的健康状态，重点看磁盘水位。",
         thought="收到任务，先取节点指标，再看历史巡检记录。",
         tool_len=1220, mid_off=300, decoys=5,
         mid_line="指标记录：节点磁盘占用 91%，已触发清理任务。",
         tail_line="巡检末端结论：最终 IO 等待 6.8%，建议扩容评估。",
         tool_short="清理任务已排队，等待维护窗口执行。",
         recent_q="给我巡检结论，并注明巡检单号。",
         recent_a="巡检结论已给出；巡检单 IN-205 已闭环。",
         facts=[
             dict(key="node", gold="ND-15", loc="head", question="巡检的节点号是什么？"),
             dict(key="disk", gold="91%", loc="mid", question="磁盘占用是多少？"),
             dict(key="io_wait", gold="6.8%", loc="tail", question="最终 IO 等待是多少？"),
             dict(key="inspect_no", gold="IN-205", loc="recent", question="巡检单号是什么？"),
         ]),
    dict(id="cf-18", domain="质量测试", obj="测试平台",
         system="你是质量测试助手，负责测试计划执行与缺陷跟踪。",
         task="汇总测试计划 TP-118 的执行结果，重点看通过率。",
         thought="收到任务，先取执行流水，再看缺陷统计。",
         tool_len=960, mid_off=340, decoys=0,
         mid_line="执行记录：本计划用例 1,540 条，含回归与冒烟。",
         tail_line="统计末端结论：最终通过率 94.2%，未达放行线。",
         tool_short="缺陷清单已同步开发侧，等待修复回归。",
         recent_q="给我测试摘要，并注明缺陷单号。",
         recent_a="测试摘要已给出；阻塞缺陷单 BG-778 已指派。",
         facts=[
             dict(key="plan", gold="TP-118", loc="head", question="汇总的测试计划号是什么？"),
             dict(key="cases", gold="1,540", loc="mid", question="执行用例多少条？"),
             dict(key="pass_rate", gold="94.2%", loc="tail", question="最终通过率是多少？"),
             dict(key="bug_no", gold="BG-778", loc="recent", question="阻塞缺陷单号是什么？"),
         ]),
    dict(id="cf-19", domain="合同履约", obj="履约系统",
         system="你是合同履约助手，负责条款核对与违约跟踪。",
         task="核对合同 CT-2026-118 的履约条款，重点看保证金约定。",
         thought="收到任务，先取合同文本，再看履约执行记录。",
         tool_len=800, mid_off=310, decoys=0,
         mid_line="条款记录：履约保证金按合同额 5% 收取。",
         tail_line="条款末端结论：最终违约金 0.05%/日，按日累计。",
         tool_short="履约台账已更新，等待法务复核。",
         recent_q="给我条款摘要，并注明修订记录号。",
         recent_a="条款摘要已给出；修订记录 AM-3 已归档。",
         facts=[
             dict(key="contract", gold="CT-2026-118", loc="head", question="核对的合同号是什么？"),
             dict(key="deposit", gold="合同额 5%", loc="mid", question="履约保证金比例是多少？"),
             dict(key="penalty", gold="0.05%/日", loc="tail", question="违约金标准是多少？"),
             dict(key="amendment", gold="AM-3", loc="recent", question="修订记录号是什么？"),
         ]),
    dict(id="cf-20", domain="环境资源", obj="资源集群",
         system="你是环境资源助手，负责集群容量与变更窗口管理。",
         task="检查集群 CL-7 的容量水位，重点看内存表现。",
         thought="收到任务，先取集群指标，再看变更窗口安排。",
         tool_len=1100, mid_off=360, decoys=2,
         mid_line="指标记录：集群内存水位 78%，处于警戒观察区。",
         tail_line="检查末端结论：最终网络丢包 0.4%，链路整体健康。",
         tool_short="容量报告已生成，等待扩容评审。",
         recent_q="给我检查摘要，并注明变更窗口。",
         recent_a="检查摘要已给出；变更窗口 MW-11 已预约。",
         facts=[
             dict(key="cluster", gold="CL-7", loc="head", question="检查的集群号是什么？"),
             dict(key="mem", gold="78%", loc="mid", question="内存水位是多少？"),
             dict(key="pkt_loss", gold="0.4%", loc="tail", question="最终网络丢包率是多少？"),
             dict(key="window", gold="MW-11", loc="recent", question="变更窗口是什么？"),
         ]),
]


def _pad_line(obj: str, k: int) -> str:
    """填充行：不含 ASCII 数字、斜杠与触发词（自检 6 保证）。"""
    verb = _PAD_VERBS[k % len(_PAD_VERBS)]
    return f"{obj}侧{verb}流程本轮无异常，各节点依次推进完毕。"


def _build_tool_long(g: dict) -> str:
    """组装长工具结果：decoy 连续段（预算压力）+ 填充行 + mid 金标行 + 尾部金标行（末行）。
    decoy 全部置于 mid 之前且连续排布——预算压力按转录顺序先后作用在 mid/tail 上，
    mid 金标位仍落在 [250,420] 两种可见窗内（对照组不失效）。"""
    obj, target = g["obj"], g["tool_len"]
    mid_off, n_decoy = g["mid_off"], g["decoys"]
    lines: list[str] = []
    used = 0
    k = 0

    def emit(line: str) -> None:
        nonlocal used
        lines.append(line)
        used += len(line) + 1

    for i in range(n_decoy):  # decoy 连续段（mid 之前）
        emit(_DECOY_FMT.format(cn=_DECOY_CN[i % len(_DECOY_CN)]))
    while used < mid_off - 40:  # 铺填充到 mid 目标位
        emit(_pad_line(obj, k))
        k += 1
    emit(g["mid_line"])
    while used < target - 80:  # mid 之后铺填充到目标长度（留出末行位置）
        emit(_pad_line(obj, k))
        k += 1
    emit(g["tail_line"])  # 金标行固定为末行 → 落入修复后尾部窗
    return "\n".join(lines)


def build_messages(g: dict, tool_long: str) -> list[dict]:
    """组消息序列（Observation 形态对齐 core.py：role=user + "Observation: " 前缀）。
    偶数组在 ack 后追加一轮纯对话（无事实），让组间结构有变化。"""
    msgs = [
        {"role": "system", "content": g["system"]},
        {"role": "user", "content": g["task"]},
        {"role": "assistant", "content": g["thought"]},
        {"role": "user", "content": f"Observation: {tool_long}"},
        {"role": "assistant", "content": "已读取工具返回，关键项已核对，继续下一步。"},
    ]
    if int(g["id"].split("-")[1]) % 2 == 0:
        msgs.append({"role": "user", "content": "补充说明：本轮对话只做背景同步，不需要执行任何操作。"})
        msgs.append({"role": "assistant", "content": "收到背景说明，无新增操作，继续按计划推进。"})
    msgs.append({"role": "user", "content": f"Observation: {g['tool_short']}"})
    msgs.append({"role": "assistant", "content": "补充项已核对完毕，本轮结论可汇总。"})
    msgs.append({"role": "user", "content": g["recent_q"]})
    msgs.append({"role": "assistant", "content": g["recent_a"]})
    return msgs


def _check_and_annotate(g: dict, msgs: list[dict]) -> list[dict]:
    """构建期自检（任一失败抛 AssertionError 拒绝写盘）+ 事实点注记。"""
    full_text = "\n".join(m["content"] for m in msgs)
    tool_long = next(m["content"] for m in msgs if m["content"].startswith("Observation: 链路") or
                     ("Observation: " in m["content"] and g["mid_line"] in m["content"]))
    assert full_text.count(g["mid_line"]) == 1 and full_text.count(g["tail_line"]) == 1

    total_tokens = sum(estimate_tokens(m["content"]) for m in msgs)
    assert total_tokens > MAX_TOKENS, f"{g['id']} 总 token {total_tokens} 未超预算，压缩不会触发"

    out = []
    for f in g["facts"]:
        gold, loc = f["gold"], f["loc"]
        assert full_text.count(gold) == 1, f"{g['id']}/{f['key']} 金标出现 {full_text.count(gold)} 次"
        if loc == "head":
            idx = msgs[1]["content"].index(gold)
            assert idx <= 120, f"{g['id']}/{f['key']} head 偏移 {idx} 超界"
        elif loc == "mid":
            idx = tool_long.index(gold)
            assert 250 <= idx <= 420, f"{g['id']}/{f['key']} mid 偏移 {idx} 超界"
        elif loc == "tail":
            idx = tool_long.index(gold)
            assert idx >= 500, f"{g['id']}/{f['key']} tail 偏移 {idx} 落在现行截断窗内（缺陷无法暴露）"
            assert len(tool_long) - idx <= TAIL_WINDOW, \
                f"{g['id']}/{f['key']} tail 距末尾 {len(tool_long) - idx} 超出修复后尾部窗"
        elif loc == "recent":
            zone_msg = msgs[-2 + 1]  # 最后一条（assistant recent_a）
            assert gold in zone_msg["content"] and zone_msg in msgs[-KEEP_RECENT:]
        # 组内金标互不为子串
        for other in g["facts"]:
            if other is not f and other["gold"] in gold:
                raise AssertionError(f"{g['id']} 金标子串冲突: {other['gold']} ⊂ {gold}")
        out.append({**f, "message_index": msgs.index(zone_msg) if loc == "recent"
                    else (1 if loc == "head" else 3)})
    # 填充行触发词自检（抽查每组的 padding 组成行）
    for line in tool_long.split("\n"):
        if line in (g["mid_line"], g["tail_line"]) or "校验点" in line:
            continue
        assert not SALIENT_RE.search(line), f"{g['id']} 填充行含触发词: {line}"
    # decoy 数量如实消耗校验
    assert tool_long.count("校验点") == g["decoys"], f"{g['id']} decoy 行数不符"
    return out


def main() -> None:
    rows = []
    for g in GROUPS:
        tool_long = _build_tool_long(g)
        msgs = build_messages(g, tool_long)
        facts = _check_and_annotate(g, msgs)
        rows.append({
            "id": g["id"],
            "domain": g["domain"],
            "system": g["system"],
            "messages": msgs,
            "facts": facts,
        })
    # 跨组金标唯一性
    seen: dict[str, str] = {}
    for r in rows:
        for f in r["facts"]:
            if f["gold"] in seen and seen[f["gold"]] != r["id"]:
                raise AssertionError(f"跨组金标重复: {f['gold']}")
            seen[f["gold"]] = r["id"]
    OUT_PATH.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    n_facts = sum(len(r["facts"]) for r in rows)
    print(f"OK 写出 {OUT_PATH}：{len(rows)} 组 / {n_facts} 个事实点"
          f"（自检 {len(GROUPS)} 组全过：可问性/截断窗/近窗/金标唯一/填充无触发词/压缩必触发）")


if __name__ == "__main__":
    main()
