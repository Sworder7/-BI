# -*- coding: utf-8 -*-
"""回填/重建周环比告警（每周一口径）。

用法：
    python 回填周环比告警.py            # 执行重建（先删旧 wow 告警再逐周生成）
    python 回填周环比告警.py --dry-run  # 只预览将生成多少条，不写库

口径（见 scraper/anomaly.py）：
    每周一对比「上周/上上周/上上上周/上上上上周」四个完整自然周，
    连续3周下跌 / 连续2周累计跌超阈值 / 最新周跌超阈值 → 预警。
    同一周用 biz_date=上周日 去重；created_at 用对应周一日期，
    使看板「近7天告警」按真实产生时间过滤。
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / 'src'))

from scraper.config_loader import load_config
from scraper.anomaly import detect_weekly_wow
from server.database import Database


def main():
    ap = argparse.ArgumentParser(description='重建周环比告警')
    ap.add_argument('--dry-run', action='store_true', help='只预览不写库')
    args = ap.parse_args()

    cfg = load_config(BASE / 'src' / 'config.ini')
    db = Database(BASE / 'src' / 'data' / 'monitor.db')

    # 统计旧 wow 告警
    with db.connect() as conn:
        old_count = conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE rule LIKE 'wow_%'").fetchone()[0]
        min_date = conn.execute('SELECT MIN(biz_date) FROM revenue_records').fetchone()[0]
    print(f'旧周环比告警：{old_count} 条')
    print(f'数据最早日期：{min_date}')

    first = date.fromisoformat(min_date)
    # 从数据首周所在周的下一个周一开始（保证有完整 4 周历史）
    monday = first - timedelta(days=first.weekday())
    monday += timedelta(days=7 * 4)
    last_monday = date.today() - timedelta(days=date.today().weekday())

    total = 0
    weeks = 0
    by_week = []
    cur = monday
    while cur <= last_monday:
        batch = detect_weekly_wow(db, cfg.alert, run_monday=cur, force=True)
        by_week.append((cur.isoformat(), len(batch)))
        total += len(batch)
        weeks += 1
        cur += timedelta(days=7)

    print(f'覆盖周一数：{weeks}（{monday} ~ {last_monday}）')
    print(f'将生成周环比告警：{total} 条')
    print('各周条数（周一:条数）：', ', '.join(f'{d[5:]}:{n}' for d, n in by_week[-12:]))

    if args.dry_run:
        print('[dry-run] 未写库')
        return

    # 重建：删旧 wow 告警 → 逐周写入（created_at 用对应周一）
    deleted = db.delete_alerts('wow_%')
    print(f'已删除旧 wow 告警：{deleted} 条')

    written = 0
    cur = monday
    while cur <= last_monday:
        batch = detect_weekly_wow(db, cfg.alert, run_monday=cur, force=True)
        last_sunday = (cur - timedelta(days=1)).isoformat()
        created_at = f'{cur.isoformat()} 09:00:00'
        for a in batch:
            ok = db.insert_alert(
                a['level'], a['rule'], a['store_id'], a['store_name'],
                a['message'], a['biz_date'], a['value'], created_at=created_at)
            if ok:
                written += 1
        cur += timedelta(days=7)

    with db.connect() as conn:
        final = conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE rule LIKE 'wow_%'").fetchone()[0]
        by_rule = conn.execute(
            "SELECT rule, COUNT(*) FROM alerts WHERE rule LIKE 'wow_%' GROUP BY rule").fetchall()
    print(f'已写入：{written} 条；库中 wow 告警合计：{final} 条')
    for rule, n in by_rule:
        print(f'  {rule}: {n}')


if __name__ == '__main__':
    main()
