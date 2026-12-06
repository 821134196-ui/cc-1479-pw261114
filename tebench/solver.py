"""算路服务：容量感知的流量比例求解 + 逐批迁移上限。

求解器
------
给定各入口需求与（估计的）链路容量，为每个入口在其候选路径上求一组
比例 ``w[i,p]``（和为 1），最小化凸代价::

    Cost = Σ_l [ (load_l / c_l)^2 + K · relu(load_l / c_l - 1)^2 ]

第二项对超容量施加二次重罚：容量可行时解会尽量把利用率拉平并避开瓶颈；
总需求超过幸存容量（如双故障 + 高峰）时，解把不可避免的超额尽量分散到
边际代价最低的链路上，而不是集中压垮单条链路。

实现为确定性的“成对路径转移 + 坐标下降”：每次在同一入口的两条路径间
转移一个比例量，一维搜索最优转移量，轮流扫描所有入口直到收敛。纯标准库。

迁移上限
--------
逐批下发时，系统处于“部分入口已应用新分配、其余仍是旧配置”的混合状态。
:func:`plan_slice` 以 **ACK 确认的当前已应用比例** 计算各链路当前负载，
再计算本批若按目标全量迁移会带来的负载增量，得到每个正向增量链路允许的
最大迁移系数 ``α``，并取``安全容量余量``与``单批最大步长``的最小值。
因此每一批都被限制在“当前混合状态下不会越过安全容量”的范围内。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from .topology import Topology


OVERFLOW_PENALTY = 40.0
WEIGHT_EPS = 1e-12


def _weights_cost(
    weights: Dict[str, List[float]],
    demands: Dict[str, float],
    topo: Topology,
    caps: Dict[str, float],
) -> float:
    load = {lk: 0.0 for lk in topo.link_ids}
    for ingress in topo.ingresses:
        d = demands.get(ingress, 0.0)
        if d <= 0.0:
            continue
        for path, w in zip(topo.paths_of(ingress), weights[ingress]):
            rate = d * w
            for lk in path.edges:
                load[lk] += rate
    cost = 0.0
    for lk in topo.link_ids:
        c = max(caps.get(lk, 0.0), 1e-9)
        u = load[lk] / c
        over = max(0.0, u - 1.0)
        cost += u * u + OVERFLOW_PENALTY * over * over
    return cost


def solve_ratios(
    demands: Dict[str, float],
    topo: Topology,
    caps: Dict[str, float],
    warm: Optional[Dict[str, Dict[str, float]]] = None,
    max_sweeps: int = 80,
    tol: float = 1e-7,
) -> Dict[str, Dict[str, float]]:
    """返回 ``{ingress: {path_id: weight}}``，每个入口权重和为 1。"""
    weights: Dict[str, List[float]] = {}
    for ingress in topo.ingresses:
        pids = topo.path_ids_of(ingress)
        if warm is not None and ingress in warm:
            wv = [max(0.0, warm[ingress].get(pid, 0.0)) for pid in pids]
            s = sum(wv)
            if s <= WEIGHT_EPS:
                wv = [1.0 / len(pids)] * len(pids)
            else:
                wv = [x / s for x in wv]
        else:
            wv = [1.0 / len(pids)] * len(pids)
        weights[ingress] = wv

    def cost_of(wmap: Dict[str, List[float]]) -> float:
        return _weights_cost(wmap, demands, topo, caps)

    for _sweep in range(max_sweeps):
        max_change = 0.0
        for ingress in topo.ingresses:
            paths = topo.paths_of(ingress)
            d = demands.get(ingress, 0.0)
            wi = weights[ingress]
            if d <= 0.0 or len(paths) < 2:
                continue
            for a in range(len(paths)):
                for b in range(a + 1, len(paths)):
                    # x：从路径 a 转移 x 到路径 b。
                    # wa' = wa - x, wb' = wb + x；可行域 x ∈ [-wb, wa]
                    lo, hi = -wi[b], wi[a]
                    if hi - lo < 1e-12:
                        continue

                    def eval_x(x: float) -> float:
                        wi[a] = max(0.0, wi[a] - x)
                        wi[b] = max(0.0, wi[b] + x)
                        # 归一化修正（边界浮点）
                        s = sum(wi)
                        if abs(s - 1.0) > 1e-12:
                            wi[:] = [v / s for v in wi]
                        c = cost_of(weights)
                        # 恢复，由调用方在最佳 x 处统一提交
                        wi[a] = wi[a] + x
                        wi[b] = wi[b] - x
                        s = sum(wi)
                        if abs(s - 1.0) > 1e-12:
                            wi[:] = [v / s for v in wi]
                        return c

                    # 粗网格 + 局部黄金分割细化（代价关于 x 凸）
                    grid_n = 21
                    xs = [lo + (hi - lo) * k / (grid_n - 1) for k in range(grid_n)]
                    cs = [eval_x(x) for x in xs]
                    kbest = min(range(grid_n), key=lambda k: cs[k])
                    xbest = xs[kbest]
                    span = (hi - lo) / (grid_n - 1) * 1.5
                    gl, gr = max(lo, xbest - span), min(hi, xbest + span)
                    if gr - gl > 1e-10:
                        gr_ratio = (5.0**0.5 - 1.0) / 2.0  # 0.618
                        x1 = gr - gr_ratio * (gr - gl)
                        x2 = gl + gr_ratio * (gr - gl)
                        c1, c2 = eval_x(x1), eval_x(x2)
                        for _ in range(24):
                            if c1 < c2:
                                gr = x2
                                x2, c2 = x1, c1
                                x1 = gr - gr_ratio * (gr - gl)
                                c1 = eval_x(x1)
                            else:
                                gl = x1
                                x1, c1 = x2, c2
                                x2 = gl + gr_ratio * (gr - gl)
                                c2 = eval_x(x2)
                        xref = 0.5 * (gl + gr)
                        if eval_x(xref) < eval_x(xbest):
                            xbest = xref
                    c_before = cost_of(weights)
                    # 提交最佳转移
                    wi[a] = max(0.0, wi[a] - xbest)
                    wi[b] = max(0.0, wi[b] + xbest)
                    s = sum(wi)
                    if abs(s - 1.0) > 1e-12:
                        wi[:] = [v / s for v in wi]
                    c_after = cost_of(weights)
                    if c_after < c_before - 1e-11:
                        max_change = max(max_change, abs(xbest))
        if max_change < tol:
            break

    return {
        ingress: {p.id: w for p, w in zip(topo.paths_of(ingress), weights[ingress])}
        for ingress in topo.ingresses
    }


def current_link_loads(
    applied: Dict[str, Dict[str, float]],
    demands: Dict[str, float],
    topo: Topology,
) -> Dict[str, float]:
    """根据 ACK 确认的已应用比例计算当前各链路负载（控制器视角的权威模型）。"""
    load = {lk: 0.0 for lk in topo.link_ids}
    for ingress in topo.ingresses:
        d = demands.get(ingress, 0.0)
        for path in topo.paths_of(ingress):
            w = applied.get(ingress, {}).get(path.id, 0.0)
            rate = d * w
            for lk in path.edges:
                load[lk] += rate
    return load


def plan_slice(
    topo: Topology,
    ingress: str,
    cur_w: Dict[str, float],
    target_w: Dict[str, float],
    demands: Dict[str, float],
    applied: Dict[str, Dict[str, float]],
    caps: Dict[str, float],
    safety_frac: float = 0.0,
    overshoot_frac: float = 0.0,
    step_frac: float = 0.15,
    max_step: float = 1.0,
    min_progress_alpha: float = 0.1,
    cap_enabled: bool = True,
) -> Tuple[Dict[str, float], dict]:
    """计算一个入口的下一批迁移切片及其上限证据。

    限幅模型（针对“部分入口已应用新分配”的混合状态）以投影护栏为主、
    迁移速率 backstop 为辅：

    * 以 ACK 确认的当前已应用比例计算各链路当前负载 ``L0_l``；
    * 本批若把该入口从当前比例移到目标，系数 α=1 时链路负载增量为
      ``D_l``（可为负）；只约束 ``D_l>0``（会被本批增加负载）的链路；
    * 投影护栏：若 ``L0_l < Ceil_l``，其中
      ``Ceil_l = c_l·(1-safety_frac) + overshoot_frac·c_l``，反解
      ``α_l = (Ceil_l - L0_l)/D_l``，令批后投影不越过护栏；
    * 若 ``L0_l ≥ Ceil_l``（需求陡增造成的既有过载，护栏在 α≥0 下
      不可行），不冻结整批，改用宽松速率 backstop
      ``α_l = step_frac·c_l / D_l``（单批新增不超过 ``step_frac``
      倍容量）并记入 ``guard_breached``；
    * ``α = clamp(min(1, max_step, min_l α_l), 0, 1)``；极端 α=0
      时退到 ``min_progress_alpha`` 最小受控步长。

    注意 uniform-α 切片会同时按比例收缩“迁出故障链路”的动作：当目的
    链路护栏/速率预算吃紧时，迁出也被相应放慢——这正是局部已应用状态
    下“限制超额迁移”的保守语义，残留在故障链路上的流量由定位模块
    计入黑洞体积。

    返回 ``(proposed_weights, info)``，``info`` 记录绑定链路、限幅原因、
    全量/限幅投影与各类预算，供报告量化“限制超额迁移”的作用。
    """
    paths = topo.paths_of(ingress)
    pids = [p.id for p in paths]
    d = demands.get(ingress, 0.0)
    cur_vec = [max(0.0, cur_w.get(pid, 0.0)) for pid in pids]
    tgt_vec = [max(0.0, target_w.get(pid, 0.0)) for pid in pids]
    s = sum(cur_vec)
    cur_vec = [v / s for v in cur_vec] if s > WEIGHT_EPS else [1 / len(pids)] * len(pids)
    s = sum(tgt_vec)
    tgt_vec = [v / s for v in tgt_vec] if s > WEIGHT_EPS else list(cur_vec)

    delta = [t - c for t, c in zip(tgt_vec, cur_vec)]
    load_cur = current_link_loads(applied, demands, topo)

    # α=1（本批一次性走到目标）时各链路的负载增量
    d_load_full: Dict[str, float] = {lk: 0.0 for lk in topo.link_ids}
    for k, path in enumerate(paths):
        inc_rate = d * delta[k]
        for lk in path.edges:
            d_load_full[lk] += inc_rate

    safe_cap = {lk: max(0.0, caps.get(lk, 0.0) * (1.0 - safety_frac))
                for lk in topo.link_ids}
    ceiling = {
        lk: safe_cap[lk] + overshoot_frac * max(0.0, caps.get(lk, 0.0))
        for lk in topo.link_ids
    }

    alpha_cap = 1.0
    binding: Optional[str] = None
    binding_reason: Optional[str] = None
    guard_breached: List[str] = []
    for lk in topo.link_ids:
        dl = d_load_full[lk]
        if dl <= 1e-12:  # 仅约束会被本批“增加”负载的链路
            continue
        c_l = max(0.0, caps.get(lk, 0.0))
        if load_cur[lk] < ceiling[lk] - 1e-9:
            # 主约束：投影护栏反解（当前负载在护栏内，α 可行）
            a_l = (ceiling[lk] - load_cur[lk]) / dl
            why = "headroom-ceiling"
        else:
            # 当前混合负载已越过护栏（需求陡增的既有过载）：护栏在 α≥0
            # 下不可行，不能因此把整批锁死；改用宽松的单批迁移速率
            # backstop（α·D ≤ step_frac·c）限制本批的进一步加码。
            guard_breached.append(lk)
            if c_l > 1e-9 and step_frac > 0.0:
                a_l = (step_frac * c_l) / dl
                why = "step-rate-backstop"
            else:
                a_l = 0.0
                why = "dead-link-block"
        if a_l < alpha_cap:
            alpha_cap = a_l
            binding = lk
            binding_reason = why

    progress_floor = False
    if cap_enabled:
        alpha = max(0.0, min(1.0, alpha_cap, max_step))
        if alpha < 1e-9 and min_progress_alpha > 0.0:
            # 极端兜底（通常是故障链路数值噪声）：给最小受控步长，
            # 避免调度器因单个噪声链路而跳过整个入口。
            alpha = min(min_progress_alpha, max_step)
            progress_floor = True
    else:
        alpha = 1.0  # 消融：不做超额迁移限制（仍逐批 ACK）

    prop_vec = [c + alpha * de for c, de in zip(cur_vec, delta)]
    sp = sum(prop_vec)
    if abs(sp - 1.0) > 1e-12:
        prop_vec = [v / sp for v in prop_vec]
    proposed = {pid: v for pid, v in zip(pids, prop_vec)}

    proj_full = {lk: load_cur[lk] + d_load_full[lk] for lk in topo.link_ids}
    proj_capped = {lk: load_cur[lk] + alpha * d_load_full[lk]
                   for lk in topo.link_ids}

    if not cap_enabled:
        limit_reason = "disabled"
    elif progress_floor:
        limit_reason = "progress-floor"
    elif alpha < 1.0 - 1e-9:
        limit_reason = binding_reason or "capped"
    else:
        limit_reason = "none"

    info = {
        "ingress": ingress,
        "alpha": alpha,
        "alpha_cap": alpha_cap,
        "max_step": max_step,
        "step_frac": step_frac,
        "min_progress_alpha": min_progress_alpha,
        "cap_enabled": cap_enabled,
        "cap_bound": cap_enabled and alpha < 1.0 - 1e-9,
        "limit_reason": limit_reason,
        "progress_floor": progress_floor,
        "binding_link": binding,
        "binding_reason": binding_reason,
        "guard_breached": guard_breached,
        "moved_volume_gbps": d * sum(abs(alpha * de) for de in delta) / 2.0,
        "load_cur": load_cur,
        "d_load_full": d_load_full,
        "safe_cap": safe_cap,
        "ceiling": ceiling,
        "proj_full": proj_full,
        "proj_capped": proj_capped,
        "would_exceed_without_cap": any(
            proj_full[lk] > ceiling[lk] + 1e-9
            for lk in topo.link_ids if d_load_full[lk] > 1e-12
        ),
    }
    return proposed, info
