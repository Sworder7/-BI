# -*- coding: utf-8 -*-
"""从美团经营参谋「门店星级评价报表」xlsx 回填 store_ratings。

用法：
    python 回填评分.py                 # 自动找 Downloads 里最新的报表
    python 回填评分.py <xlsx 路径>

规则与 BI 程序内置 import_file 一致：
  - 门店名归一化：去「十尾鲜/自助小火锅」及括号、分隔符
  - 双向包含且唯一命中才匹配；另外维护一份人工核对过的名称映射
  - review_count 填 0（报表只给「全部评价数」合计数，不是分平台口径）
  - source = 'import'，写库用 INSERT ... ON CONFLICT DO UPDATE（增量，不清表）
  - 已由后台真实抓取的 store_id 14 保留原值（含评价条数），不覆盖
"""
import glob
import os
import re
import shutil
import sqlite3
import sys
import zipfile
from datetime import datetime
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'data', 'monitor.db')
DOWNLOADS = os.path.expandvars(r'%USERPROFILE%\Downloads')
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
M = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'

# 报表名称 -> 库内 store_id（人工核对：城市一致、商圈/地标一致、候选唯一）
MANUAL = {
    '城北万象城店': '52',
    '大运城店': '59',
    '上海方圆荟店': '68',
    '嘉定宝龙店': '79',
    '前湾印象城店': '78',
    '新街口大洋百货店': '4',
    '启东吾悦广场店': '36',
    '江桥万达店': '44',
    '温州平阳店': '47',
    '上海松江大橘邻里店': '43',
    '上海招商花园店': '31',
    '温州乐清天元广场店': '42',
    '上海华泾龙湖店': '51',
    '启东吕四店': '49',
    '海安中央广场店': '29',
    '无锡八佰伴中心店': '2',
    '昆山招商花园里店': '32',
    '科教城北广场店': '75', '万象天地店': '53', '浒关大润发店': '69',
}
KEEP_BACKEND = {'14'}  # 后台真实抓取，含分平台评价条数


def read_xlsx(path):
    z = zipfile.ZipFile(path)
    root = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
    rows = []
    for row in root.iter(M + 'row'):
        cells = {}
        for c in row.findall('m:c', NS):
            v = c.find('m:v', NS)
            isel = c.find('m:is', NS)
            col = re.match(r'([A-Z]+)', c.get('r')).group(1)
            if c.get('t') == 'inlineStr' and isel is not None:
                cells[col] = ''.join(t.text or '' for t in isel.iter(M + 't'))
            elif v is not None:
                cells[col] = v.text
        rows.append(cells)
    z.close()
    return rows[0], rows[1:]


def norm(s):
    t = (s or '').strip()
    for w in ('十尾鲜自助小火锅', '十尾鲜', '自助小火锅'):
        t = t.replace(w, '')
    return re.sub(r'[（）()\s·、，,]', '', t)


def to_float(v):
    try:
        x = float(str(v).strip())
        return round(x, 2) if x > 0 else None
    except (ValueError, TypeError):
        return None


def main():
    if len(sys.argv) > 1:
        path = sys.argv[1]
    else:
        files = glob.glob(os.path.join(DOWNLOADS, '*门店星级评价报表*.xlsx'))
        if not files:
            raise SystemExit('未在 Downloads 找到门店星级评价报表 xlsx')
        path = max(files, key=os.path.getmtime)
    print('报表:', path)

    hdr, data = read_xlsx(path)
    col_of = {v: k for k, v in hdr.items()}
    need = ['门店名称', '美团星级', '点评星级']
    for n in need:
        if n not in col_of:
            raise SystemExit('报表缺少列：' + n)
    cn, cm, cd = col_of['门店名称'], col_of['美团星级'], col_of['点评星级']
    biz_date = data[0].get('A', '') if data else ''

    con = sqlite3.connect(DB, timeout=20)
    stores = con.execute('select store_id, store_name from stores').fetchall()
    # 同名时优先真实门店（数字 ID），s01..s12 是预置演示门店
    name_map = {}
    for sid, sname in stores:
        nk = norm(sname)
        if not nk:
            continue
        if nk not in name_map:
            name_map[nk] = [sid]
        elif sid[:1].isdigit() and not name_map[nk][0][:1].isdigit():
            name_map[nk] = [sid]
        elif sid[:1].isdigit():
            name_map[nk].append(sid)
    valid_ids = {sid for sid, _ in stores}

    items, matched, unresolved = [], [], []
    used = set()
    for r in data:
        poi = r.get(cn, '')
        core = norm(poi)
        hits = []
        for nk, ids in name_map.items():
            if core and nk and (core in nk or nk in core):
                hits.extend(ids)
        sid = None
        if len(set(hits)) == 1:
            sid = hits[0]
        else:
            for key, mapped in MANUAL.items():
                if key in poi:
                    sid = mapped
                    break
        if not sid or sid not in valid_ids:
            unresolved.append(poi)
            continue
        if sid in KEEP_BACKEND:
            matched.append((sid, poi, '保留后台原值'))
            continue
        if sid in used:
            unresolved.append(poi + '（store_id 重复，跳过）')
            continue
        used.add(sid)
        for platform, col in (('meituan', cm), ('dianping', cd)):
            val = to_float(r.get(col))
            if val is None:
                continue
            items.append((sid, platform, val, 0,
                          datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'import'))
        matched.append((sid, poi, '美团 %s / 点评 %s' % (r.get(cm), r.get(cd))))

    print('业务日期:', biz_date, '| 报表行数:', len(data))
    print('匹配门店:', len([m for m in matched if '保留' not in m[2]]),
          '| 保留后台:', len([m for m in matched if '保留' in m[2]]),
          '| 未匹配:', len(unresolved), '| 待写入评分条数:', len(items))

    if not items:
        raise SystemExit('没有可写入的数据，已中止（未改库）')

    # 在线备份
    bak = DB + '.bak-' + datetime.now().strftime('%Y%m%d-%H%M%S')
    d = sqlite3.connect(bak)
    con.backup(d)
    d.close()
    print('已备份:', os.path.basename(bak))

    cur = con.executemany('''
        INSERT INTO store_ratings
            (store_id, platform, rating, review_count, fetched_at, source)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(store_id, platform) DO UPDATE SET
            rating = excluded.rating,
            review_count = excluded.review_count,
            fetched_at = excluded.fetched_at,
            source = excluded.source
    ''', items)
    con.commit()
    print('写入/更新行数:', cur.rowcount)
    total = con.execute('select count(*), count(distinct store_id) from store_ratings').fetchone()
    print('库内评分合计:', total[0], '条 /', total[1], '家门店')
    con.close()

    if unresolved:
        print('\n未匹配（未写入，需人工确认）:')
        for u in unresolved:
            print('  -', u)
    return bak


if __name__ == '__main__':
    main()
