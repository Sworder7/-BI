'''日报生成模块：读取当前门店数据，渲染营收/储值 TOP10 快报图片。

- 数据口径：最新营业日为「昨日」；「当前」= 窗口期累计（近 period_days 天，
  截至最新营业日，与工作台窗口期口径一致）
- 版式：表头带生成时间戳；不展示整体门店汇总；
  营收 TOP10 列为 排名/门店/当前营收/昨日营收/当日完成率
  （按窗口期营收降序；当日完成率 = 当日营收 ÷ 当日计划值，
   与工作台明细表「当日完成率」同源，取 revenue_targets.day_completion 快照）
  储值 TOP10 列为 排名/门店/当前储值/昨日储值/储值完成率
  （按窗口期储值降序；储值完成率 = 本月累计储值 ÷ 当月目标，
   与工作台明细表同源，取 recharge_targets.completion 快照）
- 保存位置：默认桌面「日报」文件夹（不存在自动创建；桌面路径经注册表解析，
  兼容 OneDrive 重定向），也可用配置 [report] save_dir 覆盖
- 生成结果：门店快报_<营业日期>.png
'''
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from scraper.logging_setup import get_logger

log = get_logger('report')

W = 1020
MARGIN = 48
ROW_H = 58
TITLE_H = 118
GAP = 36
FOOTER_H = 90
HEAD_H = 70

_FONT_PATH = r'C:\Windows\Fonts\msyh.ttc'
_FONT_BOLD = r'C:\Windows\Fonts\msyhbd.ttc'


# ---------------------------------------------------------------- 目录解析
def desktop_dir() -> Path:
    '''解析当前用户真实桌面路径（经注册表，兼容 OneDrive 重定向）。'''
    import os
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion'
                r'\Explorer\User Shell Folders') as key:
            raw, _ = winreg.QueryValueEx(key, 'Desktop')
        expanded = os.path.expandvars(raw)
        if Path(expanded).is_dir():
            return Path(expanded)
    except Exception as exc:  # 注册表不可用时退回默认
        log.warning('注册表解析桌面路径失败，退回默认：%s', exc)
    return Path.home() / 'Desktop'


def report_dir(save_dir: str = '') -> Path:
    '''日报保存目录：配置优先，否则桌面「日报」文件夹，不存在自动创建。'''
    target = Path(save_dir) if (save_dir or '').strip() else desktop_dir() / '日报'
    target.mkdir(parents=True, exist_ok=True)
    return target


