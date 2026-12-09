# -*- coding: utf-8 -*-
'''回填会员充值档位笔数（报表 6.12.2 会员充值明细表）。

用法：
    python scripts/fetch_recharge_tiers.py --days 30

按日抓取 6.12.2 明细，逐笔按充值金额归入 200/300/500/598/其他档，
写入 recharge_tiers 表。失败日跳过并保留旧值，不影响主抓取。
'''
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from app_paths import app_root  # noqa: E402
from scraper.config_loader import load_config  # noqa: E402
from scraper.crawler import PzcateringCrawler  # noqa: E402
from scraper.logging_setup import setup_logging  # noqa: E402
from server.database import Database  # noqa: E402

BASE = app_root()


def main() -> int:
    parser = argparse.ArgumentParser(description='会员充值档位笔数回填')
    parser.add_argument('--days', type=int, default=30, help='回填最近 N 天（默认30）')
    parser.add_argument('--config', default=str(BASE / 'config.ini'))
    parser.add_argument('--date', default='', help='只回填指定日期 YYYY-MM-DD')
    args = parser.parse_args()

    setup_logging(BASE / 'logs')
    log = logging.getLogger('store_monitor.recharge_tiers')
    cfg = load_config(args.config)
    db = Database(BASE / 'data' / 'monitor.db')
    crawler = PzcateringCrawler(cfg.site, workers=cfg.schedule.workers)
    stores = crawler.fetch_stores()
    name_to_id = {s.store_name: s.store_id for s in stores}

    if args.date:
        dates = [args.date]
    else:
        today = date.today()
        dates = [(today - timedelta(days=i)).isoformat()
                 for i in range(args.days - 1, -1, -1)]

    total_rows = 0
    failures = []
    for day in dates:
        try:
            by_name = crawler.fetch_recharge_tiers_day(day, stores)
            mapping = {name_to_id[name]: tiers for name, tiers in by_name.items()
                       if name in name_to_id}
            n = db.apply_recharge_tiers(day, mapping)
            total_rows += n
            cnt = sum(sum(t.values()) for t in mapping.values())
            log.info('充值档位 %s：%d 家 / %d 笔 / %d 行入库', day, len(mapping), cnt, n)
        except Exception as exc:
            failures.append(f'{day}: {exc}')
            log.warning('充值档位抓取失败 %s：%s', day, exc)
    log.info('档位回填完成：%d 天，%d 行，失败 %d 天',
             len(dates), total_rows, len(failures))
    for f in failures:
        print('FAIL', f)
    return 0 if not failures else 1


if __name__ == '__main__':
    sys.exit(main())
