"""控制面消息总线与算路控制器策略。

三种策略共用同一个求解器与测量流，差异只在“信息如何使用、配置如何下发”：

* ``safe``（本试验台的目标设计）：保守融合延迟/缺失测量（样本老化折减），
  逐入口、逐切片下发；停等 ACK；每批用 ACK 确认的混合状态做迁移上限；
  超时重传、幂等去重、NACK 保留旧配置。
* ``uncapped``（消融对照）：保留逐批 ACK 与保守估计，但关闭迁移上限
  （每批一次性走到当前目标），用于单独定位“局部已应用新分配时不限幅”
  会让超额经过哪些链路。
* ``oneshot``（题目要求的朴素对照）：只取最新估计、每次重算全量比例，
  把三个入口的完整配置在同一 tick 一次性全部下发，不等 ACK、不做迁移
  限幅、不做测量老化修正。
"""

from __future__ import annotations

import dataclasses
from typing import Callable, Dict, List, Optional

from .forwarder import BatchAck, BatchUpdate
from .solver import plan_slice, solve_ratios
from .telemetry import EstimateBook
from .topology import Topology, equal_ratios


ACK_TIMEOUT_TICKS = 2
MAX_RETRIES = 2
TARGET_EPS = 1e-4
# 目标接受死区：新求解目标与已接受目标的最大权重差超过 2pp 才开启新
# campaign，避免测量老化抖动驱动无意义的批次 churn。
TARGET_ACCEPT_EPS = 0.02
# 批次候选收敛阈值：已应用比例与目标的最大权重差低于 1pp 即视为收敛。
MOVE_EPS = 0.01
# 故障暴露紧急度的噪声截断（Gbps）：低于此值视为无死链路暴露。
DEAD_EXPOSURE_EPS = 1e-6


class ControlBus:
    """进程间控制消息队列（本机试验台用有序队列模拟本地控制通道）。"""

    def __init__(
        self,
        drop_ack_filter: Optional[Callable[[dict], bool]] = None,
        on_drop: Optional[Callable[[dict], None]] = None,
    ):
        self._queue: List[dict] = []
        self.drop_ack_filter = drop_ack_filter
        self.on_drop = on_drop

    def post_batch(self, batch: BatchUpdate, deliver_tick: int) -> None:
        self._queue.append(
            {"kind": "batch", "msg": batch, "deliver_tick": deliver_tick}
        )

    def post_ack(self, ack: BatchAck, deliver_tick: int) -> None:
        if self.drop_ack_filter is not None:
            envelope = {"kind": "ack", **dataclasses.asdict(ack)}
            if self.drop_ack_filter(envelope):
                if self.on_drop is not None:
                    self.on_drop(envelope)
                return
        self._queue.append(
            {"kind": "ack", "msg": ack, "deliver_tick": deliver_tick}
        )

    def poll(self, tick: int, kind: Optional[str] = None) -> List[dict]:
        due = [
            m for m in self._queue
            if m["deliver_tick"] <= tick and (kind is None or m["kind"] == kind)
        ]
        due_ids = {id(m) for m in due}
        self._queue = [m for m in self._queue if id(m) not in due_ids]
        return due

    def pending_count(self) -> int:
        return len(self._queue)


def weights_changed(a: Dict[str, Dict[str, float]], b: Dict[str, Dict[str, float]],
                    eps: float = TARGET_EPS) -> bool:
    for i in a:
        for pid in a[i]:
            if abs(a[i].get(pid, 0.0) - b.get(i, {}).get(pid, 0.0)) > eps:
                return True
    return False


