"""按门店统计每日来客数：餐行健报表 6.6.2「菜品销售统计表」折算逻辑。

数据源：AR WebService reportPath=425SalesStatisticsDishes（菜类+菜品、合并做法）。
一次请求可拉取全部门店当天菜品明细（XML 每行按门店名分组），因此每日只需一次报表。

折算规则（与 scripts/来客数试算.py 同源）：
  1. 剔除分类为「内置类」「单点小食类」的记录；
  2. 分类为「锅底类」的记录，按实售数量 ×1 计入；
  3. 其他分类中，只有菜名含「含锅底」（且不含「不含锅底」）才计入：
     其中「双人套餐」×2、「三人套餐」×3、「四人套餐」×4，其余 ×1；
     菜名未写含锅底或写明不含锅底的一律不计入。
"""
from __future__ import annotations

import time
import uuid
import xml.etree.ElementTree as ET
from collections import defaultdict

from scraper.crawler import CrawlerError

REPORT_PATH = '425SalesStatisticsDishes'
EXCLUDE_CATEGORIES = ('内置类', '单点小食类', '单点小食')
POT_CATEGORY = '锅底类'
POT_IN_NAME = '含锅底'
# 必须先命中含锅底，再按套餐人数折算
PACKAGE_RULES = (
    ('四人', 4),
    ('三人', 3),
    ('双人', 2),
)


def parse_dish_xml(xml_bytes, with_store=False):
    """解析 ActiveReports XML。

    返回 [{store_name, category, code, name, qty}, ...]；
    with_store=False 时 store_name 仍返回（单店查询时也有值），调用方可忽略。
    """
    root = ET.fromstring(xml_bytes.decode('utf-8-sig', errors='replace'))
    rows = []
    for rg in root.iter('Tablix1_RowGroup1'):
        store = rg.get('TextBox3', '').strip()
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
        rows.append({'store_name': store, 'category': cat.strip(),
                     'code': code.strip(), 'name': name.strip(), 'qty': qty})
    return rows


def fetch_dish_rows(crawler, biz_date, store_id='', keep_xml=None,
                    end_date=None, with_store=False):
    """调用报表 6.6.2（菜类+菜品、合并做法），返回菜品明细行列表。

    store_id 留空 = 全部门店；end_date 不传 = 单日，传入 = 日期区间汇总。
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
            from pathlib import Path
            Path(keep_xml).write_bytes(xml_bytes)
        return parse_dish_xml(xml_bytes, with_store=with_store)
    finally:
        crawler._ar_release(token)


def decide(row):
    """返回 (人数系数, 命中规则, 是否计入)。"""
    cat = row['category']
    name = row['name']
    if any(c in cat for c in EXCLUDE_CATEGORIES):
        return 0, '剔除分类：%s' % cat, False
    if POT_CATEGORY.rstrip('类') in cat or cat == POT_CATEGORY:
        return 1, '锅底类 · 实售数量×1', True
    if '不含锅底' in name:
        return 0, '名称写明不含锅底（未计入）', False
    if POT_IN_NAME not in name:
        return 0, '名称未含锅底（未计入）', False
    for keyword, factor in PACKAGE_RULES:
        if keyword in name:
            return factor, '含锅底·%s套餐 · 实售数量×%d' % (keyword, factor), True
    return 1, '含锅底 · 实售数量×1', True


def calculate(rows):
    """按同一批菜品明细计算客流，返回含明细/汇总的结果字典。"""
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


def calculate_by_store(rows):
    """全门店明细 → {门店名: 计算结果}，便于按门店写回数据库。"""
    grouped = defaultdict(list)
    for row in rows:
        if row.get('store_name'):
            grouped[row['store_name']].append(row)
    return {name: calculate(items) for name, items in grouped.items()}


def fetch_traffic_day(crawler, biz_date):
    """一次报表拉取全部门店当日菜品明细，返回 {门店名: 客流数}。"""
    rows = fetch_dish_rows(crawler, biz_date, store_id='', with_store=True)
    return {name: res['guest_count']
            for name, res in calculate_by_store(rows).items()}
