# -*- coding: utf-8 -*-
"""生成门店营收/储值 TOP10 快报图片（用于微信群转发）。"""
import sqlite3
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(r'D:/十尾鲜BI/shixian-bi')
OUT_DIR = Path(r'D:/十尾鲜BI/快报')
OUT_DIR.mkdir(parents=True, exist_ok=True)

FONT_PATH = r'C:\Windows\Fonts\msyh.ttc'
FONT_BOLD = r'C:\Windows\Fonts\msyhbd.ttc'


def font(size, bold=False):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_PATH, size)


conn = sqlite3.connect(ROOT / 'src' / 'data' / 'monitor.db')
conn.row_factory = sqlite3.Row
latest = conn.execute('SELECT MAX(biz_date) FROM revenue_records').fetchone()[0]
q = ('''SELECT s.store_name, r.revenue, r.orders, r.avg_ticket, r.recharge, r.recharge_count
        FROM revenue_records r JOIN stores s ON s.store_id=r.store_id
        WHERE r.biz_date=?''')
rev_top = conn.execute(q + ' ORDER BY r.revenue DESC LIMIT 10', (latest,)).fetchall()
chg_top = conn.execute(q + ' ORDER BY r.recharge DESC LIMIT 10', (latest,)).fetchall()
tot = conn.execute('SELECT COUNT(*), SUM(revenue), SUM(recharge), SUM(recharge_count) '
                   'FROM revenue_records WHERE biz_date=?', (latest,)).fetchone()

W = 960
MARGIN = 48
ROW_H = 58
TITLE_H = 118
SUMMARY_H = 118
HEAD_H = 70
GAP = 36
FOOTER_H = 90
H = TITLE_H + SUMMARY_H + HEAD_H + ROW_H * 10 + GAP + HEAD_H + ROW_H * 10 + FOOTER_H

img = Image.new('RGB', (W, H), '#F5F7FA')
d = ImageDraw.Draw(img)

# 顶部品牌色带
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

# 标题
d.text((MARGIN, 40), '十尾鲜门店快报', font=f_title, fill='#1A2233')
date_cn = f'{latest[:4]}年{int(latest[5:7])}月{int(latest[8:])}日'
d.text((MARGIN + 320, 56), date_cn, font=f_date, fill='#6B7688')

# 汇总条
sy = TITLE_H + 6
d.rounded_rectangle([MARGIN, sy, W - MARGIN, sy + SUMMARY_H - 22], 16, fill='#FFFFFF', outline='#E3E8F0')
labels = [('门店数', f'{tot[0]} 家'), ('总营收', f'¥{tot[1]:,.2f}'), ('总储值', f'¥{tot[2]:,.2f}'), ('储值笔数', f'{tot[3]} 笔')]
col_w = (W - 2 * MARGIN) // 4
for i, (lab, val) in enumerate(labels):
    cx = MARGIN + col_w * i + col_w // 2
    color = '#C2410C' if '储值' in lab else '#0E5DA8'
    tb = d.textbbox((0, 0), val, font=f_sum_val)
    d.text((cx - (tb[2] - tb[0]) // 2, sy + 18), val, font=f_sum_val, fill=color)
    lb = d.textbbox((0, 0), lab, font=f_sum_label)
    d.text((cx - (lb[2] - lb[0]) // 2, sy + 58), lab, font=f_sum_label, fill='#8A93A3')


def table_title(y, text, color):
    d.text((MARGIN, y), text, font=font(26, True), fill=color)


def table_header(y):
    d.rounded_rectangle([MARGIN, y, W - MARGIN, y + 46], 10, fill='#0E5DA8')
    d.text((MARGIN + 24, y + 10), '排名', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 96, y + 10), '门店', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 460, y + 10), '营收', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 640, y + 10), '订单', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 760, y + 10), '客单价', font=f_head, fill='#FFFFFF')


def table_header_chg(y):
    d.rounded_rectangle([MARGIN, y, W - MARGIN, y + 46], 10, fill='#C2410C')
    d.text((MARGIN + 24, y + 10), '排名', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 96, y + 10), '门店', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 460, y + 10), '储值金额', font=f_head, fill='#FFFFFF')
    d.text((MARGIN + 700, y + 10), '笔数', font=f_head, fill='#FFFFFF')


def row_bg(y, i):
    if i % 2 == 0:
        d.rounded_rectangle([MARGIN, y, W - MARGIN, y + ROW_H - 12], 10, fill='#FFFFFF')
    else:
        d.rounded_rectangle([MARGIN, y, W - MARGIN, y + ROW_H - 12], 10, fill='#FFFFFF', outline='#EEF1F6')


MEDAL = {0: ('🥇', '#D97706'), 1: ('🥈', '#6B7688'), 2: ('🥉', '#B45309')}


def row(y, i, name, v1, v2, v3, highlight):
    row_bg(y, i)
    medal, color = MEDAL.get(i, ('', '#475266'))
    d.text((MARGIN + 28, y + 12), f'{i + 1}', font=f_rank, fill=color)
    name = name.replace('十尾鲜·', '')
    d.text((MARGIN + 96, y + 12), name, font=f_name, fill='#1A2233')
    if highlight:
        d.text((W - MARGIN - 24, y + 14), '★', font=font(20), fill='#D97706')
    d.text((MARGIN + 460, y + 12), v1, font=f_num, fill='#0E5DA8')
    d.text((MARGIN + 640, y + 12), v2, font=f_num, fill='#475266')
    d.text((MARGIN + 760, y + 12), v3, font=f_num, fill='#475266')


def row_chg(y, i, name, amount, count):
    row_bg(y, i)
    color = MEDAL.get(i, ('', '#475266'))[1]
    d.text((MARGIN + 28, y + 12), f'{i + 1}', font=f_rank, fill=color)
    d.text((MARGIN + 96, y + 12), name.replace('十尾鲜·', ''), font=f_name, fill='#1A2233')
    d.text((MARGIN + 460, y + 12), amount, font=f_num, fill='#C2410C')
    d.text((MARGIN + 700, y + 12), count, font=f_num, fill='#475266')


# 营收表
y = TITLE_H + SUMMARY_H
table_title(y, '营收 TOP10', '#0E5DA8')
table_header(y + 40)
yy = y + 40 + 50
for i, r in enumerate(rev_top):
    row(yy, i, r['store_name'], f"¥{r['revenue']:,.2f}", str(r['orders']), f"¥{r['avg_ticket']:.2f}", False)
    yy += ROW_H

# 储值表
y = yy + GAP - 10
table_title(y, '储值 TOP10', '#C2410C')
table_header_chg(y + 40)
yy = y + 40 + 50
for i, r in enumerate(chg_top):
    row_chg(yy, i, r['store_name'], f"¥{r['recharge']:,.2f}", f"{r['recharge_count']} 笔")
    yy += ROW_H

# 页脚
d.text((MARGIN, H - 62), '数据来源：十尾鲜 BI 工作台 · 营业日报', font=f_footer, fill='#8A93A3')
d.text((MARGIN, H - 34), '储值 = 当日会员充值金额；营收 = 当日实收金额', font=f_footer, fill='#8A93A3')

out = OUT_DIR / f'门店快报_{latest}.png'
img.save(out)
print('SAVED:', out)
