"""命令行入口：``python3 run_replay.py`` 或 ``python3 -m tebench``。

示例
----
``python3 run_replay.py --seed 1479 --ticks 56 --out out``
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from .report import generate_all
from .replay import run_all
from .scenario import build_scenario

POLICY_CHOICES = ("safe", "uncapped", "oneshot")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_replay.py",
        description="本机流量工程试验台：两相关故障 + 需求高峰同场回放，"
                    "safe/uncapped/oneshot 三策略对比并生成中文报告与图表。",
    )
    p.add_argument("--seed", type=int, default=1479,
                   help="确定性随机种子（默认 1479，与提交标记 26.11/1479 呼应）")
    p.add_argument("--ticks", type=int, default=56,
                   help="离散回放 tick 数，每 tick 1 秒（默认 56）")
    p.add_argument("--out", default="out",
                   help="产物输出目录（默认 ./out）")
    p.add_argument("--policies", default="safe,uncapped,oneshot",
                   help="逗号分隔的策略子集，可选 safe/uncapped/oneshot")
    p.add_argument("--no-charts", action="store_true",
                   help="只生成 CSV/JSON/Markdown，不生成 SVG 图表")
    return p


def _parse_policies(raw: str) -> tuple:
    names = tuple(x.strip() for x in raw.split(",") if x.strip())
    bad = [n for n in names if n not in POLICY_CHOICES]
    if bad:
        raise SystemExit(f"未知策略 {bad}；可选：{', '.join(POLICY_CHOICES)}")
    if not names:
        raise SystemExit("至少需要一个策略")
    return names


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    policies = _parse_policies(args.policies)
    out_dir = Path(args.out)

    scenario = build_scenario(seed=args.seed, ticks=args.ticks)
    print(
        f"[tebench] 开始回放 seed={args.seed} ticks={args.ticks} "
        f"policies={','.join(policies)} out={out_dir}",
        flush=True,
    )
    results = run_all(
        seed=args.seed,
        ticks=args.ticks,
        policies=policies,
        out_root=out_dir,
        scenario=scenario,
    )
    artifacts = generate_all(
        out_dir, results, scenario, make_charts=not args.no_charts
    )

    # 中文控制台摘要
    print("\n================ 回放结果摘要 ================")
    header = f"{'策略':<10}{'总超额Gb':>10}{'峰值Gbps':>10}{'黑洞Gb':>9}" \
             f"{'交付率':>9}{'批次':>6}{'重传':>5}{'限幅批':>7}"
    print(header)
    for name in policies:
        s = results[name].summary
        bs = s["batch_stats"]
        print(
            f"{name:<10}{s['excess_volume_gb']:>10.2f}"
            f"{s['peak_excess_gbps']:>10.2f}"
            f"{s['blackhole_excess_volume_gb']:>9.2f}"
            f"{s['delivery_ratio'] * 100:>8.2f}%"
            f"{bs['batches_sent']:>6d}{bs['retries']:>5d}"
            f"{bs['cap_bind_batches']:>7d}"
        )
    safe = results.get("safe")
    if safe is not None:
        links = ", ".join(
            f"{e['link']} t{e['start_tick']}-{e['end_tick']} "
            f"{e['volume_gb']:.1f}Gb/{'黑洞' if e['cause']=='fault-blackhole' else '过载'}"
            for e in safe.episodes
        )
        print(f"\n[safe] 超额定位窗口：{links}")
    print("\n产物：")
    print(f"  报告   : {artifacts['report']}")
    print(f"  对比JSON: {artifacts['comparison']}")
    for c in artifacts["charts"]:
        print(f"  图表   : {c}")
    for name in policies:
        print(f"  策略目录: {out_dir / name}/")
    print("==============================================")
    return 0


if __name__ == "__main__":
    sys.exit(main())
