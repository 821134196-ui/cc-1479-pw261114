# 本机流量工程试验台（pointwise-delivery）

一个**纯 Python 3.11 标准库**实现的单机流量工程（TE）回放试验台：三个入口各自发布
分段需求，算路服务（PCE）依据可能延迟/缺失的容量上报计算路径分流比例；实际转发进程
始终保留上一份已确认配置，控制器在「新分配只被部分入口应用」的真实状态下，按 ACK
确认的混合态逐批限制超额迁移。同一场回放包含 **SRLG `rg-duct-7` 上的两个相关断链**
（L1@t12、L2@t15）与**一个三入口共享的需求高峰**（t24–42，平台 t30–38 合计
102 Gbps），固定随机种子 **1479**，并与「只用最新估计、一次性全量重算推送」的
`oneshot` 基线以及去掉迁移上限的 `uncapped` 消融同场比较。

- 零第三方依赖：`python3 run_replay.py` 即可跑完整场回放并产出中文报告、CSV/JSON 与 3 张 SVG。
- 确定性：同一 `Scenario` 与不可变 `ImpairmentPlan`（`random.Random(1479)`）被三个策略共用；
  每个策略运行独立世界（独立记录器、转发器、控制器与 ACK 丢弃闭包），损伤绘制顺序完全一致。
- 测试：`python3 -m unittest discover -s tests -v`，**36 个测试全部通过**（含 CLI 子进程集成测试）。
- 最近一次 canonical 运行（seed=1479, T=56）的结果已落盘在 [`out/`](out/)，
  完整叙述见 [`out/REPORT.md`](out/REPORT.md)。

---

## 1. 一分钟运行

```bash
# 完整回放：safe（分批限幅）+ uncapped（不限幅消融）+ oneshot（一次性基线）
python3 run_replay.py

# 等价的模块入口
python3 -m tebench

# 只跑安全策略、不生成 SVG（最快），输出到自定义目录
python3 run_replay.py --policies safe --no-charts --out /tmp/te-demo

# 全量测试（约 3 秒）
python3 -m unittest discover -s tests -v
```