class BaseController:
    policy_name = "base"
    conservative = False
    cap_enabled = True

    def __init__(self, topo: Topology, scenario, rec=None):
        self.topo = topo
        self.scenario = scenario
        self.rec = rec
        self.demands: Dict[str, float] = dict(scenario.demand_at(0))
        self.est = EstimateBook(topo.link_ids)
        self.est.seed_snapshot(
            0, {lk: topo.link(lk).capacity for lk in topo.link_ids}
        )
        # 控制器记录的“已应用”状态：初始等于各转发进程的 boot 均分配置
        self.applied: Dict[str, Dict[str, float]] = {
            i: equal_ratios(topo, i) for i in topo.ingresses
        }
        self.target: Dict[str, Dict[str, float]] = {
            i: dict(w) for i, w in self.applied.items()
        }
        self.target_version = 0
        self.seq = 0
        self.batch_records: List[dict] = []
        self.outstanding: Optional[dict] = None
        self.rr_cursor = 0  # 逐入口公平轮转的批次选择游标
        self.stats = {
            "batches_sent": 0,
            "acks_ok": 0,
            "acks_nack": 0,
            "retries": 0,
            "timeouts_giveup": 0,
            "capped_batches": 0,
            "cap_bind_batches": 0,
            "floor_batches": 0,
            "min_alpha": 1.0,
            "target_recomputes": 0,
        }

    # ---- 事件/发布 ----
    def event(self, t: int, kind: str, **fields) -> None:
        if self.rec is not None:
            self.rec.event(t, kind, policy=self.policy_name, **fields)

    def publish_demand(self, ingress: str, rate: float, t: int) -> None:
        self.demands[ingress] = float(rate)
        self.event(t, "demand_published", ingress=ingress, rate=rate)

    def on_report(self, report, t: int) -> None:
        self.est.update(report)

    def on_ack(self, ack: BatchAck, t: int) -> None:
        recd = next((r for r in self.batch_records if r["batch_id"] == ack.batch_id), None)
        if not ack.ok:
            self.stats["acks_nack"] += 1
            if recd is not None:
                recd["status"] = "nack"
                recd["ack_tick"] = t
                recd["reason"] = ack.reason
            self.event(t, "batch_nack", batch_id=ack.batch_id,
                       ingress=ack.ingress, reason=ack.reason)
            if self.outstanding is not None and \
                    self.outstanding["batch"].batch_id == ack.batch_id:
                self.outstanding = None
            return

        self.stats["acks_ok"] += 1
        self.applied[ack.ingress] = dict(ack.applied)
        if recd is not None:
            recd["status"] = "acked"
            recd["ack_tick"] = t
            recd["duplicate_ack"] = ack.duplicate
            recd["reason"] = ack.reason
        self.event(
            t, "batch_ack", batch_id=ack.batch_id, ingress=ack.ingress,
            duplicate=ack.duplicate, config_version=ack.config_version,
        )
        if self.outstanding is not None and \
                self.outstanding["batch"].batch_id == ack.batch_id:
            self.outstanding = None

    # ---- 主循环 ----
    def on_tick(self, t: int, bus: ControlBus) -> None:
        # 停等：有未确认批次时只处理超时重传
        if self.outstanding is not None:
            o = self.outstanding
            if t - o["last_sent_tick"] >= ACK_TIMEOUT_TICKS:
                if o["retries"] < MAX_RETRIES:
                    o["retries"] += 1
                    o["last_sent_tick"] = t
                    self.stats["retries"] += 1
                    b = o["batch"]
                    bus.post_batch(b, t)  # 同 batch_id 重传
                    o["record"]["retries"] = o["retries"]
                    o["record"]["status"] = "retried"
                    self.event(t, "batch_retransmit", batch_id=b.batch_id,
                               ingress=b.ingress, retry=o["retries"])
                else:
                    self.stats["timeouts_giveup"] += 1
                    o["record"]["status"] = "timeout-giveup"
                    self.event(t, "batch_timeout_giveup",
                               batch_id=o["batch"].batch_id,
                               ingress=o["batch"].ingress)
                    self.outstanding = None
            return

        caps_route = self.est.effective_capacities(t, conservative=self.conservative)
        # 迁移上限使用“原始最新容量估计”作为物理护栏（保守老化只用于塑造
        # 目标分配），避免把测量老化折减同时当成迁移硬顶而冻结收敛。
        caps_guard = self.est.effective_capacities(t, conservative=False)
        new_target = solve_ratios(
            self.demands, self.topo, caps_route, warm=self.target
        )
        if self._target_changed_materially(new_target, self.target):
            self.target = new_target
            self.target_version += 1
            self.stats["target_recomputes"] += 1
            self.event(t, "target_recomputed", version=f"cfg-v{self.target_version}",
                       conservative=self.conservative)
        self.dispatch(t, bus, caps_route, caps_guard)

    @staticmethod
    def _target_changed_materially(new: Dict[str, Dict[str, float]],
                                  old: Dict[str, Dict[str, float]],
                                  eps: float = TARGET_ACCEPT_EPS) -> bool:
        for ingress, weights in new.items():
            for pid, w in weights.items():
                if abs(w - old.get(ingress, {}).get(pid, 0.0)) > eps:
                    return True
        return False

    def dispatch(self, t: int, bus: ControlBus,
                 caps_route: Dict[str, float], caps_guard: Dict[str, float]) -> None:
        raise NotImplementedError

    # ---- 批次构造与登记 ----
    def _make_batch_record(self, batch: BatchUpdate, extra: dict) -> dict:
        recd = {
            "batch_id": batch.batch_id,
            "campaign_id": batch.campaign_id,
            "seq": batch.seq,
            "config_version": batch.config_version,
            "ingress": batch.ingress,
            "sent_tick": batch.sent_tick,
            "ratios": dict(batch.ratios),
            "status": "sent",
            "retries": 0,
            "ack_tick": None,
            "duplicate_ack": False,
            "reason": None,
            **extra,
        }
        self.batch_records.append(recd)
        return recd

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq


