"""网络拓扑：三个入口、核心节点、两个出口，以及带 SRLG 的链路。

模型约定
~~~~~~~~
* 链路是无向边，容量为该链路上所有方向流量之和的上限（单位 Gbps）。
* 每个入口拥有若干条显式候选路径（节点序列），入口转发进程按比例把
  需求切到这些路径上；核心节点只做沿路径转发。
* SRLG（Shared Risk Link Group，共享风险链路组）表示同一物理管道/风险，
  组内链路会在同一个回放脚本中作为“两个相关故障”先后受损。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class Link:
    id: str
    a: str
    b: str
    capacity: float          # 标称容量 Gbps
    srlg: Optional[str] = None


@dataclass(frozen=True)
class Path:
    id: str
    ingress: str
    nodes: Tuple[str, ...]
    edges: Tuple[str, ...]
    egress: str

    def uses(self, link_id: str) -> bool:
        return link_id in self.edges


class Topology:
    def __init__(
        self,
        links: Sequence[Link],
        ingresses: Sequence[str],
        egresses: Sequence[str],
        paths: Sequence[Path],
    ) -> None:
        self.links: Dict[str, Link] = {lk.id: lk for lk in links}
        self.link_ids: List[str] = [lk.id for lk in links]
        self.ingresses: List[str] = list(ingresses)
        self.egresses: List[str] = list(egresses)
        self.paths: Dict[str, Path] = {p.id: p for p in paths}
        self._paths_by_ingress: Dict[str, List[Path]] = {
            i: [p for p in paths if p.ingress == i] for i in ingresses
        }
        self._edge_map: Dict[frozenset, str] = {}
        for lk in links:
            self._edge_map[frozenset((lk.a, lk.b))] = lk.id
        self._validate()

    def _validate(self) -> None:
        for p in self.paths.values():
            if p.ingress not in self.ingresses:
                raise ValueError(f"路径 {p.id} 的入口 {p.ingress} 未知")
            if p.nodes[0] != p.ingress:
                raise ValueError(f"路径 {p.id} 首节点不是入口 {p.ingress}")
            if p.nodes[-1] not in self.egresses:
                raise ValueError(f"路径 {p.id} 末节点 {p.nodes[-1]} 不是出口")
            if len(p.nodes) - 1 != len(p.edges):
                raise ValueError(f"路径 {p.id} 节点/边数量不一致")
            for u, v, eid in zip(p.nodes, p.nodes[1:], p.edges):
                resolved = self._edge_map.get(frozenset((u, v)))
                if resolved != eid:
                    raise ValueError(
                        f"路径 {p.id} 中 {u}-{v} 应解析为 {resolved}，实际 {eid}"
                    )

    def link(self, link_id: str) -> Link:
        return self.links[link_id]

    def path(self, path_id: str) -> Path:
        return self.paths[path_id]

    def paths_of(self, ingress: str) -> List[Path]:
        return self._paths_by_ingress[ingress]

    def path_ids_of(self, ingress: str) -> List[str]:
        return [p.id for p in self._paths_by_ingress[ingress]]

    def srlg_members(self, srlg: str) -> List[str]:
        return [lk.id for lk in self.links.values() if lk.srlg == srlg]

    def as_dict(self) -> dict:
        return {
            "ingresses": self.ingresses,
            "egresses": self.egresses,
            "links": [
                {
                    "id": lk.id,
                    "endpoints": [lk.a, lk.b],
                    "capacity_gbps": lk.capacity,
                    "srlg": lk.srlg,
                }
                for lk in self.links.values()
            ],
            "paths": [
                {
                    "id": p.id,
                    "ingress": p.ingress,
                    "egress": p.egress,
                    "nodes": list(p.nodes),
                    "edges": list(p.edges),
                }
                for p in self.paths.values()
            ],
        }


def default_topology() -> Topology:
    """回放使用的基准拓扑。

    示意（容量单位 Gbps）::

        I1 ──a1(100)──┐
        I2 ──a2(100)──C1 ── L1(45) ──┐
                      │               C3 ── L4(50) ── E1
                      L3(35)         │
                      │               L2(45)  ◄── 与 L1 同属 SRLG rg-duct-7
        I3 ──a3(100)──C2 ────────────┘
                      │
                      L5(50) ── E2
        C1 ── L6(25) ── E2

    L1 与 L2 是同一物理管道 ``rg-duct-7`` 内的两条链路，构成两个相关故障；
    二者同时受损后 E1 方向完全不可达，全部流量被迫收敛到 E2 方向的
    L3/L5/L6 幸存容量上，叠加需求高峰形成可定位的超额链路。
    """
    links = [
        Link("a1", "I1", "C1", 100.0),
        Link("a2", "I2", "C1", 100.0),
        Link("a3", "I3", "C2", 100.0),
        Link("L1", "C1", "C3", 45.0, srlg="rg-duct-7"),
        Link("L2", "C2", "C3", 45.0, srlg="rg-duct-7"),
        Link("L3", "C1", "C2", 35.0),
        Link("L4", "C3", "E1", 50.0),
        Link("L5", "C2", "E2", 50.0),
        Link("L6", "C1", "E2", 25.0),
    ]

    def _path(pid: str, ingress: str, nodes: Sequence[str]) -> Path:
        edges: List[str] = []
        for u, v in zip(nodes, nodes[1:]):
            eid = next(
                lk.id for lk in links if frozenset((lk.a, lk.b)) == frozenset((u, v))
            )
            edges.append(eid)
        return Path(pid, ingress, tuple(nodes), tuple(edges), nodes[-1])

    paths = [
        # 入口 I1（挂在 C1）
        _path("I1-P-E1C3", "I1", ["I1", "C1", "C3", "E1"]),   # a1,L1,L4
        _path("I1-P-E2C2", "I1", ["I1", "C1", "C2", "E2"]),   # a1,L3,L5
        _path("I1-P-E2D", "I1", ["I1", "C1", "E2"]),           # a1,L6
        # 入口 I2（挂在 C1）
        _path("I2-P-E1C3", "I2", ["I2", "C1", "C3", "E1"]),   # a2,L1,L4
        _path("I2-P-E2C2", "I2", ["I2", "C1", "C2", "E2"]),   # a2,L3,L5
        _path("I2-P-E2D", "I2", ["I2", "C1", "E2"]),           # a2,L6
        # 入口 I3（挂在 C2）
        _path("I3-P-E1C3", "I3", ["I3", "C2", "C3", "E1"]),   # a3,L2,L4
        _path("I3-P-E2D", "I3", ["I3", "C2", "E2"]),           # a3,L5
        _path("I3-P-E2C1", "I3", ["I3", "C2", "C1", "E2"]),   # a3,L3,L6
    ]
    return Topology(links, ["I1", "I2", "I3"], ["E1", "E2"], paths)


def equal_ratios(topo: Topology, ingress: str) -> Dict[str, float]:
    """启动时的保底配置：在该入口的候选路径上均分（last-good 引导配置）。"""
    pids = topo.path_ids_of(ingress)
    w = 1.0 / len(pids)
    return {pid: w for pid in pids}
