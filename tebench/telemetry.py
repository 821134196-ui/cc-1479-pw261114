"""出口/链路测量报告流水线与容量估计簿。

测量平面是**尽力而为**的：报告每 tick 由测量探针（部署在出口/边缘，
汇总链路利用率与容量状态）产生，经过 :class:`ImpairmentPlan` 决定的
延迟或丢失后才到达算路服务。

算路服务维护每个链路的“最新估计”：
* 朴素基线（oneshot）直接采用最近样本的标称容量，不做老化修正；
* 安全策略（safe / uncapped）对过期样本施加随龄增长的保守折减，
  并在迁移上限计算中使用 ACK 确认的实际配置负载作为权威状态。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .scenario import Impairment, ImpairmentPlan


@dataclass
class MeasurementReport:
    link: str
    emit_tick: int        # 报告产生的 tick
    sample_tick: int      # 测量样本对应的 tick
    seq: int
    link_up: bool
    capacity: float       # 该时刻链路可用容量（中断为 0），Gbps
    load: float           # 该时刻实测链路负载，Gbps
    source: str = "egress-probe"


class TelemetryPipeline:
    """按损伤计划调度报告送达；丢失的报告记录在 ``lost`` 中。"""

    def __init__(self, plan: ImpairmentPlan):
        self.plan = plan
        self._due: List[MeasurementReport] = []
        self.lost: List[MeasurementReport] = []
        self.delivered: List[MeasurementReport] = []
        self.trace: List[dict] = []  # 逐报告的传输轨迹

    def emit(self, report: MeasurementReport, imp: Impairment) -> None:
        if imp.lost:
            self.lost.append(report)
            self.trace.append(
                {
                    "link": report.link,
                    "emit_tick": report.emit_tick,
                    "sample_tick": report.sample_tick,
                    "arrive_tick": "",
                    "lost": 1,
                    "delay": "",
                    "capacity": report.capacity,
                    "load": round(report.load, 6),
                    "link_up": int(report.link_up),
                }
            )
            return
        arrive = report.emit_tick + imp.delay
        self._due.append((arrive, report))
        self.trace.append(
            {
                "link": report.link,
                "emit_tick": report.emit_tick,
                "sample_tick": report.sample_tick,
                "arrive_tick": arrive,
                "lost": 0,
                "delay": imp.delay,
                "capacity": report.capacity,
                "load": round(report.load, 6),
                "link_up": int(report.link_up),
            }
        )

    def due(self, tick: int) -> List[MeasurementReport]:
        ready = [r for at, r in self._due if at <= tick]
        self._due = [(at, r) for at, r in self._due if at > tick]
        for r in ready:
            self.delivered.append(r)
        return ready


class EstimateBook:
    """链路容量/状态的最新估计（按样本 tick 取最新，容忍乱序到达）。"""

    # 样本年龄超过 STALE_AGE_START 个 tick 后开始保守折减；折减曲线
    # 平缓且封顶，避免报告到达抖动（延迟 1~4 tick + 随机丢失）导致
    # 容量估计逐 tick 大幅摆动、求解器在角点之间反复重配。
    STALE_AGE_START = 3
    STALE_MAX_RESERVE = 0.25
    STALE_RESERVE_PER_TICK = 0.06
    QUARANTINE_AGE = 6      # （保留常量）极陈旧样本的折减已被上限封顶

    def __init__(self, link_ids: List[str]):
        self.link_ids = list(link_ids)
        self.latest: Dict[str, Optional[MeasurementReport]] = {
            lk: None for lk in link_ids
        }
        self.arrival_count = 0
        # 保守容量的时间平滑（EMA）：只平滑“老化折减”的抖动；
        # 故障（link_up=False → 0）走即时路径并重置平滑值。
        self._cons_smooth: Dict[str, float] = {}
        self._cons_tick: Dict[str, int] = {}

    def seed_snapshot(self, tick: int, capacities: Dict[str, float]) -> None:
        """启动时的全量容量快照（控制面引导，不走损伤通道）。"""
        for lk, cap in capacities.items():
            self.latest[lk] = MeasurementReport(
                link=lk, emit_tick=tick, sample_tick=tick, seq=0,
                link_up=True, capacity=cap, load=0.0, source="bootstrap-snapshot",
            )

    def update(self, report: MeasurementReport) -> bool:
        """更新估计；仅当样本更新时覆盖。返回是否实际更新。"""
        cur = self.latest[report.link]
        self.arrival_count += 1
        if cur is None or report.sample_tick >= cur.sample_tick:
            self.latest[report.link] = report
            return True
        return False

    def age(self, link: str, now: int) -> int:
        rep = self.latest[link]
        return now - rep.sample_tick if rep is not None else 10**9

    def reported_capacity(self, link: str) -> float:
        rep = self.latest[link]
        if rep is None:
            return 0.0
        return rep.capacity if rep.link_up else 0.0

    def effective_capacities(
        self, now: int, conservative: bool
    ) -> Dict[str, float]:
        """供算路/迁移上限使用的容量估计。

        conservative=True（安全策略）：对过期但仍报告“正常”的样本按龄
        折减，模拟“测量可能延迟或缺失”下的保守可用容量；
        conservative=False（朴素基线）：原样使用最新估计。
        """
        caps: Dict[str, float] = {}
        for lk in self.link_ids:
            rep = self.latest[lk]
            if rep is None:
                caps[lk] = 0.0
                continue
            cap = rep.capacity if rep.link_up else 0.0
            if conservative and rep.link_up:
                age = now - rep.sample_tick
                raw = cap
                if age > self.STALE_AGE_START:
                    reserve = min(
                        self.STALE_MAX_RESERVE,
                        self.STALE_RESERVE_PER_TICK * (age - self.STALE_AGE_START),
                    )
                    raw = cap * (1.0 - reserve)
                # EMA 平滑老化折减的逐 tick 抖动（同一 tick 重复调用不重复
                # 平滑）；首值直接采用，避免启动滞后。
                if self._cons_tick.get(lk) == now and lk in self._cons_smooth:
                    caps[lk] = self._cons_smooth[lk]
                    continue
                prev = self._cons_smooth.get(lk)
                smoothed = raw if prev is None else 0.5 * prev + 0.5 * raw
                self._cons_smooth[lk] = smoothed
                self._cons_tick[lk] = now
                caps[lk] = max(0.0, smoothed)
            else:
                if conservative and not rep.link_up:
                    # 故障中断是确定性硬状态：立即为 0，不做 EMA 滞后。
                    self._cons_smooth[lk] = 0.0
                    self._cons_tick[lk] = now
                caps[lk] = max(0.0, cap)
        return caps

    def latest_loads(self) -> Dict[str, float]:
        return {
            lk: (rep.load if rep is not None else 0.0)
            for lk, rep in self.latest.items()
        }
