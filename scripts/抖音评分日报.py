# -*- coding: utf-8 -*-
"""十尾鲜 BI · 抖音评分日报自动化（抖音来客「生意经 · 报表集市」）

与美团《评分日报.py》同一套流水线，业务口径保持一致：
每天按配置时区取「当前自然日的前一天」为业务日期：
  acquire(创建下载任务/复用报表) -> validate(业务日期 + 评分字段) -> archive(存档)
  -> persist(回填目标数据库) -> render(生成工作台 JSON)
每一步都有明确状态与运行流水；失败保留状态、不写脏数据、可重试。
同一业务日期重复执行不会产生重复存档（主键覆盖 + 幂等跳过）。

数据源（已在 1920x1080 最大化 Edge 上实测）：
  抖音生活服务生意经 https://www.life-data.cn/data-bazaar/my/index
  报表集市 -> 门店分类 -> 勾选 门店ID/门店名称/门店评分 -> 统计周期=昨日
  -> 创建下载任务 -> 下载列表 -> 下载（Edge 内置 Office 预览时点「下载文件」）

评分入库：rating_daily_scores(platform='douyin') 与 store_ratings(platform='douyin')，
工作台明细表「抖音评分」列随之更新；存档/流水使用抖音独立表（结构同美团）。

命令：
  python 抖音评分日报.py run    [--date YYYY-MM-DD] [--no-download] [--no-ui] [--force]
  python 抖音评分日报.py retry  [--date YYYY-MM-DD]
  python 抖音评分日报.py render [--date YYYY-MM-DD]
  python 抖音评分日报.py status [--date YYYY-MM-DD]
"""
import argparse
import configparser
import ctypes
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import zipfile
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, '抖音评分日报.ini')
M = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


# ---- 2026-12-19: pywinauto Desktop.windows() 在本机偶发卡死，改用 Win32 枚举 ----
def _edge_hwnds():
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    out = []

    def cb(h, l):
        if u.IsWindowVisible(h):
            n = u.GetWindowTextLengthW(h)
            if n:
                b = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, b, n + 1)
                if 'Edge' in b.value:
                    out.append(h)
        return True

    u.EnumWindows(CB(cb), 0)
    return out


def _install_fast_desktop_windows():
    try:
        from pywinauto import Desktop
        if getattr(Desktop, '_sw_fast_windows', False):
            return

        def _fast(self, **kwargs):
            return [Desktop(backend='uia').window(handle=h) for h in _edge_hwnds()]

        Desktop.windows = _fast
        Desktop._sw_fast_windows = True
    except Exception:
        pass


_install_fast_desktop_windows()


def ensure_runtime_deps():
    """WorkBuddy 内置 Python 升级会重置 site-packages，自动补回缺失依赖。"""
    need = []
    try:
        import pywinauto  # noqa: F401
    except ImportError:
        need.append('pywinauto')
    try:
        import PIL  # noqa: F401
    except ImportError:
        need.append('Pillow')
    _install_fast_desktop_windows()
    if not need:
        return
    try:
        subprocess.run(
            [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
             '--quiet'] + need,
            check=True, timeout=240,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        import pywinauto  # noqa: F401
        import PIL  # noqa: F401
    except Exception as exc:
        print('[deps] 自动补装失败：%s；请手动执行 python -m pip install %s'
              % (exc, ' '.join(need)), flush=True)
NS = {'m': M[1:-1]}

# 与 BI 程序内置 import_file 相同的门店归一化口径（同《评分日报.py》）
MANUAL = {
    '城北万象城店': '52', '大运城店': '59', '上海方圆荟店': '68',
    '嘉定宝龙店': '79', '前湾印象城店': '78', '新街口大洋百货店': '4',
    '启东吾悦广场店': '36', '江桥万达店': '44', '温州平阳店': '47',
    '上海松江大橘邻里店': '43', '上海招商花园店': '31',
    '温州乐清天元广场店': '42', '上海华泾龙湖店': '51',
    '启东吕四店': '49', '海安中央广场店': '29',
    '无锡八佰伴中心店': '2', '昆山招商花园里店': '32',
    '科教城北广场店': '75', '万象天地店': '53', '浒关大润发店': '69',
}

STATUS_LABEL = {
    'ok': '已存档', 'skipped': '已存档（跳过重复）',
    'download_failed': '下载失败 · 待重试',
    'validation_failed': '校验失败 · 待重试',
    'archive_failed': '存档失败 · 待重试',
    'db_failed': '入库失败 · 待重试',
    'render_failed': '渲染失败 · 待重试',
    'stale': '数据非昨日 · 待更新', 'no_data': '暂无该日评分',
}

# 下载任务状态关键词（按文本匹配，不依赖列坐标）
_STATUS_WORDS = ('已完成', '生成中', '处理中', '失败', '已撤销')


# ---------------------------------------------------------------- 配置 / 时间
def load_config():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(CONFIG_PATH, encoding='utf-8')
    g = cp['general']; p = cp['paths']

    def path(key, default):
        raw = p.get(key, default)
        raw = os.path.expandvars(raw)
        return raw if os.path.isabs(raw) else os.path.normpath(os.path.join(BASE, raw))

    return {
        'timezone': g.get('timezone', 'Asia/Shanghai'),
        'utc_offset_hours': g.getfloat('utc_offset_hours', 8),
        'run_time': g.get('run_time', '12:00'),
        'download_dir': path('download_dir', '%USERPROFILE%\\Downloads'),
        'report_glob': p.get('report_glob', '*门店评分*.xlsx'),
        'archive_dir': path('archive_dir', 'data\\rating_archive_douyin'),
        'db_path': path('db_path', 'data\\monitor.db'),
        'web_json': path('web_json', '_internal\\web\\geo\\douyin_rating_daily.json'),
        'log_path': path('log_path', 'logs\\douyin_rating_daily.log'),
        'min_stores': cp['validation'].getint('min_stores', 20),
        'rating_min': cp['validation'].getfloat('rating_min', 0),
        'rating_max': cp['validation'].getfloat('rating_max', 5),
        'skip_zero': cp['validation'].getboolean('skip_zero', True),
        'ui_enabled': cp['download'].getboolean('ui_enabled', True),
        'portal_url': cp['download'].get(
            'portal_url',
            'https://www.life-data.cn/data-bazaar/my/index?groupid=1789263227084953'),
        'task_prefix': cp['download'].get('task_prefix', '十尾鲜门店评分'),
        'load_seconds': cp['download'].getint('load_seconds', 10),
        'wait_seconds': cp['download'].getint('wait_seconds', 240),
        'base_width': cp['download'].getint('base_width', 1920),
        'base_height': cp['download'].getint('base_height', 1080),
        'skip_if_archived': cp['retry'].getboolean('skip_if_archived', True),
        'keep_run_days': cp['retry'].getint('keep_run_days', 90),
    }


def local_now(cfg):
    """按配置时区取当前时间；Windows 无 tzdata 时用配置里的 UTC 偏移回退。"""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(cfg['timezone']))
    except Exception:
        return datetime.now(timezone(timedelta(hours=cfg['utc_offset_hours'])))