命令行参数（`tebench/cli.py`）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--seed` | `1479` | 测量损伤随机种子；剧本（需求/故障/脚本损伤窗口）本身固定 |
| `--ticks` | `56` | 回放 tick 数，1 tick = 1 s，速率单位 Gbps，故超额体积单位为 Gb |
| `--out` | `out` | 产物根目录 |
| `--policies` | `safe,uncapped,oneshot` | 逗号分隔子集，取值 `safe` / `uncapped` / `oneshot` |
| `--no-charts` | 关 | 跳过 3 张 SVG 生成（报告/CSV/JSON 照常） |

运行结束会在终端打印三策略对比表与 `[safe] 超额定位窗口` 行，并列出全部产物路径。

---

## 2. 需求 → 实现 → 证据 追溯

| 原始要求 | 实现位置 | 验证 / 证据 |
|---|---|---|
| 三个入口各自发布需求、共享一个高峰 | `tebench/scenario.py`（`DEMAND_STEPS`，I1/I2/I3 各自曲线） | `tests/test_tebench.py::ScenarioTests`（t30 合计 102、t42 回基线） |
| 算路服务按容量上报决定流量比例 | `tebench/solver.py::solve_ratios`（凸代价 + 成对转移坐标下降） | `SolverTests`（权重合法/确定性/代价不劣于等比/死链规避/高峰分布） |
| 出口测量可能延迟或缺失 | `tebench/scenario.py::ImpairmentPlan` + `tebench/telemetry.py` | `TelemetryTests`（延迟投递、丢失、老化、EMA、乱序） |
| 转发进程保持旧配置 | `tebench/forwarder.py`（校验通过后单次原子赋值；任何 NACK/拒绝都不动 `active_ratios`） | `ForwarderTests`（NACK 保留旧配置、批次字典变异隔离） |
| 局部已应用新分配时限制超额迁移 | `tebench/solver.py::plan_slice` + `tebench/controller.py`（以 ACK 确认快照为 L0 的头部空间切片 + RR 调度） | `CapSliceTests` + `ProtocolReplayTests`（B0010/B0013/B0015 三次限幅） |
| 逐批更新的确认方式 | batch_id / 全局 seq / campaign version、stop-and-wait、超时重传、幂等去重、重复 ACK、seq fence、NACK | `ForwarderTests` + `ProtocolReplayTests`（B0022 丢弃→重传→重复 ACK 链） |
| 两个相关故障同场 | L1@t12、L2@t15 共用 SRLG `rg-duct-7` | `TopologyTests`（SRLG 成员）、`ScenarioTests`、报告 §5 |
| 一个需求高峰同场 | t24–42 斜坡窗，平台 t30–38 = 102 Gbps | `ScenarioTests`、热力图金色带、报告 §5 |
| 定位超额经过的链路 | `tebench/localize.py`（episode 合并/分类/逐路径流量归因） | `ProtocolReplayTests`（5 个 safe episode 及归因份额） |
| 与只用最新估计一次性重算比较 | `tebench/controller.py` 的 `oneshot` 策略 + `uncapped` 消融 | `out/comparison.json`、`out/REPORT.md` §1/§8、`chart_metrics_compare.svg` |
| 可运行入口 / 测试 / 产物 | `run_replay.py`、`tebench/__main__.py`、`tests/`、`tebench/report.py`、`tebench/charts.py` | `ReplayArtifactAndDeterminismTests`、`CliIntegrationTests`（36 tests OK） |

---

## 3. 拓扑与候选路径

`tebench/topology.py` 定义 **9 条链路、3 个入口（I1/I2/I3）、2 个出口（E1/E2）、
9 条显式候选路径**。

| 链路 | 端点 | 容量 (Gbps) | SRLG | 角色 |
|---|---|---:|---|---|
| a1 | I1–C1 | 100 | — | I1 接入 |
| a2 | I2–C1 | 100 | — | I2 接入 |
| a3 | I3–C2 | 100 | — | I3 接入 |
| L1 | C1–C3 | 45 | `rg-duct-7` | 相关故障 1（t12 断） |
| L2 | C2–C3 | 45 | `rg-duct-7` | 相关故障 2（t15 断） |
| L3 | C1–C2 | 35 | — | 核心耦合（高峰拥塞） |
| L4 | C3–E1 | 50 | — | E1 出口 |
| L5 | C2–E2 | 50 | — | E2 主出口（高峰主瓶颈） |
| L6 | C1–E2 | 25 | — | E2 小出口（三入口共享） |

9 条候选路径（每条入口 3 条）：

| 入口 | 路径 id | 经过链路 |
|---|---|---|
| I1 | `I1-P-E1C3` | a1 → L1 → L4（经 C3 出 E1） |
| I1 | `I1-P-E2C2` | a1 → L3 → L5（经 C2 出 E2） |
| I1 | `I1-P-E2D` | a1 → L6（直连 C1–E2） |
| I2 | `I2-P-E1C3` | a2 → L1 → L4 |
| I2 | `I2-P-E2C2` | a2 → L3 → L5 |
| I2 | `I2-P-E2D` | a2 → L6 |
| I3 | `I3-P-E1C3` | a3 → L2 → L4 |
| I3 | `I3-P-E2D` | a3 → L5 |
| I3 | `I3-P-E2C1` | a3 → L3 → L6 |

两个结构性事实决定了回放的下界：

1. **双断后 E1 被孤立**：L1、L2 同属管道 `rg-duct-7`，t15 之后通往 C3/E1 的两条核心
   链路全部失效，所有 `…-E1C3` 路径成为黑洞，其已发出的流量计入故障黑洞体积。
2. **E2 出口容量不足**：幸存 E2 方向只有 L5(50)+L6(25)=**75 Gbps**，而平台期三入口
   总需求为 **102 Gbps**，至少 **27 Gbps** 是任何分流策略都无法消除的结构性缺口；
   再加故障检测延迟窗口内的黑洞流量，总超额为正且策略间差异主要来自「迁移节奏」与
   「估计口径」，而非把缺口变没。

---

## 4. 确定性回放剧本

### 4.1 三入口需求发布（`Scenario.DEMAND_STEPS`）

每个入口独立发布自己的分段需求（Gbps），共享同一个高峰轮廓：

| tick | I1 | I2 | I3 | 合计 | 阶段 |
|---:|---:|---:|---:|---:|---|
| 0 | 18 | 22 | 16 | 56 | 基线 |
| 24 | 26 | 30 | 22 | 78 | 爬坡开始 |
| 27 | 32 | 34 | 27 | 93 | 爬坡 |
| 30 | 34 | 38 | 30 | **102** | 平台开始（t30–38） |
| 39 | 26 | 30 | 22 | 78 | 回落 |
| 42 | 18 | 22 | 16 | 56 | 回到基线 |

`t24–42` 为需求高峰窗口（图表金色带 / 热力图高亮带）。

### 4.2 两个相关故障与测量损伤（`ImpairmentPlan`）

损伤计划在回放开始前由 `random.Random(1479)` 一次性构造为不可变表
`(tick, link, seq) -> Impairment(lost, delay)`，三个策略读取同一份：

- **L1（故障 1，t12）**：t12 当拍的中断报告不丢失但**延迟 5 tick**（t17 才送达）；
  t13–t16 的报告全部**丢失**。控制器在 t12–16 看到的仍是陈旧的 L1 容量/负载估计。
- **L2（故障 2，t15，同一 SRLG）**：t15 报告延迟 5 tick（t20 送达）；t16–t19 报告丢失。
- **脚本化随机丢失**：`(L5,t31)`、`(L3,t33)`、`(L1,t14)`、`(L2,t17)` 四拍确定性丢失。
- **高峰测量通道拥塞**（t24–40 的 L3/L5/L6）：以 22% 概率丢报告，否则延迟 2–4 tick；
  其余链路报告延迟 1–2 tick。所有随机 draws 都来自同一个 seed=1479 的 RNG，
  因此换策略不会换损伤序列。
- **控制面 ACK 损伤（每策略各一次、同规则）**：ACK 丢弃过滤器只丢弃「第一个满足
  `ingress == I2` 且 `sent_tick >= 42`」的 `ack`，且每个策略的过滤器状态独立。
  本场上它分别命中 safe 的 **B0022**、uncapped 的 **B0019**、oneshot 的 **B0023**。

---

## 5. 系统设计

### 5.1 数据流与模块职责

```
三入口需求发布 (scenario.DEMAND_STEPS)
        │  每 tick 需求向量 D(t)
        ▼
