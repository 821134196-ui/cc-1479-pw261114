"""本机流量工程试验台的确定性单元/集成测试（仅标准库）。

运行：
    python3 -m unittest discover -s tests -v
或：
    python3 tests/test_tebench.py
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tebench.cli import main as cli_main  # noqa: E402
from tebench.forwarder import BatchUpdate, ForwardingProcess  # noqa: E402
from tebench.localize import localize_episodes  # noqa: E402
from tebench.replay import run_all, run_policy  # noqa: E402
from tebench.scenario import (  # noqa: E402
    build_scenario,
)
from tebench.solver import (  # noqa: E402
    _weights_cost,
    plan_slice,
    solve_ratios,
)
from tebench.telemetry import (  # noqa: E402
    EstimateBook,
    MeasurementReport,
    TelemetryPipeline,
)
from tebench.topology import default_topology, equal_ratios  # noqa: E402


def _all_weights_valid(topo, weights, tol=1e-6):
    for ing, w in weights.items():
        pids = topo.path_ids_of(ing)
        assert set(w.keys()) == set(pids), (ing, w.keys(), pids)
        vals = [w[p] for p in pids]
        assert all(isinstance(v, (int, float)) and math.isfinite(v) and v >= -1e-9
                   for v in vals), vals
        assert abs(sum(max(0.0, v) for v in vals) - 1.0) <= tol, (ing, sum(vals))


class TopologyTests(unittest.TestCase):
    def setUp(self):
        self.topo = default_topology()

    def test_shape_and_srlg(self):
        self.assertEqual(len(self.topo.link_ids), 9)
        self.assertEqual(len(self.topo.paths), 9)
        self.assertEqual(self.topo.ingresses, ["I1", "I2", "I3"])
        self.assertEqual(set(self.topo.egresses), {"E1", "E2"})
        self.assertEqual(self.topo.srlg_members("rg-duct-7"), ["L1", "L2"])

    def test_paths_resolve_and_have_three_per_ingress(self):
        for ing in self.topo.ingresses:
            paths = self.topo.paths_of(ing)
            self.assertEqual(len(paths), 3)
            for p in paths:
                self.assertEqual(p.nodes[0], ing)
                for u, v, eid in zip(p.nodes, p.nodes[1:], p.edges):
                    lk = self.topo.link(eid)
                    self.assertTrue(
                        {lk.a, lk.b} == {u, v},
                        f"路径 {p.id} 边 {eid} 不连接 {u}/{v}",
                    )

    def test_equal_ratios_bootstrap(self):
        for ing in self.topo.ingresses:
            w = equal_ratios(self.topo, ing)
            self.assertEqual(set(w), set(self.topo.path_ids_of(ing)))
            self.assertAlmostEqual(sum(w.values()), 1.0, places=12)


class ScenarioTests(unittest.TestCase):
    def test_scripted_impairment_constants(self):
        sc = build_scenario(1479, 56)
        self.assertEqual(sc.seed, 1479)
        self.assertEqual(sc.ticks, 56)
        p = sc.impairment
        self.assertEqual(p.get(12, "L1").delay, 5)
        self.assertFalse(p.get(12, "L1").lost)
        for t in range(13, 17):
            self.assertTrue(p.get(t, "L1").lost, f"L1 t{t} 应丢失")
        self.assertEqual(p.get(15, "L2").delay, 5)
        self.assertFalse(p.get(15, "L2").lost)
        for t in range(16, 20):
            self.assertTrue(p.get(t, "L2").lost, f"L2 t{t} 应丢失")
        for lk, t in [("L5", 31), ("L3", 33), ("L1", 14), ("L2", 17)]:
            self.assertTrue(p.get(t, lk).lost)

    def test_demand_and_fault_timeline(self):
        sc = build_scenario(1479, 56)
        self.assertEqual(sc.demand_at(0), {"I1": 18.0, "I2": 22.0, "I3": 16.0})
        self.assertEqual(sc.demand_at(24), {"I1": 26.0, "I2": 30.0, "I3": 22.0})
        plateau = sc.demand_at(30)
        self.assertEqual(sum(plateau.values()), 102.0)
        self.assertEqual(sc.demand_at(38), plateau)
        self.assertEqual(sc.demand_at(39)["I1"], 26.0)
        self.assertEqual(sc.demand_at(42), {"I1": 18.0, "I2": 22.0, "I3": 16.0})
        self.assertEqual(sc.down_links_at(11), set())
        self.assertEqual(sc.down_links_at(12), {"L1"})
        self.assertEqual(sc.down_links_at(14), {"L1"})
        self.assertEqual(sc.down_links_at(15), {"L1", "L2"})

    def test_same_seed_rebuild_is_identical(self):
        a = build_scenario(1479, 56)
        b = build_scenario(1479, 56)
        self.assertEqual(a.impairment._plan, b.impairment._plan)
        self.assertEqual(a.demand_steps, b.demand_steps)
        self.assertEqual(a.faults, b.faults)

    def test_control_drop_filter_is_once_and_selective(self):
        f = build_scenario(1479, 56).make_control_drop_filter()
        self.assertFalse(f({"kind": "batch", "ingress": "I2", "sent_tick": 42}))
        self.assertFalse(f({"kind": "ack", "ingress": "I1", "sent_tick": 42}))
        self.assertFalse(f({"kind": "ack", "ingress": "I2", "sent_tick": 41}))
        self.assertTrue(f({"kind": "ack", "ingress": "I2", "sent_tick": 42}))
        self.assertFalse(f({"kind": "ack", "ingress": "I2", "sent_tick": 50}))


class TelemetryTests(unittest.TestCase):
    def _book_with(self):
        topo = default_topology()
        book = EstimateBook(topo.link_ids)
        book.seed_snapshot(0, {lk: topo.link(lk).capacity for lk in topo.link_ids})
        return topo, book

    def test_bootstrap_first_value_direct_and_stable_same_tick(self):
        _, book = self._book_with()
        caps = book.effective_capacities(0, conservative=True)
        self.assertAlmostEqual(caps["L6"], 25.0, places=9)
        again = book.effective_capacities(0, conservative=True)
        self.assertEqual(caps, again)  # 同 tick 不重复 EMA

    def test_aging_reserve_and_ema(self):
        _, book = self._book_with()
        book.update(MeasurementReport(
            "L1", 0, 0, 0, True, 45.0, 0.0))
        # age=4：折减 6% -> 42.3；首值直接采用
        c4 = book.effective_capacities(4, conservative=True)
        self.assertAlmostEqual(c4["L1"], 42.3, places=6)
        # age=5：raw=45*(1-0.12)=39.6；EMA(0.5*42.3+0.5*39.6)=40.95
        c5 = book.effective_capacities(5, conservative=True)
        self.assertAlmostEqual(c5["L1"], 40.95, places=6)
        # 非保守口径不老化
        raw = book.effective_capacities(5, conservative=False)
        self.assertAlmostEqual(raw["L1"], 45.0, places=9)

    def test_down_report_immediate_zero_and_resets_smoother(self):
        _, book = self._book_with()
        book.update(MeasurementReport(
            "L1", 12, 12, 0, False, 0.0, 0.0))
        caps = book.effective_capacities(12, conservative=True)
        self.assertEqual(caps["L1"], 0.0)
        self.assertEqual(book._cons_smooth["L1"], 0.0)
        # 之后即使再来一个正常旧样本（乱序/旧样本不覆盖），硬状态仍由最新样本决定
        book.update(MeasurementReport(
            "L1", 13, 11, 0, True, 45.0, 0.0))  # sample_tick=11 < 12 -> 忽略
        self.assertFalse(book.update(MeasurementReport(
            "L1", 13, 11, 0, True, 45.0, 0.0)))
        self.assertEqual(book.effective_capacities(13, conservative=False)["L1"], 0.0)

    def test_pipeline_delay_and_loss(self):
        plan = build_scenario(1479, 56).impairment
        pipe = TelemetryPipeline(plan)
        lost_rep = MeasurementReport("L1", 13, 13, 0, False, 0.0, 0.0)
        pipe.emit(lost_rep, plan.get(13, "L1"))  # 脚本化丢失
        self.assertEqual(len(pipe.lost), 1)
        self.assertEqual(pipe.trace[-1]["lost"], 1)

        delayed = MeasurementReport("L1", 12, 12, 0, False, 0.0, 0.0)
        pipe.emit(delayed, plan.get(12, "L1"))  # delay=5 -> 17 到达
        self.assertEqual(pipe.due(16), [])
        due17 = pipe.due(17)
        self.assertEqual(len(due17), 1)
        self.assertIs(due17[0], delayed)


class SolverTests(unittest.TestCase):
    def setUp(self):
        self.topo = default_topology()
        self.demands = {"I1": 34.0, "I2": 38.0, "I3": 30.0}
        self.caps = {lk: self.topo.link(lk).capacity for lk in self.topo.link_ids}

    def test_weights_valid_and_deterministic(self):
        w1 = solve_ratios(self.demands, self.topo, self.caps)
        w2 = solve_ratios(self.demands, self.topo, self.caps)
        _all_weights_valid(self.topo, w1)
        self.assertEqual(w1, w2)

    def test_solver_beats_equal_split(self):
        w = solve_ratios(self.demands, self.topo, self.caps)
        equal = {i: equal_ratios(self.topo, i) for i in self.topo.ingresses}

        def as_vec(wmap):
            return {i: [wmap[i][p] for p in self.topo.path_ids_of(i)]
                    for i in self.topo.ingresses}

        c_w = _weights_cost(as_vec(w), self.demands, self.topo, self.caps)
        c_eq = _weights_cost(as_vec(equal), self.demands, self.topo, self.caps)
        self.assertLessEqual(c_w, c_eq + 1e-9)

    def test_dead_links_avoided_after_correlated_cuts(self):
        caps = dict(self.caps)
        caps["L1"] = 0.0
        caps["L2"] = 0.0
        w = solve_ratios(self.demands, self.topo, caps)
        # 经过断链的 E1 方向三条路径权重应被压到数值零
        for pid in ("I1-P-E1C3", "I2-P-E1C3", "I3-P-E1C3"):
            ing = pid.split("-")[0]
            self.assertLess(w[ing][pid], 1e-6, (pid, w[ing]))
        _all_weights_valid(self.topo, w)
        # 幸存 E2 方向承担全部流量
        self.assertGreater(w["I3"]["I3-P-E2D"] + w["I3"]["I3-P-E2C1"], 0.999)

    def test_peak_shortage_is_distributed_not_concentrated(self):
        caps = dict(self.caps)
        caps["L1"] = caps["L2"] = 0.0
        w = solve_ratios(self.demands, self.topo, caps)
        # 102 Gbps 需求 vs E2 出口 75：求解后 L5/L6/L3 负载都应被使用，
        # 且单条幸存链路的利用率不至于极端集中（代价函数的直接性质）。
        loads = {lk: 0.0 for lk in self.topo.link_ids}
        for ing in self.topo.ingresses:
            for p in self.topo.paths_of(ing):
                for lk in p.edges:
                    loads[lk] += self.demands[ing] * w[ing][p.id]
        self.assertGreater(loads["L5"], 40.0)
        self.assertGreater(loads["L6"], 15.0)


class CapSliceTests(unittest.TestCase):
    def setUp(self):
        self.topo = default_topology()
        self.demands = {"I1": 18.0, "I2": 22.0, "I3": 16.0}
        self.applied = {i: equal_ratios(self.topo, i) for i in self.topo.ingresses}
        self.caps = {lk: self.topo.link(lk).capacity for lk in self.topo.link_ids}
        self.i1_cur = dict(self.applied["I1"])

    def _slice(self, target, caps=None, **kw):
        return plan_slice(
            self.topo, "I1", self.i1_cur, target, self.demands,
            self.applied, caps or self.caps, **kw
        )

    def test_headroom_ceiling_binds_and_projects_to_capacity(self):
        target = {pid: 0.0 for pid in self.topo.path_ids_of("I1")}
        target["I1-P-E2D"] = 1.0  # I1 全部迁到 L6
        proposed, info = self._slice(target)
        #  boot 混合状态下 L6 承载 I1 6 + I2 22/3 + I3 16/3 = 56/3 ≈ 18.667；
        #  I1 全量迁到 E2D 的增量 D_L6 = 18*(1-1/3)=12；
        #  α=(25-56/3)/12 = 19/36 ≈ 0.5278
        self.assertAlmostEqual(info["alpha"], (25.0 - 56.0 / 3.0) / 12.0,
                               places=5)
        self.assertEqual(info["binding_link"], "L6")
        self.assertEqual(info["binding_reason"], "headroom-ceiling")
        self.assertTrue(info["cap_bound"])
        self.assertAlmostEqual(info["proj_capped"]["L6"], 25.0, places=6)
        self.assertAlmostEqual(info["proj_full"]["L6"], 56.0 / 3.0 + 12.0, places=6)
        self.assertTrue(info["would_exceed_without_cap"])
        _all_weights_valid(self.topo, {"I1": proposed})

    def test_step_rate_backstop_when_already_over_ceiling(self):
        caps = dict(self.caps)
        caps["L6"] = 10.0  # 当前 L6 负载 13.333 已越过护栏
        target = {pid: 0.0 for pid in self.topo.path_ids_of("I1")}
        target["I1-P-E2D"] = 1.0
        proposed, info = self._slice(target, caps=caps)
        self.assertIn("L6", info["guard_breached"])
        self.assertEqual(info["binding_reason"], "step-rate-backstop")
        # α = 0.15*c/D = 1.5/12 = 0.125；本批 L6 新增恰为 1.5 = 0.15c
        self.assertAlmostEqual(info["alpha"], 0.125, places=6)
        self.assertAlmostEqual(
            info["proj_capped"]["L6"] - info["load_cur"]["L6"], 1.5, places=6)
        _all_weights_valid(self.topo, {"I1": proposed})

    def test_dead_link_triggers_progress_floor(self):
        caps = dict(self.caps)
        caps["L6"] = 0.0
        target = {pid: 0.0 for pid in self.topo.path_ids_of("I1")}
        target["I1-P-E2D"] = 1.0
        _, info = self._slice(target, caps=caps)
        self.assertEqual(info["binding_reason"], "dead-link-block")
        self.assertTrue(info["progress_floor"])
        self.assertAlmostEqual(info["alpha"], 0.1, places=9)
        self.assertEqual(info["limit_reason"], "progress-floor")

    def test_disabled_cap_means_full_step(self):
        caps = dict(self.caps)
        caps["L6"] = 10.0
        target = {pid: 0.0 for pid in self.topo.path_ids_of("I1")}
        target["I1-P-E2D"] = 1.0
        proposed, info = self._slice(target, caps=caps, cap_enabled=False)
        self.assertEqual(info["alpha"], 1.0)
        self.assertFalse(info["cap_bound"])
        self.assertEqual(info["limit_reason"], "disabled")
        self.assertAlmostEqual(proposed["I1-P-E2D"], 1.0, places=9)

    def test_no_gap_target_returns_current(self):
        proposed, info = self._slice(dict(self.i1_cur))
        self.assertEqual(info["alpha"], 1.0)
        self.assertFalse(info["cap_bound"])
        for pid in self.i1_cur:
            self.assertAlmostEqual(proposed[pid], self.i1_cur[pid], places=9)


class ForwarderTests(unittest.TestCase):
    def setUp(self):
        self.topo = default_topology()
        self.fwd = ForwardingProcess("I1", self.topo)
        self.pids = self.topo.path_ids_of("I1")

    def _batch(self, seq=1, bid="B0001", ratios=None, ingress="I1", tick=0):
        return BatchUpdate(
            batch_id=bid, campaign_id="C01", seq=seq, ingress=ingress,
            config_version="cfg-v1",
            ratios=dict(ratios or {"I1-P-E1C3": 0.1, "I1-P-E2C2": 0.2,
                                   "I1-P-E2D": 0.7}),
            sent_tick=tick,
        )

    def test_boot_last_good_and_valid_apply_atomic(self):
        boot = equal_ratios(self.topo, "I1")
        self.assertEqual(self.fwd.active_ratios, boot)
        self.assertEqual(self.fwd.active_version, "boot")
        b = self._batch()
        ack = self.fwd.receive(b, 0, 18.0)
        self.assertTrue(ack.ok, ack.reason)
        self.assertEqual(self.fwd.apply_count, 1)
        self.assertEqual(self.fwd.active_version, "cfg-v1")
        self.assertAlmostEqual(self.fwd.active_ratios["I1-P-E2D"], 0.7, places=9)
        self.assertEqual(self.fwd.last_good_ratios, self.fwd.active_ratios)
        self.assertTrue(math.isclose(sum(ack.applied.values()), 1.0, abs_tol=1e-9))
        # 批次字典事后被修改不影响已提交配置（提交时做了全新字典拷贝）
        b.ratios["I1-P-E2D"] = 999.0
        self.assertAlmostEqual(self.fwd.active_ratios["I1-P-E2D"], 0.7, places=9)

    def test_wrong_ingress_nack_keeps_old_config(self):
        old = dict(self.fwd.active_ratios)
        ack = self.fwd.receive(self._batch(ingress="I2"), 0, 18.0)
        self.assertFalse(ack.ok)
        self.assertIn("入口", ack.reason)
        self.assertEqual(self.fwd.active_ratios, old)
        self.assertEqual(self.fwd.apply_count, 0)
        self.assertEqual(ack.applied, old)  # NACK 回带当前（旧）快照
        self.assertEqual(len(self.fwd.rejections), 1)

    def test_bad_weight_sum_and_keys_nack(self):
        old = dict(self.fwd.active_ratios)
        ack = self.fwd.receive(self._batch(ratios={
            "I1-P-E1C3": 0.5, "I1-P-E2C2": 0.5}), 0, 18.0)  # 缺路径
        self.assertFalse(ack.ok)
        self.assertEqual(self.fwd.active_ratios, old)
        ack2 = self.fwd.receive(self._batch(bid="B0002", ratios={
            "I1-P-E1C3": 0.1, "I1-P-E2C2": 0.1, "I1-P-E2D": 0.1}), 1, 18.0)
        self.assertFalse(ack2.ok)  # 和 0.3 != 1
        self.assertEqual(self.fwd.active_ratios, old)

    def test_negative_and_nan_rejected(self):
        for bad in ({"I1-P-E1C3": -0.1, "I1-P-E2C2": 0.6, "I1-P-E2D": 0.5},
                    {"I1-P-E1C3": float("nan"), "I1-P-E2C2": 0.5,
                     "I1-P-E2D": 0.5}):
            ack = self.fwd.receive(self._batch(bid=f"B{len(self.fwd.rejections)}",
                                               ratios=bad), 0, 18.0)
            self.assertFalse(ack.ok)
        self.assertEqual(self.fwd.apply_count, 0)

    def test_seq_fence(self):
        self.fwd.receive(self._batch(seq=5, bid="B0005"), 5, 18.0)
        applied = dict(self.fwd.active_ratios)
        # 同 seq 但新 batch_id -> 版本栅栏拒绝
        ack = self.fwd.receive(self._batch(seq=5, bid="B0006",
                                           ratios={"I1-P-E1C3": 0.0,
                                                   "I1-P-E2C2": 0.0,
                                                   "I1-P-E2D": 1.0}), 6, 18.0)
        self.assertFalse(ack.ok)
        self.assertIn("版本栅栏", ack.reason)
        self.assertEqual(self.fwd.active_ratios, applied)
        # 更旧 seq 同样拒绝
        ack2 = self.fwd.receive(self._batch(seq=4, bid="B0007"), 7, 18.0)
        self.assertFalse(ack2.ok)
        self.assertEqual(self.fwd.apply_count, 1)

    def test_duplicate_batch_is_idempotent(self):
        b = self._batch(seq=1, bid="B0001")
        a1 = self.fwd.receive(b, 0, 18.0)
        self.assertTrue(a1.ok and not a1.duplicate)
        active_after_first = dict(self.fwd.active_ratios)
        # 重传同一批次（同 batch_id/seq/内容）
        a2 = self.fwd.receive(self._batch(seq=1, bid="B0001"), 2, 18.0)
        self.assertTrue(a2.ok)
        self.assertTrue(a2.duplicate)
        self.assertEqual(a2.reason, "duplicate-idempotent-ack")
        self.assertEqual(self.fwd.apply_count, 1)  # 没有二次提交
        self.assertEqual(self.fwd.active_ratios, active_after_first)
        self.assertEqual(a2.applied, active_after_first)


class ProtocolReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sc = build_scenario(1479, 56)
        cls.safe = run_policy("safe", cls.sc)
        cls.uncapped = run_policy("uncapped", cls.sc)
        cls.oneshot = run_policy("oneshot", cls.sc)

    def test_safe_anchor_metrics_and_protocol(self):
        s = self.safe.summary
        self.assertAlmostEqual(s["excess_volume_gb"], 477.614, delta=0.05)
        self.assertAlmostEqual(s["delivery_ratio"], 0.8771, delta=0.001)
        self.assertEqual(s["blackhole_excess_volume_gb"], 121.758)
        bs = s["batch_stats"]
        self.assertEqual(bs["batches_sent"], 24)
        self.assertEqual(bs["acks_ok"], 24)
        self.assertEqual(bs["acks_nack"], 0)
        self.assertEqual(bs["timeouts_giveup"], 0)
        self.assertEqual(bs["retries"], 1)
        self.assertEqual(bs["cap_bind_batches"], 3)
        self.assertAlmostEqual(bs["min_alpha"], 0.045126, delta=1e-4)

        recs = self.safe.batch_records
        seqs = [b["seq"] for b in recs]
        self.assertEqual(seqs, list(range(1, 25)))
        self.assertEqual(len({b["batch_id"] for b in recs}), 24)
        b22 = next(b for b in recs if b["batch_id"] == "B0022")
        self.assertEqual(b22["ingress"], "I2")
        self.assertEqual(b22["sent_tick"], 42)
        self.assertEqual(b22["retries"], 1)
        self.assertTrue(b22["duplicate_ack"])
        self.assertEqual(b22["ack_tick"], 45)

        kinds = [(e["tick"], e["kind"], e.get("batch_id")) for e in self.safe.rec.events]
        self.assertIn((42, "control_ack_dropped", "B0022"), kinds)
        self.assertIn((44, "batch_retransmit", "B0022"), kinds)
        ack_events = [e for e in self.safe.rec.events
                       if e["kind"] == "batch_ack" and e.get("batch_id") == "B0022"]
        self.assertTrue(any(e.get("duplicate") for e in ack_events))
        self.assertFalse(any(e["kind"] == "batch_nack" for e in self.safe.rec.events))
        self.assertFalse(any(e["kind"] == "batch_timeout_giveup"
                             for e in self.safe.rec.events))

    def test_safe_data_plane_shape_and_valid_ratios(self):
        ts = self.safe.rec.timeseries
        self.assertEqual(len(ts), 56 * 9)
        for r in ts:
            for k in ("load", "excess", "util", "drop_frac"):
                v = r[k]
                self.assertTrue(v is None or (isinstance(v, (int, float))
                                              and math.isfinite(v)), (r, k))
            self.assertGreaterEqual(r["excess"], -1e-9)
        for b in self.safe.batch_records:
            _all_weights_valid(self.sc.topology, {b["ingress"]: b["ratios"]})

    def test_uncapped_ablation_has_t21_spike_and_more_excess(self):
        s = self.uncapped.summary
        self.assertEqual(s["batch_stats"]["cap_bind_batches"], 0)
        self.assertGreater(s["excess_volume_gb"], self.safe.summary["excess_volume_gb"])
        t21 = [e for e in self.uncapped.episodes
               if e["link"] == "L6" and e["start_tick"] == 21 and e["end_tick"] == 21]
        self.assertEqual(len(t21), 1)
        self.assertAlmostEqual(t21[0]["volume_gb"], 10.874, delta=0.01)
        safe_l6_t21 = [r for r in self.safe.rec.timeseries
                       if r["link"] == "L6" and r["tick"] == 21][0]
        self.assertLess(safe_l6_t21["excess"], 1e-6)

    def test_oneshot_no_retry_on_dropped_ack(self):
        bs = self.oneshot.summary["batch_stats"]
        self.assertEqual(bs["batches_sent"], 24)   # 8 个 campaign × 3 入口
        self.assertEqual(bs["acks_ok"], 23)         # 一次脚本化 ACK 丢失
        self.assertEqual(bs["retries"], 0)
        self.assertEqual(bs["timeouts_giveup"], 0)
        kinds = [e["kind"] for e in self.oneshot.rec.events]
        self.assertIn("oneshot_full_push", kinds)
        self.assertIn("control_ack_dropped", kinds)
        self.assertNotIn("batch_retransmit", kinds)
        drop = [e for e in self.oneshot.rec.events
                if e["kind"] == "control_ack_dropped"][0]
        self.assertEqual(drop["batch_id"], "B0023")
        self.assertEqual(drop["ingress"], "I2")

    def test_episode_attribution_covers_fault_links(self):
        by_link = {e["link"]: e for e in self.safe.episodes}
        self.assertEqual(by_link["L1"]["cause"], "fault-blackhole")
        self.assertEqual(by_link["L2"]["cause"], "fault-blackhole")
        self.assertAlmostEqual(by_link["L1"]["volume_gb"], 100.036, delta=0.05)
        l1_attr = {(c["ingress"], c["path"]): c["share_pct"]
                   for c in by_link["L1"]["all_contributors"]}
        self.assertIn(("I1", "I1-P-E1C3"), l1_attr)
        self.assertIn(("I2", "I2-P-E1C3"), l1_attr)
        # 归因份额之和约 100%
        total_share = sum(c["share_pct"] for c in by_link["L5"]["all_contributors"])
        self.assertAlmostEqual(total_share, 100.0, delta=0.2)


class ReplayArtifactAndDeterminismTests(unittest.TestCase):
    def test_run_all_deterministic_and_writes_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "out"
            r1 = run_all(seed=1479, ticks=56, out_root=root)
            self.assertTrue((root / "safe" / "timeseries.csv").exists())
            for name in ("timeseries.csv", "flow_rates.csv", "telemetry_trace.csv",
                         "batches.csv", "batches.json", "events.jsonl",
                         "run_meta.json", "overload_episodes.csv",
                         "excess_attribution.csv", "link_excess_summary.csv"):
                self.assertTrue((root / "safe" / name).exists(), name)
            # CSV 行数：timeseries 504 行（56 tick × 9 链路）+ 表头
            lines = (root / "safe" / "timeseries.csv").read_text().strip().splitlines()
            self.assertEqual(len(lines), 505)
            events = [json.loads(l) for l in
                      (root / "safe" / "events.jsonl").read_text().splitlines()]
            self.assertTrue(any(e["kind"] == "replay_start" for e in events))

        r2 = run_all(seed=1479, ticks=56)
        for name in ("safe", "uncapped", "oneshot"):
            self.assertEqual(r1[name].summary, r2[name].summary)
            self.assertEqual(r1[name].episodes, r2[name].episodes)

    def test_localize_empty_when_no_excess(self):
        topo = default_topology()
        rows = [{"tick": t, "link": lk, "excess": 0.0}
                for t in range(56) for lk in topo.link_ids]
        flow = [{"tick": t, "path": p.id, "rate": 1.0}
                for t in range(56) for p in topo.paths.values()]
        eps = localize_episodes(rows, flow, build_scenario(1479, 56))
        self.assertEqual(eps, [])


class CliIntegrationTests(unittest.TestCase):
    def test_cli_subset_writes_report_and_json(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "subset"
            rc = cli_main(["--out", str(out), "--policies", "safe", "--no-charts"])
            self.assertEqual(rc, 0)
            self.assertTrue((out / "REPORT.md").exists())
            comp = json.loads((out / "comparison.json").read_text(encoding="utf-8"))
            self.assertEqual(comp["meta"]["seed"], 1479)
            self.assertIn("safe", comp["policies"])
            self.assertNotIn("oneshot", comp["policies"])
            report = (out / "REPORT.md").read_text(encoding="utf-8")
            for token in ("rg-duct-7", "B0022", "plan_slice", "unittest"):
                self.assertIn(token, report)

    def test_cli_full_writes_svg_charts(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "full"
            rc = cli_main(["--out", str(out)])
            self.assertEqual(rc, 0)
            for name in ("chart_heatmap_safe.svg", "chart_stack_safe.svg",
                         "chart_metrics_compare.svg"):
                p = out / name
                self.assertTrue(p.exists() and p.stat().st_size > 1000, name)
                ET.parse(p)  # XML 良构
            json.loads((out / "comparison.json").read_text(encoding="utf-8"))

    def test_top_level_entrypoint_subprocess(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "cli"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "run_replay.py"),
                 "--out", str(out), "--policies", "safe", "--no-charts"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((out / "REPORT.md").exists())
            self.assertIn("safe", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
