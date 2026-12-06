"""超额链路定位与对比指标。

定位输出三层信息：
1. ``episodes``：每条链路上超额速率超过阈值的连续时间窗（允许 1 tick
   间隔合并），含起止 tick、峰值超额、累计超额体积；
2. 每个时间窗内按各路径在该链路上的负载占比，把超额归因到具体入口/
   路径（``top_contributors``）；
3. ``summary``：策略级对比指标（总超额体积、峰值、过载 link-tick 数、
   故障黑洞体积、端到端交付率、批处理/限幅/重传统计、故障链路反应）。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .recorder import _write_csv
from .scenario import Scenario

EXCESS_EPS = 0.01  # Gbps，小于此值视为数值噪声


@dataclass
class RunResult:
    policy: str
    rec: object
    batch_records: List[dict]
    episodes: List[dict]
    summary: dict
    service_rows: List[dict]
    controller: object = None


def _link_path_rates(flow_rows: List[dict], topo) -> Dict[int, Dict[str, float]]:
    """tick -> path_id -> rate。"""
    out: Dict[int, Dict[str, float]] = defaultdict(dict)
    for r in flow_rows:
        out[r["tick"]][r["path"]] = r["rate"]
    return out


def localize_episodes(
    timeseries: List[dict],
    flow_rows: List[dict],
    scenario: Scenario,
    eps: float = EXCESS_EPS,
    gap_tol: int = 1,
) -> List[dict]:
    topo = scenario.topology
    dt = scenario.dt
    by_link: Dict[str, Dict[int, dict]] = defaultdict(dict)
    for r in timeseries:
        by_link[r["link"]][r["tick"]] = r
    flow_at = _link_path_rates(flow_rows, topo)

    # 链路 -> 使用它的路径
    paths_on_link: Dict[str, List] = defaultdict(list)
    for p in topo.paths.values():
        for lk in p.edges:
            paths_on_link[lk].append(p)

    episodes: List[dict] = []
    for lk in topo.link_ids:
        series = by_link.get(lk, {})
        hot = {t: (series[t]["excess"] > eps) for t in range(scenario.ticks)}
        # 找热段并按 gap_tol 合并
        runs: List[List[int]] = []
        t = 0
        while t < scenario.ticks:
            if not hot[t]:
                t += 1
                continue
            a = t
            while t < scenario.ticks and hot[t]:
                t += 1
            b = t - 1
            runs.append([a, b])
        merged: List[List[int]] = []
        for a, b in runs:
            if merged and a - merged[-1][1] <= gap_tol + 1:
                merged[-1][1] = b
            else:
                merged.append([a, b])

        for a, b in merged:
            peak = 0.0
            peak_tick = a
            volume = 0.0
            blackhole_volume = 0.0
            hot_ticks = 0
            down_hot_ticks = 0
            attr: Dict[tuple, float] = defaultdict(float)
            for tt in range(a, b + 1):
                row = series.get(tt)
                if row is None:
                    continue
                ex = row["excess"]
                if ex <= eps:
                    continue
                hot_ticks += 1
                volume += ex * dt
                if ex > peak:
                    peak, peak_tick = ex, tt
                if row["cap_actual"] <= 1e-9:
                    down_hot_ticks += 1
                    blackhole_volume += ex * dt
                # 按路径负载占比归因超额
                rates = []
                tot = 0.0
                for p in paths_on_link[lk]:
                    rate = flow_at.get(tt, {}).get(p.id, 0.0)
                    if rate > 1e-9:
                        rates.append((p.ingress, p.id, rate))
                        tot += rate
                if tot > 1e-9:
                    for ingress, pid, rate in rates:
                        attr[(ingress, pid)] += ex * dt * (rate / tot)

            cause = (
                "fault-blackhole"
                if hot_ticks > 0 and down_hot_ticks / hot_ticks >= 0.5
                else "capacity-overload"
            )
            contributors = sorted(
                (
                    {
                        "ingress": ing,
                        "path": pid,
                        "excess_volume_gb": round(vol, 3),
                        "share_pct": round(100.0 * vol / volume, 1) if volume > 0 else 0.0,
                    }
                    for (ing, pid), vol in attr.items()
                ),
                key=lambda c: -c["excess_volume_gb"],
            )
            episodes.append(
                {
                    "link": lk,
                    "start_tick": a,
                    "end_tick": b,
                    "peak_tick": peak_tick,
                    "hot_ticks": hot_ticks,
                    "peak_excess_gbps": round(peak, 3),
                    "volume_gb": round(volume, 3),
                    "blackhole_volume_gb": round(blackhole_volume, 3),
                    "cause": cause,
                    "top_contributors": contributors[:6],
                    "all_contributors": contributors,
                }
            )
    episodes.sort(key=lambda e: (e["start_tick"], e["link"]))
    return episodes


def summarize(
    policy: str,
    rec,
    controller,
    episodes: List[dict],
    service_rows: List[dict],
    scenario: Scenario,
) -> dict:
    dt = scenario.dt
    ts = rec.timeseries
    excess_volume = sum(r["excess"] * dt for r in ts)
    peak_excess = max((r["excess"] for r in ts), default=0.0)
    over_link_ticks = sum(1 for r in ts if r["excess"] > EXCESS_EPS)
    blackhole_volume = sum(
        r["excess"] * dt for r in ts if r["cap_actual"] <= 1e-9
    )
    offered_vol = sum(s["offered"] * dt for s in service_rows)
    delivered_vol = sum(s["delivered"] * dt for s in service_rows)
    max_util = 0.0
    for r in ts:
        if r["cap_actual"] > 1e-9 and r["util"] is not None:
            max_util = max(max_util, r["util"])

    excess_by_link: Dict[str, float] = defaultdict(float)
    load_peak_by_link: Dict[str, float] = defaultdict(float)
    for r in ts:
        excess_by_link[r["link"]] += r["excess"] * dt
        load_peak_by_link[r["link"]] = max(load_peak_by_link[r["link"]], r["load"])

    dead_link_traffic: Dict[str, dict] = {}
    for f in scenario.faults:
        fl = f.link
        rows = [r for r in ts if r["link"] == fl and r["tick"] >= f.tick]
        hot = [r for r in rows if r["load"] > EXCESS_EPS]
        dead_link_traffic[fl] = {
            "fault_tick": f.tick,
            "traffic_ticks": len(hot),
            "first_traffic_tick": min((r["tick"] for r in hot), default=None),
            "last_traffic_tick": max((r["tick"] for r in hot), default=None),
            "offered_into_dead_gb": round(sum(r["load"] * dt for r in hot), 3),
            "note": f.note,
        }

    batches = controller.batch_records
    cap_events = [
        {
            "batch_id": b["batch_id"],
            "tick": b["sent_tick"],
            "ingress": b["ingress"],
            "binding_link": b.get("binding_link"),
            "binding_reason": b.get("binding_reason"),
            "limit_reason": b.get("limit_reason"),
            "alpha": b.get("alpha"),
            "alpha_cap": b.get("alpha_cap"),
            "would_exceed_without_cap": b.get("would_exceed_without_cap"),
            "moved_volume_gbps": b.get("moved_volume_gbps"),
        }
        for b in batches if b.get("cap_bound")
    ]
    return {
        "policy": policy,
        "excess_volume_gb": round(excess_volume, 3),
        "peak_excess_gbps": round(peak_excess, 3),
        "overloaded_link_ticks": over_link_ticks,
        "blackhole_excess_volume_gb": round(blackhole_volume, 3),
        "offered_volume_gb": round(offered_vol, 3),
        "delivered_volume_gb": round(delivered_vol, 3),
        "delivery_ratio": round(delivered_vol / offered_vol, 4) if offered_vol else None,
        "max_link_utilization": round(max_util, 4),
        "excess_by_link_gb": {k: round(v, 3) for k, v in excess_by_link.items()},
        "peak_load_by_link_gbps": {k: round(v, 3) for k, v in load_peak_by_link.items()},
        "dead_link_traffic": dead_link_traffic,
        "batch_stats": dict(controller.stats),
        "cap_events": cap_events,
        "episodes_count": len(episodes),
        "episode_links": sorted({e["link"] for e in episodes}),
    }


def write_localization_artifacts(out_dir: Path, episodes: List[dict],
                                 summary: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ep_rows = []
    for e in episodes:
        top = e["top_contributors"][0] if e["top_contributors"] else {}
        ep_rows.append(
            {
                "link": e["link"],
                "start_tick": e["start_tick"],
                "end_tick": e["end_tick"],
                "peak_tick": e["peak_tick"],
                "hot_ticks": e["hot_ticks"],
                "cause": e["cause"],
                "peak_excess_gbps": e["peak_excess_gbps"],
                "volume_gb": e["volume_gb"],
                "blackhole_volume_gb": e["blackhole_volume_gb"],
                "top_contributor": f"{top.get('ingress','')}:{top.get('path','')}",
                "top_contributor_volume_gb": top.get("excess_volume_gb", ""),
                "top_contributor_share_pct": top.get("share_pct", ""),
            }
        )
    _write_csv(
        out_dir / "overload_episodes.csv",
        ["link", "start_tick", "end_tick", "peak_tick", "hot_ticks", "cause",
         "peak_excess_gbps", "volume_gb", "blackhole_volume_gb",
         "top_contributor", "top_contributor_volume_gb",
         "top_contributor_share_pct"],
        ep_rows,
    )
    attr_rows = []
    for e in episodes:
        for c in e["all_contributors"]:
            attr_rows.append(
                {
                    "link": e["link"],
                    "window": f"{e['start_tick']}-{e['end_tick']}",
                    "cause": e["cause"],
                    "ingress": c["ingress"],
                    "path": c["path"],
                    "excess_volume_gb": c["excess_volume_gb"],
                    "share_pct": c["share_pct"],
                }
            )
    _write_csv(
        out_dir / "excess_attribution.csv",
        ["link", "window", "cause", "ingress", "path",
         "excess_volume_gb", "share_pct"],
        attr_rows,
    )
    link_rows = [
        {"link": lk,
         "excess_volume_gb": summary["excess_by_link_gb"].get(lk, 0.0),
         "peak_load_gbps": summary["peak_load_by_link_gbps"].get(lk, 0.0)}
        for lk in summary["excess_by_link_gb"]
    ]
    _write_csv(out_dir / "link_excess_summary.csv",
               ["link", "excess_volume_gb", "peak_load_gbps"], link_rows)