测量损伤计划 ImpairmentPlan(seed=1479)
        │  报告按 delay 投递 / lost 丢弃
        ▼
TelemetryPipeline 容量估计簿 (telemetry.py)
   ├─ caps_route：保守口径（老化扣减 + EMA + 下降沿归零重置）→ 喂 PCE 目标
   └─ caps_guard：最新原始样本（上行标称/下行 0）→ 喂迁移切片守卫
        │  容量向量 c_route(t), c_guard(t)
        ▼
PCE solve_ratios (solver.py)
   │  凸代价最小化 → 每个入口的目标路径比例 target[e][p]（simplex）
   ▼
Controller (controller.py)
   ├─ 目标迟滞（|target−active| 超阈值才接受新版本 campaign）
   ├─ plan_slice：以 ACK 确认的 applied 快照 L0 为起点做头部空间限幅
   ├─ 候选排序 + 轮询(RR)游标：每 tick 至多下发一个 stop-wait 批次
   └─ 批协议：batch_id/seq/campaign、超时重传、幂等、NACK 处理
        │  Batch(batch_id, seq, campaign, ingress, ratios, version)
        ▼
Forwarder (forwarder.py)  —— 每个入口一个转发进程
   校验顺序：重复 batch_id 去重 → ingress 匹配 → 路径键集合 →
            有限非负 → 比例和≈1 → seq fence
   通过 → active_ratios = staged（单次原子赋值；staged 为全新归一化副本）
   拒绝 → NACK（携带当前 active 快照），旧配置原样保留
        │  ACK / 重复 ACK / NACK（可能被脚本丢弃）
        ▼
DataPlane (replay.py)：按 active 比例分配需求 → 逐链路 load/excess/util/drop
   端到端交付 = 各路径保留率 ∏(1−q_l) 之和
        ▼
Recorder (recorder.py)：timeseries / events / batches / attribution 全量记账
        ▼
Localize (localize.py)：超额 episode 合并、故障黑洞/过载分类、路径份额归因
        ▼
Report (report.py) + Charts (charts.py)：REPORT.md / comparison.json / 3 SVG / 各策略 CSV
```

### 5.2 遥测融合：为什么用两个容量口径

延迟与缺失会让「最新报告」既可能过新（故障链路的旧容量尚未更新）又可能过旧
（高峰链路的拥塞读数被平滑）。试验台显式维护两套口径：

- **`caps_route`（算路目标口径，保守）**：某链路年龄 `age > 3` 时按
  `min(0.25, 0.06·(age−3))` 扣减可用容量（最多扣 25%）；再做
  `EMA = 0.5·prev + 0.5·raw`（每链路每 tick 独立缓存，首值直接采用）；
  一旦样本显示容量下降（故障），**立即取 0 并重置平滑器**，不等 EMA 拖尾。
- **`caps_guard`（迁移守卫口径，原始）**：始终用最新送达样本——上行用标称容量、
  下行（故障）用 0。它回答的是「此刻把流量迁过去，链路按已知真实容量还剩多少头部」，
  比目标口径更硬，用于 `plan_slice` 的逐批上限。

两套口径的差异正是「算路看到的世界」与「迁移时守卫的世界」的分离，便于复现
测量不确定性对控制行为的影响。

### 5.3 算路求解器 `solve_ratios`

对每个入口独立求解路径比例向量 `w`（非负、和为 1），最小化

```
cost(w) = Σ_{l ∈ 路径所经链路} [ (load_l(w)/c_l)^2
            + 40 · relu(load_l(w)/c_l − 1)^2 ]
