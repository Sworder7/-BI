'''日报生成模块：读取门店数据，渲染宋式美学营收/储值十强快报图片。

- 数据口径：「当日」= 最新营业日（当日累计实收/储值，榜单按当日值降序排名）；
  「上周环比」= 最新营业日往前推 7 天（同一星期几）的营业日
  营收榜列为 排名/门店/当日营收/上周环比/当日完成率
  （当日完成率 = 当日营收 ÷ 当日计划值，取 revenue_targets.day_completion 快照）
  储值榜列为 排名/门店/当日储值/上周环比/当月完成率
  （当月完成率 = 本月累计储值 ÷ 当月目标，取 recharge_targets.completion 快照）
- 版式：宣纸底 + 花鸟暗纹 + 品牌 logo + 小篆印 + 双榜 + 品牌口号；
  素材在 assets/report/（随代码入库），字体按候选列表回退，缺失时降级默认字体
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

# 宋式版式：画布与配色
W, H = 1080, 1956
BG = '#F4E3CE'
INK = '#26221E'
INK2 = '#6B6257'
CINNABAR = '#A0342A'
GOLD = '#9A8455'
LINE = '#CBBCA4'
LINE_SOFT = '#DCCEB6'

# 素材目录（随代码入库，不依赖桌面/临时路径）
_ASSETS = Path(__file__).resolve().parent / 'assets' / 'report'
_BG_SRC = _ASSETS / 'paper_bg.png'
_LOGO_SRC = _ASSETS / 'logo.png'
_ZHUAN_SRC = _ASSETS / 'seal.ttf'          # 中山王篆（OFL 可商用）
_BIRDFLOWER_SRC = _ASSETS / 'birdflower_overlay.png'

# 系统字体：思源宋体 Heavy / 宋体 / 楷体；缺失时按 fallback 逐个回退
_SERIF_CANDIDATES = [
    r'C:\Windows\Fonts\Source Han Serif SC Heavy (TrueType).ttf',
    r'C:\Windows\Fonts\simsun.ttc',
]
_SONG_CANDIDATES = [r'C:\Windows\Fonts\simsun.ttc', r'C:\Windows\Fonts\msyh.ttc']
_KAI_CANDIDATES = [r'C:\Windows\Fonts\simkai.ttf', r'C:\Windows\Fonts\simsun.ttc']

CN_NUM = '〇一二三四五六七八九'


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
    '''读取当日/昨日的营收、储值 TOP10（含目标完成率），供绘图使用。

    当日 = 最新营业日（当日累计值），上周当日 = 往前推 7 天（同一星期几）的营业日；
    营收榜按当日累计营收降序，储值榜按当日累计储值降序，各取前 10 名。
    完成率与工作台明细表同源：营收榜取当日完成率（day_completion 快照）、
    储值榜取储值完成率（completion 快照）；仅当月计划生效，计划未导入时
    显示「--」。period_days 参数保留兼容，不再使用。
    '''
    conn = sqlite3.connect(db.db_path)
    conn.row_factory = sqlite3.Row
    try:
        latest = conn.execute(
            'SELECT MAX(biz_date) FROM revenue_records').fetchone()[0]
        if not latest:
            raise RuntimeError('数据库中没有营业数据，无法生成日报')
        # 上周当日 = 最新营业日往前推 7 天（同一星期几），用于环比对比
        prev = (date.fromisoformat(latest) - timedelta(days=7)).isoformat()
        # 目标完成率快照（每次抓取后 refresh_target_completions 重算持久化）
        # 只有计划月份等于当前月份才取快照，旧月份计划在本月完成率列显示「--」
        current_month = date.today().strftime('%Y-%m')
        rev_tg, chg_tg = {}, {}
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if 'revenue_targets' in tables:
            rev_tg = {r['store_id']: r['day_completion'] for r in conn.execute(
                'SELECT store_id, day_completion, plan_month FROM revenue_targets'
            ) if (r['plan_month'] or '') == current_month}
        if 'recharge_targets' in tables:
            chg_tg = {r['store_id']: r['completion'] for r in conn.execute(
                'SELECT store_id, completion, plan_month FROM recharge_targets'
            ) if (r['plan_month'] or '') == current_month}
        q = ('''SELECT r.store_id, s.store_name, r.biz_date, r.revenue,
                       r.orders, r.avg_ticket, r.recharge, r.recharge_count,
                       r.metrics_json
                FROM revenue_records r JOIN stores s ON s.store_id=r.store_id
                WHERE r.biz_date IN (?, ?)''')
        grouped = {}
        for row in conn.execute(q, (latest, prev)):
            grouped.setdefault(row['store_id'], []).append(dict(row))

        def build(store_rows, key):
            rec_day = next((r for r in store_rows
                            if r['biz_date'] == latest), None)
            rec_prev = next((r for r in store_rows
                             if r['biz_date'] == prev), None)
            item = {
                'store_id': store_rows[0]['store_id'],
                'store_name': store_rows[0]['store_name'],
                'day': round(rec_day[key], 2) if rec_day else 0,
                'prev': round(rec_prev[key], 2) if rec_prev else 0,
            }
            if key == 'recharge':
                item['chg_pct'] = chg_tg.get(item['store_id'])
            else:
                item['day_pct'] = rev_tg.get(item['store_id'])
            return item

        revenue_top = sorted((build(recs, 'revenue')
                              for recs in grouped.values()),
                             key=lambda it: it['day'], reverse=True)[:10]
        recharge_top = sorted((build(recs, 'recharge')
                               for recs in grouped.values()),
                              key=lambda it: it['day'], reverse=True)[:10]
        return {'latest': latest, 'prev': prev,
                'revenue_top': revenue_top, 'recharge_top': recharge_top}
    finally:
        conn.close()


# ---------------------------------------------------------------- 绘图
def _pick_font(candidates, size):
    '''按候选顺序返回第一个可用字体，全部缺失时回退 PIL 默认字体。'''
    from PIL import ImageFont
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def generate_daily_report(db, save_dir: str = '',
                          period_days: int = 30) -> Path:
    '''生成宋式美学日报图片并保存到 save_dir（默认桌面「日报」），返回图片路径。

    宋式版式：宣纸底纹 + 花鸟暗纹 + 品牌 logo + 小篆印 + 营收/储值双榜 + 品牌口号。
    period_days：保留兼容参数，不再使用（榜单已改为当日/上周同期累计口径）。'''
    from PIL import Image, ImageDraw

    def F(path, size):
        from PIL import ImageFont
        return ImageFont.truetype(path, size)

    def cn_digits(s):
        return ''.join(CN_NUM[int(c)] for c in s)

    def year_cn(s):
        y, m, dd = s[:4], int(s[5:7]), int(s[8:])
        return f'{cn_digits(y)}年{cn_digits(str(m))}月{cn_digits(str(dd))}日'

    def time_cn(t):
        return f'{cn_digits(f"{t.hour:02d}")}时{cn_digits(f"{t.minute:02d}")}分'

    def short(name):
        return name.replace('十尾鲜', '').replace('·', '')

    def money(v):
        return f'{v:,.2f}'

    data = _load_top10(db, period_days)
    latest = data['latest']
    rev, chg = data['revenue_top'], data['recharge_top']
    now = datetime.now()

    # ---------- 底：宣纸背景 + 花鸟暗纹 ----------
    bg = Image.open(_BG_SRC).convert('RGBA').resize((W, H), Image.LANCZOS)
    canvas = Image.new('RGB', (W, H), BG)
    canvas.paste(bg, (0, 0), bg)
    if _BIRDFLOWER_SRC.exists():
        overlay = Image.open(_BIRDFLOWER_SRC).convert('RGBA').resize(
            (W, H), Image.LANCZOS)
        canvas.paste(overlay, (0, 0), overlay)
    d = ImageDraw.Draw(canvas)

    # ---------- 装饰辅助 ----------
    def vline(x, y0, y1, color=CINNABAR, w=2):
        d.line([x, y0, x, y1], fill=color, width=w)

    def center_text(cx, y, text, font, fill):
        bb = d.textbbox((0, 0), text, font=font)
        tw = bb[2] - bb[0]
        d.text((cx - tw / 2, y), text, font=font, fill=fill)
        return tw

    def diamond(cx, cy, r=5, color=GOLD):
        d.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r),
                   (cx - r, cy)], fill=color)

    def seal(x, y, size, text, color=CINNABAR, seal_font=None):
        '''阴文方印：朱底、米色字。seal_font 可指定篆体。'''
        d.rounded_rectangle([x, y, x + size, y + size], radius=3, fill=color)
        d.rectangle([x + 5, y + 5, x + size - 5, y + size - 5],
                    outline=BG, width=2)
        if seal_font:
            f = F(seal_font, int(size * 0.50))
            for i, ch in enumerate(text[:2]):
                bb = d.textbbox((0, 0), ch, font=f)
                gw, gh = bb[2] - bb[0], bb[3] - bb[1]
                tx = x + size / 2 - (bb[0] + gw / 2)
                ty = y + size * (0.28 if i == 0 else 0.68) - bb[1] - gh / 2
                d.text((tx, ty), ch, font=f, fill=BG,
                       stroke_width=1, stroke_fill=BG)
        else:
            f = _pick_font(_SERIF_CANDIDATES, int(size * 0.44))
            if len(text) == 2:
                center_text(x + size / 2, y + size * 0.12, text[0], f, BG)
                center_text(x + size / 2, y + size * 0.52, text[1], f, BG)
            else:
                center_text(x + size / 2, y + size * 0.28, text, f, BG)

    X0, X1 = 92, W - 92

    # ---------- 外框 ----------
    d.rectangle([34, 34, W - 34, H - 34], outline=LINE, width=2)
    d.rectangle([42, 42, W - 42, H - 42], outline=LINE_SOFT, width=1)
    for cx, cy in [(34, 34), (W - 34, 34), (34, H - 34), (W - 34, H - 34)]:
        diamond(cx, cy, 5, GOLD)

    # ---------- 版头：右上 logo + 左上小篆印 + 居中大标题 ----------
    logo = Image.open(_LOGO_SRC).convert('RGBA')
    logo.thumbnail((250, 76), Image.LANCZOS)
    canvas.paste(logo, (X1 - logo.width, 70), logo)
    d = ImageDraw.Draw(canvas)

    if _ZHUAN_SRC.exists():
        seal(X0 + 4, 72, 62, '拾味', seal_font=str(_ZHUAN_SRC))
    else:
        seal(X0 + 4, 72, 62, '拾味')

    center_text(W / 2, 158, '门店实时榜单',
                _pick_font(_SERIF_CANDIDATES, 76), INK)
    center_text(W / 2, 262, 'SHI WEI XIAN  ·  LIVE RANKING',
                _pick_font(_SONG_CANDIDATES, 17), GOLD)

    sep_y = 300
    d.line([X0, sep_y, W / 2 - 92, sep_y], fill=LINE, width=1)
    d.line([X0, sep_y + 4, W / 2 - 92, sep_y + 4], fill=LINE_SOFT, width=1)
    diamond(W / 2, sep_y + 2, 7, CINNABAR)
    diamond(W / 2 - 22, sep_y + 2, 4, GOLD)
    diamond(W / 2 + 22, sep_y + 2, 4, GOLD)
    d.line([W / 2 + 92, sep_y, X1, sep_y], fill=LINE, width=1)
    d.line([W / 2 + 92, sep_y + 4, X1, sep_y + 4], fill=LINE_SOFT, width=1)

    date_str = year_cn(latest) + '　' + time_cn(now) + '　实时'
    fd = _pick_font(_KAI_CANDIDATES, 24)
    bb = d.textbbox((0, 0), date_str, font=fd)
    tw = bb[2] - bb[0]
    cy = 350
    d.line([150, cy + 17, W / 2 - tw / 2 - 22, cy + 17], fill=LINE, width=1)
    diamond(W / 2 - tw / 2 - 12, cy + 17, 4, GOLD)
    d.text((W / 2 - tw / 2, cy), date_str, font=fd, fill=INK2)
    diamond(W / 2 + tw / 2 + 12, cy + 17, 4, GOLD)
    d.line([W / 2 + tw / 2 + 22, cy + 17, W - 150, cy + 17],
           fill=LINE, width=1)

    # ---------- 榜单 ----------
    COL_RANK = X0 + 6
    COL_NAME = X0 + 92
    RIGHT_CUR = X1 - 340
    RIGHT_PRE = X1 - 140
    RIGHT_PCT = X1
    ROW_H = 56
    HEAD_Y0 = 430

    def section(y_top, cn_title, en_title, rows, cur_label, pre_label,
                pct_label, pct_key, accent):
        vline(X0, y_top, y_top + 46, CINNABAR, 3)
        f_title = _pick_font(_SERIF_CANDIDATES, 40)
        d.text((X0 + 20, y_top - 2), cn_title, font=f_title, fill=INK)
        bb = d.textbbox((0, 0), cn_title, font=f_title)
        d.text((X0 + 26 + (bb[2] - bb[0]), y_top + 16), en_title,
               font=_pick_font(_SONG_CANDIDATES, 15), fill=GOLD)

        hy = y_top + 62
        fh = _pick_font(_SERIF_CANDIDATES, 21)
        d.text((COL_RANK, hy), '序', font=fh, fill=accent)
        d.text((COL_NAME, hy), '门店', font=fh, fill=accent)

        def rtext(x, t):
            bb = d.textbbox((0, 0), t, font=fh)
            d.text((x - (bb[2] - bb[0]), hy), t, font=fh, fill=accent)

        rtext(RIGHT_CUR, cur_label)
        rtext(RIGHT_PRE, pre_label)
        rtext(RIGHT_PCT, pct_label)
        d.line([X0, hy + 36, X1, hy + 36], fill=accent, width=2)

        f_rank = _pick_font(_SERIF_CANDIDATES, 24)
        f_name = _pick_font(_SONG_CANDIDATES, 23)
        f_num = _pick_font(_SERIF_CANDIDATES, 23)
        ry = hy + 40
        for i, r in enumerate(rows):
            cy2 = ry + i * ROW_H
            if i % 2 == 0:
                d.rectangle([X0, cy2, X1, cy2 + ROW_H - 4], fill='#EFE2CD')
            rank_color = CINNABAR if i < 3 else INK2
            d.text((COL_RANK, cy2 + 10), f'{i + 1:02d}',
                   font=f_rank, fill=rank_color)
            d.text((COL_NAME, cy2 + 12), short(r['store_name']),
                   font=f_name, fill=INK)

            def rnum(x, t, color):
                bb = d.textbbox((0, 0), t, font=f_num)
                d.text((x - (bb[2] - bb[0]), cy2 + 11), t,
                       font=f_num, fill=color)

            rnum(RIGHT_CUR, money(r['day']), accent)
            rnum(RIGHT_PRE, money(r['prev']), INK2)
            pct = r.get(pct_key)
            rnum(RIGHT_PCT, f'{pct * 100:.1f}%' if pct is not None else '—',
                 INK)
            d.line([X0, cy2 + ROW_H - 4, X1, cy2 + ROW_H - 4],
                   fill=LINE_SOFT, width=1)
        return ry + len(rows) * ROW_H

    y1 = section(HEAD_Y0, '营收十强', 'REVENUE  TOP 10', rev,
                 '当日营收', '上周环比', '当日完成率', 'day_pct', INK)
    y2 = section(y1 + 58, '储值十强', 'RECHARGE  TOP 10', chg,
                 '当日储值', '上周环比', '当月完成率', 'chg_pct', CINNABAR)

    # ---------- 版底：横排品牌口号 ----------
    fy = y2 + 30
    d.line([X0 + 40, fy, X1 - 40, fy], fill=LINE, width=1)
    d.line([X0 + 40, fy + 4, X1 - 40, fy + 4], fill=LINE_SOFT, width=1)

    f_slogan = _pick_font(_KAI_CANDIDATES, 32)
    s1, s2 = '十尾一锅鲜', '梦回宋时宴'
    w1 = d.textbbox((0, 0), s1, font=f_slogan)[2]
    w2 = d.textbbox((0, 0), s2, font=f_slogan)[2]
    gap = 46
    total = w1 + gap + w2
    sx = W / 2 - total / 2
    sy = fy + 24
    d.text((sx, sy), s1, font=f_slogan, fill=INK)
    diamond(sx + w1 + gap / 2, sy + 22, 5, GOLD)
    d.text((sx + w1 + gap, sy), s2, font=f_slogan, fill=INK)

    out_dir = report_dir(save_dir)
    out = out_dir / f'门店快报_{latest}.png'
    canvas.save(out)
    log.info('宋式日报已生成：%s', out)
    return out