def fmt(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def log(cfg, msg):
    line = '%s | %s' % (fmt(local_now(cfg)), msg)
    try:
        os.makedirs(os.path.dirname(cfg['log_path']), exist_ok=True)
        with open(cfg['log_path'], 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 数据库
# rating_daily_scores / store_ratings 与美团共用（platform='douyin' 区分）；
# 存档与流水按同一结构建抖音独立表，互不干扰。
SCHEMA = [
    '''CREATE TABLE IF NOT EXISTS rating_daily_scores (
         biz_date TEXT NOT NULL, store_id TEXT NOT NULL, store_name TEXT, city TEXT,
         platform TEXT NOT NULL, rating REAL NOT NULL, review_count INTEGER DEFAULT 0,
         mid_bad_count INTEGER, mid_reply_rate REAL, updated_at TEXT NOT NULL,
         source TEXT NOT NULL,
         PRIMARY KEY (biz_date, store_id, platform))''',
    '''CREATE TABLE IF NOT EXISTS rating_daily_archives_douyin (
         biz_date TEXT PRIMARY KEY, as_of TEXT NOT NULL, report_name TEXT NOT NULL,
         report_file TEXT NOT NULL, report_sha256 TEXT NOT NULL,
         store_count INTEGER NOT NULL, score_count INTEGER NOT NULL,
         validated_at TEXT NOT NULL, archived_at TEXT NOT NULL,
         run_id INTEGER, status TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS rating_daily_runs_douyin (
         id INTEGER PRIMARY KEY AUTOINCREMENT, biz_date TEXT NOT NULL,
         started_at TEXT NOT NULL, finished_at TEXT, stage TEXT NOT NULL,
         status TEXT NOT NULL, trigger TEXT, report_path TEXT, report_sha256 TEXT,
         store_count INTEGER DEFAULT 0, score_count INTEGER DEFAULT 0,
         error TEXT, retry_of INTEGER)''',
    'CREATE INDEX IF NOT EXISTS idx_rating_runs_douyin_date '
    'ON rating_daily_runs_douyin(biz_date, started_at)',
]


def db(cfg):
    con = sqlite3.connect(cfg['db_path'], timeout=30)
    for sql in SCHEMA:
        con.execute(sql)
    # 旧库迁移：rating_daily_scores 增加中差评数列（与评分日报脚本共用表）
    cols = {r[1] for r in con.execute('PRAGMA table_info(rating_daily_scores)')}
    if 'mid_bad_count' not in cols:
        con.execute('ALTER TABLE rating_daily_scores ADD COLUMN mid_bad_count INTEGER')
    sr_cols = {r[1] for r in con.execute('PRAGMA table_info(store_ratings)')}
    if 'mid_reply_rate' not in cols:
        con.execute('ALTER TABLE rating_daily_scores ADD COLUMN mid_reply_rate REAL')
    if 'mid_bad_count' not in sr_cols:
        con.execute('ALTER TABLE store_ratings ADD COLUMN mid_bad_count INTEGER')
    if 'mid_reply_rate' not in sr_cols:
        con.execute('ALTER TABLE store_ratings ADD COLUMN mid_reply_rate REAL')
    con.commit()
    return con


def parse_count(v):
    """中差评数解析：'0.0'/'3.0'/整数 -> int；空/非法返回 None。"""
    if v is None or str(v).strip() in ('', '--', '-'):
        return None
    try:
        return int(float(str(v).strip()))
    except ValueError:
        return None


def run_begin(con, cfg, biz_date, trigger, retry_of=None):
    # 启动自愈：上次进程被杀后停留在 running 的运行标记为「中断」，保证流水可追溯
    con.execute(
        "UPDATE rating_daily_runs_douyin SET status='interrupted', "
        "error='运行被中断（进程终止），由下次运行自愈标记', finished_at=? "
        "WHERE status='running'", (fmt(local_now(cfg)),))
    con.commit()
    cur = con.execute(
        'INSERT INTO rating_daily_runs_douyin (biz_date,started_at,stage,status,trigger,retry_of) '
        'VALUES (?,?,?,?,?,?)',
        (biz_date, fmt(local_now(cfg)), 'init', 'running', trigger, retry_of))
    con.commit()
    return cur.lastrowid


def run_update(con, cfg, run_id, **kw):
    cols = ','.join('%s=?' % k for k in kw)
    con.execute('UPDATE rating_daily_runs_douyin SET %s WHERE id=?' % cols,
                list(kw.values()) + [run_id])
    con.commit()


def archived(con, biz_date):
    return con.execute(
        'SELECT * FROM rating_daily_archives_douyin WHERE biz_date=? AND status=?',
        (biz_date, 'archived')).fetchone()


# ---------------------------------------------------------------- xlsx 解析
def read_xlsx(path):
    z = zipfile.ZipFile(path)
    try:
        root = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
        rows = []
        for row in root.iter(M + 'row'):
            cells = {}
            for c in row.findall('m:c', NS):
                col = re.match(r'([A-Z]+)', c.get('r')).group(1)
                v = c.find('m:v', NS)
                isel = c.find('m:is', NS)
                if c.get('t') == 'inlineStr' and isel is not None:
                    cells[col] = ''.join(t.text or '' for t in isel.iter(M + 't'))
                elif v is not None:
                    cells[col] = v.text
            rows.append(cells)
        return (rows[0] if rows else {}), rows[1:]
    finally:
        z.close()


def norm_date(v):
    s = (v or '').strip().replace('/', '-').replace('.', '-')
    m = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})', s)
    if not m:
        return ''
    return '%04d-%02d-%02d' % (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_rating(v, cfg):
    if v is None or str(v).strip() in ('', '--', '-'):
        return None
    try:
        x = float(str(v).strip().rstrip('分'))
    except ValueError:
        return None
    if x < cfg['rating_min'] or x > cfg['rating_max']:
        return None
    if cfg['skip_zero'] and x == 0:
        return None
    return round(x, 2)


def norm_name(s):
    t = (s or '').strip()
    for w in ('十尾鲜自助小火锅', '十尾鲜', '自助小火锅'):
        t = t.replace(w, '')
    return re.sub(r'[（）()\s·、，,]', '', t)


def build_name_map(con):
    name_map = {}
    for sid, sname, city in con.execute('SELECT store_id,store_name,city FROM stores'):
        nk = norm_name(sname)
        if not nk:
            continue
        if nk not in name_map:
            name_map[nk] = (sid, sname, city or '')
        elif sid[:1].isdigit() and not name_map[nk][0][:1].isdigit():
            name_map[nk] = (sid, sname, city or '')
    return name_map


def match_store(poi, name_map):
    core = norm_name(poi)
    hits = [v for nk, v in name_map.items()
            if core and nk and (core in nk or nk in core)]
    if len(hits) == 1:
        return hits[0]
    for key, sid in MANUAL.items():
        if key in poi:
            for v in name_map.values():
                if v[0] == sid:
                    return v
    return None


# ---------------------------------------------------------------- 校验
def validate(cfg, path, biz_date):
    errors = []
    try:
        hdr, rows = read_xlsx(path)
    except Exception as e:
        return {'ok': False, 'errors': ['报表无法解析：%s' % e], 'rows': [], 'hdr': {}}
    col = {v: k for k, v in hdr.items()}
    for need in ('天', '门店名称', '门店评分'):
        if need not in col:
            errors.append('缺少必需列：%s' % need)
    if errors:
        return {'ok': False, 'errors': errors, 'rows': rows, 'hdr': hdr}

    dcol, ncol = col['天'], col['门店名称']
    dates = {norm_date(r.get(dcol)) for r in rows}
    dates.discard('')
    # 2026-11 改版后日历点选失效，允许「覆盖式」统计周期（范围含业务日期及更早日期），
    # 入库时 persist 只取业务日期行；未来日期仍不允许
    if biz_date not in dates:
        errors.append('业务日期 %s 不在报表内：报表含 %s' %
                      (biz_date, ','.join(sorted(dates)) or '空'))
    future = sorted(d for d in dates if d > biz_date)
    if future:
        errors.append('报表含晚于业务日期的数据：%s' % ','.join(future))
    compact = biz_date.replace('-', '')
    if compact not in os.path.basename(path):
        errors.append('文件名日期与目标业务日期不一致：%s' % os.path.basename(path))
    rows_biz = [r for r in rows if norm_date(r.get(dcol)) == biz_date]
    if len(rows_biz) < cfg['min_stores']:
        errors.append('业务日期行数不足：%d < %d' % (len(rows_biz), cfg['min_stores']))

    valid = 0
    for r in rows_biz:
        if not (r.get(ncol) or '').strip():
            continue
        if parse_rating(r.get(col['门店评分']), cfg) is not None:
            valid += 1
    if valid == 0:
        errors.append('评分字段无任何合法数值')

    return {'ok': not errors, 'errors': errors, 'rows': rows,
            'rows_biz': rows_biz, 'hdr': hdr, 'col': col, 'valid_scores': valid}


# ---------------------------------------------------------------- 下载
def find_existing(cfg, biz_date):
    """复用下载目录里业务日期正确的报表（含手动下载 / 上次失败留下的文件）。"""
    pat = os.path.join(cfg['download_dir'], cfg['report_glob'])
    cands = sorted(glob.glob(pat), key=os.path.getmtime, reverse=True)
    for p in cands:
        try:
            if validate(cfg, p, biz_date)['ok']:
                return p
        except Exception:
            pass
    return None


class _UI:
    """抖音来客「生意经 · 报表集市」下载自动化。

    登录 Cookie 是应用绑定加密无法离线读取，只能借用已登录的 Edge 界面操作；
    全程优先按控件名+区域定位（比美团固定坐标更稳，不受窗口尺寸影响）。
    """

    def __init__(self, cfg, biz_date, reuse_task=True):
        self.cfg = cfg
        self.biz_date = biz_date
        self.compact = biz_date.replace('-', '')
        # --force/--ui-only 重跑时关闭「复用下载列表里已完成任务」：
        # 早上抓的报表该指标常为 0，中午出数后必须新建任务拿最新数据，
        # 否则永远复用早上那份错误报表（2026-11-30 实测踩坑）。
        self.reuse_task = reuse_task
        # 任务名必须唯一：报表集市不允许重名任务，重名会在「确定」时被校验拦截；
        # 文件名=任务名，仍包含 YYYYMMDD 供校验识别业务日期
        self.task_name = '%s_%s_%s' % (
            cfg['task_prefix'], self.compact, local_now(cfg).strftime('%H%M%S'))
        self.u = ctypes.WinDLL('user32', use_last_error=True)
        u = self.u
        u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.DWORD, ctypes.c_size_t]
        u.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.IsZoomed.argtypes = [wintypes.HWND]
        u.GetForegroundWindow.restype = wintypes.HWND

    # ---- 基础操作 ----
    def click_xy(self, x, y):
        self.u.SetCursorPos(int(x), int(y))
        time.sleep(0.15)
        self.u.mouse_event(0x0002, 0, 0, 0, 0)
        self.u.mouse_event(0x0004, 0, 0, 0, 0)

    def wheel(self, notches):
        r = self.win.element_info.rectangle
        cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        self.u.SetCursorPos(cx, cy)
        time.sleep(0.25)
        self.u.mouse_event(0x0800, 0, 0, int(notches * 120), 0)
        time.sleep(1.2)

    def click_rect_center(self, el):
        r = el.element_info.rectangle
        self.click_xy((r.left + r.right) / 2, (r.top + r.bottom) / 2)

    def texts(self, name=None, ct=('Text', 'Button', 'Hyperlink', 'Edit', 'DataItem', 'TabItem')):
        """枚举页面控件（两遍枚举缓解 Chromium 懒加载）。"""
        from pywinauto import Desktop
        out = []
        for _ in range(2):
            out = []
            try:
                descs = self.win.descendants()
            except Exception:
                time.sleep(1.5)
                continue
            for d in descs:
                try:
                    ei = d.element_info
                    if ei.control_type in ct:
                        nm = (ei.name or '').strip()
                        if name is None or nm == name:
                            out.append((nm, ei.control_type, ei.rectangle, d))
                except Exception:
                    continue
            if out:
                break
            time.sleep(2)
        return out

    def find(self, name, ct='Text', region=None, contains=False):
        """按名称（可含区域约束 [left, top, right, bottom]）找控件；返回 wrapper。"""
        for nm, c, r, d in self.texts(name if not contains else None, (ct,)):
            if contains:
                if name not in nm:
                    continue
            elif nm != name:
                continue
            if c != ct:
                continue
            if region:
                L, T, R, B = region
                if not (L <= r.left <= R and T <= r.top <= B):
                    continue
            return d
        return None

    def edge_exe(self):
        for p in (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                  r'C:\Program Files\Microsoft\Edge\Application\msedge.exe'):
            if os.path.exists(p):
                return p
        return 'msedge.exe'

    def _tab_items(self):
        """标签的稳定标识：runtime_id 不随页面标题变化，标题会变。"""
        from pywinauto import Desktop
        try:
            wins = [w for w in Desktop(backend='uia').windows()
                    if 'Edge' in w.window_text()]
            if not wins:
                return []
            out = []
            for d in wins[0].descendants(control_type='TabItem'):
                try:
                    ei = d.element_info
                    out.append({'rid': ei.runtime_id, 'name': (ei.name or '').strip(),
                                'rect': ei.rectangle, 'el': d})
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def _open_dedicated_tab(self, url):
        """新开专用标签并切到它，返回稳定标识；识别不到返回 None。"""
        import subprocess
        before = self._tab_items()
        before_rids = {i['rid'] for i in before}
        try:
            subprocess.Popen([self.edge_exe(), '--new-tab', url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            return None
        newly = []
        deadline = time.time() + 18
        while time.time() < deadline:
            time.sleep(1)
            now = self._tab_items()
            newly = [i for i in now if i['rid'] not in before_rids]
            if newly:
                break
        if not newly:
            return None
        tab = newly[-1]
        try:
            from pywinauto import Desktop
            wins = [w for w in Desktop(backend='uia').windows()
                    if 'Edge' in w.window_text()]
            if wins:
                wins[0].set_focus()
                time.sleep(0.3)
                r = tab['rect']
                self.click_xy((r.left + r.right) / 2, (r.top + r.bottom) / 2)
        except Exception:
            pass
        self.dedicated_tab = {'rid': tab['rid'], 'name': tab['name'], 'index': len(before)}
        return self.dedicated_tab

    def focus(self):
        self.u.keybd_event(0x12, 0, 0, 0)
        self.u.keybd_event(0x12, 0, 2, 0)   # ALT 抖动绕过前台锁
        self.u.ShowWindow(self.hwnd, 3)     # 最大化：UI 坐标基准
        self.u.SetForegroundWindow(self.hwnd)
        time.sleep(0.6)
        return self.u.GetForegroundWindow() == self.hwnd

    # ---- 主流程 ----
    def run(self):
        from pywinauto import Desktop
        cfg = self.cfg
        edge_tabs_before = self._tab_titles()
        opened_tab = None

        wins = [w for w in Desktop(backend='uia').windows() if 'Edge' in w.window_text()]
        if not wins:
            raise RuntimeError('未找到已打开的 Edge 窗口（需保持浏览器登录抖音来客）')
        self.win = wins[0]
        self.hwnd = self.win.handle
        self.was_zoomed = bool(self.u.IsZoomed(self.hwnd))
        self.focus()
        time.sleep(2)

        # 【2026-12-19 修复】先开专用标签，后续 Ctrl+L 只在这个标签里导航；
        # 旧版直接改"当前标签"，用户开着 BI 看板时会被顶掉。
        opened_tab = self._open_dedicated_tab(cfg['portal_url'])
        if not opened_tab:
            raise RuntimeError('无法创建专用 Edge 标签，已停止以免覆盖你正在看的页面')

        # 【2026-12-16 修复】不再靠标签标题猜"抖音生活服务生意经"（实际标签常叫
        # "抖音来客"，匹配不到就新开标签又没激活，F5 刷在首页 → 全流程落空）。
        # 直接 Ctrl+L 导航到报表集市 URL，再验证集市特征出现。
        self._navigate(cfg['portal_url'])
        self.wheel(12)          # 回到页面顶部：分类页签/筛选项都在顶部
        # F5 强刷一次：日历的日期禁用态（灰格）可能是旧缓存，
        # 刷新后平台最新出数状态才会生效，否则统计周期扩不进新的一天
        self.u.keybd_event(0x74, 0, 0, 0)
        self.u.keybd_event(0x74, 0, 2, 0)
        time.sleep(cfg['load_seconds'] + 8)     # 重载比普通跳转慢，多等 8 秒
        self.wheel(12)

        before = {p for p in glob.glob(os.path.join(cfg['download_dir'], '*.xlsx'))}
        try:
            self._ensure_marketplace()
            # 复用检查：下载列表里同业务日期已有「已完成」任务时直接点下载，
            # 不再重复创建（报表集市每日创建次数有限，重试无需再建任务）。
            # --force/--ui-only 时跳过复用，强制新建任务拿出数后的最新数据。
            if self.reuse_task and self._open_download_list():
                hit = self._find_task_row(
                    '%s_%s_' % (cfg['task_prefix'], self.compact))
                if hit:
                    row_top, name = hit
                    st = self._row_status(row_top)
                    if st == '已完成':
                        log(cfg, '发现同日期已完成任务 %s，直接复用下载' % name)
                        reused = self._download_row(row_top, before, name)
                        if reused:
                            return reused
                        log(cfg, '复用下载未拿到文件，转新建任务流程')
                    else:
                        log(cfg, '同日期任务 %s 当前状态：%s，不满足复用'
                            % (name, st or '未知'))
            self._ensure_marketplace()      # 从下载列表回到集市工作区
            self._ensure_category()
            self._ensure_indicators()
            self._ensure_date()
            self._create_task()
            path = self._wait_and_download(before)
        finally:
            self._cleanup_tabs(edge_tabs_before, opened_tab)
            if not self.was_zoomed:
                try:
                    self.u.ShowWindow(self.hwnd, 9)
                except Exception:
                    pass
        if not path:
            # 兜底：报表可能晚于 _download_row 的等待窗口才落盘
            # （2026-12-09 实测：12:09:37 落盘，脚本 12:09:40 就判失败）。
            # 下载任务确实已完成、文件也已在下载目录时，再扫一次目录并按业务日期
            # 校验复用，避免「下载成功却不入库、不渲染」。
            late = None
            try:
                late = find_existing(self.cfg, self.biz_date)
            except Exception:
                pass
            if late:
                log(self.cfg, '等待窗口内未捕获，兜底复用晚落盘报表：%s'
                    % os.path.basename(late))
                return late
            raise RuntimeError('下载任务已完成，但未等到新报表文件落盘')
        return path

    # ---- 页面各步骤 ----
    def _tab_titles(self):
        from pywinauto import Desktop
        try:
            wins = [w for w in Desktop(backend='uia').windows() if 'Edge' in w.window_text()]
            if not wins:
                return []
            out = []
            for d in wins[0].descendants():
                try:
                    if d.element_info.control_type == 'TabItem':
                        out.append((d.element_info.name or '').strip())
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def _find_tab(self, titles, name):
        return name in titles

    def _open_tab(self, _flag):
        """点击标签页标题切到生意经标签。"""
        from pywinauto import Desktop
        try:
            wins = [w for w in Desktop(backend='uia').windows() if 'Edge' in w.window_text()]
            w = wins[0]
            w.set_focus()
            time.sleep(0.5)
            for d in w.descendants():
                try:
                    nm = (d.element_info.name or '').strip()
                    if nm == '抖音生活服务生意经' and d.element_info.control_type == 'TabItem':
                        r = d.element_info.rectangle
                        self.click_xy((r.left + r.right) / 2, (r.top + r.bottom) / 2)
                        return
                except Exception:
                    continue
        except Exception:
            pass

    def _navigate(self, url):
        """在当前 Edge 标签用 Ctrl+L 粘贴 URL 导航。
        【2026-12-16 修复】不再靠标签标题猜"抖音生活服务生意经"——实际标签常叫
        "抖音来客"，找不到标题就新开标签又没激活，F5 刷在首页导致全流程落空。
        直接地址栏导航最稳，URL 含 ?&= 等字符用剪贴板粘贴（send_keys 会误解析）。"""
        import ctypes
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        # 64 位剪贴板 API 必须声明指针原型，否则句柄被截断（历史踩坑）
        k.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = (ctypes.c_void_p,)
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = (ctypes.c_void_p,)
        k.GlobalUnlock.restype = ctypes.c_bool
        k.GlobalFree.argtypes = (ctypes.c_void_p,)
        u.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
        u.SetClipboardData.restype = ctypes.c_void_p
        data = (url + '\x00').encode('utf-16-le') + b'\x00\x00'
        if not u.OpenClipboard(0):
            raise RuntimeError('无法打开剪贴板')
        try:
            u.EmptyClipboard()
            h = k.GlobalAlloc(0x0002, len(data))     # GMEM_MOVEABLE
            p = k.GlobalLock(h)
            ctypes.memmove(p, data, len(data))
            k.GlobalUnlock(h)
            u.SetClipboardData(13, h)                # CF_UNICODETEXT
        finally:
            u.CloseClipboard()
        self.focus()
        u.keybd_event(0x11, 0, 0, 0)                 # Ctrl
        u.keybd_event(0x4C, 0, 0, 0)                 # L
        u.keybd_event(0x4C, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.4)
        u.keybd_event(0x11, 0, 0, 0)                 # Ctrl+V
        u.keybd_event(0x56, 0, 0, 0)
        u.keybd_event(0x56, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.4)
        u.keybd_event(0x0D, 0, 0, 0)                 # Enter
        u.keybd_event(0x0D, 0, 2, 0)
        time.sleep(self.cfg['load_seconds'] + 6)     # 等报表集市加载

    def _ensure_marketplace(self):
        """确认停在报表集市工作区（有数据范围/创建下载任务等特征）；
        若停在生意经其他子页（如下载列表），点顶部导航「报表集市」跳转。

        2026-12-11 失败复盘：F5 强刷后停在「下载列表」子页，UIA 的
        descendants() 偶发拿不到页面文字节点（标签多/页面重时），导致
        find('报表集市') 一直落空而误报「登录失效」，实际登录与页面都正常。
        修复：UIA 找不到时用顶部导航的固定相对坐标兜底点击（最大化 Edge
        下「报表集市」约在窗口左 7%~9%、顶部 94~108px），不依赖 UIA 树。"""
        for i in range(8):
            if self.find('数据范围', 'Text', (200, 250, 600, 900)) or \
               self.find('指标选择', 'Text', (200, 250, 600, 900)) or \
               self.find('创建下载任务', 'Button', (700, 500, 1500, 1500)):
                return
            nav = self.find('报表集市', 'Text', (200, 60, 1000, 200))
            if nav:
                self.click_rect_center(nav)
            else:
                # UIA 偶发拿不到导航节点：用顶部导航固定相对坐标兜底。
                # 从 UIA 全量枚举里再捞一次（放宽 control_type 与名称模糊匹配）。
                got = None
                try:
                    for nm, c, r, d in self.texts(None):
                        if nm == '报表集市':
                            got = d
                            break
                except Exception:
                    pass
                if got is not None:
                    self.click_rect_center(got)
                else:
                    # 最后兜底：最大化窗口时顶部导航「报表集市」约 x=750,y=101。
                    # 用屏幕绝对坐标点击（多标签页下该位置稳定）。
                    try:
                        r = self.win.element_info.rectangle
                        x = r.left + int((r.right - r.left) * 0.39)
                        y = r.top + 101
                    except Exception:
                        x, y = 750, 101
                    self.click_xy(x, y)
                    log(self.cfg, '_ensure_marketplace: UIA 未命中，坐标兜底点击 (%s,%s)' % (x, y))
            time.sleep(self.cfg['load_seconds'] if i == 0 else 6)
        raise RuntimeError('未能进入「报表集市」页面（登录可能已失效）')

    def _ensure_category(self):
        """切到「门店」分类页签（报表集市每次进入默认在「交易」）。"""
        # 等页面就绪：分类页签行出现（生意经页面较重，加载可能超过 10 秒）
        tab = None
        for i in range(8):
            if i:
                self.wheel(6)   # 每次重试先回到顶部
            for nm, c, r, d in self.texts('门店', ('Text',)):
                # 刷新后页签横向位置可能漂移几像素，边界放宽避免漏检
                if 380 <= r.left <= 620 and 150 <= r.top <= 400:
                    tab = d
                    break
            if tab is not None:
                break
            time.sleep(2)
        if tab is None:
            raise RuntimeError('未找到「门店」分类页签')
        self.click_rect_center(tab)
        time.sleep(5)

    def _preview_top(self):
        """报表预览标签的 y 坐标：指标区（上方）与预览表头（下方）的分界。"""
        hit = self.find('报表预览', 'Text')
        return hit.element_info.rectangle.top if hit else 10 ** 6

    def _preview_header(self, py):
        """预览表头已选指标集合（点击勾选框前先读它，避免盲目切换）。"""
        got = set()
        for nm, c, r, d in self.texts(None, ('Text',)):
            if nm in ('门店ID', '门店名称', '门店评分', '累计中差评数',
                      '新增中差评数', '新中差评数') and \
                    py + 2 <= r.top <= py + 90 and 240 <= r.left <= 1100:
                got.add(nm)
        return got

    def _ensure_indicators(self):
        """确保 门店ID / 门店名称 / 门店评分 / 新增中差评数 四个指标被勾选（读预览表头校验）。

        「新增中差评数」在指标面板「履约」分组右半区（x≈1317，2026-11-20 实测），
        查找区域需放宽到 x<=1700。若模板只有「累计中差评数」列，入库时用
        当日累计-前日累计 推导新增（persist 兜底）。指标列表可能需要滚动，
        勾选完成后滚回页面顶部，保证后续「统计周期」「创建下载任务」可见。
        """
        py = self._preview_top()
        have = self._preview_header(py)
        scrolled = 0
        for need in ('门店ID', '门店名称', '门店评分', '新增中差评数'):
            if need in have:
                continue
            ok = False
            for attempt in range(8):
                el = self.find(need, 'Text', (340, 250, 1700, py))
                if el is None:
                    # 指标项不在屏内：向下轻滚后重找
                    self.wheel(-2)
                    scrolled += 2
                    py = self._preview_top()
                    time.sleep(1)
                    continue
                r = el.element_info.rectangle
                for dx in (-24, -15, 0):
                    self.click_xy(r.left + dx if dx < 0 else (r.left + r.right) / 2,
                                  (r.top + r.bottom) / 2)
                    time.sleep(2.5)
                    if need in self._preview_header(py if self._preview_top() == py
                                                    else self._preview_top()):
                        ok = True
                        break
                if ok:
                    break
            if not ok:
                raise RuntimeError('未能勾选指标「%s」（勾选框点击未生效）' % need)
            time.sleep(1)
        if scrolled:
            self.wheel(min(12, scrolled))   # 滚回顶部，后续步骤的坐标基准不受影响

    def _range_covers(self, val):
        """统计周期值 'YYYY-MM-DD ～ YYYY-MM-DD' 是否覆盖业务日期。"""
        parts = [norm_date(p) for p in val.replace('～', '~').split('~')]
        parts = [p for p in parts if p]
        return len(parts) == 2 and parts[0] <= self.biz_date <= parts[1]

    def _read_range(self, edit):
        """读取统计周期输入框当前值（读不到返回空串）。"""
        try:
            return (edit.get_value() or '').strip()
        except Exception:
            return ''

    def _find_day_cell(self, panels):
        """在日历面板区域中找业务日期的格子，返回 (rect, wrapper) 或 None。"""
        day = str(int(self.biz_date[8:10]))
        for _nm, pr in panels:
            for nm, c, r, d in self.texts(day, ('Text',)):
                if nm == day and pr.left - 150 <= r.left <= pr.left + 130 \
                        and r.top > pr.top + 30:
                    return r, d
        return None

    def _pick_day_in_calendar(self):
        """在已打开的日历中点选业务日期：起止各点一次（每次点前重新枚举格子，
        首次点选后面板可能刷新导致坐标失效）。用包装器 click_input 真实点击
        （SendInput 带窗口前置），原始 mouse_event 在该页面上不触发 React 事件。
        返回是否成功点到。"""
        for _ in range(2):
            got = self._find_day_cell(self._month_panels())
            if not got:
                return False
            _r, d = got
            try:
                d.click_input()
            except Exception:
                return False
            time.sleep(2.0)
        return True

    def _month_panels(self):
        """日历中「N月」月标题面板列表（与业务日期同月）。"""
        month = str(int(self.biz_date[5:7])) + '月'
        return [(nm, r) for nm, c, r, d in self.texts(month, ('Text',))
                if r.top > 300 and len(nm) <= 4]

    def _calendar_open(self):
        """日历面板是否已打开（找「N月」月标题）。"""
        return bool(self._month_panels())

    def _dump_date_debug(self):
        """日期设置失败时留档全屏截图，便于回放排查 UI 自动化卡点。"""
        try:
            from PIL import ImageGrab
            img = ImageGrab.grab()
            d = os.path.join(BASE, 'logs')
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, 'douyin_date_debug_%s.png'
                             % datetime.now().strftime('%Y%m%d_%H%M%S'))
            img.save(p)
            log(self.cfg, '日期设置失败，已留档截图 %s' % p)
        except Exception as e:
            log(self.cfg, '留档截图失败：%r' % e)

    def _type_range(self, edit):
        """键盘直接输入起止日期（日历点选不可靠时的兜底）：真实点击输入框让 DOM
        获得焦点，全选清空后连续键入两遍日期（范围选择器前 10 位作起始日、
        后 10 位作结束日）再回车。"""
        try:
            edit.click_input()
            time.sleep(1.0)
            edit.set_focus()
            edit.type_keys('^a{VK_BACK}', pause=0.2)
            s = self.biz_date.replace('-', '')
            edit.type_keys(s + s, pause=0.08)
            edit.type_keys('{ENTER}', pause=0.3)
        except Exception:
            return False
        time.sleep(1.5)
        return True

    def _ensure_date(self):
        """统计周期需覆盖业务日期。2026-11 改版后：点输入框左端日历图标弹日历，
        点选业务日期格（起止各一次）后值更新；日历点选不生效时改用键盘在
        输入框直接键入起止日期。已覆盖则直接用；未覆盖时最多尝试 3 轮，
        全部失败留档截图。"""
        lab = self.find('统计周期', 'Text', (200, 250, 400, 800))
        if not lab:
            raise RuntimeError('未找到「统计周期」标签')
        ly = lab.element_info.rectangle.top
        edit = None
        for nm, c, r, d in self.texts(None, ('Edit',)):
            if ly - 12 <= r.top <= ly + 40 and 300 <= r.left <= 900:
                edit = d
                break
        if edit is None:
            raise RuntimeError('未找到统计周期日期输入框')
        if self._range_covers(self._read_range(edit)):
            return
        for attempt in (1, 2, 3):
            er = edit.element_info.rectangle
            if not self._calendar_open():
                # 日历图标落点可能偏移，依次试左端几个位置
                for x in (er.left + 12, er.left + 20, er.left + 6):
                    self.click_xy(x, (er.top + er.bottom) / 2)
                    time.sleep(2.5)
                    if self._calendar_open():
                        break
            if self._calendar_open():
                self._pick_day_in_calendar()
                self.u.keybd_event(0x1B, 0, 0, 0)      # ESC 关闭日历
                self.u.keybd_event(0x1B, 0, 2, 0)
                time.sleep(1.5)
            if self._range_covers(self._read_range(edit)):
                return
            # 日历点选未生效 → 键盘直接键入起止日期兜底
            if self._type_range(edit) and \
                    self._range_covers(self._read_range(edit)):
                return
            log(self.cfg, '统计周期第 %d 次设置未生效（当前 %s），重试'
                % (attempt, self._read_range(edit) or '空'))
            time.sleep(2)
        self._dump_date_debug()
        raise RuntimeError(
            '统计周期无法覆盖 %s（日历中该日期为禁用态，抖音平台通常尚未出数，'
            '待 16:30 补抓自动重试；留档截图见 logs）' % self.biz_date)

    def _dialog_open(self):
        """弹窗是否仍开着（以「任务命名」标签 + 弹窗内输入框为准，避免幽灵节点误判）。"""
        for nm, c, r, d in self.texts(None, ('Edit',)):
            if 300 <= r.top <= 900 and 700 <= r.left <= 1600:
                return True
        return self.find('任务命名', 'Text', (700, 300, 1400, 700)) is not None and \
            self.find('确定', 'Button', (800, 500, 1200, 700)) is not None

    def _create_task(self):
        """点「创建下载任务」，弹窗里命名后确定；重名被拒时换名重试。"""
        cfg = self.cfg
        self.wheel(-8)
        btn = self.find('创建下载任务', 'Button')
        if btn is None:
            self.wheel(-5)
            btn = self.find('创建下载任务', 'Button')
        if btn is None:
            raise RuntimeError('未找到「创建下载任务」按钮')
        H = self.u.GetSystemMetrics(1)
        r = btn.element_info.rectangle
        if r.top > H - 30:
            self.wheel(-4)
            r = btn.element_info.rectangle
        # 【2026-12-15 修复】完整流程（F5刷新+勾选指标+设日期）耗时长，期间 Edge
        # 可能失去前台；裸 mouse_event 坐标点击会落到别的窗口上，弹窗自然不出现。
        # 点击前先 focus() 确保 Edge 前台，并用 click_input（控件级点击）替代裸坐标。
        self.focus()
        time.sleep(0.4)
        # 重新取一次按钮（focus 可能使矩形/布局变化）
        btn = self.find('创建下载任务', 'Button') or btn
        try:
            btn.click_input()
        except Exception:
            self.click_rect_center(btn)
        # 弹窗进入 UIA 树有延迟，轮询最多 18 秒；若中途没出，再 focus+点一次兜底
        dialog_ok = False
        for i in range(12):
            time.sleep(1.5)
            if self._dialog_open():
                dialog_ok = True
                break
            if i == 5:   # 已等 9 秒仍无弹窗：可能点击落空，再置前点一次
                try:
                    self.focus()
                    b2 = self.find('创建下载任务', 'Button')
                    if b2:
                        b2.click_input()
                        log(self.cfg, '弹窗未出现，已 focus 后重点一次「创建下载任务」')
                except Exception:
                    pass
        if not dialog_ok:
            raise RuntimeError('点击创建下载任务后 18 秒内未出现确认弹窗（请检查页面是否提示次数用尽或弹窗渲染异常）')

        for attempt in range(3):
            # 每次尝试都用带时分秒的新名字，规避重名校验
            if attempt:
                self.task_name = '%s_%s_%s' % (
                    cfg['task_prefix'], self.compact,
                    local_now(cfg).strftime('%H%M%S') + str(attempt))
            name_edit = None
            for nm, c, rr, d in self.texts(None, ('Edit',)):
                if 300 <= rr.top <= 900 and 700 <= rr.left <= 1600:
                    name_edit = d
                    break
            if name_edit is None:
                break
            self.click_rect_center(name_edit)
            time.sleep(0.6)
            try:
                # 先清空再输入（上次尝试可能已留下文字）
                name_edit.type_keys('^a')
                time.sleep(0.2)
                name_edit.type_keys(self.task_name, with_spaces=True)
                time.sleep(0.8)
            except Exception:
                pass
            self.focus()
            ok = self.find('确定', 'Button', (200, 200, 1900, 1000))
            if ok is None:
                break
            self.click_rect_center(ok)
            time.sleep(3)
            if not self._dialog_open():
                time.sleep(3)
                return
        # 兜底：取消掉弹窗，让后续步骤不被遮罩挡住
        cancel = self.find('取消', 'Button', (200, 200, 1900, 1000))
        if cancel is not None:
            self.click_rect_center(cancel)
            time.sleep(2)
        raise RuntimeError('创建下载任务失败：确认弹窗未通过（可能任务名重复或次数用尽）')

    def _open_download_list(self):
        """切到「下载列表」子页并确认列表已渲染。"""
        for _ in range(4):
            dl = self.find('下载列表', 'Text', (20, 150, 200, 400))
            if dl:
                self.click_rect_center(dl)
            time.sleep(4)
            if self.find('任务名', 'DataItem', (200, 250, 700, 420)):
                return True
        return False

    def _find_task_row(self, prefix):
        """下载列表里找任务行：优先精确匹配本次任务名，否则取同前缀最新一行。
        返回 (row_top, task_name)，找不到返回 None。"""
        rows = {}
        for nm, c, r, d in self.texts(None, ('DataItem',)):
            if nm.startswith(prefix):
                rows[r.top] = nm
        if not rows:
            return None
        for top, nm in sorted(rows.items()):
            if nm == self.task_name:
                return (top, nm)
        top = min(rows)
        return (top, rows[top])

    def _row_status(self, row_top):
        """按关键词读任务行状态。页面改版后列位置会漂移，固定 left 区间
        曾把「创建时间」列误当状态列，导致任务已完成也判不中，故不再依赖坐标。"""
        if row_top is None:
            return ''
        for nm, c, r, d in self.texts(None, ('DataItem',)):
            if abs(r.top - row_top) <= 12:
                for w in _STATUS_WORDS:
                    if w in nm:
                        return w
        return ''

    def _download_row(self, row_top, before, task_name):
        """点任务行的「下载」并等文件落盘；Edge 用 Office 预览打开时点「下载文件」。"""
        dl_btn = None
        for nm, c, r, d in self.texts('下载', ('Button',)):
            if row_top is not None and abs(r.top - row_top) <= 40 and r.left > 1500:
                dl_btn = d
                break
        if dl_btn is None:
            raise RuntimeError('任务行内未找到「下载」按钮')
        self.click_rect_center(dl_btn)
        # 等文件落盘；若 Edge 用内置 Office 预览打开则点「下载文件」
        end = time.time() + 30
        while time.time() < end:
            time.sleep(3)
            fresh = self._new_files(before)
            if fresh:
                return fresh[0]
        viewer = self.find(task_name + '.xlsx', 'TabItem')
        if viewer is None:
            for nm, c, r, d in self.texts(None, ('TabItem',)):
                if nm.endswith('.xlsx') and task_name.split('_')[0] in nm:
                    viewer = d
                    break
        if viewer is None:
            return None
        try:
            self.click_rect_center(viewer)
            time.sleep(4)
            btn = self.find('下载文件', 'Button', (400, 40, 1100, 160))
            if btn is None:
                return None
            self.click_rect_center(btn)
        except Exception:
            return None
        end = time.time() + 30
        while time.time() < end:
            time.sleep(3)
            fresh = self._new_files(before)
            if fresh:
                return fresh[0]
        return None

    def _wait_and_download(self, before):
        """下载列表轮询任务状态；完成后下载文件（兼容 Edge Office 预览）。"""
        cfg = self.cfg
        prefix = '%s_%s' % (cfg['task_prefix'], self.compact)
        if not self._open_download_list():
            raise RuntimeError('未能打开「下载列表」页面')

        deadline = time.time() + cfg['wait_seconds']
        status = ''
        row_top = None
        while time.time() < deadline:
            rf = self.find('刷新', 'Button', (1600, 180, 1900, 350))
            if rf:
                self.click_rect_center(rf)
                time.sleep(3)
            hit = self._find_task_row(prefix)
            row_top = hit[0] if hit else None
            status = self._row_status(row_top)
            if status == '已完成':
                break
            if status in ('失败', '已撤销'):
                raise RuntimeError('下载任务状态异常：%s' % status)
            time.sleep(6)
        if status != '已完成':
            raise RuntimeError('%d 秒内任务未完成（最后状态：%s）' %
                               (cfg['wait_seconds'], status or '未知'))
        return self._download_row(row_top, before, self.task_name)

    def _new_files(self, before):
        out = []
        for p in glob.glob(os.path.join(self.cfg['download_dir'], '*.xlsx')):
            if p in before or p.endswith('.part') or os.path.basename(p).startswith('~$'):
                continue
            try:
                if os.path.getsize(p) > 500:
                    out.append(p)
            except OSError:
                pass
        return out

    def _cleanup_tabs(self, tabs_before, opened_tab):
        """收尾：按 runtime_id 精确关掉本次专用标签和 Office 预览标签。"""
        try:
            items = self._tab_items()
            def close_one(pred):
                for i in items:
                    if not pred(i):
                        continue
                    for c in i['el'].children():
                        try:
                            if (c.element_info.name or '').strip() == '关闭标签页':
                                r = c.element_info.rectangle
                                self.click_xy((r.left + r.right) / 2,
                                              (r.top + r.bottom) / 2)
                                time.sleep(1.2)
                                return True
                        except Exception:
                            continue
                return False
            close_one(lambda i: i['name'] == self.task_name + '.xlsx')
            if opened_tab:
                done = close_one(lambda i: i['rid'] == opened_tab['rid'])
                if not done and 0 <= opened_tab['index'] < len(items):
                    idx = items[opened_tab['index']]
                    if '十尾鲜' in idx['name'] or 'BI监控' in idx['name']:
                        return
                    r = idx['rect']
                    self.click_xy((r.left + r.right) / 2, (r.top + r.bottom) / 2)
                    time.sleep(0.5)
                    from pywinauto import Desktop
                    wins = [w for w in Desktop(backend='uia').windows()
                            if 'Edge' in w.window_text()]
                    title = wins[0].window_text() if wins else ''
                    if '十尾鲜' in title or 'BI监控' in title:
                        return
                    self.u.keybd_event(0x11, 0, 0, 0); self.u.keybd_event(0x57, 0, 0, 0)
                    self.u.keybd_event(0x57, 0, 2, 0); self.u.keybd_event(0x11, 0, 2, 0)
        except Exception:
            pass


def acquire(cfg, biz_date, no_download=False, no_ui=False, ui_only=False,
            force=False):
    if not ui_only:
        hit = find_existing(cfg, biz_date)
        if hit:
            return hit, 'reused'
    if no_download:
        raise RuntimeError('下载目录中没有业务日期为 %s 的报表' % biz_date)
    if no_ui or not cfg['ui_enabled']:
        raise RuntimeError('未找到可复用报表，且界面下载未启用')
    # force 时不在下载列表复用旧任务，强制新建拿最新数据
    ui = _UI(cfg, biz_date, reuse_task=not force)
    try:
        return ui.run(), 'downloaded'
    finally:
        # 异常路径兜底：run() 里的 finally 已关过则这里匹配不到，无副作用
        ui._cleanup_tabs([], getattr(ui, 'dedicated_tab', None))


# ---------------------------------------------------------------- 存档 / 入库
def archive_file(cfg, biz_date, path):
    compact = biz_date.replace('-', '')
    d = os.path.join(cfg['archive_dir'], compact)
    os.makedirs(d, exist_ok=True)
    # 固定按业务日期命名：同一业务日期永远只有一个归档文件
    dst = os.path.join(d, 'douyin_rating_%s%s' % (compact, os.path.splitext(path)[1]))
    for old in glob.glob(os.path.join(d, '*.xlsx')):
        if os.path.abspath(old) != os.path.abspath(dst):
            try:
                os.remove(old)
            except OSError:
                pass
    shutil.copy2(path, dst)
    return dst


def persist(con, cfg, biz_date, val, run_id, report_name, report_file, digest):
    hdr, col = val['hdr'], val['col']
    # 覆盖式统计周期报表含多天，只取业务日期行
    rows = val.get('rows_biz') or val['rows']
    name_map = build_name_map(con)
    now = fmt(local_now(cfg))
    # 「新增中差评数」为可选列：报表集市模板含该列即直接解析；
    # 实际模板只有「累计中差评数」指标，用 当日累计-前日累计 推导新增
    mid_col = col.get('新增中差评数') or col.get('新中差评数')
    cum_col = col.get('累计中差评数')
    cum_prev = {}
    if cum_col and not mid_col:
        dcol = col['天']
        prev_dates = sorted({norm_date(r.get(dcol)) for r in rows} - {''})
        prev_dates = [d for d in prev_dates if d < biz_date]
        if prev_dates:
            prev_d = prev_dates[-1]
            for r in rows:
                if norm_date(r.get(dcol)) != prev_d:
                    continue
                poi = (r.get(col['门店名称']) or '').strip()
                v = parse_count(r.get(cum_col))
                if poi and v is not None:
                    cum_prev[poi] = v
        if not cum_prev:
            print('%s | WARN | 报表内无业务日期前一天的数据行，'
                  '无法推导「新增中差评数」，本日将记空' % fmt(local_now(cfg)))
    daily, live, stores = [], [], {}
    for r in rows:
        poi = r.get(col['门店名称']) or ''
        m = match_store(poi, name_map)
        if not m:
            continue
        sid, sname, city = m
        if mid_col:
            mid_bad = parse_count(r.get(mid_col))
        elif cum_col:
            cur = parse_count(r.get(cum_col))
            prev = cum_prev.get(poi.strip())
            mid_bad = (cur - prev) if (cur is not None and prev is not None
                                       and cur >= prev) else None
        else:
            mid_bad = None
        rec = stores.setdefault(sid, {'store_id': sid, 'store_name': sname,
                                      'city': city, 'douyin': None,
                                      'mid_bad': None,
                                      'updated_at': now})
        if mid_bad is not None:
            rec['mid_bad'] = mid_bad
        rating = parse_rating(r.get(col['门店评分']), cfg)
        if rating is None:
            continue
        daily.append((biz_date, sid, sname, city, 'douyin', rating, 0,
                      mid_bad, now, 'douyin_rating_daily'))
        live.append((sid, 'douyin', rating, 0, mid_bad, now, 'import'))
        rec['douyin'] = rating
    if not daily:
        raise RuntimeError('没有可写入的评分记录（门店匹配失败或评分字段全为空）')

    # 实时评分缓存（store_ratings）只跟最新业务日；历史日期回填不覆盖实时数据
    expected = (local_now(cfg).date() - timedelta(days=1)).isoformat()
    live_ok = (biz_date == expected)

    con.execute('BEGIN')
    try:
        con.execute('DELETE FROM rating_daily_scores WHERE biz_date=? AND platform=?',
                    (biz_date, 'douyin'))
        con.executemany(
            'INSERT INTO rating_daily_scores '
            '(biz_date,store_id,store_name,city,platform,rating,review_count,'
            'mid_bad_count,updated_at,source) '
            'VALUES (?,?,?,?,?,?,?,?,?,?)', daily)
        if live_ok:
            con.executemany(
                'INSERT INTO store_ratings '
                '(store_id,platform,rating,review_count,mid_bad_count,'
                ' fetched_at,source) '
                'VALUES (?,?,?,?,?,?,?) ON CONFLICT(store_id,platform) DO UPDATE SET '
                'rating=excluded.rating, review_count=excluded.review_count, '
                'mid_bad_count=coalesce(excluded.mid_bad_count, mid_bad_count), '
                'fetched_at=excluded.fetched_at, source=excluded.source', live)

        # 历史天数补写：抖音平台「新增中差评数」滞后出数——下载日的昨天行常是
        # 0，过一两天平台才填上真实值；而每天任务只存「昨天」一天，错过就
        # 永远是 0。统计周期报表本身包含近 12 天全量行，这里用同一份报表
        # 回写历史日的中差评，修复此前被记 0 的值。
        if mid_col and col.get('天'):
            dcol = col['天']
            fix = []
            for r in val['rows']:
                d = norm_date(r.get(dcol))
                if not d or d == biz_date:
                    continue
                poi = r.get(col['门店名称']) or ''
                m = match_store(poi, name_map)
                if not m:
                    continue
                mb = parse_count(r.get(mid_col))
                if mb is None:
                    continue
                fix.append((d, m[0], mb))
            if fix:
                con.executemany(
                    'UPDATE rating_daily_scores SET '
                    'mid_bad_count=COALESCE(?, mid_bad_count), '
                    'updated_at=? '
                    'WHERE biz_date=? AND store_id=? AND platform=?',
                    [(mb, now, d, sid, 'douyin') for d, sid, mb in fix])
                print('%s | INFO | 历史天数补写：更新 %d 条历史日中差评'
                      % (fmt(local_now(cfg)), len(fix)))
        con.execute(
            'INSERT INTO rating_daily_archives_douyin '
            '(biz_date,as_of,report_name,report_file,report_sha256,store_count,score_count,'
            'validated_at,archived_at,run_id,status) VALUES (?,?,?,?,?,?,?,?,?,?,?) '
            'ON CONFLICT(biz_date) DO UPDATE SET '
            'as_of=excluded.as_of, report_name=excluded.report_name, '
            'report_file=excluded.report_file, report_sha256=excluded.report_sha256, '
            'store_count=excluded.store_count, score_count=excluded.score_count, '
            'validated_at=excluded.validated_at, archived_at=excluded.archived_at, '
            'run_id=excluded.run_id, status=excluded.status',
            (biz_date, local_now(cfg).strftime('%Y-%m-%d'), report_name, report_file,
             digest, len(stores), len(daily), now, now, run_id, 'archived'))
        con.commit()
    except Exception:
        con.rollback()
        raise
    return list(stores.values()), len(daily)


# ---------------------------------------------------------------- 渲染 JSON
def recent_runs(con, biz_date, limit=6):
    cur = con.execute(
        'SELECT id,started_at,finished_at,stage,status,trigger,error '
        'FROM rating_daily_runs_douyin WHERE biz_date=? ORDER BY id DESC LIMIT ?',
        (biz_date, limit))
    return [{'id': r[0], 'started_at': r[1], 'finished_at': r[2], 'stage': r[3],
             'status': r[4], 'trigger': r[5], 'error': r[6]} for r in cur.fetchall()]


def attach_deltas(con, biz_date, stores, platforms):
    """为每家门店计算相对「上一统计日」的评分涨跌，写入 s['chg']。

    上一统计日 = 归档评分中早于本业务日的最近一天（MAX(biz_date) < 当前）。
    该日缺分的门店/平台不显示涨跌；变化为 0 不写入（页面不显示提示）。
    delta = round(本日评分 - 上日评分, 2)，精度与评分存储精度一致。
    返回上一统计日（无历史时为 None），供 JSON 标注基准日期。
    """
    row = con.execute(
        'SELECT MAX(biz_date) FROM rating_daily_scores '
        'WHERE biz_date < ? AND platform IN (%s)' % ','.join('?' * len(platforms)),
        (biz_date, *platforms)).fetchone()
    prev_date = row[0] if row else None
    if not prev_date:
        return None
    prev = {(sid, platform): rating for sid, platform, rating in con.execute(
        'SELECT store_id, platform, rating FROM rating_daily_scores '
        'WHERE biz_date=?', (prev_date,))}
    for s in stores:
        chg = {}
        for p in platforms:
            cur_v = s.get(p)
            old = prev.get((s.get('store_id'), p))
            if cur_v is None or old is None:
                continue
            delta = round(float(cur_v) - float(old), 2)
            if delta:
                chg[p] = delta
        if chg:
            s['chg'] = chg
    # 中差评涨跌（「新增中差评数」口径），写入 s['mid_chg'] = {'douyin': 增量}；
    # 缺基准或增量为 0 不写入
    prev_mid = {sid: mid for sid, mid in con.execute(
        'SELECT store_id, mid_bad_count FROM rating_daily_scores '
        'WHERE biz_date=? AND platform=? AND mid_bad_count IS NOT NULL',
        (prev_date, 'douyin'))}
    for s in stores:
        cur = s.get('mid_bad')
        old = prev_mid.get(s.get('store_id'))
        if cur is None or old is None:
            continue
        delta = int(cur) - int(old)
        if delta:
            s['mid_chg'] = {'douyin': delta}
    return prev_date


def write_json(cfg, con, biz_date, status, **kw):
    as_of = local_now(cfg).strftime('%Y-%m-%d')
    expected = (local_now(cfg).date() - timedelta(days=1)).isoformat()
    stores = kw.get('stores', [])
    prev_date = attach_deltas(con, biz_date, stores, ('douyin',))
    payload = {
        'schema': 1,
        'timezone': cfg['timezone'],
        'utc_offset_hours': cfg['utc_offset_hours'],
        'as_of': as_of,
        'expected_date': expected,
        'biz_date': biz_date,
        'prev_biz_date': prev_date,
        'updated_at': fmt(local_now(cfg)),
        'status': status,
        'status_label': STATUS_LABEL.get(status, status),
        'run_id': kw.get('run_id'),
        'report_name': kw.get('report_name'),
        'report_sha256': kw.get('report_sha256'),
        'store_count': kw.get('store_count', 0),
        'score_count': kw.get('score_count', 0),
        'last_error': kw.get('error'),
        'retry_hint': 'python 抖音评分日报.py retry --date %s' % biz_date,
        'stores': stores,
        'runs': recent_runs(con, biz_date),
    }
    os.makedirs(os.path.dirname(cfg['web_json']), exist_ok=True)
    tmp = cfg['web_json'] + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, cfg['web_json'])
    return payload