# ---------------------------------------------------------------- 数据读取
def _load_top10(db: Database, period_days: int = 30) -> dict:  # noqa: F821
    '''读取窗口期/最新营业日的营收、储值 TOP10（含目标完成率），供绘图使用。

    窗口期 = 近 period_days 天截至最新营业日（与工作台窗口期口径一致）。
    营收榜按窗口期营收降序，储值榜按窗口期储值降序，各取前 10 名。
    完成率与工作台明细表同源：营收榜取当日完成率（day_completion 快照）、
    储值榜取储值完成率（completion 快照）。
    '''
    conn = sqlite3.connect(db.db_path)
    conn.row_factory = sqlite3.Row
    try:
        latest = conn.execute(
            'SELECT MAX(biz_date) FROM revenue_records').fetchone()[0]
        if not latest:
            raise RuntimeError('数据库中没有营业数据，无法生成日报')
        window_start = (date.fromisoformat(latest)
                        - timedelta(days=max(1, period_days) - 1)).isoformat()
        # 目标完成率快照（每次抓取后 refresh_target_completions 重算持久化）
        rev_tg, chg_tg = {}, {}
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if 'revenue_targets' in tables:
            rev_tg = {r['store_id']: r['day_completion'] for r in conn.execute(
                'SELECT store_id, day_completion FROM revenue_targets')}
        if 'recharge_targets' in tables:
            chg_tg = {r['store_id']: r['completion'] for r in conn.execute(
                'SELECT store_id, completion FROM recharge_targets')}
        # 各店最新营业日（昨日口径按各店自身最新数据，避免部分门店缺数时错位）
        latest_by_store = {
            r['store_id']: r['biz_date']
            for r in conn.execute(
                'SELECT store_id, MAX(biz_date) AS biz_date '
                'FROM revenue_records GROUP BY store_id')}
        q = ('''SELECT r.store_id, s.store_name, r.biz_date, r.revenue,
                       r.orders, r.avg_ticket, r.recharge, r.recharge_count,
                       r.metrics_json
                FROM revenue_records r JOIN stores s ON s.store_id=r.store_id
                WHERE r.biz_date BETWEEN ? AND ?''')
        rows = [dict(r) for r in conn.execute(q, (window_start, latest))]
        grouped = {}
        for row in rows:
            grouped.setdefault(row['store_id'], []).append(row)

        def build(store_rows, key):
            latest_day = latest_by_store.get(store_rows[0]['store_id'])
            rec_day = next((r for r in store_rows
                            if r['biz_date'] == latest_day), None)
            item = {
                'store_id': store_rows[0]['store_id'],
                'store_name': store_rows[0]['store_name'],
                'window': round(sum(r[key] or 0 for r in store_rows), 2),
                'day': round(rec_day[key], 2) if rec_day else 0,
            }
            if key == 'recharge':
                item['chg_pct'] = chg_tg.get(store_rows[0]['store_id'])
            else:
                item['day_pct'] = rev_tg.get(store_rows[0]['store_id'])
            return item

        by_window = lambda item: item['window']  # noqa: E731
        revenue_top = sorted((build(recs, 'revenue')
                              for recs in grouped.values()),
                             key=by_window, reverse=True)[:10]
        recharge_top = sorted((build(recs, 'recharge')
                               for recs in grouped.values()),
                              key=by_window, reverse=True)[:10]
        return {'latest': latest, 'window_start': window_start,
                'revenue_top': revenue_top, 'recharge_top': recharge_top}
    finally:
        conn.close()