class SafeBatchedController(BaseController):
    """逐批确认 + 局部已应用状态下的超额迁移限制。"""

    policy_name = "safe"
    conservative = True
    cap_enabled = True

    def dispatch(self, t: int, bus: ControlBus,
                 caps_route: Dict[str, float], caps_guard: Dict[str, float]) -> None:
        # 候选入口：ACK 确认的已应用比例与当前目标仍有 ≥MOVE_EPS 的差距。
        ingresses = list(self.topo.ingresses)
        candidates = [
            i for i in ingresses
            if max(abs(self.applied[i].get(pid, 0.0) - self.target[i].get(pid, 0.0))
                   for pid in self.topo.path_ids_of(i)) >= MOVE_EPS
        ]
        if not candidates:
            return

        # 紧急度：该入口 ACK 确认配置中，仍压在“护栏容量为 0”的链路
        # （即已收到中断报告的故障链路）上的需求速率。故障疏散优先，
        # 避免严格轮转把仍在黑洞链路上的入口排到后面。
        def dead_exposure(ingress: str) -> float:
            d = self.demands.get(ingress, 0.0)
            exp = 0.0
            for p in self.topo.paths_of(ingress):
                if any(caps_guard.get(lk, 0.0) <= 1e-9 for lk in p.edges):
                    exp += d * self.applied[ingress].get(p.id, 0.0)
            # 阈值化：求解器在死链路上会残留 ~1e-17 量级权重，浮点累加
            # 可产生 1e-15 Gbps 的“伪暴露”；若不截断，排序键中 -exp 会
            # 成为比 0 更小的负数，压过公平轮转次序导致同一入口连续占批。
            return exp if exp > DEAD_EXPOSURE_EPS else 0.0

        # 公平轮转次序（无故障暴露时的默认调度）
        start = self.rr_cursor % len(ingresses)
        rr_order = [ingresses[(start + k) % len(ingresses)]
                    for k in range(len(ingresses))]
        ordered = sorted(
            candidates,
            key=lambda i: (-dead_exposure(i), rr_order.index(i)),
        )

        chosen = None
        chosen_info = None
        chosen_proposed = None
        for ingress in ordered:
            proposed, info = plan_slice(
                self.topo, ingress, self.applied[ingress], self.target[ingress],
                self.demands, self.applied, caps_guard,
                safety_frac=0.0, overshoot_frac=0.0, step_frac=0.15,
                max_step=1.0, min_progress_alpha=0.1,
                cap_enabled=self.cap_enabled,
            )
            if info["alpha"] > 1e-6 and info["moved_volume_gbps"] > 1e-6:
                chosen, chosen_info, chosen_proposed = ingress, info, proposed
                break
        if chosen is None:
            # 所有候选入口的本批切片都被压到 0（理论上 progress-floor
            # 会兜底；保留此事件作为可观测的安全网）。
            self.event(t, "migration_blocked_by_cap", cursor=self.rr_cursor)
            return
        # 游标前进到被选入口的下一个入口（公平轮转记账）
        self.rr_cursor = (ingresses.index(chosen) + 1) % len(ingresses)

        ingress, proposed, info = chosen, chosen_proposed, chosen_info
        exposure = dead_exposure(ingress)
        seq = self._next_seq()
        bid = f"B{seq:04d}"
        version = f"cfg-v{self.target_version}"
        batch = BatchUpdate(
            batch_id=bid, campaign_id=f"C{self.target_version:02d}",
            seq=seq, ingress=ingress, config_version=version,
            ratios=proposed, sent_tick=t,
        )
        extra = {
            "alpha": round(info["alpha"], 6),
            "alpha_cap": round(info["alpha_cap"], 6),
            "max_step": info["max_step"],
            "cap_enabled": info["cap_enabled"],
            "limit_reason": info["limit_reason"],
            "progress_floor": info["progress_floor"],
            "guard_breached": info["guard_breached"],
            "dead_exposure_gbps": round(exposure, 4),
            "binding_link": info["binding_link"],
            "binding_reason": info["binding_reason"],
            "cap_bound": info["cap_bound"],
            "would_exceed_without_cap": info["would_exceed_without_cap"],
            "moved_volume_gbps": round(info["moved_volume_gbps"], 6),
            "proj_full": {k: round(v, 4) for k, v in info["proj_full"].items()},
            "proj_capped": {k: round(v, 4) for k, v in info["proj_capped"].items()},
            "safe_cap": {k: round(v, 4) for k, v in info["safe_cap"].items()},
            "ceiling": {k: round(v, 4) for k, v in info["ceiling"].items()},
            "load_cur": {k: round(v, 4) for k, v in info["load_cur"].items()},
        }
        recd = self._make_batch_record(batch, extra)
        self.outstanding = {
            "batch": batch, "record": recd,
            "sent_tick": t, "last_sent_tick": t, "retries": 0,
        }
        bus.post_batch(batch, t)
        self.stats["batches_sent"] += 1
        self.stats["min_alpha"] = min(self.stats["min_alpha"], info["alpha"])
        if info["cap_bound"]:
            self.stats["capped_batches"] += 1
            self.stats["cap_bind_batches"] += 1
        if info["progress_floor"]:
            self.stats["floor_batches"] += 1
        self.event(
            t, "batch_sent", batch_id=bid, ingress=ingress,
            alpha=round(info["alpha"], 4),
            binding=info["binding_link"], cap_bound=info["cap_bound"],
            limit_reason=info["limit_reason"],
            dead_exposure=round(exposure, 2),
            would_exceed_without_cap=info["would_exceed_without_cap"],
        )


