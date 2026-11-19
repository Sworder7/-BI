# -*- coding: utf-8 -*-
"""生成门店营收/储值 TOP10 快报到 D:/十尾鲜BI/快报（供手动转发微信群）。

绘图逻辑统一在 src/server/daily_report.py；本脚本只是薄封装，
命令行参数可换输出目录：python scripts/gen_daily_report.py [输出目录]
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from server.daily_report import generate_daily_report  # noqa: E402
from server.database import Database  # noqa: E402

OUT_DIR = sys.argv[1] if len(sys.argv) > 1 else str(ROOT.parent / '快报')
out = generate_daily_report(Database(ROOT / 'src' / 'data' / 'monitor.db'),
                            OUT_DIR)
print('SAVED:', out)
