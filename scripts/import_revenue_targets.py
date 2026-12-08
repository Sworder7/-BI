# -*- coding: utf-8 -*-
'''导入门店营收月度目标（.xls → monitor.db 的 revenue_targets 表）。

用法：
    python scripts/import_revenue_targets.py            # 默认读桌面「11月销售计划导入模板新(1).xls」
    python scripts/import_revenue_targets.py 某文件.xls  # 指定其他目标表

模板格式（用友/收银销售计划导入模板）：第 1 行说明、第 2 行表头、数据行中
B 列=门店名称、C 列=月份、D 列=月计划值。按门店名精确/近似匹配 stores 表
写入目标；匹配不上的行逐条列出，不影响其他行。导入后立即刷新完成率快照。
'''
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from server.database import Database
from app_paths import app_root  # noqa: E402

DEFAULT_XLS = Path.home() / 'Desktop' / '11月销售计划导入模板新(1).xls'


def plan_month_of(month):
    '''把模板里的月份数字转成 YYYY-MM；比当前月大时按上一年处理（如 1 月导入去年 12 月计划）。'''
    today = date.today()
    year = today.year if month <= today.month else today.year - 1
    return f'{year}-{month:02d}'


# 目标表门店名 → BI 系统门店名的手工别名（自动匹配处理不了的差异在此登记）
ALIASES = {
    '十尾鲜上海亚乐城店': '十尾鲜上海松江亚乐城店',
}

# 源表月计划值有误、需按逐日计划之和修正的门店（确认后登记，避免重导入回退）。
# 12月表「十尾鲜常熟永旺梦乐城店」月计划填 480000，逐日合计 563000，按后者为准。
TARGET_OVERRIDES = {
    '十尾鲜常熟永旺梦乐城': 563000.0,
}


def main() -> int:
    xls_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_XLS
    if not xls_path.exists():
        print(f'目标表不存在：{xls_path}')
        return 1
    try:
        import xlrd
    except ImportError:
        print('缺少 xlrd：请先 pip install xlrd（读取旧版 .xls 需要）')
        return 1

    wb = xlrd.open_workbook(str(xls_path))
    ws = wb.sheet_by_index(0)
    entries = []
    for r in range(2, ws.nrows):  # 第 1 行说明、第 2 行表头，数据从第 3 行
        name = ws.cell_value(r, 1)
        month = ws.cell_value(r, 2)
        target = ws.cell_value(r, 3)
        # 第 5 列起为「1日~31日」逐日计划值（列 4~34），供「当日完成率」使用
        day_targets = {}
        for c in range(4, min(ws.ncols, 35)):
            try:
                v = float(ws.cell_value(r, c) or 0)
            except (TypeError, ValueError):
                continue
            if v > 0:
                day_targets[str(c - 3)] = round(v, 2)
        name = str(name).strip() if name else ''
        if not name:
            continue
        try:
            month = int(float(month))
        except (TypeError, ValueError):
            month = 0
        try:
            target = float(target or 0)
        except (TypeError, ValueError):
            print(f'目标值非法，跳过：{name} → {target!r}')
            continue
        entries.append((name, month, target, day_targets))
    if not entries:
        print('没有读到任何目标数据（应从第 3 行起含「门店名称/月份/月计划值/1日~31日」）')
        return 1
    months = sorted({m for _, m, _, _ in entries})
    print(f'读到 {len(entries)} 行目标，月份：{months}')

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
    for name, month, target, day_targets in entries:
        alias = ALIASES.get(name)
        if alias:
            store_id = name_to_id.get(alias) or name_to_id.get(name)
            note = '别名表匹配'
        else:
            store_id = name_to_id.get(name)
            note = '名称精确匹配'
        if not store_id:
            store_id, note = fuzzy_match(name)
        if store_id:
            override = TARGET_OVERRIDES.get(name)
            if override is not None and abs(override - target) > 0.01:
                print(f'月计划修正：{name} {target:,.0f} → {override:,.0f}（按逐日计划合计）')
                target = override
            db.set_revenue_target(store_id, target, day_targets,
                                  plan_month_of(month))
            matched += 1
            if note != '名称精确匹配':
                print(f'近似匹配：{name} → {note}')
        else:
            unmatched.append(name)
    print(f'导入完成：{matched}/{len(entries)} 家门店营收目标已写入 revenue_targets')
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
