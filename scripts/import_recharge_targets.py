# -*- coding: utf-8 -*-
'''导入门店储值月度目标（xlsx → monitor.db 的 recharge_targets 表）。

用法：
    python scripts/import_recharge_targets.py            # 默认读桌面「11月门店会员储值目标.xlsx」
    python scripts/import_recharge_targets.py 某文件.xlsx # 指定其他目标表

xlsx 要求：Sheet1 两列 —— A 列门店名（与 BI 系统门店名完全一致）、B 列储值目标（元）。
按门店名精确匹配 stores 表写入目标；匹配不上的行会逐条列出，不影响其他行。
计划月份从文件名「N月」识别（识别不到按当前月），写入 plan_month；只有当月
计划才会参与完成率计算，旧月份计划在看板上显示「--」。
'''
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from server.database import Database
from app_paths import app_root  # noqa: E402

DEFAULT_XLSX = (Path.home() / 'Desktop' / '11月门店会员储值目标.xlsx')


def plan_month_from(filename):
    '''从文件名「N月…」识别计划月份，识别不到按当前月份；跨年时取上一年。'''
    today = date.today()
    match = re.search(r'(\d{1,2})\s*月', Path(filename).stem)
    month = int(match.group(1)) if match else today.month
    year = today.year if month <= today.month else today.year - 1
    return f'{year}-{month:02d}'


# 目标表门店名 → BI 系统门店名的手工别名（自动匹配处理不了的差异在此登记）
ALIASES = {
    '十尾鲜上海亚乐城店': '十尾鲜上海松江亚乐城店',
    '十尾鲜昆山招商花园城店': '十尾鲜昆山招商花园里店',
}


def main() -> int:
    xlsx_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_XLSX
    if not xlsx_path.exists():
        print(f'目标表不存在：{xlsx_path}')
        return 1
    try:
        from openpyxl import load_workbook
    except ImportError:
        print('缺少 openpyxl：请先 pip install openpyxl')
        return 1

    wb = load_workbook(str(xlsx_path), data_only=True, read_only=True)
    ws = wb[wb.sheetnames[0]]
    # 表头自动定位：找含「门店」的列，目标列取其右侧第一列。
    # 兼容旧版（A=门店/B=目标）与 12 月新版（A=区域/B=门店/C=会员目标）。
    header = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
    name_col = next((i for i, v in enumerate(header)
                     if v and '门店' in str(v)), 0)
    target_col = name_col + 1
    print(f'表头定位：门店列={name_col + 1}，目标列={target_col + 1}')
    entries = []
    for row in ws.iter_rows(min_row=2, max_col=target_col + 1, values_only=True):
        name = row[name_col] if len(row) > name_col else None
        target = row[target_col] if len(row) > target_col else None
        name = (str(name).strip() if name is not None else '')
        if not name:
            continue
        try:
            target = float(target or 0)
        except (TypeError, ValueError):
            print(f'目标值非法，跳过：{name} → {target!r}')
            continue
        entries.append((name, target))
    wb.close()
    if not entries:
        print('没有读到任何目标数据（Sheet1 第 2 行起应有「门店/目标」两列）')
        return 1

    plan_month = plan_month_from(xlsx_path)
    print(f'储值计划月份：{plan_month}')
    db = Database(app_root() / 'data' / 'monitor.db')
    store_rows = db.stores()
    name_to_id = {s['store_name']: s['store_id'] for s in store_rows}

    def norm(name):
        '''归一化：去结尾「店」字、去「广场」后缀，缩小名称差异。'''
        if name.endswith('店'):
            name = name[:-1]
        return name.replace('广场', '')

    def fuzzy_match(name):
        '''近似匹配：先归一化相等，再要求唯一包含关系，避免误配。返回 store_id。'''
        key = norm(name)
        eq = [n for n in name_to_id if norm(n) == key]
        if len(eq) == 1:
            return name_to_id[eq[0]], '名称归一化后匹配'
        contains = [n for n in name_to_id
                    if key in norm(n) or norm(n) in key]
        if len(contains) == 1:
            return name_to_id[contains[0]], '唯一包含关系匹配'
        return None, ''

    matched, unmatched = 0, []
    for name, target in entries:
        alias = ALIASES.get(name)
        if alias:
            name_to_id.setdefault(alias, None)
            store_id = name_to_id.get(alias) or name_to_id.get(name)
            note = '别名表匹配'
        else:
            store_id = name_to_id.get(name)
            note = '名称精确匹配'
        if not store_id:
            store_id, note = fuzzy_match(name)
        if store_id:
            db.set_recharge_target(store_id, target, plan_month)
            matched += 1
            if note != '名称精确匹配':
                print(f'近似匹配：{name} → {note}')
        else:
            unmatched.append(name)
    print(f'导入完成：{matched}/{len(entries)} 家门店目标已写入 recharge_targets')
    if unmatched:
        print('以下门店名未匹配到 BI 系统门店（未导入，请核对名称）：')
        for name in unmatched:
            print(f'  - {name}')
    if matched:
        db.refresh_target_completions()
        print('完成率快照已刷新')
    return 0


if __name__ == '__main__':
    sys.exit(main())