def rebuild_from_archive(cfg, con, biz_date):
    row = archived(con, biz_date)
    if not row:
        return write_json(cfg, con, biz_date, 'no_data',
                          error='该业务日期尚无存档')
    cur = con.execute(
        'SELECT store_id,store_name,city,platform,rating,mid_bad_count,'
        'updated_at '
        'FROM rating_daily_scores WHERE biz_date=? AND platform=?',
        (biz_date, 'douyin'))
    stores = {}
    for sid, name, city, platform, rating, mid_bad, at in cur.fetchall():
        rec = stores.setdefault(sid, {'store_id': sid, 'store_name': name,
                                      'city': city or '', 'douyin': None,
                                      'mid_bad': None,
                                      'updated_at': at})
        rec[platform] = rating
        if mid_bad is not None:
            rec['mid_bad'] = mid_bad
    score_count = con.execute(
        'SELECT COUNT(*) FROM rating_daily_scores WHERE biz_date=? AND platform=?',
        (biz_date, 'douyin')).fetchone()[0]
    data = write_json(cfg, con, biz_date, 'ok', stores=list(stores.values()),
                      store_count=len(stores), score_count=score_count,
                      report_name=row[2], report_sha256=row[4], run_id=row[9])
    return data


# ---------------------------------------------------------------- 主流程
def _write_fail(cfg, con, biz_date, run_id, path, status, message):
    """失败状态只写在「昨日 = 目标业务日」的 JSON 上；
    其他业务日期（如手动补历史）的失败只入流水表，不覆盖工作台的昨日数据。"""
    try:
        expected = (local_now(cfg).date() - timedelta(days=1)).isoformat()
        if biz_date != expected:
            log(cfg, 'RUN#%d 状态仅入流水（%s ≠ 工作台目标日 %s）' %
                (run_id, biz_date, expected))
            return
        write_json(cfg, con, biz_date, status, run_id=run_id, error=message,
                   report_name=os.path.basename(path) if path else None)
    except Exception as e2:
        log(cfg, 'RUN#%d 写状态 JSON 失败：%s' % (run_id, e2))


