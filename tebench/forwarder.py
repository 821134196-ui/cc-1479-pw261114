"""实际转发进程（每个入口一个）。

职责与安全性质
--------------
* 维护一份**活动配置** ``active_ratios``（数据面每 tick 只读它）和
  最近一次成功配置；新批次先在暂存区校验，校验通过后用一次字典替换
  原子提交——数据面永远不会看到“半个比例向量”。
* 任何校验失败（权重和不为 1、路径不属于本入口、非法负值、旧序号）
  都**不触碰活动配置**，并回 ``NACK`` 与原因；进程继续按旧配置转发，
  即“保持旧配置 / last-good retention”。
* 批次以 ``batch_id`` 幂等：重传同一批次时不重复应用，直接回当前状态
  的重复 ACK（配合控制器超时重传）。
* ACK 回带应用后的比例与本入口各路径的实际发送速率计数器，作为
  控制器确认“局部已应用新分配”的权威依据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .topology import Topology, equal_ratios


@dataclass
class BatchUpdate:
    batch_id: str
    campaign_id: str
    seq: int                    # 控制器全局单调序号
    ingress: str
    config_version: str
    ratios: Dict[str, float]    # path_id -> 权重（仅本入口的路径）
    sent_tick: int


@dataclass
class BatchAck:
    batch_id: str
    campaign_id: str
    seq: int
    ingress: str
    config_version: str
    ok: bool
    reason: Optional[str]
    applied: Dict[str, float]
    counters: Dict[str, float]  # path_id -> 该 tick 实际发送速率 Gbps
    ack_tick: int
    sent_tick: int = -1         # 对应批次的发送 tick
    duplicate: bool = False


class ForwardingProcess:
    def __init__(self, ingress: str, topo: Topology):
        self.ingress = ingress
        self.topo = topo
        self.path_ids = topo.path_ids_of(ingress)
        # 引导（boot）配置：均分，保证进程启动即能转发
        self.active_ratios: Dict[str, float] = equal_ratios(topo, ingress)
        self.active_version = "boot"
        self.last_good_ratios: Dict[str, float] = dict(self.active_ratios)
        self.last_good_version = "boot"
        self.applied_batch_ids: Dict[str, int] = {}  # batch_id -> seq
        self.last_applied_seq = -1
        self.apply_count = 0
        self.rejections: List[dict] = []
        self.apply_log: List[dict] = []

    def active_snapshot(self) -> Dict[str, float]:
        return dict(self.active_ratios)

    def _validate(self, batch: BatchUpdate) -> Optional[str]:
        if batch.ingress != self.ingress:
            return f"批次入口 {batch.ingress} 与进程 {self.ingress} 不匹配"
        if set(batch.ratios.keys()) != set(self.path_ids):
            return (
                f"比例键集合不符：需要 {sorted(self.path_ids)}，"
                f"收到 {sorted(batch.ratios.keys())}"
            )
        for pid, w in batch.ratios.items():
            if not isinstance(w, (int, float)) or w != w or w < -1e-9:
                return f"路径 {pid} 权重非法: {w!r}"
        total = sum(max(0.0, w) for w in batch.ratios.values())
        if abs(total - 1.0) > 1e-6:
            return f"权重和 {total:.6f} != 1"
        if batch.batch_id in self.applied_batch_ids:
            return None  # 幂等重传，交给调用方判定
        if batch.seq <= self.last_applied_seq:
            return f"旧批次序号 {batch.seq} <= 已应用 {self.last_applied_seq}（版本栅栏）"
        return None

    def receive(
        self,
        batch: BatchUpdate,
        tick: int,
        demand_rate: float,
    ) -> BatchAck:
        """处理一个批次；永远返回 ACK（成功或 NACK），不抛异常。"""
        # 1) 幂等重传：同一 batch_id 已应用 -> 不重复提交，回当前状态
        if batch.batch_id in self.applied_batch_ids:
            return BatchAck(
                batch_id=batch.batch_id,
                campaign_id=batch.campaign_id,
                seq=batch.seq,
                ingress=self.ingress,
                config_version=self.active_version,
                ok=True,
                reason="duplicate-idempotent-ack",
                applied=self.active_snapshot(),
                counters=self._counters(demand_rate),
                ack_tick=tick,
                sent_tick=batch.sent_tick,
                duplicate=True,
            )

        # 2) 校验（不触碰活动配置）
        reason = self._validate(batch)
        if reason is not None:
            self.rejections.append(
                {"tick": tick, "batch_id": batch.batch_id, "reason": reason}
            )
            return BatchAck(
                batch_id=batch.batch_id,
                campaign_id=batch.campaign_id,
                seq=batch.seq,
                ingress=self.ingress,
                config_version=self.active_version,
                ok=False,
                reason=reason,
                applied=self.active_snapshot(),  # 活动配置保持旧值
                counters=self._counters(demand_rate),
                ack_tick=tick,
                sent_tick=batch.sent_tick,
                duplicate=False,
            )

        # 3) 暂存 + 原子提交：构造全新字典后一次性替换
        staged = {pid: max(0.0, float(batch.ratios[pid])) for pid in self.path_ids}
        s = sum(staged.values())
        staged = {pid: v / s for pid, v in staged.items()}
        self.active_ratios = staged                 # 原子切换点
        self.active_version = batch.config_version
        self.last_good_ratios = dict(staged)
        self.last_good_version = batch.config_version
        self.applied_batch_ids[batch.batch_id] = batch.seq
        self.last_applied_seq = max(self.last_applied_seq, batch.seq)
        self.apply_count += 1
        self.apply_log.append(
            {
                "tick": tick,
                "batch_id": batch.batch_id,
                "config_version": batch.config_version,
                "ratios": dict(staged),
            }
        )
        return BatchAck(
            batch_id=batch.batch_id,
            campaign_id=batch.campaign_id,
            seq=batch.seq,
            ingress=self.ingress,
            config_version=batch.config_version,
            ok=True,
            reason=None,
            applied=dict(staged),
            counters=self._counters(demand_rate),
            ack_tick=tick,
            sent_tick=batch.sent_tick,
            duplicate=False,
        )

    def _counters(self, demand_rate: float) -> Dict[str, float]:
        """本入口各路径实际发送速率（转发进程本地计数器）。"""
        return {
            pid: demand_rate * self.active_ratios.get(pid, 0.0)
            for pid in self.path_ids
        }
