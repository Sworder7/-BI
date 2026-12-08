# -*- coding: utf-8 -*-
"""十尾鲜 BI · 按门店统计每日来客数（试算版）

数据源：餐行健·品智系统 报表 6.6.2「菜品销售统计表」
        （菜类+菜品维度，菜品做法已合并，取实售数量）

计算规则：
  1. 剔除分类为「内置类」「单点小食类」的记录；
  2. 分类为「锅底类」的记录，按实售数量 ×1 计入；
  3. 其他分类中，只有菜名含「含锅底」（且不含「不含锅底」）的记录才计入：
     其中「双人套餐」×2、「三人套餐」×3、「四人套餐」×4，其余 ×1；
     菜名未写「含锅底」或写明「不含锅底」的一律不计入，也不按 ×1 计入；
  4. 其余记录不计入。上述计入项求和即为该门店当日客流。

用法：
  python 来客数试算.py                         # 昨天 · 十尾鲜常熟万达
  python 来客数试算.py --date 2026-12-07
  python 来客数试算.py --date 2026-12-07 --store 十尾鲜无锡高新万达店
  python 来客数试算.py --store-id 54 --json    # 只输出 JSON
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
import xml.etree.ElementTree as ET

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))

from scraper.config_loader import load_config  # noqa: E402
from scraper.crawler import PzcateringCrawler, CrawlerError  # noqa: E402

REPORT_PATH = '425SalesStatisticsDishes'   # 6.6.2 菜类+菜品
DEFAULT_STORE = '十尾鲜常熟万达'
EXCLUDE_CATEGORIES = ('内置类', '单点小食类', '单点小食')
POT_CATEGORY = '锅底类'

# 套餐人数折算（必须先命中「含锅底」，再按实售数量 ×N）
PACKAGE_RULES = (
    ('四人', 4),
    ('三人', 3),
    ('双人', 2),
)
POT_IN_NAME = '含锅底'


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


def fetch_dish_rows(crawler, biz_date, store_id, keep_xml=None, end_date=None):
    """调用报表 6.6.2（菜类+菜品、合并做法），返回菜品明细行列表。

    end_date 不传时按单日查询；传入后按 [biz_date, end_date] 区间汇总。
    """
    end_date = end_date or biz_date
    param = (f'menustarttime={biz_date}&menuendtime={end_date}&ppid=1&jyms=&qyid=&qyids=&mdtype='
             f'&mdid={store_id}&mdsid={store_id}&ywlx=&syid=&fssid=&fsid=&tableCategory=&cdid='
             f'&dishesType=3&dishesno=&recc=&checkOut=1&coefficient=')
    params = [
        {'Name': 'parameter', 'Value': param},
        {'Name': 'startDate', 'Value': biz_date},
        {'Name': 'endDate', 'Value': end_date},
        {'Name': 'timeInterval', 'Value': '3'},   # 3=菜类+菜品
        {'Name': 'mode', 'Value': '1'},           # 1=合并做法
        {'Name': 'coefficient', 'Value': '0'},
        {'Name': 'tjcp', 'Value': '0'},
        {'Name': 'tpByOneself', 'Value': '0'},    # 配料金额并入菜品
        {'Name': 'language', 'Value': '1:zh_CN'},
        {'Name': 'havsubtotal', 'Value': 1},
        {'Name': 'timestamp', 'Value': str(uuid.uuid4())},
    ]
    opened = crawler._ar_post('OpenReport', {
        'version': 4, 'culture': 'en_US', 'reportPath': REPORT_PATH,
        'acceptedFormats': [8], 'lifeTime': 90})
    token = opened.get('Token')
    if not token:
        raise CrawlerError('报表 6.6.2 OpenReport 未返回 Token')
    try:
        crawler._ar_post('SetParameters', {'token': token, 'parametersSetAtClient': params})
        crawler._ar_post('RunReportEx', {'token': token,
                                        'settings': '{"RenderMode":"Galley"}'}, timeout=90)
        status = {}
        for _ in range(60):
            time.sleep(1)
            status = crawler._ar_post('GetStatus', {'token': token})
            load_state = status.get('LoadState')
            if load_state == 2 and status.get('AvailablePages', 0) > 0:
                break
            if load_state in (4, 5):
                raise CrawlerError('报表渲染失败：%s' % status)
        else:
            raise CrawlerError('报表渲染超时：%s' % status)
        link = crawler._ar_post('GetRenderedReportLink', {'token': token})
        uri = (link.get('ReportLink') or {}).get('Uri')
        if not uri:
            raise CrawlerError('未获取到渲染链接')
        resp = crawler._ar_session().get(uri, timeout=90)
        resp.raise_for_status()
        xml_bytes = resp.content
        if keep_xml:
            Path(keep_xml).write_bytes(xml_bytes)
        return parse_dish_xml(xml_bytes)
    finally:
        crawler._ar_release(token)


def parse_dish_xml(xml_bytes):
    """解析 ActiveReports XML，返回 {category, code, name, qty} 列表。"""
    root = ET.fromstring(xml_bytes.decode('utf-8-sig', errors='replace'))
    rows = []
    for rg in root.iter('Tablix1_RowGroup1'):
        cat = next((e.get('TextBox11') for e in rg.iter('TextBox11')
                    if e.get('TextBox11')), '')
        code = next((e.get('TextBox7') for e in rg.iter('TextBox7')
                     if e.get('TextBox7') and len(list(e)) > 0), '')
        name = next((e.get('TextBox17') for e in rg.iter('TextBox17')
                     if e.get('TextBox17') and len(list(e)) > 0), '')
        qty = next((e.get('TextBox43') for e in rg.iter('TextBox13')
                    if e.get('TextBox13') == '实售数量'), '0')
        if not name:
            continue
        try:
            qty = float(qty or 0)
        except ValueError:
            qty = 0
        rows.append({'category': cat.strip(), 'code': code.strip(),
                     'name': name.strip(), 'qty': qty})
    return rows


def decide(row):
    """返回 (人数系数, 命中规则, 是否计入)。"""
    cat = row['category']
    name = row['name']
    if any(c in cat for c in EXCLUDE_CATEGORIES):
        return 0, '剔除分类：%s' % cat, False
    if POT_CATEGORY.rstrip('类') in cat or cat == POT_CATEGORY:
        return 1, '锅底类 · 实售数量×1', True
    # 关键前提：套餐名（或描述）必须写明「含锅底」才计入；写明「不含锅底」的一律不算
    if '不含锅底' in name:
        return 0, '名称写明不含锅底（未计入）', False
    if POT_IN_NAME not in name:
        return 0, '名称未含锅底（未计入）', False
    for keyword, factor in PACKAGE_RULES:
        if keyword in name:
            return factor, '含锅底·%s套餐 · 实售数量×%d' % (keyword, factor), True
    return 1, '含锅底 · 实售数量×1', True


def calculate(rows):
    included, excluded = [], []
    for row in rows:
        factor, rule, ok = decide(row)
        item = dict(row)
        item['factor'] = factor
        item['contribution'] = row['qty'] * factor
        item['rule'] = rule
        (included if ok else excluded).append(item)
    total = sum(x['contribution'] for x in included)
    by_rule = defaultdict(lambda: {'items': 0, 'qty': 0.0, 'contribution': 0.0})
    for x in included:
        b = by_rule[x['rule']]
        b['items'] += 1
        b['qty'] += x['qty']
        b['contribution'] += x['contribution']
    return {
        'guest_count': int(round(total)),
        'raw_total': round(total, 2),
        'included': included,
        'excluded': excluded,
        'by_rule': dict(by_rule),
    }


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