def run_job(cfg, biz_date, trigger='schedule', no_download=False, no_ui=False,
            force=False, retry_of=None, ui_only=False):
    con = db(cfg)
    run_id = run_begin(con, cfg, biz_date, trigger, retry_of)
    log(cfg, 'RUN#%d 开始 biz_date=%s trigger=%s' % (run_id, biz_date, trigger))
    path = None

    try:
        if not force and cfg['skip_if_archived'] and archived(con, biz_date):
            run_update(con, cfg, run_id, stage='done', status='skipped',
                       finished_at=fmt(local_now(cfg)),
                       error='该业务日期已存档，跳过（幂等）')
            rebuild_from_archive(cfg, con, biz_date)
            log(cfg, 'RUN#%d 跳过：%s 已存档' % (run_id, biz_date))
            return {'ok': True, 'status': 'skipped', 'run_id': run_id}

        run_update(con, cfg, run_id, stage='acquire')
        try:
            path, origin = acquire(cfg, biz_date, no_download, no_ui, ui_only,
                                   force=force)
        except Exception as e:
            raise JobError('download_failed', 'acquire', str(e))
        digest = sha256(path)
        log(cfg, 'RUN#%d 取得报表(%s)：%s' % (run_id, origin, os.path.basename(path)))
        run_update(con, cfg, run_id, stage='validate', report_path=path,
                   report_sha256=digest)

        val = validate(cfg, path, biz_date)
        if not val['ok']:
            raise JobError('validation_failed', 'validate', '；'.join(val['errors']))

        run_update(con, cfg, run_id, stage='archive')
        try:
            archived_path = archive_file(cfg, biz_date, path)
        except Exception as e:
            raise JobError('archive_failed', 'archive', str(e))

        run_update(con, cfg, run_id, stage='store')
        try:
            stores, score_count = persist(con, cfg, biz_date, val, run_id,
                                          os.path.basename(path), archived_path, digest)
        except Exception as e:
            raise JobError('db_failed', 'store', str(e))

        run_update(con, cfg, run_id, stage='render', status='ok',
                   store_count=len(stores), score_count=score_count,
                   finished_at=fmt(local_now(cfg)))
        try:
            # 先落库状态再生成 JSON，保证 JSON 里的运行流水显示的是最终状态
            write_json(cfg, con, biz_date, 'ok', run_id=run_id, stores=stores,
                       store_count=len(stores), score_count=score_count,
                       report_name=os.path.basename(path), report_sha256=digest)
        except Exception as e:
            run_update(con, cfg, run_id, stage='render', status='render_failed',
                       error=str(e))
            raise JobError('render_failed', 'render', str(e))

        run_update(con, cfg, run_id, stage='done', status='ok',
                   finished_at=fmt(local_now(cfg)))
        log(cfg, 'RUN#%d 完成：%s / %d 家门店 / %d 条评分' %
            (run_id, biz_date, len(stores), score_count))
        return {'ok': True, 'status': 'ok', 'run_id': run_id,
                'stores': len(stores), 'scores': score_count}

    except JobError as e:
        run_update(con, cfg, run_id, stage=e.stage, status=e.status,
                   finished_at=fmt(local_now(cfg)), error=e.message)
        _write_fail(cfg, con, biz_date, run_id, path, e.status, e.message)
        log(cfg, 'RUN#%d 失败 %s @%s：%s' % (run_id, e.status, e.stage, e.message))
        return {'ok': False, 'status': e.status, 'run_id': run_id, 'error': e.message}
    except Exception as e:
        run_update(con, cfg, run_id, status='failed', finished_at=fmt(local_now(cfg)),
                   error='未分类异常：%s' % e)
        _write_fail(cfg, con, biz_date, run_id, path, 'db_failed', '未分类异常：%s' % e)
        log(cfg, 'RUN#%d 未分类异常：%s' % (run_id, e))
        return {'ok': False, 'status': 'failed', 'run_id': run_id, 'error': str(e)}
    finally:
        con.close()


