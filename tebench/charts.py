"""零依赖 SVG 图表生成（标准库字符串拼装）。

三张图均为自包含 SVG（内联 ``<title>`` 提供逐标记悬停提示，Markdown
表格 / CSV 作为可访问的数据视图）：

* :func:`heatmap_svg`     —— 安全策略逐链路 × 逐 tick 的超额热力图（顺序色阶）；
* :func:`stacked_excess_svg` —— 安全策略按链路堆叠的超额时间序列（分类色）；
* :func:`metrics_compare_svg` —— 三策略关键指标小多联条形图（每面板独立量纲）。

配色取自 dataviz 技能的参考调色板（light surface ``#fcfcfb``），
分类色顺序已经过 CVD / 正常视觉校验。
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

from .topology import default_topology

# ---- 调色板（dataviz reference, light mode，已通过 validate_palette） ----
SURFACE = "#fcfcfb"
PAGE = "#f9f9f7"
INK = "#0b0b0b"
INK_2 = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
BASELINE = "#c3c2b7"
CRIT = "#d03b3b"          # status critical（仅用于故障标注线）
WARN = "#eda100"          # categorical slot 4（同时用于高峰窗底色）

# 策略固定配色（slot 1..3，all-pairs 校验通过）：safe / uncapped / oneshot
POLICY_COLORS = {
    "safe": "#2a78d6",        # slot 1 blue
    "uncapped": "#eb6834",    # slot 2 orange
    "oneshot": "#1baf7a",     # slot 3 aqua
}
POLICY_LABELS = {
    "safe": "safe 分批限幅",
    "uncapped": "uncapped 不限幅消融",
    "oneshot": "oneshot 一次性基线",
}

# 堆叠图中 5 条超额链路的固定配色与堆叠顺序（自底向上 = 调色板相邻 slot
# 1..5，保证相邻段为校验通过的相邻色对；颜色随链路实体固定）。
STACK_LINKS = ["L5", "L6", "L3", "L2", "L1"]
STACK_COLORS = {
    "L5": "#2a78d6",   # slot 1 blue  （C2–E2, 50，高峰主瓶颈）
    "L6": "#eb6834",   # slot 2 orange（C1–E2, 25）
    "L3": "#1baf7a",   # slot 3 aqua  （C1–C2, 35 耦合）
    "L2": "#eda100",   # slot 4 yellow（SRLG 故障 2，C2–C3, 45）
    "L1": "#e87ba4",   # slot 5 magenta（SRLG 故障 1，C1–C3, 45）
}

# 蓝色顺序色阶（dataviz sequential blue ramp 节选，浅→深），用于热力图。
HEAT_RAMP = [
    "#cde2fb",  # 100
    "#9ec5f4",  # 200
    "#6da7ec",  # 300
    "#3987e5",  # 400
    "#256abf",  # 500
    "#1c5cab",  # 550
    "#0d366b",  # 700
]
HEAT_ZERO = "#f2f4f8"  # 零超额格子（贴近 surface，仍有发丝网格）

FONT = ("system-ui, -apple-system, 'Segoe UI', 'PingFang SC', "
        "'Hiragino Sans GB', 'Microsoft YaHei', sans-serif")


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def _svg_doc(width: int, height: int, body: str, title: str, desc: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        f'font-family="{FONT}" text-rendering="geometricPrecision">\n'
        f"<title>{_esc(title)}</title>\n"
        f"<desc>{_esc(desc)}</desc>\n"
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{SURFACE}"/>\n'
        f"{body}\n</svg>\n"
    )


def _text(x: float, y: float, s: str, size: int = 12, fill: str = INK_2,
          anchor: str = "start", weight: int = 400, mono: bool = False) -> str:
    fam = ("ui-monospace, 'SFMono-Regular', Menlo, Consolas, monospace"
           if mono else FONT)
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" '
            f'text-anchor="{anchor}" font-weight="{weight}" '
            f'font-family="{fam}">{_esc(s)}</text>')


def _heat_color(value: float, vmax: float) -> str:
    if value <= 0.01 or vmax <= 0:
        return HEAT_ZERO
    t = max(0.0, min(1.0, value / vmax))
    idx = min(len(HEAT_RAMP) - 1, int(t * len(HEAT_RAMP)))
    return HEAT_RAMP[idx]


def _excess_grid(timeseries: List[dict], link_ids: Sequence[str],
                 ticks: int) -> Dict[Tuple[str, int], dict]:
    grid: Dict[Tuple[str, int], dict] = {}
    for r in timeseries:
        grid[(r["link"], int(r["tick"]))] = r
    return grid


# ---------------------------------------------------------------------------
# 图 1：链路 × tick 超额热力图
# ---------------------------------------------------------------------------
def heatmap_svg(timeseries: List[dict], link_ids: Sequence[str], ticks: int,
                capacities: Dict[str, float], seed: int = 1479,
                out_path: Path | str | None = None) -> str:
    grid = _excess_grid(timeseries, link_ids, ticks)
    vmax = max((r["excess"] for r in timeseries), default=0.0)
    # 布局坐标（显式分行，避免 bracket 说明 / x 刻度 / 色阶图例互相重叠）：
    #   y=25 标题；y=42 副标题；y≈56 故障标注；y0=66 网格顶；
    #   网格底 gy；y=gy+18 x 刻度数字；y=gy+38 高峰 bracket；
    #   y≈308 色阶图例；H=330 底边。
    W, H = 1000, 330
    x0, y0 = 96, 66
    plot_w = W - x0 - 20
    row_h = 18.5
    plot_h = row_h * len(link_ids)
    gy = y0 + plot_h
    cw = plot_w / ticks

    p: List[str] = []
    p.append(_text(24, 25, "图1  safe 策略：逐链路超额热力图（单位 Gbps，颜色越深超额越大）",
                   size=16, fill=INK, weight=700))
    p.append(_text(24, 42, f"同场回放 seed={seed}，T={ticks} tick（1 tick=1 s）；"
                           "红色虚线为 SRLG rg-duct-7 两次相关断链，金色带为需求高峰窗口",
                   size=11, fill=MUTED))

    # 高峰窗口底带（t24..42）
    bx = x0 + 24 * cw
    bw = (42 - 24 + 1) * cw
    p.append(f'<rect x="{bx:.1f}" y="{y0 - 4:.1f}" width="{bw:.1f}" '
             f'height="{plot_h + 8:.1f}" fill="{WARN}" opacity="0.10"/>')

    # 格子
    for ri, lk in enumerate(link_ids):
        y = y0 + ri * row_h
        cap = capacities.get(lk, 0.0)
        dot = STACK_COLORS.get(lk)
        if dot:
            p.append(f'<rect x="{24}" y="{y + row_h/2 - 4:.1f}" width="8" height="8" '
                     f'rx="2" fill="{dot}"/>')
            label_x = 40
        else:
            label_x = 24
        p.append(_text(label_x, y + row_h / 2 + 4,
                       f"{lk}（{cap:g}）", size=11.5,
                       fill=INK if dot else INK_2,
                       weight=600 if dot else 400))
        for t in range(ticks):
            r = grid.get((lk, t))
            ex = r["excess"] if r else 0.0
            load = r["load"] if r else 0.0
            cap_actual = r["cap_actual"] if r else cap
            fill = _heat_color(ex, vmax)
            tip = (f"{lk} t={t}：负载 {load:.2f} Gbps，"
                   f"实际容量 {cap_actual:.0f}，超额 {ex:.2f} Gbps")
            p.append(
                f'<rect x="{x0 + t*cw:.2f}" y="{y:.1f}" width="{cw + 0.15:.2f}" '
                f'height="{row_h - 1.2:.1f}" fill="{fill}" stroke="{SURFACE}" '
                f'stroke-width="0.5"><title>{_esc(tip)}</title></rect>'
            )

    # 故障时刻竖线与标注（标注位于网格上方独立一行，避开副标题）
    for ft, name in ((12, "L1 断 t12"), (15, "L2 断 t15")):
        x = x0 + ft * cw
        p.append(f'<line x1="{x:.1f}" y1="{y0 - 6}" x2="{x:.1f}" '
                 f'y2="{gy + 2}" stroke="{CRIT}" stroke-width="1.4" '
                 f'stroke-dasharray="4 3"/>')
        p.append(_text(x + 3, y0 - 10, name, size=10.5, fill=CRIT, weight=700))

    # 高峰 bracket 标注（x 刻度数字行的下方，独立一行）
    by = gy + 38
    p.append(f'<line x1="{bx:.1f}" y1="{by}" x2="{bx + bw:.1f}" y2="{by}" '
             f'stroke="{WARN}" stroke-width="2"/>')
    p.append(f'<line x1="{bx:.1f}" y1="{by - 4}" x2="{bx:.1f}" y2="{by + 4}" '
             f'stroke="{WARN}" stroke-width="2"/>')
    p.append(f'<line x1="{bx + bw:.1f}" y1="{by - 4}" x2="{bx + bw:.1f}" y2="{by + 4}" '
             f'stroke="{WARN}" stroke-width="2"/>')
    p.append(_text(bx + bw / 2, by + 15,
                   "需求高峰 t24–42（平台 t30–38：I1+I2+I3=102 Gbps）",
                   size=11, fill=INK_2, anchor="middle", weight=600))

    # x 轴刻度（刻度线贴网格底，数字独占一行）
    for t in range(0, ticks, 4):
        x = x0 + t * cw
        p.append(f'<line x1="{x:.1f}" y1="{gy + 2}" x2="{x:.1f}" '
                 f'y2="{gy + 5}" stroke="{BASELINE}" stroke-width="1"/>')
        p.append(_text(x, gy + 18, str(t), size=10.5, fill=MUTED,
                       anchor="middle", mono=True))

    # 色阶图例（最底行；轴标题放在图例右侧的同一底部带，水平不重叠）
    lx = x0
    ly = 314
    p.append(_text(lx, ly - 6, "超额 0", size=10, fill=MUTED))
    for i, c in enumerate(HEAT_RAMP):
        p.append(f'<rect x="{lx + 44 + i*22}" y="{ly - 14}" width="22" height="10" '
                 f'fill="{c}" stroke="{SURFACE}" stroke-width="0.5"/>')
    p.append(_text(lx + 44 + len(HEAT_RAMP) * 22 + 6, ly - 5,
                   f"≥{vmax:.1f} Gbps", size=10, fill=MUTED))
    p.append(_text(x0 + plot_w / 2, H - 12, "tick（秒）", size=11, fill=MUTED,
                   anchor="middle"))

    svg = _svg_doc(W, H, "\n".join(p),
                   "safe 策略逐链路超额热力图",
                   f"{len(link_ids)} 条链路在 {ticks} 个 tick 上的超额速率，"
                   "蓝色越深超额越大；标注两次相关故障与需求高峰窗口。")
    if out_path is not None:
        Path(out_path).write_text(svg, encoding="utf-8")
    return svg


# ---------------------------------------------------------------------------
# 图 2：按链路堆叠的超额时间序列
# ---------------------------------------------------------------------------
def stacked_excess_svg(timeseries: List[dict], ticks: int, seed: int = 1479,
                       out_path: Path | str | None = None) -> str:
    grid = _excess_grid(timeseries, list(STACK_LINKS), ticks)
    W, H = 1000, 372
    x0, y0 = 52, 70
    plot_w = W - x0 - 20
    plot_h = 226
    cw = plot_w / ticks

    totals = []
    for t in range(ticks):
        totals.append(sum(max(0.0, grid.get((lk, t), {}).get("excess", 0.0))
                          for lk in STACK_LINKS))
    ymax = max(totals + [1.0])
    y_top = ((int(ymax // 8) + 1) * 8)  # 向上取整到 8 的倍数
    y_top = max(y_top, 8)

    def y(v: float) -> float:
        return y0 + plot_h - v / y_top * plot_h

    p: List[str] = []
    p.append(_text(24, 26, "图2  safe 策略：超额流量按链路堆叠（Gbps / tick）",
                   size=16, fill=INK, weight=700))
    # 图例（固定链路色）
    lx = 24
    for lk in STACK_LINKS:
        p.append(f'<rect x="{lx}" y="38" width="11" height="11" rx="2" '
                 f'fill="{STACK_COLORS[lk]}"/>')
        cap_note = {"L5": "L5 C2–E2/50", "L6": "L6 C1–E2/25",
                    "L3": "L3 C1–C2/35", "L2": "L2 故障2/45",
                    "L1": "L1 故障1/45"}[lk]
        p.append(_text(lx + 16, 48, cap_note, size=11, fill=INK_2))
        lx += 118 if lk not in ("L2", "L1") else 128

    # 高峰窗底带
    p.append(f'<rect x="{x0 + 24*cw:.1f}" y="{y0}" width="{19*cw:.1f}" '
             f'height="{plot_h}" fill="{WARN}" opacity="0.09"/>')

    # 网格 + y 轴刻度
    for gv in range(0, y_top + 1, 8):
        gy = y(gv)
        p.append(f'<line x1="{x0}" y1="{gy:.1f}" x2="{x0 + plot_w}" y2="{gy:.1f}" '
                 f'stroke="{GRID}" stroke-width="1"/>')
        p.append(_text(x0 - 8, gy + 4, str(gv), size=10.5, fill=MUTED,
                       anchor="end", mono=True))
    p.append(f'<line x1="{x0}" y1="{y0 + plot_h}" x2="{x0 + plot_w}" '
             f'y2="{y0 + plot_h}" stroke="{BASELINE}" stroke-width="1.2"/>')

    # 堆叠柱（每 tick 一段一段自底向上）
    bar_w = cw * 0.72
    for t in range(ticks):
        cx = x0 + t * cw + cw / 2
        base = 0.0
        for lk in STACK_LINKS:
            v = max(0.0, grid.get((lk, t), {}).get("excess", 0.0))
            if v <= 0.01:
                continue
            yb = y(base)
            yt = y(base + v)
            h = max(1.0, yb - yt)
            tip = f"{lk} t={t}：超额 {v:.2f} Gbps"
            p.append(
                f'<rect x="{cx - bar_w/2:.2f}" y="{yt:.2f}" width="{bar_w:.2f}" '
                f'height="{h:.2f}" fill="{STACK_COLORS[lk]}" '
                f'stroke="{SURFACE}" stroke-width="0.6"><title>{_esc(tip)}</title></rect>'
            )
            base += v

    # 故障竖线
    for ft, name in ((12, "L1@12"), (15, "L2@15")):
        x = x0 + ft * cw + cw / 2
        p.append(f'<line x1="{x:.1f}" y1="{y0 - 2}" x2="{x:.1f}" '
                 f'y2="{y0 + plot_h}" stroke="{CRIT}" stroke-width="1.3" '
                 f'stroke-dasharray="4 3" opacity="0.85"/>')
        p.append(_text(x + 3, y0 + 10, name, size=10, fill=CRIT, weight=700))

    # 最大值直接标注
    tmax = max(range(ticks), key=lambda t: totals[t])
    vmax_t = totals[tmax]
    if vmax_t > 0:
        xt = x0 + tmax * cw + cw / 2
        yt = y(vmax_t)
        p.append(_text(xt, yt - 6, f"合计峰值 {vmax_t:.1f}@t{tmax}",
                       size=11, fill=INK, anchor="middle", weight=700))

    # x 刻度
    for t in range(0, ticks, 4):
        x = x0 + t * cw + cw / 2
        p.append(_text(x, y0 + plot_h + 18, str(t), size=10.5, fill=MUTED,
                       anchor="middle", mono=True))
    p.append(_text(x0 + plot_w / 2, H - 12, "tick（秒）；金色带 = 需求高峰 t24–42",
                   size=11, fill=MUTED, anchor="middle"))

    svg = _svg_doc(W, H, "\n".join(p),
                   "safe 策略超额流量按链路堆叠时间序列",
                   "56 个 tick 上 L5/L6/L3/L2/L1 五条链路的超额速率堆叠；"
                   "t12、t15 为 SRLG 相关断链，t24–42 为需求高峰。")
    if out_path is not None:
        Path(out_path).write_text(svg, encoding="utf-8")
    return svg


# ---------------------------------------------------------------------------
# 图 3：三策略关键指标小多联条形图
# ---------------------------------------------------------------------------
def metrics_compare_svg(comparison: dict,
                         out_path: Path | str | None = None) -> str:
    order = ["safe", "uncapped", "oneshot"]
    panels = [
        ("总超额体积", "excess_volume_gb", "Gb", True, 1),
        ("峰值超额速率", "peak_excess_gbps", "Gbps", True, 2),
        ("故障黑洞体积", "blackhole_excess_volume_gb", "Gb", True, 1),
        ("端到端交付率", "delivery_ratio", "%", False, 2),
    ]
    W, H = 1000, 344
    p: List[str] = []
    p.append(_text(24, 26, "图3  三策略关键指标对比（同一脚本、同一 seed=1479）",
                   size=16, fill=INK, weight=700))
    # 图例
    lx = 24
    for name in order:
        p.append(f'<rect x="{lx}" y="40" width="12" height="12" rx="2" '
                 f'fill="{POLICY_COLORS[name]}"/>')
        p.append(_text(lx + 18, 50, POLICY_LABELS[name], size=11.5, fill=INK_2))
        lx += 210

    panel_w, gap = 228, 14
    base_y = 250
    bar_h_max = 150
    for pi, (title, key, unit, lower_better, ndigits) in enumerate(panels):
        px = 24 + pi * (panel_w + gap)
        vals = []
        for name in order:
            v = comparison["policies"][name]["summary"][key]
            if key == "delivery_ratio":
                v = v * 100.0
            vals.append(float(v))
        vmax = max(vals) * 1.14
        # 面板卡片
        p.append(f'<rect x="{px}" y="66" width="{panel_w}" height="246" rx="10" '
                f'fill="{PAGE}" stroke="{GRID}" stroke-width="1"/>')
        dir_hint = "越低越好" if lower_better else "越高越好"
        p.append(_text(px + panel_w / 2, 90, f"{title}（{unit}）· {dir_hint}",
                       size=12.5, fill=INK, anchor="middle", weight=700))
        # 基线
        p.append(f'<line x1="{px + 18}" y1="{base_y}" x2="{px + panel_w - 14}" '
                 f'y2="{base_y}" stroke="{BASELINE}" stroke-width="1.2"/>')
        bw = 46
        centers = [px + 52, px + panel_w / 2, px + panel_w - 52]
        for bi, (name, v, cx) in enumerate(zip(order, vals, centers)):
            bh = max(2.0, v / vmax * bar_h_max)
            by = base_y - bh
            color = POLICY_COLORS[name]
            tip = f"{POLICY_LABELS[name]}：{title} = {v:.{ndigits}f} {unit}"
            p.append(
                f'<rect x="{cx - bw/2:.1f}" y="{by:.1f}" width="{bw}" '
                f'height="{bh:.1f}" rx="4" fill="{color}">'
                f'<title>{_esc(tip)}</title></rect>'
            )
            p.append(_text(cx, by - 7, f"{v:.{ndigits}f}", size=12, fill=INK,
                           anchor="middle", weight=700, mono=True))
            p.append(_text(cx, base_y + 18, name, size=11, fill=INK_2,
                           anchor="middle", mono=True))
        # 面板内最优值小标记（仅文字颜色，不单独编码颜色）
        best_i = min(range(3), key=lambda i: vals[i]) if lower_better else \
            max(range(3), key=lambda i: vals[i])
        p.append(_text(centers[best_i], base_y + 36, "★ 本面板最优",
                       size=10, fill="#006300", anchor="middle", weight=700))

    p.append(_text(24, H - 10,
                   "注：各面板量纲独立、纵轴均自 0 起；精确值与逐 tick 数据见 "
                   "comparison.json 与各策略目录下 CSV。",
                   size=10.5, fill=MUTED))

    svg = _svg_doc(W, H, "\n".join(p),
                   "三策略关键指标对比",
                   "总超额体积、峰值超额、故障黑洞体积越低越好，交付率越高越好；"
                   "safe 在总超额、黑洞体积与交付率上最优。")
    if out_path is not None:
        Path(out_path).write_text(svg, encoding="utf-8")
    return svg


def write_all_charts(out_dir: Path | str, results: dict, comparison: dict,
                     seed: int = 1479, ticks: int = 56) -> List[str]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    safe = results["safe"]
    topo = getattr(safe.controller, "topo", None) or default_topology()
    capacities = {lk: topo.link(lk).capacity for lk in topo.link_ids}
    chart_paths = [
        out / "chart_heatmap_safe.svg",
        out / "chart_stack_safe.svg",
        out / "chart_metrics_compare.svg",
    ]
    heatmap_svg(safe.rec.timeseries, topo.link_ids, ticks,
                capacities, seed, chart_paths[0])
    stacked_excess_svg(safe.rec.timeseries, ticks, seed, chart_paths[1])
    metrics_compare_svg(comparison, chart_paths[2])
    return [str(p) for p in chart_paths]
