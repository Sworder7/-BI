'''日报生成模块：读取当前门店数据，渲染营收/储值 TOP10 快报图片。

- 数据口径：revenue_records 最新营业日，营收/储值各取前 10 名（金额降序）
- 保存位置：默认桌面「日报」文件夹（不存在自动创建；桌面路径经注册表解析，
  兼容 OneDrive 重定向），也可用配置 [report] save_dir 覆盖
- 生成结果：门店快报_<营业日期>.png
'''
from __future__ import annotations

import sqlite3
from pathlib import Path

from scraper.logging_setup import get_logger

log = get_logger('report')

W = 960
MARGIN = 48
ROW_H = 58
TITLE_H = 118
SUMMARY_H = 118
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
    target = Path(save_dir) if save_dir.strip() else desktop_dir() / '日报'
    target.mkdir(parents=True, exist_ok=True)
    return target


# ---------------------------------------------------------------- 数据读取
def _load_top10(db: Database) -> dict:  # noqa: F821 —— 仅类型提示
    '''读取最新营业日的营收/储值 TOP10 与汇总，供绘图使用。'''
    conn = sqlite3.connect(db.db_path)
    conn.row_factory = sqlite3.Row
    try:
        latest = conn.execute(
            'SELECT MAX(biz_date) FROM revenue_records').fetchone()[0]
        if not latest:
            raise RuntimeError('数据库中没有营业数据，无法生成日报')
        q = ('''SELECT s.store_name, r.revenue, r.orders, r.avg_ticket,
                       r.recharge, r.recharge_count
                FROM revenue_records r JOIN stores s ON s.store_id=r.store_id
                WHERE r.biz_date=?''')
        revenue_top = [dict(r) for r in conn.execute(
            q + ' ORDER BY r.revenue DESC LIMIT 10', (latest,))]
        recharge_top = [dict(r) for r in conn.execute(
            q + ' ORDER BY r.recharge DESC LIMIT 10', (latest,))]
        totals = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(revenue),0), COALESCE(SUM(recharge),0), '
            'COALESCE(SUM(recharge_count),0) FROM revenue_records WHERE biz_date=?',
            (latest,)).fetchone()
        return {'latest': latest, 'revenue_top': revenue_top,
                'recharge_top': recharge_top, 'totals': tuple(totals)}
    finally:
        conn.close()


# ---------------------------------------------------------------- 绘图
def generate_daily_report(db, save_dir: str = '') -> Path:
    '''生成日报图片并保存到 save_dir（默认桌面「日报」），返回图片路径。'''
    from PIL import Image, ImageDraw, ImageFont

    def font(size, bold=False):
        return ImageFont.truetype(_FONT_BOLD if bold else _FONT_PATH, size)

    data = _load_top10(db)
    latest = data['latest']
    rev_top, chg_top = data['revenue_top'], data['recharge_top']
    store_count, total_rev, total_chg, chg_count = data['totals']

    H = (TITLE_H + SUMMARY_H + HEAD_H + ROW_H * 10 + GAP
         + HEAD_H + ROW_H * 10 + FOOTER_H)
    img = Image.new('RGB', (W, H), '#F5F7FA')
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 12], fill='#0E5DA8')

    f_title = font(40, True)
    f_date = font(24)
    f_sum_label = font(22)
    f_sum_val = font(26, True)
    f_head = font(22, True)
    f_rank = font(22, True)
    f_name = font(22)
    f_num = font(22)
    f_footer = font(18)

    d.text((MARGIN, 40), '十尾鲜门店快报', font=f_title, fill='#1A2233')
    date_cn = f'{latest[:4]}年{int(latest[5:7])}月{int(latest[8:])}日'
    d.text((MARGIN + 320, 56), date_cn, font=f_date, fill='#6B7688')

    sy = TITLE_H + 6
    d.rounded_rectangle([MARGIN, sy, W - MARGIN, sy + SUMMARY_H - 22], 16,
                        fill='#FFFFFF', outline='#E3E8F0')
    labels = [('门店数', f'{store_count} 家'), ('总营收', f'¥{total_rev:,.2f}'),
              ('总储值', f'¥{total_chg:,.2f}'), ('储值笔数', f'{chg_count} 笔')]
    col_w = (W - 2 * MARGIN) // 4
    for i, (lab, val) in enumerate(labels):
        cx = MARGIN + col_w * i + col_w // 2
        color = '#C2410C' if '储值' in lab else '#0E5DA8'
        tb = d.textbbox((0, 0), val, font=f_sum_val)
        d.text((cx - (tb[2] - tb[0]) // 2, sy + 18), val,
               font=f_sum_val, fill=color)
        lb = d.textbbox((0, 0), lab, font=f_sum_label)
        d.text((cx - (lb[2] - lb[0]) // 2, sy + 58), lab,
               font=f_sum_label, fill='#8A93A3')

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

    # 营收表
    y = TITLE_H + SUMMARY_H
    d.text((MARGIN, y), '营收 TOP10', font=font(26, True), fill='#0E5DA8')
    y += 40
    d.rounded_rectangle([MARGIN, y, W - MARGIN, y + 46], 10, fill='#0E5DA8')
    d.text((MARGIN + 24, y + 10), '排名', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 96, y + 10), '门店', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 460, y + 10), '营收', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 640, y + 10), '订单', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 760, y + 10), '客单价', font=f_head, fill='#FFFFFF')
    yy = y + 50
    for i, r in enumerate(rev_top):
        row_common(yy, i, r['store_name'])
        d.text((MARGIN + 460, yy + 12), f"¥{r['revenue']:,.2f}",
               font=f_num, fill='#0E5DA8')
        d.text((MARGIN + 640, yy + 12), str(r['orders']),
               font=f_num, fill='#475266')
        d.text((MARGIN + 760, yy + 12), f"¥{r['avg_ticket']:.2f}",
               font=f_num, fill='#475266')
        yy += ROW_H

    # 储值表
    y = yy + GAP - 10
    d.text((MARGIN, y), '储值 TOP10', font=font(26, True), fill='#C2410C')
    y += 40
    d.rounded_rectangle([MARGIN, y, W - MARGIN, y + 46], 10, fill='#C2410C')
    d.text((MARGIN + 24, y + 10), '排名', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 96, y + 10), '门店', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 460, y + 10), '储值金额', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 700, y + 10), '笔数', font=f_head, fill='#FFFFFF')
    yy = y + 50
    for i, r in enumerate(chg_top):
        row_common(yy, i, r['store_name'])
        d.text((MARGIN + 460, yy + 12), f"¥{r['recharge']:,.2f}",
               font=f_num, fill='#C2410C')
        d.text((MARGIN + 700, yy + 12), f"{r['recharge_count']} 笔",
               font=f_num, fill='#475266')
        yy += ROW_H

    d.text((MARGIN, H - 62), '数据来源：十尾鲜 BI 工作台 · 营业日报',
           font=f_footer, fill='#8A93A3')
    d.text((MARGIN, H - 34), '储值 = 当日会员充值金额；营收 = 当日实收金额',
           font=f_footer, fill='#8A93A3')

    out_dir = report_dir(save_dir)
    out = out_dir / f'门店快报_{latest}.png'
    img.save(out)
    log.info('日报已生成：%s', out)
    return out