```

二次项鼓励均衡利用，超大系数的 relu 惩罚把超载压向 0。求解采用**成对路径转移**
坐标下降：每次在同一入口的两条路径间转移质量，21 点粗网格 + 24 次黄金分割
精修，沿用上一版解 warm-start，最后归一化回单纯形。测试断言：解合法、同种子
确定性复现、代价不劣于等比方案、双断后 E1 路径权重 `< 1e-6`、平台期 L5 负载
`> 40` 且 L6 `> 15`。

目标更新带迟滞 `TARGET_ACCEPT_EPS = 0.02`：新解与当前已接受目标差异过小则不
开新 campaign，避免测量噪声引发的无意义重推。`safe`/`uncapped` 全场接受
16 次目标重算；`oneshot` 使用 `1e-4` 迟滞且每次都把三入口全量比例一次性推出
（8 次重算 × 3 入口 = 24 批）。

### 5.4 逐批确认协议（设计重点）

每个控制器维护**单调递增全局 `seq`** 与 stop-and-wait  outstanding 槽：

- 批次标识：`batch_id = B{seq:04d}`（全场唯一）；安全策略的目标版本为
  `campaign = C{target_version:02d}`；基线用 `ONESHOT-{v}`。
- 一个批次只携带**一个入口**的一份完整路径比例快照（safe 调度粒度），字段含
  `batch_id / seq / campaign / ingress / version / ratios / sent_tick`。
- 发送后等待 ACK；`ACK_TIMEOUT_TICKS = 2`，超时以**同一 batch_id** 重传，
  `MAX_RETRIES = 2`；超过则记 `timeout_giveup`（本场均未发生）。
- 转发器（`Forwarder`）收到批次后的校验顺序：
  1. **重复 batch_id 优先**：若该 batch_id 已应用，直接回
     `duplicate=True, reason="duplicate-idempotent-ack"` 的 ACK，**绝不二次应用**；
  2. ingress 必须与转发进程所属入口一致；
  3. 路径键集合必须与拓扑候选路径完全一致；
  4. 权重必须有限、非负（`w < -1e-9` 或 NaN 拒绝）；
  5. `Σ max(0, w)` 与 1 的偏差 ≤ `1e-6`；
  6. **seq fence**：`seq <= last_applied_seq` 的旧序号批次 → NACK。
- 全部通过后才执行 `self.active_ratios = staged`——**单次字典引用原子替换**，
  且 `staged` 是新构造的归一化副本，控制器之后修改批次字典不会污染已生效配置。
  任何一步失败都回 NACK，NACK 体携带当前 `active` 快照，转发进程继续跑旧配置
  （last-good）。
- ACK 也可能在网络/回放层被脚本丢弃；控制器靠超时重传收敛，转发器靠幂等去重
  保证「至少一次送达 + 恰好一次生效」。

**本场实证链（safe，B0022 / seq=22 / campaign C14，I2）**（`out/safe/events.jsonl`
与 `batches.json` 可逐行核对）：

| tick | 事件 | 记录与语义 |
|---:|---|---|
| 42 | 控制器首发 `B0022`；批次当拍到达 I2 转发器，六项校验通过后**首次且唯一一次**原子替换 `active_ratios` | `batch_sent`；转发器应用计数 +1 |
| 42 | 转发器回执 ACK 在控制面投递路径命中脚本丢弃过滤器，控制器未收到 | `control_ack_dropped`（note：脚本化 ACK 丢失，等待超时重传） |
| 44 | stop-and-wait 超时（`ACK_TIMEOUT_TICKS=2`），以**同一 batch_id** 重传，`retries=1` | `batch_retransmit` |
| 45 | 重传到达转发器：batch_id 已应用 → 命中幂等去重分支，**不再应用**，回 `duplicate=True / duplicate-idempotent-ack`；控制器收到后关闭批次 | `batch_ack`（`duplicate=true`，`ack_tick=45`）；`batches.json` 中 `status=acked, duplicate_ack=true` |

这正是「至少一次送达、恰好一次生效」：数据面配置在 t42 已经切换，t45 的幂等
重复 ACK 只是让控制器的确认簿记与转发器实际状态对齐。单元级的「同一 batch_id
连续提交两次」由 `ForwarderTests` 单独覆盖（应用计数恒为 1、两次 active 快照
完全相同、第二次 ACK `duplicate=True`）。

最终 safe 共 **24 批、24 个 ACK 全部确认、0 NACK、0 放弃、1 次重传**；
`seq` 恰好为 1..24 单调唯一，24 个 `batch_id` 全局唯一（`comparison.json`
`policies.safe.protocol` 可机读核对，报告 §8 有完整重试链表格）。

> 诚实的控制面细节：`oneshot` 的 B0023 ACK 同样在 t42 被丢弃，而其自定义
> `on_ack` 路径没有 stop-wait/重试逻辑，因此控制器簿记中 I2 停留在上一 campaign；
> 但转发器侧 B0023 的全量配置已原子生效。这是「控制面确认状态」与「数据面实际
> 配置」分离的真实情形，报告 §8 明确记录，未把它粉饰成完全一致。

### 5.5 局部已应用状态下的超额迁移限制 `plan_slice`

这是本题的核心机制。控制器在规划下一批时，**不使用「我刚下发的目标」作为起点，
而是使用 ACK 确认过的转发器 `applied` 快照**（每个入口各自的 `last_applied`），
因此能准确知道「新分配在全场到底落地了多少」。

对选定入口的当前确认比例 `cur` 与目标 `target`，先做全量迁移模拟得到每条链路的
当前负载基准 `L0_l`（来自 ACK 确认比例 × 各入口需求）与全量增量
`D_l = load_l(cur→target) − L0_l`（只约束 `D_l > 1e-12` 的链路）。对每条受影响
链路计算头部空间允许的迁移比例：

```
若 L0_l < c_l − 1e-9：
    α_l = (c_l − L0_l) / D_l          # headroom-ceiling：搬到容量顶为止
否则（确认态已超载，进入 guard_breached）：
    c_l ≈ 0  → α_l = 0                 # dead-link-block（死链不迁入）
    否则     → α_l = 0.15 · c_l / D_l  # step-rate-backstop（按容量 15%/拍限速）
