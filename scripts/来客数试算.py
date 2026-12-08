# -*- coding: utf-8 -*-
"""十尾鲜 BI · 按门店统计每日来客数（试算版）

数据源：餐行健·品智系统 报表 6.6.2「菜品销售统计表」
        （菜类+菜品维度，菜品做法已合并，取实售数量）
折算规则与线上抓取共用 src/scraper/traffic.py，避免口径漂移。

用法：
  python 来客数试算.py                         # 昨天 · 十尾鲜常熟万达
  python 来客数试算.py --date 2026-12-07
  python 来客数试算.py --date 2026-12-07 --store 十尾鲜无锡高新万达店
  python 来客数试算.py --start 2026-11-01 --end 2026-11-30 --store-id 54
  python 来客数试算.py --store-id 54 --json    # 只输出 JSON
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))

from scraper.config_loader import load_config  # noqa: E402
from scraper.crawler import PzcateringCrawler  # noqa: E402
from scraper.traffic import fetch_dish_rows, calculate  # noqa: E402

DEFAULT_STORE = '十尾鲜常熟万达'


def ensure_runtime_deps():
    """WorkBuddy 内置 Python 升级会重置 site-packages，自动补回缺失依赖。"""
    import subprocess
    need = []
    try:
        import requests  # noqa: F401
    except ImportError:
        need.append('requests')
    if not need:
        return
    try:
        subprocess.run([sys.executable, '-m', 'pip', 'install',
                        '--disable-pip-version-check', '--quiet'] + need,
                       check=True, timeout=240,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception as exc:
        print('[deps] 自动补装失败：%s' % exc, flush=True)


def main():
    ap = argparse.ArgumentParser(description='报表6.6.2 菜品销售 · 来客数试算')
    ap.add_argument('--date', help='业务日期 YYYY-MM-DD，默认昨天')
    ap.add_argument('--start', help='区间起始日期 YYYY-MM-DD（与 --end 联用，整段一次汇总）')
    ap.add_argument('--end', help='区间结束日期 YYYY-MM-DD')
    ap.add_argument('--store', default=DEFAULT_STORE, help='门店名（包含匹配）')
    ap.add_argument('--store-id', help='门店ID，给定后优先使用')
    ap.add_argument('--json', action='store_true', help='只输出 JSON')
    ap.add_argument('--keep-xml', help='保存原始报表 XML 到指定路径')
    args = ap.parse_args()

    ensure_runtime_deps()
    if args.start and not args.end:
        raise SystemExit('指定了 --start 时必须同时指定 --end')
    if args.end and not args.start:
        raise SystemExit('指定了 --end 时必须同时指定 --start')
    biz_date = args.start or args.date or (date.today() - timedelta(days=1)).isoformat()
    end_date = args.end
    app_cfg = load_config(BASE / 'src' / 'config.ini')
    crawler = PzcateringCrawler(app_cfg.site)

    stores = crawler.fetch_stores()
    if args.store_id:
        store = next((s for s in stores if s.store_id == str(args.store_id)), None)
    else:
        store = next((s for s in stores if args.store in s.store_name), None)
    if not store:
        raise SystemExit('未找到门店：%s' % (args.store_id or args.store))

    rows = fetch_dish_rows(crawler, biz_date, store.store_id, args.keep_xml, end_date)
    result = calculate(rows)
    result.update({'biz_date': '%s ~ %s' % (biz_date, end_date) if end_date else biz_date,
                   'start_date': biz_date, 'end_date': end_date or biz_date,
                   'store_id': store.store_id,
                   'store_name': store.store_name,
                   'report': '6.6.2 菜品销售统计表（菜类+菜品 · 合并做法）',
                   'dish_rows': len(rows)})

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    print('门店：%s（ID %s）' % (result['store_name'], result['store_id']))
    print('业务日期：%s' % result['biz_date'])
    print('数据源：%s' % result['report'])
    print('菜品明细：%d 条（计入 %d 条 / 剔除 %d 条）'
          % (result['dish_rows'], len(result['included']), len(result['excluded'])))
    print('\n=== 计入明细 ===')
    for x in result['included']:
        print('  %-10s %-7s %-34s 实售=%6.1f  ×%d = %6.1f  [%s]'
              % (x['category'], x['code'], x['name'], x['qty'],
                 x['factor'], x['contribution'], x['rule']))
    print('\n=== 各项汇总 ===')
    for rule, b in sorted(result['by_rule'].items(), key=lambda kv: -kv[1]['contribution']):
        print('  %-28s 条目%2d  实售合计%7.1f  → 客流贡献%7.1f'
              % (rule, b['items'], b['qty'], b['contribution']))
    print('\n=== 剔除/未计入 ===')
    for x in result['excluded']:
        print('  %-10s %-34s 实售=%6.1f  [%s]'
              % (x['category'], x['name'], x['qty'], x['rule']))
    print('\n>>> 该门店 %s 试算客流：%d 人' % (result['biz_date'], result['guest_count']))


if __name__ == '__main__':
    main()
