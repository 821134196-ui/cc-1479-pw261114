#!/usr/bin/env python3
"""本机流量工程试验台顶层入口。

用法：
    python3 run_replay.py [--seed 1479] [--ticks 56] [--out out]
                          [--policies safe,uncapped,oneshot] [--no-charts]

仅依赖 Python 3.11 标准库。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 保证从任意工作目录调用时都能导入同目录下的 tebench 包。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tebench.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