class JobError(Exception):
    def __init__(self, status, stage, message):
        super().__init__(message)
        self.status, self.stage, self.message = status, stage, message


def main():
    ap = argparse.ArgumentParser(description='十尾鲜 BI 抖音评分日报自动化')
    ap.add_argument('command', choices=['run', 'retry', 'render', 'status'])
    ap.add_argument('--date', help='业务日期 YYYY-MM-DD，默认=配置时区下的昨天')
    ap.add_argument('--no-download', action='store_true', help='只复用下载目录里已有报表')
    ap.add_argument('--no-ui', action='store_true', help='禁用浏览器界面下载')
    ap.add_argument('--force', action='store_true', help='已有存档也重跑（仍不产生重复存档）')
    ap.add_argument('--ui-only', action='store_true', help='跳过复用，强制走浏览器界面下载')
    args = ap.parse_args()

    cfg = load_config()
    today = local_now(cfg).date()
    biz_date = args.date or (today - timedelta(days=1)).isoformat()
    con = db(cfg)

    if args.command == 'render':
        data = rebuild_from_archive(cfg, con, biz_date)
        log(cfg, '重建渲染数据 %s：%s / %d 家' %
            (biz_date, data['status'], data['store_count']))
        print(json.dumps({k: data[k] for k in ('biz_date', 'status', 'status_label',
                                               'store_count', 'score_count')},
                         ensure_ascii=False))
    elif args.command == 'status':
        a = archived(con, biz_date)
        print('时区=%s  当前自然日=%s  目标业务日=%s' %
              (cfg['timezone'], today.isoformat(), biz_date))
        print('存档：', '有' if a else '无', a[2] if a else '')
        print('最近运行：')
        for r in recent_runs(con, biz_date, 8):
            print('  #%d %s %-18s %-10s %s' %
                  (r['id'], r['started_at'], r['status'], r['stage'], r['error'] or ''))
        if os.path.exists(cfg['web_json']):
            d = json.load(open(cfg['web_json'], encoding='utf-8'))
            print('工作台状态：%s / %s / %d 家' %
                  (d.get('status'), d.get('biz_date'), d.get('store_count', 0)))
    elif args.command == 'retry':
        last = con.execute(
            'SELECT id FROM rating_daily_runs_douyin WHERE biz_date=? AND status NOT IN '
            "('ok','skipped') ORDER BY id DESC LIMIT 1", (biz_date,)).fetchone()
        res = run_job(cfg, biz_date, trigger='retry', force=True,
                      retry_of=last[0] if last else None)
        print(json.dumps(res, ensure_ascii=False))
    else:
        res = run_job(cfg, biz_date, trigger='manual',
                      no_download=args.no_download, no_ui=args.no_ui,
                      force=args.force, ui_only=args.ui_only)
        print(json.dumps(res, ensure_ascii=False))
    con.close()


if __name__ == '__main__':
    ensure_runtime_deps()
    main()