class UncappedBatchedController(SafeBatchedController):
    """消融：同样逐批 ACK + 保守测量，但关闭迁移上限（α=1 全量迁移）。"""

    policy_name = "uncapped"
    cap_enabled = False


class OneShotLatestController(BaseController):
    """朴素对照：只用最新估计，每次重算全量并一次性下发三个入口。"""

    policy_name = "oneshot"
    conservative = False

    def __init__(self, topo, scenario, rec=None):
        super().__init__(topo, scenario, rec)
        self._last_pushed: Optional[Dict[str, Dict[str, float]]] = None

    def on_ack(self, ack: BatchAck, t: int) -> None:  # 不做停等
        recd = next((r for r in self.batch_records if r["batch_id"] == ack.batch_id), None)
        if ack.ok:
            self.stats["acks_ok"] += 1
            self.applied[ack.ingress] = dict(ack.applied)
            if recd is not None:
                recd["status"] = "acked"
                recd["ack_tick"] = t
            self.event(t, "batch_ack", batch_id=ack.batch_id,
                       ingress=ack.ingress, duplicate=ack.duplicate)
        else:
            self.stats["acks_nack"] += 1
            if recd is not None:
                recd["status"] = "nack"
                recd["ack_tick"] = t
                recd["reason"] = ack.reason
            self.event(t, "batch_nack", batch_id=ack.batch_id,
                       ingress=ack.ingress, reason=ack.reason)

    def dispatch(self, t: int, bus: ControlBus,
                 caps_route: Dict[str, float], caps_guard: Dict[str, float]) -> None:
        if self._last_pushed is not None and not weights_changed(
            self.target, self._last_pushed, eps=TARGET_EPS
        ):
            return
        self._last_pushed = {i: dict(w) for i, w in self.target.items()}
        # target_version 已由 BaseController.on_tick 在目标发生实质性变化时
        # 递增；这里直接使用该版本作为本次全量推送的配置版本。
        version = f"cfg-v{self.target_version}"
        sent = []
        for ingress in self.topo.ingresses:
            seq = self._next_seq()
            bid = f"B{seq:04d}"
            batch = BatchUpdate(
                batch_id=bid, campaign_id=f"ONEShot-{self.target_version:02d}",
                seq=seq, ingress=ingress, config_version=version,
                ratios=dict(self.target[ingress]), sent_tick=t,
            )
            recd = self._make_batch_record(
                batch,
                {"alpha": 1.0, "alpha_cap": 1.0, "cap_enabled": False,
                 "binding_link": None, "cap_bound": False,
                 "would_exceed_without_cap": None, "full_config": True},
            )
            bus.post_batch(batch, t)
            self.stats["batches_sent"] += 1
            sent.append(bid)
        self.event(t, "oneshot_full_push", version=version,
                   batches=sent, ingresses=list(self.topo.ingresses))


POLICIES = {
    "safe": SafeBatchedController,
    "uncapped": UncappedBatchedController,
    "oneshot": OneShotLatestController,
}