# ---------------------------------------------------------------- 绘图
def generate_daily_report(db, save_dir: str = '',
                          period_days: int = 30) -> Path:
    '''生成日报图片并保存到 save_dir（默认桌面「日报」），返回图片路径。

    period_days：窗口期天数（「当前营收/储值」的累计口径），与工作台一致。'''
    from PIL import Image, ImageDraw, ImageFont

    def font(size, bold=False):
        return ImageFont.truetype(_FONT_BOLD if bold else _FONT_PATH, size)

    data = _load_top10(db, period_days)
    latest = data['latest']
    rev_top, chg_top = data['revenue_top'], data['recharge_top']

    H = (TITLE_H + HEAD_H + ROW_H * 10 + GAP
         + HEAD_H + ROW_H * 10 + FOOTER_H)
    img = Image.new('RGB', (W, H), '#F5F7FA')
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 12], fill='#0E5DA8')

    f_title = font(40, True)
    f_date = font(24)
    f_head = font(22, True)
    f_rank = font(22, True)
    f_name = font(22)
    f_num = font(22)
    f_footer = font(18)

    d.text((MARGIN, 40), '十尾鲜门店快报', font=f_title, fill='#1A2233')
    date_cn = f'{latest[:4]}年{int(latest[5:7])}月{int(latest[8:])}日'
    stamp = datetime.now().strftime('%m-%d %H:%M')
    d.text((MARGIN + 320, 56), date_cn, font=f_date, fill='#6B7688')
    d.text((MARGIN + 560, 56), f'生成于 {stamp}', font=f_date, fill='#9AA3B2')

    MEDAL_COLOR = ('#D97706', '#6B7688', '#B45309')

    def row_bg(y, i):
        if i % 2 == 0:
            d.rounded_rectangle([MARGIN, y, W - MARGIN, y + ROW_H - 12], 10,
                                fill='#FFFFFF')
        else:
            d.rounded_rectangle([MARGIN, y, W - MARGIN, y + ROW_H - 12], 10,
                                fill='#FFFFFF', outline='#EEF1F6')

    def rank_color(i):
        return MEDAL_COLOR[i] if i < 3 else '#475266'

    def row_common(y, i, name):
        row_bg(y, i)
        d.text((MARGIN + 28, y + 12), f'{i + 1}', font=f_rank,
               fill=rank_color(i))
        d.text((MARGIN + 96, y + 12), name.replace('十尾鲜·', ''),
               font=f_name, fill='#1A2233')

    # 两张榜单共用的 5 列横向定位（排名/门店/当前/昨日/完成率）
    X_CUR, X_DAY, X_TAIL = MARGIN + 415, MARGIN + 645, MARGIN + 800

    def head_cells(title, head_fill):
        d.text((MARGIN, y), title, font=font(26, True), fill=head_fill)
        y2 = y + 40
        d.rounded_rectangle([MARGIN, y2, W - MARGIN, y2 + 46], 10,
                            fill=head_fill)
        d.text((MARGIN + 24, y2 + 10), '排名', font=f_head, fill='#FFFFFF')
        d.text((MARGIN + 96, y2 + 10), '门店', font=f_head, fill='#FFFFFF')
        d.text((X_CUR, y2 + 10), cur_label, font=f_head, fill='#FFFFFF')
        d.text((X_DAY, y2 + 10), day_label, font=f_head, fill='#FFFFFF')
        d.text((X_TAIL, y2 + 10), tail_label, font=f_head, fill='#FFFFFF')
        return y2 + 50

    # 营收表：排名 / 门店 / 当前营收 / 昨日营收 / 当日完成率（按当前营收降序）
    cur_label, day_label, tail_label = '当前营收', '昨日营收', '当日完成率'
    y = TITLE_H
    yy = head_cells('营收 TOP10', '#0E5DA8')
    for i, r in enumerate(rev_top):
        row_common(yy, i, r['store_name'])
        d.text((X_CUR, yy + 12), f"¥{r['window']:,.2f}",
               font=f_num, fill='#0E5DA8')
        d.text((X_DAY, yy + 12), f"¥{r['day']:,.2f}",
               font=f_num, fill='#1A2233')
        dp = r.get('day_pct')
        d.text((X_TAIL, yy + 12),
               f"{dp * 100:.1f}%" if dp is not None else '--',
               font=f_num, fill='#475266')
        yy += ROW_H

    # 储值表：排名 / 门店 / 当前储值 / 昨日储值 / 储值完成率（按当前储值降序）
    cur_label, day_label, tail_label = '当前储值', '昨日储值', '储值完成率'
    y = yy + GAP - 10
    yy = head_cells('储值 TOP10', '#C2410C')
    for i, r in enumerate(chg_top):
        row_common(yy, i, r['store_name'])
        d.text((X_CUR, yy + 12), f"¥{r['window']:,.2f}",
               font=f_num, fill='#C2410C')
        d.text((X_DAY, yy + 12), f"¥{r['day']:,.2f}",
               font=f_num, fill='#1A2233')
        cp = r.get('chg_pct')
        d.text((X_TAIL, yy + 12),
               f"{cp * 100:.1f}%" if cp is not None else '--',
               font=f_num, fill='#475266')
        yy += ROW_H

    d.text((MARGIN, H - 62), '数据来源：十尾鲜 BI 工作台 · 营业日报',
           font=f_footer, fill='#8A93A3')
    d.text((MARGIN, H - 34),
           f'当前营收/储值 = 近{period_days}天累计；'
           '当日完成率 = 当日营收 ÷ 当日目标；储值完成率 = 本月累计储值 ÷ 当月目标',
           font=f_footer, fill='#8A93A3')

    out_dir = report_dir(save_dir)
    out = out_dir / f'门店快报_{latest}.png'
    img.save(out)
    log.info('日报已生成：%s', out)
    return out