α = clamp(min(1, min_l α_l, max_step=1.0),  …)
若 α < 1e-9：α = 0.1                    # progress-floor：保证每拍有进展
提议比例 = normalize( cur + α · (target − cur) )
```

其余参数：`step_frac=0.15`（速率背压基准）、`safety_frac=overshoot_frac=0`
（切片守卫直接用硬容量，保守性由 `caps_route` 目标口径承担）。返回的富信息字典
记录每条绑定链路的 `alpha / binding_reason / would_exceed_without_cap /
moved_volume_gbps`，写入 `batches.csv/json` 与 `comparison.json` 的 `cap_events`。

调度器每 tick 计算所有入口「已确认应用 vs 接受目标」的缺口，按
`(-dead_exposure, rr_order.index)` 排序（死链暴露大的优先），RR 游标在选中
入口后推进到下一个入口（模 3）；只有第一个满足 `α > 1e-6` 且
`moved_volume > 1e-6` 的入口获得本 tick 唯一的 stop-wait 批次——这保证了
**批次之间串行确认、三个入口公平轮转、局部应用状态逐批收敛**。

safe 全场三次真正触发限幅（`cap_events`）：

| 批次 | tick | 入口 | 绑定链路 | 原因 | α | 若不限幅 |
|---|---:|---|---|---|---:|---|
| B0010 | 21 | I1 | L6 (cap 25) | headroom-ceiling | 0.3959 | 全量迁移后 L6 峰值负载约 35.9 Gbps（超 10.9），形成 uncapped 独有的 t21 尖峰 |
| B0013 | 24 | I1 | L5 (cap 50) | headroom-ceiling | 0.0451 | 高峰爬坡起点 L5 头部极小，只能小步迁移 |
| B0015 | 27 | I1 | L3 (cap 35) | headroom-ceiling | 0.2855 | 耦合链路 L3 头部受限 |

全场最小 α = 0.0451（B0013），共 3 个限幅批次；没有触发 progress-floor 之外
的异常路径。

### 5.6 三种策略的对照定义

| 维度 | `safe`（本题方案） | `uncapped`（消融） | `oneshot`（基线） |
|---|---|---|---|
| 容量口径 | `caps_route` 保守融合出目标；`caps_guard` 硬守卫切片 | 与 safe 完全相同 | 最新原始估计，迟滞 `1e-4` |
| 目标更新 | 迟滞 0.02，16 次重算，按 campaign 版本化 | 同 safe（16 次） | 8 次重算，每次三入口全量目标 |
| 迁移切片 | `plan_slice` 头部空间限幅 + 速率背压 + 进度地板 | **`cap_enabled=False → α=1`**（其余逐字相同） | 不切片，全量比例直接入批 |
| 调度 | 缺口排序 + RR，每 tick 一个 stop-wait 批 | 同 safe | 每目标把 3 个入口批次连续推出，自定义 ACK 簿记 |
| 确认/重传 | batch_id+seq+ACK 超时 2、重试 2、幂等/重复 ACK/NACK | 同 safe | 有批次/ACK 记录，但**无超时重试** |
| 批次总数 | 24（24 ACK，1 重传） | 21（21 ACK，1 重传） | 24（23 ACK，1 次 ACK 丢弃未重传） |

`safe` 与 `uncapped` 是严格消融：目标序列、调度顺序、ACK 损伤闭包规则全部一致，
仅差迁移上限开关，因此二者的指标差可以**因果归因于限幅机制**。

---

## 6. 回放结果与超额定位（seed=1479, T=56）

### 6.1 三策略总览（数值取自 `out/comparison.json`）

| 指标 | safe 分批限幅 | uncapped 不限幅 | oneshot 一次性 |
|---|---:|---:|---:|
| 总超额体积 (Gb) ↓ | **477.614** | 489.422 | 495.487 |
| 峰值超额速率 (Gbps) ↓ | 19.972 | 19.972 | **19.613** |
| 过载链路×tick 数 ↓ | **57** | 60 | 58 |
| 故障黑洞体积 (Gb) ↓ | **121.758** | **121.758** | 134.082 |
| 端到端交付率 ↑ | **87.71%**（交付 3326.65 / 供给 3793.00 Gb） | 87.40% | 87.27% |
| 最大链路利用率 ↓ | 1.3994 | 1.4349 | **1.3923** |
| 批次 / ACK 成功 | 24 / 24 | 21 / 21 | 24 / 23 |
| 重传 / NACK / 放弃 | 1 / 0 / 0 | 1 / 0 / 0 | 0 / 0 / 0 |
| 限幅批次 / 最小 α | 3 / 0.0451 | 0 / 1.0 | 0 / 1.0 |

读法（与 `out/REPORT.md` §1、§8 一致，不做过度宣称）：

- **safe 在总超额、过载 tick 数、黑洞体积、交付率四项上最优**；相对 oneshot
  总超额少 **17.87 Gb**（−3.6%），交付率高 0.44 个百分点，黑洞少 12.32 Gb。
- **限幅的因果效应由 safe vs uncapped 隔离**：两者目标与协议完全相同，仅差
  cap 开关；限幅使总超额减少 **11.81 Gb**、过载 tick 减少 3，并**消除了
  uncapped 在 t21 的 L6 迁移尖峰（单 tick 超额 10.874 Gbps，峰值即 10.874）**
  ——safe 在该 tick 的 L6 超额 `< 1e-6`（B0010 的 α=0.396 把这次迁移切成
  两拍以上）。峰值窗口内 safe 的 L5/L6/L3 超额分别为 222.71/92.29/40.86 Gb，
  均低于 uncapped 的 225.99/99.89/41.79。
- **safe 与 uncapped 黑洞体积完全相同（121.758 Gb）**：黑洞由「故障已发生但
  中断报告延迟 5 tick + 后续丢失」的检测窗口决定，发生在迁移收敛之前，限幅
  无法回溯消除——这是机制边界，不是实现缺陷。
- **oneshot 的平台峰值超额 19.613 略低 0.36 Gbps**：它在 t30 平台起点用最新
  估计对三入口做同步全量重推，短期贴合了当时的容量视图；代价是故障窗口的
  错误全量迁移使 L2 黑洞扩大到 39.82 Gb（safe 仅 21.72）、L1 窗口延长形态
  不同，且 ACK 丢弃后无重试、控制面簿记与数据面脱节。峰值这一项 oneshot 占优
  是真实但局部的，报告与图表均直接标注「本面板最优」星标，不隐藏。

### 6.2 safe 策略的超额链路定位（`localize.py` 输出）

定位器把逐 tick 超额序列合并为 episode（阈值 0.01 Gbps、允许 1 tick 间隙），
按「≥50% 高热 tick 落在容量为 0 的故障链路」分类为 `fault-blackhole`，否则为
`capacity-overload`；每个 episode 再按当 tick 各路径流份额归因到入口/路径。

| 链路 | 窗口 (t) | 超额体积 (Gb) | 峰值超额 (Gbps) | 类型 | 主要归因（入口 / 路径 / 份额） |
|---|---|---:|---:|---|---|
| L1 | 12–17 | 100.036 | 18.853 @t12 | 故障黑洞 | I1 `I1-P-E1C3` ≈ 59.4%（59.4 Gb）；I2 `I2-P-E1C3` ≈ 40.6%（40.6 Gb） |
| L2 | 15–19 | 21.723 | 11.043 @t19 | 故障黑洞 | **I3 `I3-P-E1C3` 100%**（I3 经 a3→L2→L4 出 E1） |
| L6 | 24–41 | 92.291 | 7.902 @t35 | 容量过载 | I1 `I1-P-E2D` ≈ 92%（L6 是三入口共享的 25 Gbps 小出口） |
| L5 | 25–41 | 222.709 | 19.972 @t33 | 容量过载 | I2 `I2-P-E2C2` ≈ 51%；I3 `I3-P-E2D` ≈ 43%（E2 主瓶颈 50 Gbps） |
| L3 | 28–38 | 40.856 | 4.972 @t33 | 容量过载 | I2 `I2-P-E2C2` ≈ 90%（C1–C2 耦合链路，被 I1/I2 的 E2C2 路径共用） |

逐链路超额体积三策略对照（Gb，来自 comparison.json）：

| 链路 | safe | uncapped | oneshot | 说明 |
|---|---:|---:|---:|---|
| L1 | 100.036 | 100.036 | 94.266 | 黑洞窗口形态随配置节奏不同（oneshot 为 t12–16 共 5 拍） |
| L2 | 21.723 | 21.723 | 39.816 | oneshot 故障前/初的全量配置把 I3 更多压向 L2 |
| L3 | 40.856 | 41.790 | 46.405 | safe 限幅 + 迟滞降低耦合链路冲击 |
| L5 | 222.709 | 225.985 | 231.456 | 高峰主瓶颈，占 safe 总超额约 47% |
| L6 | 92.291 | 99.888（另有 t21 独立 episode 10.874） | 83.544 | safe 以 B0010 削掉 t21 迁移尖峰；oneshot 平台期一次性贴合使该链路总量较低 |
| a1/a2/a3/L4 | 0 | 0 | 0 | 接入链路与 E1 出口在剧本内未过载（L4 仅承载黑洞前/后残余流量） |

可视化对应：`out/chart_heatmap_safe.svg`（9 链路 × 56 tick 蓝色顺序热力图，
红虚线标 t12/t15，金色带标高峰，每格 `<title>` 有负载/容量/超额悬停值）、
`out/chart_stack_safe.svg`（L5/L6/L3/L2/L1 堆叠超额时序，逐段悬停）、
`out/chart_metrics_compare.svg`（四指标小多联条形图，含每面板最优星标）。
环境中无 SVG 光栅化器，三张图均通过 XML 解析与逐元素坐标审计（文本不越界、
关键行不重叠）；在浏览器中打开可获得完整悬停提示。

---

## 7. 产物地图（`out/`）

```
out/
├── REPORT.md                     # 中文完整报告（10 节：结论/图表/追溯/架构/
│                                 #   拓扑时间线/融合与限幅公式/定位/策略对比/
│                                 #   复现命令/模型边界）
├── comparison.json               # 机器可读全部结果：meta（拓扑/需求/故障剧本）、
│                                 #   三策略 summary、episodes、protocol 证据、cap_events
├── chart_heatmap_safe.svg        # 图1 逐链路×tick 超额热力图
├── chart_stack_safe.svg         # 图2 五链路堆叠超额时间序列
├── chart_metrics_compare.svg    # 图3 三策略四指标对比
├── safe/                         # 每个策略一个目录，文件结构相同：
│   ├── run_meta.json             # 运行参数/种子/版本/模块信息
│   ├── timeseries.csv            # 9 链路 × 56 tick = 504 行：load/cap_actual/
│   │                             #   excess/util/drop_frac + 端到端字段
│   ├── link_excess_summary.csv   # 每链路总量/峰值/过载 tick/死链流量
│   ├── overload_episodes.csv     # 定位出的超额 episode（窗口/体积/峰值/分类）
│   ├── excess_attribution.csv    # episode × 入口 × 路径 的流量份额与归因体积
│   ├── flow_rates.csv            # 每 tick 每入口每路径的生效比例与流量
│   ├── telemetry_trace.csv       # 测量报告投递/延迟/丢失与容量估计轨迹
│   ├── batches.csv / batches.json# 批次台账（batch_id/seq/ingress/α/限幅原因/
│   │                             #   retry/duplicate/ack 状态）
│   └── events.jsonl              # 全部控制面/数据面事件（含 ack_dropped/
│                                 #   retransmit/nack/duplicate_ack/replay_start）
├── uncapped/
└── oneshot/
```

CSV 均为 UTF-8、首行表头、标准库 `csv` 写出；`comparison.json` 使用
`ensure_ascii=False, indent=2, allow_nan=False`。

---

## 8. 测试套件（`tests/test_tebench.py`，36 个测试）

不依赖 `pytest`，直接 `unittest`：

- **TopologyTests（4）**：9 链路 / 9 路径 / 3 入口 / 2 出口、SRLG 成员恰为
  L1+L2、路径端点可解析、转发器启动等比 1/3。
- **ScenarioTests（6）**：脚本常量（L1@t12 延迟 5 非丢失、t13–16 丢失；
  L2@t15 延迟 5、t16–19 丢失；四个 SCRIPTED_LOSSES；t30 需求合计 102；
  t42 回基线）；同 seed 两次构造的损伤计划完全相等；ACK 丢弃过滤器的
  I2/sent_tick≥42/一次性选择性。
- **TelemetryTests（6）**：直采、同 tick 缓存稳定；老化与 EMA 精确值
  （age4→42.3；age5 原始 39.6 → EMA 40.95；非保守口径 45）；下行立即 0
  且重置平滑器；乱序样本忽略；流水线延迟/丢失投递。
- **SolverTests（5）**：权重合法、确定性、代价 ≤ 等比方案；死链规避；
  高峰 L5/L6 分布。
- **CapSliceTests（6）**：头部空间算例（含 L6 被 I1/I2/I3 三条路径共享的
  正确数学 `α=(25−56/3)/12=19/36`）；`would_exceed_without_cap`；
  guard_breached 速率背压（α=0.125、增量恰 1.5）；死链阻断 + 进度地板
  （α=0.1）；`cap_enabled=False → α=1`；无缺口时 α=1 且返回当前比例。
- **ForwarderTests（5）**：启动等比；合法应用原子性 + 批次字典变异隔离；
  错误 ingress / 缺键 / 和≠1 / 负数 / NaN 的 NACK 且旧配置与 ACK 快照不变；
  seq fence（新 seq 应用后同批旧 seq 与更小 seq 均 NACK，应用计数不增）；
  同 batch_id 重复 → 幂等重复 ACK、应用计数仍为 1、active 快照不变。
- **ProtocolReplayTests（3，`setUpClass` 共享一次 1479 三策略回放）**：
  safe 锚定指标（477.614±0.05、交付 0.8771±0.001、黑洞 121.758、
  24 批/24 ACK/0 NACK/0 放弃/1 重传/3 限幅/min α≈0.0451）；seq=1..24
  与 batch_id 唯一；B0022 的 t42 丢弃、t44 重传、t45 重复 ACK 证据；
  uncapped 限幅为 0、总超额更大且独有 L6@t21 episode ≈10.874；
  oneshot 24 发/23 ACK/0 重传与 B0023 丢弃；L1/L2 黑洞 episode 归因份额；
  504 行时序字段有限且超额非负；所有批次比例合法。
- **ReplayArtifactAndDeterminismTests（2）**：`run_all` 写出全部 10 类
  产物、timeseries 505 行（含表头）、events 含 `replay_start`；同 seed
  第二次运行三策略摘要与 episode 完全相等；零超额合成数据定位返回空。
- **CliIntegrationTests（3）**：`cli_main(["--out", tmp/"subset",
  "--policies","safe","--no-charts"])` 返回 0 且 REPORT.md/comparison.json
  存在、报告含 `rg-duct-7`/`B0022`/`plan_slice`/`unittest`；完整 CLI 生成
  3 个 >1 KB 且可 XML 解析的 SVG；子进程 `python3 run_replay.py
  --out ... --policies safe --no-charts`（cwd=/workspace）返回 0 且 stdout
  含 `safe`。

运行方式任选：

```bash
python3 -m unittest discover -s tests -v     # 推荐
python3 tests/test_tebench.py                 # 直接运行测试文件
```

---

## 9. 复现实验与调参

```bash
# 复现 canonical 结果（覆盖 out/）
python3 run_replay.py --seed 1479 --ticks 56 --out out

