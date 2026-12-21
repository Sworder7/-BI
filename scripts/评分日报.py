# -*- coding: utf-8 -*-
"""十尾鲜 BI · 评分日报自动化

每天按配置时区取「当前自然日的前一天」为业务日期：
  acquire(下载/复用报表) -> validate(业务日期 + 评分字段) -> archive(存档)
  -> persist(回填目标数据库) -> render(生成工作台 JSON)
每一步都有明确状态与运行流水；失败保留状态、不写脏数据、可重试。
同一业务日期重复执行不会产生重复存档（主键覆盖 + 幂等跳过）。

命令：
  python 评分日报.py run    [--date YYYY-MM-DD] [--no-download] [--no-ui] [--force]
  python 评分日报.py retry  [--date YYYY-MM-DD]
  python 评分日报.py render [--date YYYY-MM-DD]
  python 评分日报.py status [--date YYYY-MM-DD]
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
import urllib.request
import zipfile
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, '评分日报.ini')
M = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
NS = {'m': M[1:-1]}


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

# 与 BI 程序内置 import_file 相同的门店归一化口径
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
        'run_time': g.get('run_time', '09:00'),
        'download_dir': path('download_dir', '%USERPROFILE%\\Downloads'),
        'report_glob': p.get('report_glob', '*门店星级评价报表*.xlsx'),
        'archive_dir': path('archive_dir', 'data\\rating_archive'),
        'db_path': path('db_path', 'data\\monitor.db'),
        'web_json': path('web_json', '_internal\\web\\geo\\rating_daily.json'),
        'log_path': path('log_path', 'logs\\rating_daily.log'),
        'min_stores': cp['validation'].getint('min_stores', 20),
        'rating_min': cp['validation'].getfloat('rating_min', 0),
        'rating_max': cp['validation'].getfloat('rating_max', 5),
        'skip_zero': cp['validation'].getboolean('skip_zero', True),
        'ui_enabled': cp['download'].getboolean('ui_enabled', True),
        'portal_url': cp['download'].get('portal_url', ''),
        'wait_seconds': cp['download'].getint('wait_seconds', 150),
        'download_referer': cp['download'].get('download_referer', 'https://ecom.meituan.com/'),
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
SCHEMA = [
    '''CREATE TABLE IF NOT EXISTS rating_daily_scores (
         biz_date TEXT NOT NULL, store_id TEXT NOT NULL, store_name TEXT, city TEXT,
         platform TEXT NOT NULL, rating REAL NOT NULL, review_count INTEGER DEFAULT 0,
         mid_bad_count INTEGER, mid_reply_rate REAL, updated_at TEXT NOT NULL,
         source TEXT NOT NULL,
         PRIMARY KEY (biz_date, store_id, platform))''',
    '''CREATE TABLE IF NOT EXISTS rating_daily_archives (
         biz_date TEXT PRIMARY KEY, as_of TEXT NOT NULL, report_name TEXT NOT NULL,
         report_file TEXT NOT NULL, report_sha256 TEXT NOT NULL,
         store_count INTEGER NOT NULL, score_count INTEGER NOT NULL,
         validated_at TEXT NOT NULL, archived_at TEXT NOT NULL,
         run_id INTEGER, status TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS rating_daily_runs (
         id INTEGER PRIMARY KEY AUTOINCREMENT, biz_date TEXT NOT NULL,
         started_at TEXT NOT NULL, finished_at TEXT, stage TEXT NOT NULL,
         status TEXT NOT NULL, trigger TEXT, report_path TEXT, report_sha256 TEXT,
         store_count INTEGER DEFAULT 0, score_count INTEGER DEFAULT 0,
         error TEXT, retry_of INTEGER)''',
    'CREATE INDEX IF NOT EXISTS idx_rating_runs_date ON rating_daily_runs(biz_date, started_at)',
]


def db(cfg):
    con = sqlite3.connect(cfg['db_path'], timeout=30)
    for sql in SCHEMA:
        con.execute(sql)
    # 旧库迁移：rating_daily_scores 增加新中差评数列（报表 2026-11 起提供）
    cols = {r[1] for r in con.execute('PRAGMA table_info(rating_daily_scores)')}
    if 'mid_bad_count' not in cols:
        con.execute('ALTER TABLE rating_daily_scores ADD COLUMN mid_bad_count INTEGER')
    if 'mid_reply_rate' not in cols:
        con.execute('ALTER TABLE rating_daily_scores ADD COLUMN mid_reply_rate REAL')
    sr_cols = {r[1] for r in con.execute('PRAGMA table_info(store_ratings)')}
    if 'mid_bad_count' not in sr_cols:
        con.execute('ALTER TABLE store_ratings ADD COLUMN mid_bad_count INTEGER')
    if 'mid_reply_rate' not in sr_cols:
        con.execute('ALTER TABLE store_ratings ADD COLUMN mid_reply_rate REAL')
    con.commit()
    return con


def run_begin(con, cfg, biz_date, trigger, retry_of=None):
    # 启动自愈：把上次进程被杀后仍停留在 running 的运行标记为「中断」，保证流水可追溯
    con.execute(
        "UPDATE rating_daily_runs SET status='interrupted', "
        "error='运行被中断（进程终止），由下次运行自愈标记', finished_at=? "
        "WHERE status='running'", (fmt(local_now(cfg)),))
    con.commit()
    cur = con.execute(
        'INSERT INTO rating_daily_runs (biz_date,started_at,stage,status,trigger,retry_of) '
        'VALUES (?,?,?,?,?,?)',
        (biz_date, fmt(local_now(cfg)), 'init', 'running', trigger, retry_of))
    con.commit()
    return cur.lastrowid


def run_update(con, cfg, run_id, **kw):
    cols = ','.join('%s=?' % k for k in kw)
    con.execute('UPDATE rating_daily_runs SET %s WHERE id=?' % cols,
                list(kw.values()) + [run_id])
    con.commit()


def archived(con, biz_date):
    return con.execute(
        'SELECT * FROM rating_daily_archives WHERE biz_date=? AND status=?',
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
    for need in ('日期', '门店名称', '美团星级', '点评星级'):
        if need not in col:
            errors.append('缺少必需列：%s' % need)
    if errors:
        return {'ok': False, 'errors': errors, 'rows': rows, 'hdr': hdr}

    dcol, ncol = col['日期'], col['门店名称']
    dates = {norm_date(r.get(dcol)) for r in rows}
    dates.discard('')
    if dates != {biz_date}:
        errors.append('业务日期不符：报表内为 %s，期望 %s' %
                      (','.join(sorted(dates)) or '空', biz_date))
    compact = biz_date.replace('-', '')
    if compact not in os.path.basename(path):
        errors.append('文件名日期与目标业务日期不一致：%s' % os.path.basename(path))
    if len(rows) < cfg['min_stores']:
        errors.append('门店行数不足：%d < %d' % (len(rows), cfg['min_stores']))

    valid = 0
    for r in rows:
        if not (r.get(ncol) or '').strip():
            continue
        for p in ('美团星级', '点评星级'):
            if parse_rating(r.get(col[p]), cfg) is not None:
                valid += 1
    if valid == 0:
        errors.append('评分字段无任何合法数值')

    return {'ok': not errors, 'errors': errors, 'rows': rows,
            'hdr': hdr, 'col': col, 'valid_scores': valid}


# ---------------------------------------------------------------- 下载
def find_existing(cfg, biz_date):
    """复用下载目录里业务日期正确的报表（含用户手动下载 / 上次失败留下的文件）。"""
    pat = os.path.join(cfg['download_dir'], cfg['report_glob'])
    cands = sorted(glob.glob(pat), key=os.path.getmtime, reverse=True)
    for p in cands:
        if biz_date.replace('-', '') not in os.path.basename(p):
            continue
        try:
            if validate(cfg, p, biz_date)['ok']:
                return p
        except Exception:
            pass
    return None


def _edge_history_rows():
    """只读读取 Edge 下载记录（immutable 连接，不锁库、不影响浏览器）。"""
    hist = os.path.expandvars(
        r'%LOCALAPPDATA%\Microsoft\Edge\User Data\Default\History')
    if not os.path.exists(hist):
        return []
    try:
        uri = 'file:' + hist.replace('\\', '/') + '?immutable=1'
        con = sqlite3.connect(uri, uri=True, timeout=2)
        rows = con.execute(
            'select tab_url, tab_referrer_url, referrer, target_path, id '
            'from downloads order by id desc limit 40').fetchall()
        con.close()
        return rows
    except Exception:
        return []


def _report_url_from_row(row):
    """从一条下载记录里解出报表直链；兼容 Office 预览页引用与直接链接。
    返回保留百分号编码的原始 URL（HTTP 请求必须用编码形态）。"""
    for cell in row[:3]:
        if not cell:
            continue
        cands = [cell]
        m = re.search(r'[?&]src=([^&]+)', cell)
        if m:
            cands.append(urllib.parse.unquote(m.group(1)))
        for cand in cands:
            dec = urllib.parse.unquote(cand)
            if 's3plus.sankuai.com' in cand and \
                    ('门店星级评价报表' in dec or '门店星级评价报表' in cand):
                return cand
    return None


def _url_biz_dates(url):
    """报表文件名形如 20261111_20261111_门店星级评价报表_*；返回起止日期。"""
    name = urllib.parse.unquote(url.split('/')[-1])
    m = re.match(r'(\d{8})_(\d{8})_门店星级评价报表_', name)
    return (m.group(1), m.group(2)) if m else (None, None)


def _fetch_direct(cfg, url):
    """报表直链仅校验 Referer，不要求登录 Cookie；用直链拉取更稳。"""
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Referer': cfg.get('download_referer', 'https://ecom.meituan.com/'),
    })
    with urllib.request.urlopen(req, timeout=90) as r:
        data = r.read()
    if not data.startswith(b'PK'):
        raise RuntimeError('直链返回内容不是合法 xlsx（%d 字节）' % len(data))
    name = urllib.parse.unquote(url.split('/')[-1])
    dst = os.path.join(cfg['download_dir'], name)
    tmp = dst + '.part'
    with open(tmp, 'wb') as f:
        f.write(data)
    shutil.move(tmp, dst)
    return dst


def _ui_download(cfg, biz_date):
    """借用已登录的 Edge 页面完成下载；登录 Cookie 是应用绑定加密，无法离线读取。"""
    u = ctypes.WinDLL('user32', use_last_error=True)
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.SetForegroundWindow.argtypes = [wintypes.HWND]
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.IsZoomed.argtypes = [wintypes.HWND]
    u.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    u.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                              wintypes.DWORD, ctypes.c_size_t]
    u.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    u.OpenClipboard.argtypes = [wintypes.HWND]
    u.GetClipboardData.argtypes = [wintypes.UINT]
    u.GetClipboardData.restype = wintypes.HANDLE
    u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u.SetClipboardData.restype = wintypes.HANDLE
    k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k.GlobalAlloc.restype = wintypes.HGLOBAL
    k.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

    def clip_get():
        if not u.OpenClipboard(None):
            return ''
        h = u.GetClipboardData(13)
        t = ''
        if h:
            p = k.GlobalLock(h)
            if p:
                t = ctypes.wstring_at(p)
                k.GlobalUnlock(h)
        u.CloseClipboard()
        return t

    def clip_set(s):
        d = s.encode('utf-16-le') + b'\x00\x00'
        if not u.OpenClipboard(None):
            return False
        u.EmptyClipboard()
        h = k.GlobalAlloc(2, len(d))
        p = k.GlobalLock(h)
        ctypes.memmove(p, d, len(d))
        k.GlobalUnlock(h)
        u.SetClipboardData(13, h)
        u.CloseClipboard()
        return True

    def key(code, up=False):
        u.keybd_event(code, 0, 2 if up else 0, 0)

    def combo(mods, code):
        for m in mods:
            key(m)
        key(code); key(code, True)
        for m in reversed(mods):
            key(m, True)

    wins = []
    CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, lp):
        if u.IsWindowVisible(hwnd):
            n = u.GetWindowTextLengthW(hwnd)
            if n:
                b = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, b, n + 1)
                if 'Microsoft' in b.value and 'Edge' in b.value:
                    wins.append(hwnd)
        return True

    u.EnumWindows(CB(cb), 0)
    if not wins:
        raise RuntimeError('未找到已打开的 Edge 窗口（需保持浏览器登录经营参谋）')
    hwnd = wins[0]
    was_zoomed = bool(u.IsZoomed(hwnd))

    def focus():
        # ALT 抖动绕过 Windows 前台锁，否则后续按键会发到别的窗口
        key(0x12); key(0x12, True)
        u.ShowWindow(hwnd, 3)      # 最大化：UI 坐标基准
        u.SetForegroundWindow(hwnd)
        time.sleep(0.5)
        return u.GetForegroundWindow() == hwnd

    def edge_exe():
        for p in (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                  r'C:\Program Files\Microsoft\Edge\Application\msedge.exe'):
            if os.path.exists(p):
                return p
        return 'msedge.exe'

    old_clip = clip_get()
    # 用浏览器命令行把页面打开到已登录实例的新标签，避免键盘导航与前台焦点问题
    # 【2026-12-19 修复】记录打开前的标签，收尾只关本次新开的标签；
    # 绝不再用 Ctrl+W 关"当前标签"——用户可能正看 BI 看板，会被误关。
    def tab_items():
        """标签的稳定标识：runtime_id 不随页面标题变化，标题会变。"""
        try:
            from pywinauto import Desktop
            ws = [x for x in Desktop(backend='uia').windows()
                  if 'Edge' in x.window_text()]
            if not ws:
                return []
            out = []
            for d in ws[0].descendants(control_type='TabItem'):
                try:
                    ei = d.element_info
                    out.append({'rid': ei.runtime_id, 'name': (ei.name or '').strip(),
                                'rect': ei.rectangle, 'el': d})
                except Exception:
                    continue
            return out
        except Exception:
            return []

    tabs_before = tab_items()
    subprocess.Popen([edge_exe(), cfg['portal_url']],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(6)
    focus()

    W = u.GetSystemMetrics(0)
    H = u.GetSystemMetrics(1)
    sx, sy = W / cfg['base_width'], H / cfg['base_height']
    # 点击前先记录已有文件与已有下载记录，否则新下载会被误判为旧文件
    before = {p for p in glob.glob(os.path.join(cfg['download_dir'], '*.xlsx'))}
    known_dl_ids = {r[4] for r in _edge_history_rows()}

    def click(bx, by):
        x, y = int(bx * sx), int(by * sy)
        u.SetCursorPos(x, y)
        time.sleep(0.12)
        u.mouse_event(0x0002, 0, 0, 0, 0)
        u.mouse_event(0x0004, 0, 0, 0, 0)

    def try_history():
        """浏览器下载已开始就会出现在下载记录里；抓到直链后自行拉取（只需 Referer）。"""
        for row in _edge_history_rows():
            if row[4] in known_dl_ids:
                continue
            url = _report_url_from_row(row)
            if not url:
                continue
            d1, d2 = _url_biz_dates(url)
            compact = biz_date.replace('-', '')
            if d1 != compact or d2 != compact:
                continue
            return _fetch_direct(cfg, url)
        return None

    try:
        # ---- UIA 元素驱动导航（美团改版后 portal hash 不再直跳常用模板页，固定坐标已失效）----
        def uia_win():
            from pywinauto import Desktop
            ws = [x for x in Desktop(backend='uia').windows() if 'Edge' in x.window_text()]
            return ws[0] if ws else None

        def uia_find(name, ctype, region=None, timeout=15):
            """在 Edge 窗口下按名称+类型找元素；region=(l,t,r,b) 过滤中心点。"""
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    win = uia_win()
                    if win is not None:
                        for d in win.descendants():
                            try:
                                ei = d.element_info
                                if ei.control_type != ctype:
                                    continue
                                if (ei.name or '').strip() != name:
                                    continue
                                r = ei.rectangle
                                cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
                                if region and not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
                                    continue
                                return (cx, cy)
                            except Exception:
                                continue
                except Exception:
                    pass
                time.sleep(1.2)
            return None

        def uia_click(pos, fallback=None):
            if pos:
                u.SetCursorPos(pos[0], pos[1])
                time.sleep(0.15)
                u.mouse_event(0x0002, 0, 0, 0, 0)
                u.mouse_event(0x0004, 0, 0, 0, 0)
                return True
            if fallback:
                click(*fallback)
            return False

        focus()
        # ① 报表导航 → 常用模板（等待页面加载，失败则回退旧坐标流程）
        p = uia_find('报表', 'Hyperlink')
        uia_click(p, fallback=(325, 260))
        time.sleep(2.5)
        p = uia_find('常用模板', 'Hyperlink', timeout=8)
        uia_click(p)
        time.sleep(3.0)
        # ② 门店星级评价报表卡片行右侧「下载」（卡片标题 y 与下载按钮同排）
        card = uia_find('门店星级评价报表', 'Text', timeout=25)
        dl = None
        if card:
            dl = uia_find('下载', 'Text', region=(card[0] + 60, card[1] - 40, card[0] + 900, card[1] + 40), timeout=8)
        uia_click(dl, fallback=(1613, 566))
        time.sleep(2.5)
        # ③ 弹窗「前往下载」→ 下载列表
        p = uia_find('前往下载', 'Text', timeout=6) or uia_find('前往下载', 'Hyperlink', timeout=3) \
            or uia_find('前往下载', 'Button', timeout=3)
        uia_click(p, fallback=(1190, 623))
        time.sleep(3.0)
        # ④ 下载列表最新一行「下载」（列表默认倒序，取页面最上方那个）
        p = uia_find('下载', 'Text', region=(1300, 150, 1750, 420), timeout=8)
        uia_click(p, fallback=(1602, 267))
    finally:
        if old_clip:
            clip_set(old_clip)

    # 等待新文件落盘；两条路并行：① 浏览器下载到下载目录 ② 从下载记录抓直链自行拉取
    result = None
    try:
        deadline = time.time() + cfg['wait_seconds']
        last_click = time.time()
        click_dy = 0
        while time.time() < deadline:
            time.sleep(2)
            # 路线②：下载记录里出现新报表条目即直接拉取
            try:
                result = try_history()
            except Exception:
                result = None
            if result:
                break
            # 路线①：浏览器自己下载完成
            for p in glob.glob(os.path.join(cfg['download_dir'], '*.xlsx')):
                if p in before or p.endswith('.part'):
                    continue
                try:
                    if os.path.getsize(p) > 1000:
                        result = p
                        break
                except OSError:
                    pass
            if result:
                break
            # 周期性补点「下载」按钮，行位置上下漂移时交替尝试
            if time.time() - last_click >= 18:
                focus()
                click_dy = -14 if click_dy == 0 else (14 if click_dy == -14 else 0)
                click(1602, 267 + click_dy)
                last_click = time.time()
    finally:
        # 【2026-12-19 二次修复】按 runtime_id 精确关本次新开的标签；
        # 标题会随页面加载改变，旧版按标题差集经常找不到 → 标签越积越多。
        try:
            before_rids = {i['rid'] for i in tabs_before}
            for i in [x for x in tab_items() if x['rid'] not in before_rids]:
                if '十尾鲜' in i['name'] or 'BI监控' in i['name']:
                    continue
                closed = False
                for c in i['el'].children():
                    try:
                        if (c.element_info.name or '').strip() == '关闭标签页':
                            r = c.element_info.rectangle
                            u.SetCursorPos((r.left + r.right) // 2, (r.top + r.bottom) // 2)
                            u.mouse_event(0x0002, 0, 0, 0, 0)
                            u.mouse_event(0x0004, 0, 0, 0, 0)
                            time.sleep(0.8)
                            closed = True
                            break
                    except Exception:
                        continue
                if not closed:
                    r = i['rect']
                    u.SetCursorPos((r.left + r.right) // 2, (r.top + r.bottom) // 2)
                    u.mouse_event(0x0002, 0, 0, 0, 0)
                    u.mouse_event(0x0004, 0, 0, 0, 0)
                    time.sleep(0.4)
                    try:
                        from pywinauto import Desktop
                        ws = [x for x in Desktop(backend='uia').windows()
                              if 'Edge' in x.window_text()]
                        title = ws[0].window_text() if ws else ''
                    except Exception:
                        title = ''
                    if '十尾鲜' in title or 'BI监控' in title:
                        continue
                    combo([0x11], 0x57)
        except Exception:
            pass
        if not was_zoomed:
            u.ShowWindow(hwnd, 9)
    if not result:
        raise RuntimeError('已触发下载，但 %d 秒内未等到新报表文件' % cfg['wait_seconds'])
    return result


def acquire(cfg, biz_date, no_download=False, no_ui=False, ui_only=False):
    if not ui_only:
        hit = find_existing(cfg, biz_date)
        if hit:
            return hit, 'reused'
    if no_download:
        raise RuntimeError('下载目录中没有业务日期为 %s 的报表' % biz_date)
    if no_ui or not cfg['ui_enabled']:
        raise RuntimeError('未找到可复用报表，且界面下载未启用')
    return _ui_download(cfg, biz_date), 'downloaded'


# ---------------------------------------------------------------- 存档 / 入库
def archive_file(cfg, biz_date, path):
    compact = biz_date.replace('-', '')
    d = os.path.join(cfg['archive_dir'], compact)
    os.makedirs(d, exist_ok=True)
    # 固定按业务日期命名：同一业务日期永远只有一个归档文件
    dst = os.path.join(d, 'rating_%s%s' % (compact, os.path.splitext(path)[1]))
    for old in glob.glob(os.path.join(d, '*.xlsx')):
        if os.path.abspath(old) != os.path.abspath(dst):
            try:
                os.remove(old)
            except OSError:
                pass
    shutil.copy2(path, dst)
    return dst


def parse_count(v):
    """中差评数解析：'0.0'/'51.0'/整数 -> int；空/非法返回 None。"""
    if v is None or str(v).strip() in ('', '--', '-'):
        return None
    try:
        return int(float(str(v).strip()))
    except ValueError:
        return None


def persist(con, cfg, biz_date, val, run_id, report_name, report_file, digest):
    hdr, rows, col = val['hdr'], val['rows'], val['col']
    name_map = build_name_map(con)
    now = fmt(local_now(cfg))
    # 报表的「新中差评数」为门店级合并口径（美团+点评），随评分一同入库
    mid_col = col.get('新中差评数')
    daily, live, stores = [], [], {}
    for r in rows:
        poi = r.get(col['门店名称']) or ''
        m = match_store(poi, name_map)
        if not m:
            continue
        sid, sname, city = m
        mid_bad = parse_count(r.get(mid_col)) if mid_col else None
        rec = stores.setdefault(sid, {'store_id': sid, 'store_name': sname,
                                      'city': city, 'meituan': None,
                                      'dianping': None, 'mid_bad': None,
                                      'updated_at': now})
        if mid_bad is not None:
            rec['mid_bad'] = mid_bad
        for platform, label in (('meituan', '美团星级'), ('dianping', '点评星级')):
            rating = parse_rating(r.get(col[label]), cfg)
            if rating is None:
                continue
            daily.append((biz_date, sid, sname, city, platform, rating, 0,
                          mid_bad, now, 'rating_daily'))
            live.append((sid, platform, rating, 0, mid_bad, now, 'import'))
            rec[platform] = rating
    if not daily:
        raise RuntimeError('没有可写入的评分记录（门店匹配失败或评分字段全为空）')

    # 实时评分缓存（store_ratings）只跟最新业务日；历史日期回填不覆盖实时数据
    expected = (local_now(cfg).date() - timedelta(days=1)).isoformat()
    live_ok = (biz_date == expected)

    con.execute('BEGIN')
    try:
        # 只清本脚本负责的平台，避免覆盖同日抖音评分（抖音脚本按 platform 精确删除）
        con.execute("DELETE FROM rating_daily_scores WHERE biz_date=? "
                    "AND platform IN ('meituan','dianping')", (biz_date,))
        con.executemany(
            'INSERT INTO rating_daily_scores '
            '(biz_date,store_id,store_name,city,platform,rating,review_count,'
            'mid_bad_count,updated_at,source) '
            'VALUES (?,?,?,?,?,?,?,?,?,?)', daily)
        if live_ok:
            con.executemany(
            'INSERT INTO store_ratings '
            '(store_id,platform,rating,review_count,mid_bad_count,fetched_at,source) '
            'VALUES (?,?,?,?,?,?,?) ON CONFLICT(store_id,platform) DO UPDATE SET '
            'rating=excluded.rating, review_count=excluded.review_count, '
            'mid_bad_count=coalesce(excluded.mid_bad_count, mid_bad_count), '
            'fetched_at=excluded.fetched_at, source=excluded.source', live)
        con.execute(
            'INSERT INTO rating_daily_archives '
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
        'SELECT id,started_at,finished_at,stage,status,trigger,error FROM rating_daily_runs '
        'WHERE biz_date=? ORDER BY id DESC LIMIT ?', (biz_date, limit))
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
    # 中差评涨跌（与明细表「新中差评数」同口径：meituan 行优先，缺则 dianping），
    # 写入 s['mid_chg'] = {'meituan': 增量}；缺基准或增量为 0 不写入
    prev_mid = {}
    for sid, platform, mid in con.execute(
            'SELECT store_id, platform, mid_bad_count FROM rating_daily_scores '
            'WHERE biz_date=? AND platform IN (%s)' % ','.join('?' * len(platforms)),
            (prev_date, *platforms)):
        if mid is None:
            continue
        if sid not in prev_mid or (platform == 'meituan'
                                   and prev_mid[sid][1] != 'meituan'):
            prev_mid[sid] = (mid, platform)
    for s in stores:
        pm = prev_mid.get(s.get('store_id'))
        cur = s.get('mid_bad')
        if pm is None or cur is None:
            continue
        delta = int(cur) - int(pm[0])
        if delta:
            s['mid_chg'] = {'meituan': delta}
    return prev_date


def write_json(cfg, con, biz_date, status, **kw):
    as_of = local_now(cfg).strftime('%Y-%m-%d')
    expected = (local_now(cfg).date() - timedelta(days=1)).isoformat()
    stores = kw.get('stores', [])
    prev_date = attach_deltas(con, biz_date, stores, ('meituan', 'dianping'))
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
        'retry_hint': 'python 评分日报.py retry --date %s' % biz_date,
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
        'FROM rating_daily_scores WHERE biz_date=?', (biz_date,))
    stores = {}
    for sid, name, city, platform, rating, mid_bad, at in cur.fetchall():
        rec = stores.setdefault(sid, {'store_id': sid, 'store_name': name,
                                      'city': city or '', 'meituan': None,
                                      'dianping': None, 'mid_bad': None,
                                      'updated_at': at})
        rec[platform] = rating
        if mid_bad is not None:
            rec['mid_bad'] = mid_bad
    score_count = con.execute(
        'SELECT COUNT(*) FROM rating_daily_scores WHERE biz_date=?',
        (biz_date,)).fetchone()[0]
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
            path, origin = acquire(cfg, biz_date, no_download, no_ui, ui_only)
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
    ap = argparse.ArgumentParser(description='十尾鲜 BI 评分日报自动化')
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
            'SELECT id FROM rating_daily_runs WHERE biz_date=? AND status NOT IN '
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
