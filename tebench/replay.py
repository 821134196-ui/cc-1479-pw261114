"""逐 tick 回放引擎：把场景、测量平面、控制总线、转发进程与控制器
按确定的相位顺序组装起来，并完成数据面记账。

每个策略在**独立的运行世界**中回放同一份 :class:`Scenario`（含相同的
测量损伤计划），因此策略间差异只来自控制器/转发配置逻辑。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

from .controller import POLICIES, ControlBus
from .forwarder import ForwardingProcess
from .localize import RunResult, localize_episodes, summarize, write_localization_artifacts
from .recorder import Recorder
from .scenario import Scenario, build_scenario
from .telemetry import MeasurementReport, TelemetryPipeline
from .topology import Topology


def compute_data_plane(
    tick: int,
    topo: Topology,
    down: set,
    forwarders: Dict[str, ForwardingProcess],
    demands: Dict[str, float],
):
    """根据各转发进程的活动比例计算链路负载/超额与路径交付。"""
    path_rate: Dict[str, float] = {}
    flow_rows: List[dict] = []
    for ingress in topo.ingresses:
        d = float(demands.get(ingress, 0.0))
        fwd = forwarders[ingress]
        for p in topo.paths_of(ingress):
            w = fwd.active_ratios.get(p.id, 0.0)
            rate = d * w
            path_rate[p.id] = rate
            flow_rows.append(
                {"tick": tick, "ingress": ingress, "path": p.id,
                 "rate": round(rate, 6)}
            )

    load: Dict[str, float] = {lk: 0.0 for lk in topo.link_ids}
    for pid, rate in path_rate.items():
        for lk in topo.path(pid).edges:
            load[lk] += rate

    # 每条链路的丢弃比例（超额部分按比例丢弃/排队溢出）
    drop_frac: Dict[str, float] = {}
    ts_rows: List[dict] = []
    for lk in topo.link_ids:
        up = lk not in down
        cap = topo.link(lk).capacity if up else 0.0
        ld = load[lk]
        excess = max(0.0, ld - cap)
        q = excess / ld if ld > 1e-12 else 0.0
        drop_frac[lk] = q
        util = (ld / cap) if cap > 1e-9 else None
        ts_rows.append(
            {
                "tick": tick,
                "link": lk,
                "up": int(up),
                "cap_actual": round(cap, 6),
                "load": round(ld, 6),
                "excess": round(excess, 6),
                "util": round(util, 4) if util is not None else None,
                "drop_frac": round(q, 6),
            }
        )

    # 端到端交付：路径沿链路的保留率乘积（近似逐链路比例丢弃）
    offered = sum(float(demands.get(i, 0.0)) for i in topo.ingresses)
    delivered = 0.0
    for pid, rate in path_rate.items():
        keep = 1.0
        for lk in topo.path(pid).edges:
            keep *= (1.0 - drop_frac[lk])
        delivered += rate * keep
    service_row = {"tick": tick, "offered": round(offered, 6),
                   "delivered": round(delivered, 6)}
    load_raw = dict(load)
    return ts_rows, flow_rows, service_row, load_raw


def run_policy(
    policy_name: str,
    scenario: Scenario,
    out_dir: Optional[Path] = None,
) -> RunResult:
    if policy_name not in POLICIES:
        raise ValueError(f"未知策略 {policy_name!r}，可选 {sorted(POLICIES)}")

    rec = Recorder(policy_name, scenario.seed, scenario.ticks)

    def _on_control_drop(envelope: dict) -> None:
        rec.control_drops.append(envelope)
        rec.event(
            int(envelope.get("ack_tick", -1)),
            "control_ack_dropped",
            batch_id=envelope.get("batch_id"),
            ingress=envelope.get("ingress"),
            note="脚本化 ACK 丢失，等待超时重传",
        )

    drop_filter = scenario.make_control_drop_filter()
    bus = ControlBus(drop_ack_filter=drop_filter, on_drop=_on_control_drop)
    topo = scenario.topology
    forwarders = {i: ForwardingProcess(i, topo) for i in topo.ingresses}
    controller = POLICIES[policy_name](topo, scenario, rec=rec)
    pipeline = TelemetryPipeline(scenario.impairment)

    rec.event(
        0, "replay_start", policy=policy_name, seed=scenario.seed,
        ticks=scenario.ticks, dt=scenario.dt, scenario=scenario.title,
        policies_note="同一事件脚本与同一测量损伤计划",
    )

    service_rows: List[dict] = []
    for t in range(scenario.ticks):
        # 相位 1：场景事件（入口需求发布 / 故障发生）
        for step in scenario.demand_events_at(t):
            for ingress, rate in step.demands.items():
                controller.publish_demand(ingress, rate, t)
        for f in scenario.fault_events_at(t):
            rec.event(
                t, "fault_event", link=f.link, fault_kind=f.kind, note=f.note,
                srlg=topo.link(f.link).srlg,
            )
        down = scenario.down_links_at(t)

        # 相位 2：到期测量报告进入算路服务
        for rep in pipeline.due(t):
            controller.on_report(rep, t)

        # 相位 3：到期 ACK 回到控制器
        for msg in bus.poll(t, "ack"):
            controller.on_ack(msg["msg"], t)

        # 相位 4：控制器决策并下发批次（safe 每 tick 至多一个停等批次；
        # oneshot 一次发三个入口的完整配置）
        controller.on_tick(t, bus)

        # 相位 5：转发进程接收批次 -> 原子应用/NACK -> 产生 ACK（下 tick 到）
        for msg in bus.poll(t, "batch"):
            batch = msg["msg"]
            fwd = forwarders[batch.ingress]
            ack = fwd.receive(
                batch, t, controller.demands.get(batch.ingress, 0.0)
            )
            bus.post_ack(ack, deliver_tick=t + 1)

        # 相位 6：数据面记账（本 tick 实际转发状态）
        ts_rows, flow_rows, service_row, load_raw = compute_data_plane(
            t, topo, down, forwarders, controller.demands
        )
        rec.record_timeseries(ts_rows, flow_rows)
        service_rows.append(service_row)

        # 相位 7：测量探针按本 tick 实测状态产生报告，进入损伤流水线
        for lk in topo.link_ids:
            is_up = lk not in down
            rep = MeasurementReport(
                link=lk,
                emit_tick=t,
                sample_tick=t,
                seq=0,
                link_up=is_up,
                capacity=topo.link(lk).capacity if is_up else 0.0,
                load=load_raw[lk],
            )
            pipeline.emit(rep, scenario.impairment.get(t, lk, 0))

    rec.record_telemetry_trace(pipeline.trace)
    rec.event(
        scenario.ticks - 1, "replay_end",
        batches_sent=controller.stats["batches_sent"],
        acks_ok=controller.stats["acks_ok"],
        retries=controller.stats["retries"],
        capped_batches=controller.stats["capped_batches"],
    )

    episodes = localize_episodes(rec.timeseries, rec.flow_rates, scenario)
    summary = summarize(
        policy_name, rec, controller, episodes, service_rows, scenario
    )
    result = RunResult(
        policy=policy_name, rec=rec, batch_records=controller.batch_records,
        episodes=episodes, summary=summary, service_rows=service_rows,
        controller=controller,
    )

    if out_dir is not None:
        out = Path(out_dir)
        rec.write(
            out, controller.batch_records, controller.stats,
            run_meta={
                "policy": policy_name,
                "seed": scenario.seed,
                "ticks": scenario.ticks,
                "dt_seconds": scenario.dt,
                "scenario": scenario.title,
            },
        )
        write_localization_artifacts(out, episodes, summary)
    return result


def run_all(
    seed: int = 1479,
    ticks: int = 56,
    policies=("safe", "oneshot", "uncapped"),
    out_root: Optional[Path] = None,
    scenario: Optional[Scenario] = None,
) -> Dict[str, RunResult]:
    sc = scenario or build_scenario(seed=seed, ticks=ticks)
    results: Dict[str, RunResult] = {}
    for name in policies:
        out_dir = Path(out_root) / name if out_root is not None else None
        results[name] = run_policy(name, sc, out_dir=out_dir)
    return results