# 只看安全策略 + 报告，不画图
python3 run_replay.py --policies safe --no-charts --out /tmp/safe-only

# 对比不同种子下的损伤扰动（需求/故障剧本不变，随机丢失/延迟 draws 改变）
python3 run_replay.py --seed 2026 --out /tmp/seed2026

# 在 Python 内直接驱动
python3 - <<'PY'
from tebench.scenario import build_scenario
from tebench.replay import run_all
from tebench.report import generate_all
sc = build_scenario(1479, 56)
res = run_all(seed=1479, ticks=56, policies=["safe","uncapped","oneshot"])
paths = generate_all("out", res, sc, make_charts=True)
print(paths)
PY
```

确定性边界：需求阶梯、故障时刻、脚本损伤窗口与四个固定丢失点是**剧本常量**；
`seed` 只驱动 `ImpairmentPlan` 中高峰拥塞期的随机丢失/延迟与常规延迟抖动，
以及（通过 `random.Random(seed)` 的同一绘制序列）任何策略内的随机路径。
三个策略共享同一个 plan 对象，但各自的 ACK 丢弃过滤器是独立闭包且规则相同，
因此「同场」意味着损伤输入逐拍一致、对照差异只来自策略逻辑。

---

## 10. 模型边界与诚实声明

1. 这是**离散 tick 流体模型**（1 tick = 1 s，速率 Gbps，超额×1 s 记 Gb），
   不建模包级转发、队列缓冲、传播/排队 RTT；「延迟」指测量报告到达 PCE 的
   延迟，不是数据面传播延迟。
2. 三个「入口转发进程」与控制器是**同一进程内的协作对象**；题目要求的
   「转发进程保持旧配置」由 `Forwarder` 的版本化原子状态、校验/ fence、
   last-good 快照与 ACK 协议语义保证，并未使用真实多进程/IPC。如需升级为
   真进程，`forwarder.py` 的接口（`apply_batch` / `active_ratios` /
   ACK 结构）可直接包一层消息总线。
3. 求解器是确定性启发式坐标下降（网格+黄金分割+warm start），不是全局最优
   证明；其代价函数与权重系数（超载惩罚 40、EMA 0.5、老化系数等）是本试验台
   的工程取值，测试锚定的是这些取值下的可复现行为。
4. 所有定量结论是 **seed=1479 这一固定剧本**下的结果；它证明机制在该剧本中
   按设计工作且对照差异方向明确，不构成对所有流量场景的统计断言。
5. 图表为标准库手工拼装的自包含 SVG（配色经 dataviz 调色板校验脚本验证
   CVD/对比度），环境内无光栅化器，故未提供 PNG 截图；SVG 可在任意浏览器
   打开，且每个数据标记带 `<title>` 悬停提示，CSV/Markdown 表格作为可访问
   的数据视图并存。

---

## 11. 仓库布局

```
/workspace
├── run_replay.py          # 顶层入口（把 /workspace 注入 sys.path 后调用 tebench.cli）
├── README.md              # 本文件
├── tebench/               # 试验台包（纯标准库）
│   ├── __main__.py        # python3 -m tebench
│   ├── cli.py             # argparse 入口 + 中文摘要打印
│   ├── topology.py        # 9 链路 / 9 路径 / SRLG
│   ├── scenario.py         # 需求剧本 + 故障 + ImpairmentPlan(seed=1479) + ACK 丢弃过滤器
│   ├── telemetry.py       # 报告流水线 + 双口径容量估计簿
│   ├── solver.py          # solve_ratios 凸求解 + plan_slice 迁移上限
│   ├── forwarder.py      # 转发进程：校验/幂等/seq fence/原子切换/ACK
│   ├── controller.py      # safe / uncapped / oneshot 三策略 + 批协议状态机
│   ├── replay.py          # 逐 tick 引擎、数据面、run_all
│   ├── localize.py        # episode 定位与路径归因
│   ├── recorder.py        # CSV/JSONL/JSON 记账
│   ├── charts.py          # 3 张零依赖 SVG
│   └── report.py          # comparison.json + REPORT.md 生成
├── tests/
│   └── test_tebench.py   # 36 个 unittest（含集成/确定性/CLI 子进程）
└── out/                   # 已生成的 canonical 产物（报告/图/三策略数据）
```

分支：`pointwise-delivery`。本试验台不依赖任何第三方包；若环境装有 Node，
仅 dataviz 技能的调色板校验脚本可用于复核配色，与运行回放无关。
