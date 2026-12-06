"""运行记录器：收集逐 tick 时序、流速率、事件、批次与测量轨迹。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional


class Recorder:
    def __init__(self, policy: str, seed: int, ticks: int):
        self.policy = policy
        self.seed = seed
        self.ticks = ticks
        self.events: List[dict] = []
        self.timeseries: List[dict] = []
        self.flow_rates: List[dict] = []
        self.telemetry_trace: List[dict] = []
        self.control_drops: List[dict] = []

    def event(self, tick: int, kind: str, **fields: Any) -> None:
        row = {"tick": tick, "kind": kind}
        row.update(fields)
        # 确保可 JSON 序列化
        self.events.append(_jsonable(row))

    def record_timeseries(self, rows: List[dict], flow_rows: List[dict]) -> None:
        self.timeseries.extend(rows)
        self.flow_rates.extend(flow_rows)

    def record_telemetry_trace(self, trace: List[dict]) -> None:
        self.telemetry_trace.extend(trace)

    def write(self, out_dir: Path, batch_records: List[dict],
              controller_stats: dict, run_meta: dict) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        _write_csv(out_dir / "timeseries.csv",
                   ["tick", "link", "up", "cap_actual", "load", "excess",
                    "util", "drop_frac"],
                   self.timeseries)
        _write_csv(out_dir / "flow_rates.csv",
                   ["tick", "ingress", "path", "rate"],
                   self.flow_rates)
        _write_csv(out_dir / "telemetry_trace.csv",
                   ["link", "emit_tick", "sample_tick", "arrive_tick",
                    "lost", "delay", "capacity", "load", "link_up"],
                   self.telemetry_trace)
        _write_csv(out_dir / "batches.csv",
                   ["batch_id", "seq", "campaign_id", "config_version",
                    "ingress", "sent_tick", "ack_tick", "status", "retries",
                    "duplicate_ack", "alpha", "alpha_cap", "binding_link",
                    "cap_bound", "limit_reason", "progress_floor",
                    "would_exceed_without_cap", "reason"],
                   batch_records)
        with (out_dir / "events.jsonl").open("w", encoding="utf-8") as f:
            for ev in self.events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        with (out_dir / "batches.json").open("w", encoding="utf-8") as f:
            json.dump(batch_records, f, ensure_ascii=False, indent=2)
        with (out_dir / "run_meta.json").open("w", encoding="utf-8") as f:
            json.dump({"meta": run_meta, "stats": controller_stats},
                      f, ensure_ascii=False, indent=2)


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, float):
        return round(obj, 6)
    return obj


def _write_csv(path: Path, header: List[str], rows: List[dict]) -> None:
    import csv
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
