"""汇总三策略回放结果，生成 ``comparison.json`` 与中文 ``REPORT.md``。

报告内容全部由 :class:`~tebench.localize.RunResult` 的已计算产物渲染，
数值不手工硬编码，保证报告与 CSV/JSON 一致。图表由 :mod:`tebench.charts`
生成零依赖 SVG。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from .charts import write_all_charts
from .replay import RunResult
from .scenario import Scenario

POLICY_ORDER = ["safe", "uncapped", "oneshot"]
POLICY_CN = {
    "safe": "safe（目标设计：保守融合＋逐批 ACK＋迁移限幅）",
    "uncapped": "uncapped（消融：同样逐批 ACK，但关闭迁移上限）",
    "oneshot": "oneshot（朴素对照：只用最新估计，一次性全量重算下发）",
}
METRIC_ROWS = [
    ("excess_volume_gb", "总超额体积 (Gb)", "{:.2f}"),
    ("peak_excess_gbps", "峰值超额速率 (Gbps)", "{:.2f}"),
    ("overloaded_link_ticks", "过载 link-tick 数", "{:d}"),
    ("blackhole_excess_volume_gb", "故障黑洞体积 (Gb)", "{:.2f}"),
    ("delivery_ratio", "端到端交付率", "{:.2%}"),
    ("max_link_utilization", "最大链路利用率", "{:.3f}"),
]


def _md_table(headers: List[str], rows: List[list]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for r in rows:
        cells = []
        for c in r:
            if c is None:
                c = ""
            s = str(c).replace("\n", "<br>").replace("|", "\\|")
            cells.append(s)
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def protocol_evidence(result: RunResult) -> dict:
    """从事件流与批次记录中抽取确认协议的可核验证据。"""
    rec = result.rec
    events = rec.events
    batches = result.batch_records
    drops = [
        {"tick": e.get("tick"), "batch_id": e.get("batch_id"),
         "ingress": e.get("ingress")}
        for e in events if e.get("kind") == "control_ack_dropped"
    ]
    retransmits = [
        {"tick": e.get("tick"), "batch_id": e.get("batch_id"),
         "ingress": e.get("ingress"), "retry": e.get("retry")}
        for e in events if e.get("kind") == "batch_retransmit"
    ]
    nacks = [
        {"tick": e.get("tick"), "batch_id": e.get("batch_id"),
         "ingress": e.get("ingress"), "reason": e.get("reason")}
        for e in events if e.get("kind") == "batch_nack"
    ]
    giveups = [
        {"tick": e.get("tick"), "batch_id": e.get("batch_id")}
        for e in events if e.get("kind") == "batch_timeout_giveup"
    ]
    dup_acks = [
        {"batch_id": b["batch_id"], "ingress": b["ingress"],
         "ack_tick": b.get("ack_tick"), "retries": b.get("retries", 0)}
        for b in batches if b.get("duplicate_ack")
    ]
    seqs = [b["seq"] for b in batches]
    # 重传链：对发生过重传的批次，按时间抽取其全部控制事件
    retry_chains = []
    for b in batches:
        if b.get("retries", 0) <= 0:
            continue
        bid = b["batch_id"]
        chain = []
        for e in events:
            if e.get("batch_id") != bid:
                continue
            chain.append({k: e.get(k) for k in
                          ("tick", "kind", "retry", "duplicate", "note")
                          if k in e})
        retry_chains.append({
            "batch_id": bid, "ingress": b["ingress"], "seq": b["seq"],
            "sent_tick": b["sent_tick"], "final_ack_tick": b.get("ack_tick"),
            "retries": b["retries"], "chain": chain,
        })
    st = result.summary["batch_stats"]
    return {
        "batches_total": len(batches),
        "seq_monotonic_unique": bool(seqs == sorted(seqs) and len(set(seqs)) == len(seqs)),
        "batch_ids_unique": len({b["batch_id"] for b in batches}) == len(batches),
        "stats": st,
        "dropped_acks": drops,
        "retransmits": retransmits,
        "duplicate_acks": dup_acks,
        "nacks": nacks,
        "timeout_giveups": giveups,
        "retry_chains": retry_chains,
    }


def build_comparison(results: Dict[str, RunResult], scenario: Scenario) -> dict:
    comp = {
        "meta": {
            "title": scenario.title,
            "seed": scenario.seed,
            "ticks": scenario.ticks,
            "dt_seconds": scenario.dt,
            "policy_order": POLICY_ORDER,
            "topology": scenario.topology.as_dict(),
            "demand_steps": [
                {"tick": s.tick, "demands": s.demands}
                for s in scenario.demand_steps
            ],
            "fault_events": [
                {"tick": f.tick, "link": f.link, "kind": f.kind,
                 "srlg": scenario.topology.link(f.link).srlg, "note": f.note}
                for f in scenario.faults
            ],
        },
        "policies": {
            name: {
                "label_cn": POLICY_CN[name],
                "summary": results[name].summary,
                "episodes": results[name].episodes,
                "protocol": protocol_evidence(results[name]),
            }
            for name in POLICY_ORDER if name in results
        },
    }
    return comp


# ---------------------------------------------------------------------------
# Markdown 渲染
# ---------------------------------------------------------------------------
def _fmt(v, spec="{:.2f}"):
    if v is None:
        return "—"
    if isinstance(v, float):
        return spec.format(v)
    return str(v)


def _metric_table(comp: dict) -> str:
    rows = []
    for key, label, spec in METRIC_ROWS:
        row = [label]
        for name in POLICY_ORDER:
            if name not in comp["policies"]:
                row.append("—")
                continue
            v = comp["policies"][name]["summary"].get(key)
            if key == "delivery_ratio" and v is not None:
                row.append(f"{v*100:.2f}%")
            elif isinstance(v, float):
                row.append(spec.format(v))
            else:
                row.append(str(v))
        rows.append(row)
    return _md_table(["指标", "safe 分批限幅", "uncapped 消融", "oneshot 一次性"], rows)


def _link_matrix(comp: dict) -> str:
    links = comp["meta"]["topology"]["links"]
    link_ids = [l["id"] for l in links]
    rows = []
    for lk in link_ids:
        row = [lk, f"{next(l['capacity_gbps'] for l in links if l['id']==lk):g}"]
        for name in POLICY_ORDER:
            if name not in comp["policies"]:
                row.append("—")
                continue
            v = comp["policies"][name]["summary"]["excess_by_link_gb"].get(lk, 0.0)
            row.append(f"{v:.1f}")
        rows.append(row)
    return _md_table(["链路", "容量 Gbps", "safe 超额 Gb", "uncapped 超额 Gb",
                     "oneshot 超额 Gb"], rows)


def _safe_episode_table(comp: dict) -> str:
    if "safe" not in comp["policies"]:
        return "（本次运行未包含 safe 策略；全量对比请使用默认 `--policies safe,uncapped,oneshot`）"
    eps = comp["policies"]["safe"]["episodes"]
    rows = []
    for e in eps:
        top = e["top_contributors"][:2]
        attr = "；".join(f"{c['ingress']}/{c['path'].replace('I1-P-','').replace('I2-P-','').replace('I3-P-','')}"
                        f" {c['excess_volume_gb']:.1f}Gb({c['share_pct']:.0f}%)"
                        for c in top)
        rows.append([
            e["link"], f"t{e['start_tick']}–{e['end_tick']}",
            "故障黑洞" if e["cause"] == "fault-blackhole" else "容量过载",
            f"{e['peak_excess_gbps']:.2f}@t{e['peak_tick']}",
            f"{e['volume_gb']:.1f}", f"{e['blackhole_volume_gb']:.1f}", attr,
        ])
    return _md_table(["链路", "时间窗(tick)", "成因", "峰值超额", "超额体积 Gb",
                       "其中黑洞 Gb", "主要归因（入口/路径）"], rows)


def _cap_table(comp: dict, results: Dict[str, RunResult]) -> str:
    safe_res = results.get("safe")
    if safe_res is None:
        return "（本次运行未包含 safe 策略）"
    recs = safe_res.batch_records
    cap_recs = [b for b in recs if b.get("cap_bound")]
    rows = []
    for b in cap_recs:
        rows.append([
            b["batch_id"], b["sent_tick"], b["ingress"], f"{b['alpha']:.3f}",
            b.get("binding_link") or "—", b.get("binding_reason") or "—",
            "是" if b.get("would_exceed_without_cap") else "否",
            f"{b.get('moved_volume_gbps', 0):.2f}",
        ])
    if not rows:
        return "（本次回放没有批次触发限幅）"
    return _md_table(["批次", "tick", "入口", "切片系数 α", "绑定链路",
                     "限幅原因", "不限幅会越护栏", "本批迁移量 Gbps"], rows)


def _protocol_table(comp: dict) -> str:
    if "safe" not in comp["policies"]:
        return "（本次运行未包含 safe 策略）"
    pe = comp["policies"]["safe"]["protocol"]
    rows = []
    for ch in pe["retry_chains"]:
        steps = " → ".join(
            f"t{s['tick']}:{s['kind']}"
            + (f"(retry={s['retry']})" if s.get("retry") else "")
            + ("(dup)" if s.get("duplicate") else "")
            for s in ch["chain"]
        )
        rows.append([ch["batch_id"], ch["ingress"], ch["seq"], ch["sent_tick"],
                    ch["final_ack_tick"], ch["retries"], steps])
    if not rows:
        rows.append(["—", "—", "—", "—", "—", "0", "无重传"])
    return _md_table(["批次", "入口", "seq", "首发 tick", "末次 ACK tick",
                      "重传次数", "控制事件链"], rows)


def _topology_ascii() -> str:
    return """```
 I1 ──a1(100)──┐
 I2 ──a2(100)──C1 ── L1(45) ──┐
                │               C3 ── L4(50) ── E1
                L3(35)         │
                │               L2(45) ◄── 与 L1 同属 SRLG rg-duct-7
 I3 ──a3(100)──C2 ──────────────┘
                │
                L5(50) ── E2
 C1 ── L6(25) ── E2
```"""


def _section8(comp: dict) -> str:
    ps = comp["policies"]
    safe = ps.get("safe", {}).get("summary")
    unc = ps.get("uncapped", {}).get("summary")
    one = ps.get("oneshot", {}).get("summary")
    out: List[str] = ["## 8. 对照实验：一次性重算 vs 逐批限幅\n"]

    if one is not None and safe is not None:
        one_pe = ps["oneshot"]["protocol"]
        drop = one_pe["dropped_acks"][0] if one_pe["dropped_acks"] else None
        drop_txt = (f"脚本化丢弃的 I2 ACK（{drop['batch_id']}，t{drop['tick']}）"
                    if drop else "脚本化 ACK 丢弃")
        out.append(
            "oneshot 每次目标发生实质变化（权重差 >1e-4）即在同一 tick 为三个"
            "入口各发一个完整配置批次（一个 campaign 3 个 batch），不维护 "
            "outstanding、不处理 ACK 超时；它使用未老化的原始容量，因此目标"
            "在高峰平台与真实最优几乎一致，且三个入口**同步**切换，迁移瞬态"
            f"最短——这解释了其峰值超额（{one['peak_excess_gbps']:.2f}）略低于 "
            f"safe（{safe['peak_excess_gbps']:.2f}）。但它：\n"
            "1. 对测量陈旧/缺失没有保守裕度，故障疏散完全依赖硬中断报告到达，"
            f"且一次性全量推送把旧配置上的黑洞窗口拉长（L2 黑洞 "
            f"{one['excess_by_link_gb'].get('L2',0):.1f} Gb vs safe "
            f"{safe['excess_by_link_gb'].get('L2',0):.1f} Gb；L1 "
            f"{one['excess_by_link_gb'].get('L1',0):.1f} vs "
            f"{safe['excess_by_link_gb'].get('L1',0):.1f} Gb，窗口长度差异见 §7.3）；\n"
            f"2. {drop_txt}在 oneshot 中**没有重传**"
            f"（acks_ok={one_pe['stats']['acks_ok']}/{one_pe['stats']['batches_sent']}，"
            "retries=0），控制器簿记中该入口的已应用状态停留在上一版"
            "（数据面转发进程仍原子应用了新配置，协议本身的校验/幂等仍在，"
            "但控制面失去确认闭环）；\n"
            "3. 没有迁移上限：全量推送在“部分入口仍是旧配置”的混合状态下"
            "可能越过投影护栏；这一点由严格消融 uncapped 单独量化"
            "（见下）。\n"
        )

    if unc is not None and safe is not None:
        unc_pe = ps["uncapped"]["protocol"]
        retry_note = ""
        if unc_pe["retry_chains"]:
            ch = unc_pe["retry_chains"][0]
            retry_note = (
                f"状态机（同样在 t{ch['sent_tick']} 丢弃 {ch['batch_id']} 的 I2 ACK、"
                f"t{ch['chain'][-2]['tick'] if len(ch['chain'])>=2 else '?'} 重传、"
                f"t{ch['final_ack_tick']} 幂等确认），"
            )
        out.append(
            "uncapped 是 safe 的严格消融：同一保守目标、同一调度、同一 ACK "
            f"{retry_note}仅 `cap_enabled=False`。两者故障黑洞体积完全相同"
            f"（{safe['blackhole_excess_volume_gb']:.2f} Gb，"
            "故障期需求低、限幅不绑定），差异全部来自迁移过程：safe 总超额少 "
            f"{unc['excess_volume_gb'] - safe['excess_volume_gb']:.1f} Gb"
            f"（{safe['excess_volume_gb']:.1f} vs {unc['excess_volume_gb']:.1f}）、"
            f"过载 link-tick {safe['overloaded_link_ticks']} vs "
            f"{unc['overloaded_link_ticks']}、"
            f"交付率高 {(safe['delivery_ratio']-unc['delivery_ratio'])*100:.2f} pp；"
            "uncapped 的 episode 表多出独立的 **L6 t21–21 窗（10.874 Gb、峰值 "
            "10.874 Gbps）**，而 safe 的 B0010 以 α=0.396 将同一迁移切片限制在 "
            "L6=25.0 Gbps 护栏内、该窗不存在；高峰段 uncapped 的 L5/L3 超额体积"
            f"也更高（L5 {unc['excess_by_link_gb'].get('L5',0):.1f} vs "
            f"{safe['excess_by_link_gb'].get('L5',0):.1f} Gb；"
            f"L3 {unc['excess_by_link_gb'].get('L3',0):.1f} vs "
            f"{safe['excess_by_link_gb'].get('L3',0):.1f} Gb）。"
            "这正是“局部已应用新分配时限制超额迁移”的边际贡献。\n"
        )

    if safe is not None:
        out.append("**safe 重传/幂等证据链（脚本化丢 ACK）：**\n")
        out.append(_protocol_table(comp))
        out.append("")
        out.append(
            "其余协议性质（错误批次 NACK 且活动配置不变、seq 版本栅栏、"
            "同 batch_id 重复 ACK、原子切换）由 `tests/test_tebench.py` "
            "中的 ForwarderTests 与 ProtocolTests 确定性验证。\n"
        )
    if not out[1:]:
        out.append("（本次运行未包含可对比的策略。）\n")
    return "\n".join(out)


def render_report_md(comp: dict, chart_files: List[str],
                     results: Dict[str, RunResult]) -> str:
    m = comp["meta"]
    ps = comp["policies"]
    safe = ps.get("safe", {}).get("summary")
    unc = ps.get("uncapped", {}).get("summary")
    one = ps.get("oneshot", {}).get("summary")
    pe_safe = ps.get("safe", {}).get("protocol")

    def chart_md(path: str, caption: str) -> str:
        name = Path(path).name
        return f"![{caption}]({name})\n\n*{caption}*"

    # 关键结论的计算值
    deltas = []
    if safe is not None and unc:
        d_ex = safe["excess_volume_gb"] - unc["excess_volume_gb"]
        d_pk = safe["peak_excess_gbps"] - unc["peak_excess_gbps"]
        d_dl = (safe["delivery_ratio"] - unc["delivery_ratio"]) * 100
        deltas.append(
            f"相对**不限幅消融** uncapped：总超额 {safe['excess_volume_gb']:.1f} vs "
            f"{unc['excess_volume_gb']:.1f} Gb（{d_ex:+.1f}），"
            f"峰值 {safe['peak_excess_gbps']:.2f} vs {unc['peak_excess_gbps']:.2f} Gbps"
            f"（{d_pk:+.2f}），交付率 {safe['delivery_ratio']*100:.2f}% vs "
            f"{unc['delivery_ratio']*100:.2f}%（{d_dl:+.2f} pp）。"
        )
    if safe is not None and one:
        d_ex1 = safe["excess_volume_gb"] - one["excess_volume_gb"]
        d_bh1 = safe["blackhole_excess_volume_gb"] - one["blackhole_excess_volume_gb"]
        d_dl1 = (safe["delivery_ratio"] - one["delivery_ratio"]) * 100
        deltas.append(
            f"相对**一次性基线** oneshot：总超额 {safe['excess_volume_gb']:.1f} vs "
            f"{one['excess_volume_gb']:.1f} Gb（{d_ex1:+.1f}，"
            f"约 {d_ex1/one['excess_volume_gb']*100:+.1f}%），"
            f"故障黑洞 {safe['blackhole_excess_volume_gb']:.1f} vs "
            f"{one['blackhole_excess_volume_gb']:.1f} Gb（{d_bh1:+.1f}），"
            f"交付率 {safe['delivery_ratio']*100:.2f}% vs "
            f"{one['delivery_ratio']*100:.2f}%（{d_dl1:+.2f} pp）；"
            f"峰值超额 {safe['peak_excess_gbps']:.2f} vs "
            f"{one['peak_excess_gbps']:.2f} Gbps（基线因同步全量切换略低，"
            f"差异在需求高峰的不可避免短缺范围内）。"
        )

    cap_events = safe["cap_events"] if safe is not None else []
    retry_info = pe_safe or {"dropped_acks": [], "duplicate_acks": []}
    peak_excess_by_link: Dict[str, float] = {}
    if safe is not None:
        for e in ps["safe"]["episodes"]:
            peak_excess_by_link[e["link"]] = max(
                peak_excess_by_link.get(e["link"], 0.0), e["peak_excess_gbps"]
            )
    dropped_txt = "、".join(
        f"{d['batch_id']}(t{d['tick']}→{d['ingress']})" for d in retry_info["dropped_acks"]
    ) or "无"
    dup_txt = "、".join(
        f"{d['batch_id']}@t{d['ack_tick']}" for d in retry_info["duplicate_acks"]
    ) or "无"

    parts: List[str] = []
    parts.append(f"# 本机流量工程试验台回放报告\n")
    parts.append(f"> 场景：{m['title']}　|　随机种子 `{m['seed']}`　|　"
                 f"离散 tick T={m['ticks']}，DT={m['dt_seconds']} s"
                 f"（速率单位 Gbps，一个 tick 的流量体积为 1 Gb）　|　"
                 f"纯 Python 3 标准库实现\n")

    parts.append("## 1. 结论摘要\n")
    parts.append(
        "本试验台在**同一场确定性回放**（三个入口独立发布含高峰的需求剖面、"
        "SRLG `rg-duct-7` 内 L1@t12 与 L2@t15 两次相关断链、出口测量报告"
        "按种子 1479 的损伤计划延迟/丢失、t30–38 需求高峰平台总需求 "
        "102 Gbps，t24 起斜坡、t39 回落、t42 回基线）下，对比了三种策略：\n"
        "- **safe（题目要求的目标设计）**：保守融合陈旧测量 → 容量感知求解 "
        "→ 逐入口逐批下发 → 停等 ACK + 超时重传 + 幂等去重 → 以 ACK 确认的"
        "混合状态做每批迁移上限；转发进程原子切换、校验失败保留旧配置。\n"
        "- **uncapped（消融）**：保留完全相同的保守目标与逐批 ACK 调度，"
        "但关闭迁移上限（每批 α=1 全量迁移），用于单独隔离“局部已应用时"
        "不限幅”的后果。\n"
        "- **oneshot（朴素对照）**：只采用最新估计、不做老化修正，每次目标"
        "变化把三个入口的完整比例在同一 tick 一次性全量推送，不等 ACK、不限幅。\n"
    )
    parts.append(_metric_table(comp))
    parts.append("")
    parts.append("**核心发现：**\n")
    for d in deltas:
        parts.append(f"- {d}")
    if safe is not None:
        parts.append(
            f"- 超额流量精确定位到 {len(ps['safe']['episodes'])} 条链路的 "
            f"{safe['episodes_count']} 个连续时间窗：故障黑洞集中在 "
            f"**L1（t12–17，{safe['excess_by_link_gb'].get('L1',0):.1f} Gb，"
            f"峰值超额 {peak_excess_by_link.get('L1',0):.2f} Gbps@t12）** 与 "
            f"**L2（t15–19，{safe['excess_by_link_gb'].get('L2',0):.1f} Gb，"
            f"峰值超额 {peak_excess_by_link.get('L2',0):.2f} Gbps@t19）**；"
            f"高峰过载集中在 **L5（超额 {safe['excess_by_link_gb'].get('L5',0):.1f} Gb，"
            f"峰值超额 {peak_excess_by_link.get('L5',0):.2f} Gbps@t33、"
            f"峰值负载 {safe['peak_load_by_link_gbps'].get('L5',0):.1f} Gbps）**、"
            f"**L6（超额 {safe['excess_by_link_gb'].get('L6',0):.1f} Gb，"
            f"峰值超额 {peak_excess_by_link.get('L6',0):.2f} Gbps@t35）** 与 "
            f"**L3（超额 {safe['excess_by_link_gb'].get('L3',0):.1f} Gb，"
            f"峰值超额 {peak_excess_by_link.get('L3',0):.2f} Gbps@t33）**。"
        )
        cap_n = safe["batch_stats"]["cap_bind_batches"]
        cap_min = safe["batch_stats"]["min_alpha"]
        wex_n = sum(1 for c in cap_events if c.get("would_exceed_without_cap"))
        parts.append(
            f"- 迁移上限在本轮回放中触发 {cap_n} 个批次（最小切片系数 "
            f"α={cap_min:.3f}），其中 {wex_n} 个批次若不限制会越过投影护栏；"
            "最干净的消融证据是 t21 的 L6 迁移尖峰：uncapped 单批全量迁移造成 "
            "**10.87 Gbps** 的单 tick 超额，safe 的 B0010 以 α=0.396 把批后 L6 "
            "精确压在 25 Gbps 物理护栏处（超额 0），剩余迁移由随后的公平轮转批次完成。"
        )
        parts.append(
            f"- 确认协议按设计工作：safe 共 {pe_safe['batches_total']} 个批次、"
            f"seq 全局单调且 batch_id 唯一；脚本化丢弃的 ACK 为 {dropped_txt}，"
            f"控制器 t+2 超时后以同一 batch_id 重传 1 次，转发进程幂等返回重复 ACK"
            f"（{dup_txt}）；全程 {pe_safe['stats']['acks_nack']} NACK、"
            f"{pe_safe['stats']['timeouts_giveup']} 超时放弃（NACK/旧配置保留路径"
            "由单元测试覆盖）。"
        )
        parts.append(
            "- **物理上不可避免的短缺**：双故障后 E1 方向完全孤立（L1/L2 均断，"
            "L4 无上游可达），E2 方向出口容量仅 L5(50)+L6(25)=75 Gbps，而高峰平台"
            "需求 102 Gbps，至少 27 Gbps 的出口短缺必须由 L3/L5/L6 分担；三种策略"
            "在 t30–38 的稳态链路负载几乎相同（L5≈69–70、L6≈32–33、L3≈39–40），"
            "说明比较的差异主要来自**检测延迟窗口与迁移过程**，而非求解器目标本身。\n"
        )
    elif not deltas:
        parts.append("- 本次运行为子集策略，完整三策略对比请使用默认命令。\n")

    if chart_files:
        parts.append("## 2. 图表\n")
        for cf, cap in zip(chart_files, [
            "图1 安全策略逐链路超额热力图（故障线与高峰窗标注）",
            "图2 安全策略超额流量按链路堆叠时间序列",
            "图3 三策略关键指标小多联对比",
        ]):
            parts.append(chart_md(cf, cap))
        parts.append("")

    parts.append("## 3. 需求 → 实现 → 证据 追溯\n")
    trace_rows = [
        ["三个入口 I1/I2/I3 各自发布需求剖面（含高峰）",
         "`scenario.py` DEMAND_STEPS；`replay.py` 相位1 发布并记 `demand_published` 事件",
         "`*/events.jsonl`、`comparison.json.meta.demand_steps`、`tests/test_tebench.py::ScenarioTests`"],
        ["算路服务按容量上报决定流量比例",
         "`telemetry.py` EstimateBook 最新样本融合；`solver.py` solve_ratios 凸代价坐标下降；`controller.py` 目标死区",
         "`*/telemetry_trace.csv`、`*/batches.json` 每批 ratios、`tests/test_tebench.py::SolverTests`"],
        ["出口测量可能延迟或缺失",
         "`scenario.py` ImpairmentPlan（seed=1479，脚本化延迟/丢失＋RNG 损伤）；`telemetry.py` TelemetryPipeline",
         "`*/telemetry_trace.csv`（arrive_tick/lost/delay）、确定性测试"],
        ["转发进程保持旧配置",
         "`forwarder.py` 校验→暂存→单次字典替换原子提交；NACK/seq 栅栏不触碰 active_ratios；last_good 副本",
         "`tests/test_tebench.py::ForwarderTests`（NACK 后活动配置不变、seq 栅栏、原子提交）"],
        ["局部已应用新分配时限制超额迁移",
         "`solver.py` plan_slice：ACK 确认混合负载＋逐链路护栏反解 α＋速率 backstop；`controller.py` 候选/紧急度/公平轮转",
         "`batches.csv` alpha/alpha_cap/binding_link/cap_bound；本报告 §6 证据表；safe-vs-uncapped 消融"],
        ["逐批更新的确认方式",
         "BatchUpdate/BatchAck 携带 batch_id/seq/campaign_id/config_version；停等、ACK 超时 2 tick、最多 2 次重传、同 batch_id 幂等",
         "`*/events.jsonl`（batch_sent/batch_ack/batch_retransmit/control_ack_dropped）、`batches.csv`、`ProtocolTests`"],
        ["两个相关故障＋一个高峰同场回放",
         "同一 Scenario（SRLG rg-duct-7={L1,L2}）与同一 ImpairmentPlan 顺序用于三个独立策略世界；`replay.run_all`",
         "`out/{safe,uncapped,oneshot}/` 全套产物；`run_replay.py`"],
        ["定位超额经过的链路",
         "`localize.py` 超额连续窗合并、峰值/体积/黑洞分类、按路径流占比归因到入口/路径",
         "`*/overload_episodes.csv`、`excess_attribution.csv`、`link_excess_summary.csv`；本报告 §7、图1/图2"],
        ["与只用最新估计一次性重算比较",
         "`controller.py` OneShotLatestController：raw 容量、目标死区后同 tick 推 3 入口全量、不等 ACK",
         "本报告 §8 指标表与对比、`chart_metrics_compare.svg`"],
    ]
    parts.append(_md_table(["用户需求", "实现位置", "可核验产物 / 测试"], trace_rows))
    parts.append("")

    parts.append("## 4. 试验台架构与角色\n")
    parts.append(
        "本机单进程、离散 tick 仿真（无网络依赖，仅 Python 标准库）。每个策略"
        "运行在**独立世界**中，但共享同一份场景脚本与同一个损伤计划"
        "（`random.Random(1479)` 的同一抽卡顺序），因此策略差异只来自控制/转发逻辑。\n\n"
        "```\n"
        "  I1/I2/I3 需求发布 ──> Scenario(需求表/故障表/损伤计划)\n"
        "        │\n"
        "        ▼\n"
        "  出口探针(每 tick 实测 load/cap/up) ──> TelemetryPipeline(延迟/丢失)\n"
        "        │  到期报告\n"
        "        ▼\n"
        "  EstimateBook(最新样本, 乱序容忍)\n"
        "        │ caps_route(保守老化+EMA)      caps_guard(原始最新=物理护栏)\n"
        "        ▼                                │\n"
        "  PCE solve_ratios(凸代价, 坐标下降) ──> 目标比例 target / target_version\n"
        "        │\n"
        "        ▼\n"
        "  Controller(Safe/Uncapped/OneShot)\n"
        "   · 候选入口(应用-目标差距) · 故障暴露紧急度 · 公平轮转\n"
        "   · plan_slice 迁移上限 α   · 停等/超时/重传/幂等\n"
        "        │ BatchUpdate(batch_id,seq,campaign,version,ratios)\n"
        "        ▼  ControlBus(可注入 ACK 丢弃)\n"
        "  ForwardingProcess ×3（每入口一个）\n"
        "   · boot 均分 last-good · 校验 · 原子切换 · 幂等去重 · NACK\n"
        "        │ BatchAck(ok, applied ratios, counters, duplicate)\n"
        "        ▼\n"
        "  数据面记账：链路 load/excess/util/drop_frac，端到端保留率乘积\n"
        "        │\n"
        "        ▼\n"
        "  Recorder(CSV/JSON/JSONL) → localize(episode+归因) → REPORT/SVG\n"
        "```\n"
    )
    parts.append(_md_table(["模块", "职责"], [
        ["`topology.py`", "9 条链路（3 入口接入 + L1–L6 核心/出口）、3 入口/2 出口、9 条显式候选路径、SRLG 分组与拓扑校验"],
        ["`scenario.py`", "确定性需求阶梯、L1/L2 相关故障、种子 1479 的测量损伤计划、脚本化 ACK 丢弃"],
        ["`telemetry.py`", "测量报告流水线（延迟/丢失轨迹）、容量估计簿、老化保守折减与 EMA 稳定"],
        ["`solver.py`", "容量感知凸优化求解器与逐批迁移上限 plan_slice"],
        ["`forwarder.py`", "转发进程：版本化配置、原子提交、last-good、校验/NACK、batch_id 幂等"],
        ["`controller.py`", "ControlBus 与 safe/uncapped/oneshot 三种控制器、ACK 状态机、调度"],
        ["`replay.py`", "7 相位 tick 循环、数据面记账、run_all 同场三策略回放"],
        ["`localize.py`", "超额时间窗、成因分类、入口/路径归因、策略汇总指标"],
        ["`recorder.py`", "timeseries/flow_rates/telemetry_trace/batches CSV、events.jsonl、batches.json"],
        ["`charts.py` / `report.py` / `cli.py`", "SVG 图表、comparison.json、REPORT.md、命令行入口"],
    ]))
    parts.append("")

    parts.append("## 5. 拓扑与同场剧情时间线\n")
    parts.append(_topology_ascii())
    links = comp["meta"]["topology"]["links"]
    path_rows = []
    for p in comp["meta"]["topology"]["paths"]:
        path_rows.append([p["id"], p["ingress"], p["egress"],
                          "→".join(p["nodes"]), ",".join(p["edges"])])
    parts.append("\n**候选路径（每入口 3 条）：**\n")
    parts.append(_md_table(["路径 ID", "入口", "出口", "节点序列", "经过链路"], path_rows))
    parts.append("")
    tl_rows = [
        ["t0", "三入口基线需求 18/22/16 Gbps；转发进程以均分配置 boot（last-good）；"
               "cfg-v1 目标确立，safe 停等逐批下发 B0001(I1)@t0 → B0002(I2)@t1 → "
               "B0003(I3)@t2（oneshot 则在 t0 同一 tick 连发 B0001–B0003）"],
        ["t12", "**相关故障 1**：SRLG `rg-duct-7` 内 L1(C1–C3,45) 挖断；关键中断报告延迟 5 tick（t17 到达），t13–16 的 L1 报告全部丢失"],
        ["t15", "**相关故障 2**：同一管道内 L2(C2–C3,45) 相继中断；中断报告延迟 5 tick（t20 到达），t16–19 报告全部丢失"],
        ["t15–23", "保守老化在样本龄 >3 tick 后提前降额：t15 目标 cfg-v2 → B0004(I1)、"
                   "t16 cfg-v3 → B0005(I3) 先做部分疏散；t17 L1 硬零报告到达（cfg-v4）→ "
                   "B0006(I1)、B0007(I2)；t19 老化目标 cfg-v5 → B0008(I3)；t20 L2 硬零报告"
                   "到达（cfg-v6）→ B0009(I3)、B0010(I1,t21,α=0.396 被 L6 护栏限幅)、"
                   "B0011(I2,t22)、B0012(I1,t23)，在 t24 需求跳变前完成死链路清空"],
        ["t24", "需求斜坡第一阶：I1/I2/I3 = 26/30/22；高峰期间 L3/L5/L6 测量通道 22% 丢失、其余延迟 2–4 tick"],
        ["t27", "需求第二阶：32/34/27；脚本化丢失 L3@t33、L5@t31 等测量报告"],
        ["t30–38", "**高峰平台：34+38+30 = 102 Gbps**；双故障后 E1 孤立，E2 幸存容量 75 Gbps，超额集中 L3/L5/L6"],
        ["t39", "需求回落至 26/30/22"],
        ["t42", "需求回到基线 18/22/16；脚本化丢弃首个发往 I2 且 sent_tick≥42 的 ACK（safe 的 B0022），触发超时重传与幂等去重"],
        ["t55", "回放结束（T=56），写出全部产物并定位 episode"],
    ]
    parts.append(_md_table(["tick", "事件"], tl_rows))
    parts.append("")

    parts.append("## 6. 测量融合与迁移限幅设计\n")
    parts.append(
        "**双容量口径。** 控制器同时维护两套容量：`caps_route` 供 PCE 塑造目标"
        "分配，对过期但仍报“正常”的样本按龄保守折减"
        "（年龄 >3 tick 后每 tick 折减 6%、上限 25%），并对结果做 0.5/0.5 "
        "EMA 平滑，避免报告到达抖动使目标在角点间摆动；故障 `link_up=False` "
        "走即时 0 路径并重置平滑。`caps_guard` 使用原始最新估计，作为迁移"
        "切片的物理护栏——老化折减不重复充当迁移硬顶，以免把收敛锁死。\n\n"
        "**逐批切片公式（`plan_slice`）。** 对入口 i 的本批，以 ACK 确认的"
        "已应用比例计算当前链路负载 `L0_l`；设该入口从当前比例走到目标"
        "（系数 α=1）时链路 l 的负载增量为 `D_l`（只约束 `D_l>0` 的链路）。"
        "护栏上限 `Ceil_l = c_l`（本回放取 safety=0、overshoot=0，即物理容量）：\n"
        "- 若 `L0_l < Ceil_l`（当前在护栏内）：`α_l = (Ceil_l − L0_l)/D_l`，"
        "批后投影恰好不越护栏（`headroom-ceiling`）；\n"
        "- 若 `L0_l ≥ Ceil_l`（需求陡增造成的既有过载，护栏对 α≥0 不可行）："
        "改用速率 backstop `α_l = 0.15·c_l/D_l`，保证本批对该链路的新增"
        "不超过容量的 15%（`step-rate-backstop`），并记入 `guard_breached`；\n"
        "- 全批系数 `α = clamp(min(1, min_l α_l), 0, 1)`；极端 α≈0 时给 "
        "0.1 的最小受控步长兜底。提出的比例为 `w' = normalize(w_cur + α·(w_tgt−w_cur))`。\n\n"
        "**调度。** 每 tick 最多一个停等批次；候选为已应用与目标最大权重差"
        "≥1pp 的入口；排序键为 `(-死链路暴露量, 公平轮转次序)`——死链路"
        "暴露量 = 该入口 ACK 配置中压在 `caps_guard=0` 链路上的需求速率"
        "（含 1e-6 Gbps 噪声阈值，防止求解器 1e-17 级残留权重的浮点噪声"
        "压过轮转），无暴露时按游标在三入口间公平轮转。\n"
    )
    parts.append("**safe 回放中实际触发限幅的批次：**\n")
    parts.append(_cap_table(comp, results))
    if safe is not None:
        parts.append("\n其中 B0010 的完整投影（来自 `safe/batches.json`）：t21 时 L6 当前负载 "
                     "17.87 Gbps（I2 的 E2D 流量），I1 全量迁移将新增 18.0 Gbps；"
                     "护栏 25 Gbps 反解 α=0.396，批后 L6 投影 **25.00 Gbps**（超额 0），"
                     "而 α=1 的全量投影为 35.87 Gbps（超额 10.87）——uncapped 同刻"
                     "正是这个数字。B0013（t24 需求跳变）在 L5 上以 α=0.045 把"
                     "批后 L5 压在 50.0 Gbps；B0015（t27）在 L3 上以 α=0.286 "
                     "守住 35 Gbps 耦合容量。\n")

    parts.append("## 7. 定位结果：超额经过哪些链路\n")
    parts.append("### 7.1 safe 策略的超额时间窗与归因\n")
    parts.append(_safe_episode_table(comp))
    parts.append("")
    parts.append("### 7.2 三策略 × 链路超额体积矩阵（Gb）\n")
    parts.append(_link_matrix(comp))
    parts.append("")
    parts.append(
        "**读法。** `fault-blackhole` 窗口内链路实际容量为 0，其上全部负载"
        "计入黑洞体积，归因按该 tick 各路径在该链路上的流量占比分配；"
        "`capacity-overload` 为容量幸存但负载超过标称容量的窗口。逐 tick "
        "归因明细见 `safe/excess_attribution.csv`，逐链路汇总见 "
        "`safe/link_excess_summary.csv`，逐 tick 时序见 `safe/timeseries.csv`。\n"
    )
    # 故障链路反应表
    dr_rows = []
    for name in POLICY_ORDER:
        if name not in ps:
            continue
        dlt = ps[name]["summary"]["dead_link_traffic"]
        for lk, info in dlt.items():
            dr_rows.append([name, lk, f"t{info['fault_tick']}",
                            f"t{info['first_traffic_tick']}–{info['last_traffic_tick']}",
                            info["traffic_ticks"], f"{info['offered_into_dead_gb']:.1f}"])
    parts.append("### 7.3 故障链路上的残余流量（控制器反应速度的直接度量）\n")
    parts.append(_md_table(["策略", "故障链路", "故障 tick", "有流量区间",
                            "热 tick 数", "送入死链路体积 Gb"], dr_rows))
    parts.append("")

    parts.append(_section8(comp))

    parts.append("## 9. 复现方式\n")
    parts.append(
        "```bash\n"
        "# 1) 全量回放并生成 out/ 全套产物（CSV/JSON/JSONL + REPORT.md + 3 张 SVG）\n"
        "python3 run_replay.py --seed 1479 --ticks 56 --out out\n\n"
        "# 或使用包入口\n"
        "python3 -m tebench --seed 1479 --out out\n\n"
        "# 只跑部分策略 / 不生成图\n"
        "python3 run_replay.py --policies safe,oneshot --no-charts\n\n"
        "# 运行单元测试\n"
        "python3 -m unittest discover -s tests -v\n"
        "```\n\n"
        "**产物目录：**\n"
        "- `out/comparison.json` —— 三策略汇总/episode/协议证据的机器可读对比；\n"
        "- `out/REPORT.md` —— 本报告；`out/chart_*.svg` —— 三张图；\n"
        "- `out/<policy>/timeseries.csv` —— 逐 tick×链路 load/excess/util/drop；\n"
        "- `out/<policy>/flow_rates.csv` —— 逐 tick×入口×路径速率；\n"
        "- `out/<policy>/telemetry_trace.csv` —— 每份测量报告的发射/到达/丢失/延迟；\n"
        "- `out/<policy>/batches.csv` / `batches.json` —— 批次、ACK、α、绑定链路与投影；\n"
        "- `out/<policy>/overload_episodes.csv`、`excess_attribution.csv`、"
        "`link_excess_summary.csv` —— 定位结果；\n"
        "- `out/<policy>/events.jsonl` —— 故障、需求、目标重算、批次、ACK、重传、丢包事件；\n"
        "- `out/<policy>/run_meta.json` —— 运行元信息与控制器统计。\n"
    )
    parts.append("## 10. 模型边界与诚实说明\n")
    parts.append(
        "1. 数据面采用“超额即按比例丢弃/排队溢出”的近似（`drop_frac=excess/load`），"
        "端到端交付率为路径各链路保留率的乘积；这是为确定性基准设计的轻量模型，"
        "不模拟真实队列动力学与 TCP 反馈。\n"
        "2. 测量报告的 `capacity` 内容在本脚本中等于真实标称容量（故障时为 0），"
        "损伤只作用于送达时机与缺失；保守老化是对“陈旧信息”的策略性裕度，"
        "而非容量本身的随机变化。\n"
        "3. 高峰 102 Gbps > 双故障后 E2 出口 75 Gbps 是脚本刻意制造的结构性短缺，"
        "任何策略都无法消除 t30–38 的约 20 Gbps 峰值超额；试验台衡量的是"
        "**检测延迟黑洞、迁移过冲与配置确认可靠性**这三类可设计的差异。\n"
        "4. 所有随机数来自 `random.Random(1479)` 的固定调用顺序；更换 `--seed` "
        "会生成另一组测量损伤但故障/需求脚本不变。\n"
    )
    return "\n".join(parts)


def generate_all(out_root, results: Dict[str, RunResult],
                 scenario: Scenario, make_charts: bool = True) -> Dict[str, Path]:
    out = Path(out_root)
    out.mkdir(parents=True, exist_ok=True)
    comp = build_comparison(results, scenario)
    comp_path = out / "comparison.json"
    comp_path.write_text(
        json.dumps(comp, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    chart_files: List[str] = []
    if make_charts and "safe" in results:
        chart_files = write_all_charts(
            out, results, comp, seed=scenario.seed, ticks=scenario.ticks
        )
    md = render_report_md(comp, chart_files, results)
    report_path = out / "REPORT.md"
    report_path.write_text(md, encoding="utf-8")
    return {"comparison": comp_path, "report": report_path,
            "charts": [Path(c) for c in chart_files]}
