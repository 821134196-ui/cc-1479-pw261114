"""本机流量工程试验台 (local traffic-engineering testbed).

模块划分
--------
- topology.py  : 拓扑、链路容量、SRLG 相关故障组、候选路径
- scenario.py  : 确定性回放脚本（三个入口的需求发布、两个相关故障、
                 出口测量的延迟/缺失计划、控制面确认脚本）
- telemetry.py : 出口测量报告与延迟/缺失流水线、容量估计簿
- solver.py    : 算路服务使用的容量感知流量比例求解器 + 逐批迁移上限计算
- forwarder.py : 实际转发进程（版本化配置、原子切换、last-good 保留、ACK）
- controller.py: 逐批确认控制器（safe / uncapped / oneshot 三种策略）
- replay.py    : 逐 tick 回放引擎、数据面记账、端到端运行入口
- localize.py  : 超额链路定位（时间窗、峰值、超额量、流量归因）与指标
- report.py    : 中文回放报告 / CSV / JSON / SVG 产物
"""

__version__ = "1.0.0"
