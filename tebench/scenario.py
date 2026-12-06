"""确定性回放脚本（scenario）。

同一场回放包含三类剧情，且对所有对比策略使用**完全相同**的事件与测量
损伤计划（延迟/缺失只取决于 tick/链路/序号，与策略无关；测量负载数值
则由各策略自己的数据面产生）：

1. 三个入口 I1/I2/I3 各自按时间表发布需求（含 t=24..42 的需求高峰）；
2. 两个相关故障：SRLG ``rg-duct-7`` 内的 L1 在 t=12 中断、L2 在 t=15
   中断（同一物理管道的两次相关受损）；
3. 出口/链路测量报告存在确定性的延迟与缺失，故障窗口与高峰拥塞窗口内
   损伤加重；控制面另有一次脚本化 ACK 丢失，用于检验逐批确认的重传。

固定随机种子（默认 1479，呼应环境标记 26.11/1479）保证回放可复现。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .topology import Topology, default_topology

DT_SECONDS = 1.0  # 一个 tick = 1 秒；速率 Gbps 时，一个 tick 的流量为 1 Gb


@dataclass(frozen=True)
class DemandStep:
    tick: int
    demands: Dict[str, float]  # 入口 -> Gbps，自该 tick 起恒定


@dataclass(frozen=True)
class FaultEvent:
    tick: int
    link: str
    kind: str          # "correlated-cut"
    note: str


@dataclass(frozen=True)
class Impairment:
    lost: bool = False
    delay: int = 1     # 送达 tick = 发射 tick + delay（未丢失时）


# 需求脚本：基线 -> 高峰斜坡 -> 峰值平台 -> 回落
DEMAND_STEPS: List[DemandStep] = [
    DemandStep(0, {"I1": 18.0, "I2": 22.0, "I3": 16.0}),
    DemandStep(24, {"I1": 26.0, "I2": 30.0, "I3": 22.0}),
    DemandStep(27, {"I1": 32.0, "I2": 34.0, "I3": 27.0}),
    DemandStep(30, {"I1": 34.0, "I2": 38.0, "I3": 30.0}),  # 高峰平台 30..38
    DemandStep(39, {"I1": 26.0, "I2": 30.0, "I3": 22.0}),
    DemandStep(42, {"I1": 18.0, "I2": 22.0, "I3": 16.0}),
]

FAULT_EVENTS: List[FaultEvent] = [
    FaultEvent(12, "L1", "correlated-cut",
               "SRLG rg-duct-7：C1-C3 纤芯被挖断（相关故障 1）"),
    FaultEvent(15, "L2", "correlated-cut",
               "同一管道 rg-duct-7 内 C2-C3 纤芯相继中断（相关故障 2）"),
]

# 测量损伤脚本窗口
FAULT_WINDOW_L1 = range(12, 17)   # L1 在 t=12..16 的报告
FAULT_WINDOW_L2 = range(15, 20)   # L2 在 t=15..19 的报告
PEAK_WINDOW = range(24, 41)       # 高峰斜坡/平台/回落初期
CONGESTED_LINKS = ("L3", "L5", "L6")
SCRIPTED_LOSSES = {("L5", 31), ("L3", 33), ("L1", 14), ("L2", 17)}

TOTAL_TICKS = 56


class ImpairmentPlan:
    """每个 (tick, link, seq) 一份测量报告的延迟/丢失计划（不可变）。"""

    def __init__(self, plan: Dict[Tuple[int, str, int], Impairment]):
        self._plan = plan

    def get(self, tick: int, link: str, seq: int = 0) -> Impairment:
        return self._plan[(tick, link, seq)]

    @classmethod
    def build(cls, seed: int, ticks: int, link_ids: List[str]) -> "ImpairmentPlan":
        rng = random.Random(seed)
        plan: Dict[Tuple[int, str, int], Impairment] = {}
        for t in range(ticks):
            for lk in link_ids:
                imp = cls._one(rng, t, lk)
                plan[(t, lk, 0)] = imp
        return cls(plan)

    @staticmethod
    def _one(rng: random.Random, t: int, lk: str) -> Impairment:
        # --- 脚本化的故障测量缺口：故障链路的关键“中断”报告延迟送达，
        #     其后若干报告直接缺失，形成延迟 + 缺失叠加。 ---
        if lk == "L1" and t in FAULT_WINDOW_L1:
            if t == 12:
                return Impairment(lost=False, delay=5)   # 中断报告 t=17 才到
            return Impairment(lost=True, delay=0)       # t=13..16 报告缺失
        if lk == "L2" and t in FAULT_WINDOW_L2:
            if t == 15:
                return Impairment(lost=False, delay=5)   # 中断报告 t=20 才到
            return Impairment(lost=True, delay=0)
        if (lk, t) in SCRIPTED_LOSSES:
            return Impairment(lost=True, delay=0)
        # --- 高峰期间关键幸存链路的测量通道拥塞：延迟加大、丢失率升高 ---
        if lk in CONGESTED_LINKS and t in PEAK_WINDOW:
            if rng.random() < 0.22:
                return Impairment(lost=True, delay=0)
            return Impairment(lost=False, delay=2 + rng.randint(0, 2))
        # --- 常态：1~2 tick 延迟，约 8% 随机缺失 ---
        if rng.random() < 0.08:
            return Impairment(lost=True, delay=0)
        return Impairment(lost=False, delay=1 + rng.randint(0, 1))


@dataclass
class Scenario:
    seed: int = 1479
    ticks: int = TOTAL_TICKS
    dt: float = DT_SECONDS
    topology: Topology = field(default_factory=default_topology)
    demand_steps: List[DemandStep] = field(default_factory=lambda: list(DEMAND_STEPS))
    faults: List[FaultEvent] = field(default_factory=lambda: list(FAULT_EVENTS))
    impairment: Optional[ImpairmentPlan] = None
    title: str = "两相关故障 + 需求高峰 同场回放（seed=1479）"

    def __post_init__(self) -> None:
        if self.impairment is None:
            self.impairment = ImpairmentPlan.build(
                self.seed, self.ticks, self.topology.link_ids
            )

    # ---- 需求与故障的时间查询 ----
    def demand_at(self, t: int) -> Dict[str, float]:
        current = dict(self.demand_steps[0].demands)
        for step in self.demand_steps:
            if step.tick <= t:
                current = dict(step.demands)
            else:
                break
        return current

    def demand_events_at(self, t: int) -> List[DemandStep]:
        return [s for s in self.demand_steps if s.tick == t]

    def fault_events_at(self, t: int) -> List[FaultEvent]:
        return [f for f in self.faults if f.tick == t]

    def down_links_at(self, t: int) -> set:
        return {f.link for f in self.faults if f.tick <= t}

    def make_control_drop_filter(
        self, on_drop: Optional[Callable[[dict, int], None]] = None
    ) -> Callable[[dict], bool]:
        """构造每个运行独立的控制面 ACK 丢弃过滤器（脚本化一次丢 ACK）。

        规则：丢弃 t>=42（需求回落恢复窗口）之后、第一个发往入口 I2 的
        ACK（模拟一次确认丢失，用以验证控制器超时重传与转发进程幂等去重；
        放在恢复窗口以免干扰故障反应与高峰对比的主指标）。返回 True 表示
        丢弃。每个 policy 运行调用一次，因此三个策略各自拥有独立状态。
        """
        state = {"dropped": False}

        def _filter(ack: dict) -> bool:
            if state["dropped"]:
                return False
            if ack.get("kind") != "ack":
                return False
            if ack.get("ingress") != "I2":
                return False
            if ack.get("sent_tick", 0) < 42:
                return False
            state["dropped"] = True
            if on_drop is not None:
                on_drop(ack, ack.get("ack_tick", -1))
            return True

        return _filter


def build_scenario(seed: int = 1479, ticks: int = TOTAL_TICKS) -> Scenario:
    return Scenario(seed=seed, ticks=ticks)
