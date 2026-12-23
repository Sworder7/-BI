# -*- coding: utf-8 -*-
"""十尾鲜 BI · 抖音差评内容抓取（抖音来客「评价管理」→ 导出评价）

与《抖音评分日报.py》互补：评分日报只抓数量评分，本脚本抓评价**文字内容**，
供看板点击「抖音新中差评」弹窗展示该门店近 7 天所有差评（1-3 星）。

流程（1920x1080 最大化 Edge 实测，2026-12-08）：
  复用已登录 Edge 的评价管理页 -> 点「导出」->「导出评价」
  -> 选近 7 天日期范围 -> 导出（异步任务）-> 导出记录页等「生成成功」
  -> 点「下载」-> Edge Office 预览点「下载文件」-> 落盘 xlsx
  -> 解析（仅保留 1-3 星中差评）-> 映射 BI store_id -> 写入 review_details 表

登录 Cookie 应用绑定无法离线读取，只能借用已登录的 Edge 界面操作。
每日定时运行（比评分日报晚，避开抢前台）；同一窗口重复抓取按主键幂等覆盖。

命令：
  python 抖音评价内容.py run [--days 7] [--db PATH] [--file XLSX] [--dry-run]
  python 抖音评价内容.py import --file XLSX [--days 7]   # 仅解析入库，不操作浏览器
"""
import argparse
import configparser
import glob
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
# 仓库根：从 scripts/ 运行时是上级；从产线目录运行时用固定仓库路径。
ROOT = os.path.dirname(BASE) if os.path.isdir(os.path.join(BASE, 'src')) else \
    r'D:\十尾鲜BI\shixian-bi'
SRC_DIR = os.path.join(ROOT, 'src')
CONFIG_PATH = os.path.join(BASE, '抖音评分日报.ini')
PORTAL_URL = ('https://life.douyin.com/p/life_comment/management'
              '?groupid=1789263227084953')
EXPORT_RECORDS_URL = ('https://life.douyin.com/p/fulfillsettle/export_records/20101'
                      '?groupid=1789263227084953')

# 导出文件列 -> 含义（实测 20 列）
COL_STORE = '门店名称'
COL_STORE_ID = '门店ID'
COL_NICK = '用户昵称'
COL_TIME = '评价时间'
COL_STAR = '推荐等级'
COL_CONTENT = '文本内容'
COL_IMAGES = '图片内容'
COL_REPLY = '商家是否回复'
COL_REPLY_CONTENT = '商家回复内容'
COL_REPLY_TIME = '商家回复时间'

MANUAL = {
    '城北万象城店': '52', '大运城店': '59', '上海方圆荟店': '68',
    '嘉定宝龙店': '79', '前湾印象城店': '78', '新街口大洋百货店': '4',
    '启东吾悦广场店': '36', '江桥万达店': '44', '温州平阳店': '47',
    '上海松江大橘邻里店': '43', '上海招商花园店': '31',
    '温州乐清天元广场店': '42', '上海华泾龙湖店': '51',
    '启东吕四店': '49', '海安中央广场店': '29',
    '无锡八佰伴中心店': '2', '昆山招商花园里店': '32',
    '科教城北广场店': '75', '万象天地店': '53', '浒关大润发店': '69',
    # 【2026-12-23 补】平台导出带城市/区域前缀，与 BI 门店名不同；
    # 映射经 data/history/revenue_*.json 的 store_id 逐一核实。
    '上海奉贤金汇天街店': '57', '上海奉贤龙湖天街店': '70',
    '上海徐汇华泾天街店': '51', '上海普陀百联中环店': '76',
    '上海松江亚乐城店': '83', '常州武进歌林公园店': '55',
    '杭州萧山奥体印象城店': '61', '温州龙港新鸿未来城店': '62',
    '苏州工业园星湖天街店': '77',
}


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
    import importlib.util
    need = []
    for mod, pkg in [('pywinauto', 'pywinauto'), ('PIL', 'Pillow'),
                     ('openpyxl', 'openpyxl')]:
        if importlib.util.find_spec(mod) is None:
            need.append(pkg)
    _install_fast_desktop_windows()
    if not need:
        return
    try:
        subprocess.run([sys.executable, '-m', 'pip', 'install',
                        '--disable-pip-version-check', '--quiet'] + need,
                       check=True, timeout=300,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception as exc:
        print('[deps] 自动补装失败：%s；请手动 pip install %s'
              % (exc, ' '.join(need)), flush=True)


def _log_path():
    """定时任务用 pythonw 运行时 stdout 无处可去，日志落盘到 logs/ 供排障。"""
    return os.path.join(BASE, 'logs', 'douyin_review.log')


def log(msg):
    line = '%s | %s' % (datetime.now().strftime('%H:%M:%S'), msg)
    print(line, flush=True)
    try:
        p = _log_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass  # 日志落盘失败不能影响抓取主流程


def load_db_path():
    """主库路径：src/data/monitor.db（junction 指向 exe 目录的真实库）。

    评分日报 ini 的 db_path 是相对 exe 目录的，借用会解析到错误位置，
    这里直接用项目根下的 src/data/monitor.db；可用环境变量覆盖。
    """
    env = os.environ.get('BI_DB_PATH')
    if env:
        return os.path.normpath(os.path.expandvars(env))
    return os.path.join(SRC_DIR, 'data', 'monitor.db')


def norm_name(s):
    """门店名归一化：去品牌前缀/括号/标点，用于与 BI 门店名匹配。"""
    t = str(s or '')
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
        elif str(sid)[:1].isdigit() and not str(name_map[nk][0])[:1].isdigit():
            name_map[nk] = (sid, sname, city or '')
    return name_map


def match_store(poi, name_map):
    core = norm_name(poi)
    hits = [v for nk, v in name_map.items()
            if core and nk and (core in nk or nk in core)]
    if len(hits) == 1:
        return hits[0]
    for key, sid in MANUAL.items():
        if key in str(poi):
            for v in name_map.values():
                if v[0] == sid:
                    return v
    return None


# ---------------------------------------------------------------- xlsx 解析
def parse_star(v):
    """'5星'/'1星' -> int；空/非法 -> None。"""
    m = re.search(r'(\d)\s*星', str(v or ''))
    return int(m.group(1)) if m else None


def parse_reviews(path, days=7):
    """解析导出的评价 xlsx，返回近 days 天的中差评（1-3星）记录列表。"""
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    header = [str(c.value or '').strip() for c in ws[1]]
    idx = {h: i for i, h in enumerate(header)}
    need = [COL_STORE, COL_STAR, COL_TIME, COL_CONTENT]
    missing = [c for c in need if c not in idx]
    if missing:
        raise RuntimeError('导出文件缺少列：%s（实际表头：%s）'
                           % (missing, header))

    import sqlite3
    con = sqlite3.connect(load_db_path())
    name_map = build_name_map(con)
    con.close()

    since = (date.today() - timedelta(days=days - 1)).isoformat()
    rows, unmatched = [], set()
    for values in ws.iter_rows(min_row=2, values_only=True):
        def g(col):
            i = idx.get(col)
            return values[i] if i is not None and i < len(values) else None

        star = parse_star(g(COL_STAR))
        if star is None or star > 3:      # 只保留 1-3 星中差评
            continue
        rtime = str(g(COL_TIME) or '').strip()
        if rtime[:10] < since:            # 近 N 天窗口
            continue
        store_name = str(g(COL_STORE) or '').strip()
        hit = match_store(store_name, name_map)
        if not hit:
            unmatched.add(store_name)
            continue
        sid = hit[0]
        dy_id = str(g(COL_STORE_ID) or '').strip()
        review_id = '%s_%s_%s' % (dy_id, rtime, norm_name(g(COL_NICK))[:12])
        reply = str(g(COL_REPLY_CONTENT) or '').strip()
        rows.append({
            'store_id': sid,
            'store_name': store_name,
            'review_id': review_id,
            'star': star,
            'content': str(g(COL_CONTENT) or '').strip(),
            'nickname': str(g(COL_NICK) or '').strip(),
            'review_time': rtime,
            'reply_content': reply if reply and reply != '-' else '',
            'reply_time': str(g(COL_REPLY_TIME) or '').strip(),
            'images': str(g(COL_IMAGES) or '').strip(),
            'source': 'douyin_export',
        })
    if unmatched:
        log('警告：%d 个门店未匹配到 BI 门店ID：%s'
            % (len(unmatched), ', '.join(sorted(unmatched)[:8])))
    return rows


# ---------------------------------------------------------------- 浏览器自动化
class ReviewExporter:
    """借用已登录 Edge，走评价管理导出流程，返回落盘的 xlsx 路径。"""

    def __init__(self, days=7, download_dir=None):
        from pywinauto import Desktop
        self.days = days
        self.download_dir = download_dir or os.path.expanduser(r'~\Downloads')
        self.Desktop = Desktop
        self.win = None

    def _edge(self):
        wins = [w for w in self.Desktop(backend='uia').windows()
                if 'Edge' in w.window_text()]
        if not wins:
            raise RuntimeError('未找到已打开的 Edge 窗口（需保持登录抖音来客）')
        self.win = wins[0]
        return self.win

    def _focus(self):
        self.win.set_focus()
        time.sleep(0.4)

    # ---- 2026-12-19 标签页保护：绝不占用用户当前标签（BI 看板）----
    def _edge_exe_path(self):
        for p in (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                  r'C:\Program Files\Microsoft\Edge\Application\msedge.exe'):
            if os.path.exists(p):
                return p
        return 'msedge.exe'

    def _tab_titles(self):
        return [i['name'] for i in self._tab_items()]

    def _tab_items(self):
        """标签的稳定标识：runtime_id 不随页面标题变化，标题会变。"""
        from pywinauto import Desktop
        try:
            wins = [w for w in self.Desktop(backend='uia').windows()
                    if 'Edge' in w.window_text()]
            if not wins:
                return []
            out = []
            for d in wins[0].descendants(control_type='TabItem'):
                try:
                    ei = d.element_info
                    # 【2026-12-23 修复】Office 预览的功能区也有 TabItem，只取浏览器标签栏
                    if ei.rectangle.top > 40:
                        continue
                    out.append({'rid': ei.runtime_id, 'name': (ei.name or '').strip(),
                                'rect': ei.rectangle, 'el': d})
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def _select_tab(self, tab):
        try:
            from pywinauto import Desktop
            wins = [w for w in self.Desktop(backend='uia').windows()
                    if 'Edge' in w.window_text()]
            if not wins:
                return
            wins[0].set_focus()
            time.sleep(0.3)
            el = tab.get('el')
            r = el.rectangle() if el is not None else tab['rect']
            import pywinauto
            pywinauto.mouse.click(coords=((r.left + r.right) // 2,
                                          (r.top + r.bottom) // 2))
        except Exception:
            pass

    def _open_dedicated_tab(self, url):
        """新开专用标签并切到它，返回稳定标识；识别不到返回 None（宁可停机也不碰用户标签）。"""
        import subprocess
        before = self._tab_items()
        before_rids = {i['rid'] for i in before}
        try:
            subprocess.Popen([self._edge_exe_path(), '--new-tab', url],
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
        self._select_tab(tab)
        return {'rid': tab['rid'], 'name': tab['name'], 'index': len(before)}

    def _close_dedicated_tab(self, tab):
        """按 runtime_id 精确关闭本次新开的标签；索引兜底时禁止误关 BI 看板。"""
        if not tab:
            return
        try:
            import pywinauto
            items = self._tab_items()
            target = next((i for i in items if i['rid'] == tab['rid']), None)
            if target is None and 0 <= tab['index'] < len(items):
                idx = items[tab['index']]
                if '十尾鲜' in idx['name'] or 'BI监控' in idx['name']:
                    return
                target = idx
            if target is None:
                return
            closed = False
            for c in target['el'].children():
                try:
                    if (c.element_info.name or '').strip() == '关闭标签页':
                        r = c.element_info.rectangle
                        pywinauto.mouse.click(coords=((r.left + r.right) // 2,
                                                      (r.top + r.bottom) // 2))
                        closed = True
                        break
                except Exception:
                    continue
            if not closed:
                self._select_tab(target)
                from pywinauto import Desktop
                wins = [w for w in Desktop(backend='uia').windows()
                        if 'Edge' in w.window_text()]
                title = wins[0].window_text() if wins else ''
                if '十尾鲜' in title or 'BI监控' in title:
                    return
                import ctypes
                u = ctypes.windll.user32
                u.keybd_event(0x11, 0, 0, 0); u.keybd_event(0x57, 0, 0, 0)
                u.keybd_event(0x57, 0, 2, 0); u.keybd_event(0x11, 0, 2, 0)
            time.sleep(0.8)
        except Exception:
            pass

    def _find(self, text, exact=False, ct=None):
        out = []
        for e in self.win.descendants():
            try:
                t = (e.window_text() or '').strip()
                c = e.element_info.control_type
                ok = (t == text) if exact else (text in t)
                if ok and (ct is None or c == ct):
                    out.append(e)
            except Exception:
                pass
        return out

    def _click(self, text, exact=False, ct=None, index=0):
        els = self._find(text, exact=exact, ct=ct)
        if not els:
            raise RuntimeError('未找到元素：%s' % text)
        el = els[min(index, len(els) - 1)]
        try:
            el.click_input()
        except Exception:
            r = el.rectangle()
            import pywinauto
            pywinauto.mouse.click(coords=((r.left + r.right) // 2,
                                          (r.top + r.bottom) // 2))
        time.sleep(0.8)
        return el

    def _new_xlsx(self, before):
        after = set(glob.glob(os.path.join(self.download_dir, '*.xlsx')))
        new = after - before
        return max(new, key=os.path.getmtime) if new else None

    def run(self):
        import pywinauto
        w = self._edge()
        self._focus()
        # 【2026-12-19 修复】开专用标签，绝不占用用户当前标签（BI 看板）
        dedicated = self._open_dedicated_tab(PORTAL_URL)
        if not dedicated:
            raise RuntimeError('无法创建专用 Edge 标签，已停止以免覆盖你正在看的页面')
        self.dedicated_tab = dedicated   # 异常路径也能由 main() 兜底关闭
        log('打开抖音来客评价管理页（专用标签）')
        # 【2026-12-15 修复】旧版按标签标题含"抖音来客"复用标签，但 Edge 里的
        # 抖音标签标题其实是"抖音生活服务生意经"，匹配不到就新开标签；而 Edge
        # 已开 8 个标签时新标签常没激活，脚本落在"美团经营宝"页上点不到"导出"。
        # 改为：直接 Ctrl+L 在当前标签导航到评价管理 URL，确保活动页正确。
        import ctypes
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        GMEM_MOVEABLE = 0x0002
        CF_UNICODETEXT = 13
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = (ctypes.c_void_p,)
        k.GlobalUnlock.argtypes = (ctypes.c_void_p,)
        u.SetClipboardData.restype = ctypes.c_void_p
        u.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
        # URL 写入剪贴板（send_keys 会把 ? & = 当特殊键，必须粘贴）
        data = (PORTAL_URL + '\x00').encode('utf-16-le') + b'\x00\x00'
        if u.OpenClipboard(0):
            try:
                u.EmptyClipboard()
                h = k.GlobalAlloc(GMEM_MOVEABLE, len(data))
                p = k.GlobalLock(h)
                ctypes.memmove(p, data, len(data))
                k.GlobalUnlock(h)
                u.SetClipboardData(CF_UNICODETEXT, h)
            finally:
                u.CloseClipboard()
        u.keybd_event(0x11, 0, 0, 0)          # Ctrl
        u.keybd_event(0x4C, 0, 0, 0)          # L
        u.keybd_event(0x4C, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.5)
        u.keybd_event(0x11, 0, 0, 0)          # Ctrl+V
        u.keybd_event(0x56, 0, 0, 0)
        u.keybd_event(0x56, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.4)
        u.keybd_event(0x0D, 0, 0, 0)          # Enter
        u.keybd_event(0x0D, 0, 2, 0)
        time.sleep(10)                        # 等评价管理页加载
        self._focus()
        w = self._edge()
        # 验证确实到了评价管理页（有"导出"按钮），否则报告
        if not self._find('导出', exact=True, ct='Button'):
            raise RuntimeError('未加载出评价管理页（无「导出」按钮），请确认 Edge 已登录抖音来客')

        # 滚到顶部
        pywinauto.mouse.move(coords=(700, 400))
        pywinauto.mouse.scroll(coords=(700, 400), wheel_dist=20)
        time.sleep(1)

        before = set(glob.glob(os.path.join(self.download_dir, '*.xlsx')))
        log('点导出 → 导出评价')
        self._click('导出', exact=True, ct='Button')
        # 【2026-12-15 修复】旧版 sleep(0.8) 后找一次「导出评价」：Chromium 菜单
        # 渲染/UIA 枚举偶尔慢一拍，单次落空即报"未找到元素"直接失败（实测控件
        # 约 1~2 秒后才进 UIA 树）。改轮询最多 10 秒，期间未出现则再点一次「导出」。
        menu = None
        for i in range(10):
            time.sleep(1.0)
            hits = self._find('导出评价')
            if hits:
                menu = hits[0]
                break
        if menu is None:
            # 菜单可能根本没展开（点击落空）：确保置前后再点一次「导出」
            self._focus()
            self._click('导出', exact=True, ct='Button')
            for i in range(8):
                time.sleep(1.0)
                hits = self._find('导出评价')
                if hits:
                    menu = hits[0]
                    break
        if menu is None:
            raise RuntimeError('点「导出」后未出现「导出评价」菜单项')
        menu.click_input()
        time.sleep(1.2)
        if not self._find('请选择要导出的评价范围'):
            raise RuntimeError('导出对话框未打开')

        # 选日期范围（近 N 天）：日期框是 Edit，点击弹日历后选起止日
        start = date.today() - timedelta(days=self.days - 1)
        end = date.today()
        log('选择日期范围 %s ~ %s' % (start, end))
        self._select_date_range(start, end)

        # 【2026-12-23 修复根因】页面上存在两个「导出」Button：顶部工具栏
        # (top≈162) 与导出对话框底部 (top≈422)。旧版 _click('导出') 取 els[0]
        # 点到顶部工具栏，对话框根本没提交，平台自 12-15 起再未生成新报表，
        # 导致近 7 天差评正文全部断更。改为精确点击对话框内的「导出」按钮。
        log('提交导出任务')
        dlg_btns = [b for b in self._find('导出', exact=True, ct='Button')
                    if b.rectangle().top > 400]
        if not dlg_btns:
            raise RuntimeError('导出对话框中未找到「导出」提交按钮')
        r_btn = dlg_btns[-1].rectangle()
        import pywinauto as _pw
        _pw.mouse.click(coords=((r_btn.left + r_btn.right) // 2,
                                (r_btn.top + r_btn.bottom) // 2))
        time.sleep(3)
        if self._find('请选择要导出的评价范围') or self._find('取消', exact=True, ct='Button'):
            raise RuntimeError('导出对话框未关闭，提交可能未生效，禁止继续等待旧报表')
        # 读回日期框，确认提交范围与期望一致
        edits_now = [e for e in self.win.descendants(control_type='Edit')
                     if ('～' in (e.window_text() or '') or '~' in (e.window_text() or ''))]
        if edits_now:
            shown = edits_now[0].window_text() or ''
            exp = '%s/%02d/%02d ～ %s/%02d/%02d' % (
                start.year, start.month, start.day, end.year, end.month, end.day)
            log('导出日期框回读：%s（期望 %s）' % (shown.strip(), exp))

        # 【2026-12-23 加固】提交后直接导航到导出记录页 URL，不再依赖顶部「导出」
        # 菜单（提交瞬间页面重载，工具栏按钮/菜单常短暂消失导致点击失败）。
        log('打开评价导出记录页')
        self._focus()
        self._navigate(EXPORT_RECORDS_URL)
        time.sleep(6)
        if not (self._find('生成成功') or self._find('生成中')):
            log('导出记录页暂无状态，稍后重试读取')

        # 等导出记录生成成功 → 下载
        path = self._wait_download(before)
        self._close_dedicated_tab(dedicated)
        return path

    def _navigate(self, url):
        """在当前 Edge 标签用 Ctrl+L 粘贴 URL 导航（供导出记录页兜底）。"""
        import ctypes
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        # 64 位必须声明指针原型，否则 GlobalLock 返回句柄被截断为 32 位 → 写内存崩溃
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = (ctypes.c_void_p,)
        k.GlobalUnlock.argtypes = (ctypes.c_void_p,)
        u.SetClipboardData.restype = ctypes.c_void_p
        u.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
        data = (url + '\x00').encode('utf-16-le') + b'\x00\x00'
        if u.OpenClipboard(0):
            try:
                u.EmptyClipboard()
                h = k.GlobalAlloc(0x0002, len(data))
                p = k.GlobalLock(h)
                ctypes.memmove(p, data, len(data))
                k.GlobalUnlock(h)
                u.SetClipboardData(13, h)
            finally:
                u.CloseClipboard()
        self._focus()
        u.keybd_event(0x11, 0, 0, 0); u.keybd_event(0x4C, 0, 0, 0)
        u.keybd_event(0x4C, 0, 2, 0); u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.4)
        u.keybd_event(0x11, 0, 0, 0); u.keybd_event(0x56, 0, 0, 0)
        u.keybd_event(0x56, 0, 2, 0); u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.3)
        u.keybd_event(0x0D, 0, 0, 0); u.keybd_event(0x0D, 0, 2, 0)
        time.sleep(6)

    def _edge_exe(self):
        for p in (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                  r'C:\Program Files\Microsoft\Edge\Application\msedge.exe'):
            if os.path.exists(p):
                return p
        return 'msedge.exe'

    def _select_date_range(self, start, end):
        """点击日期框，在双月日历中点击起止日。

        【2026-12-22 修复根因】抖音日历是双月视图（如 11月+12月），月份标题
        是分开的两个控件（'2026年' + '11月'）。旧版 _month_panels 用正则匹配
        单个'YYYY年M月'控件，永远匹配不到→翻页失效；_click_day 点第一个同数字
        的格子→点到左面板(11月)，于是选成 11/08~11/21，导出仍是旧报表。
        改为：面板识别用分开的年份/月份控件按坐标配对，_click_day 按目标月
        面板的 x 范围选格，翻月按需点左/右箭头。
        """
        edits = [e for e in self.win.descendants(control_type='Edit')
                 if ('～' in (e.window_text() or '') or '~' in (e.window_text() or ''))
                 and 0 < e.rectangle().top < 1040]
        if not edits:
            edits = [e for e in self.win.descendants(control_type='Edit')
                     if 700 < e.rectangle().left < 1200
                     and 355 < e.rectangle().top < 415]
        if not edits:
            raise RuntimeError('未找到日期输入框')
        # 【2026-12-22 修复】click_input() 点在 Edit 控件中心有时不展开日历；
        # 实测点在控件左偏 20px 的位置能稳定弹出双月日历。
        import pywinauto
        r = edits[0].rectangle()
        pywinauto.mouse.click(coords=(r.left + 20, r.top + r.height() // 2))
        time.sleep(1.5)

        # 让起始月出现在某个面板中（最多翻 12 次，方向按目标月 vs 面板月份）
        for _ in range(12):
            panels = self._month_panels()   # [(year, month, x)，按 x 升序=左小右大]
            if any(y == start.year and m == start.month for y, m, _x in panels):
                break
            target = start.year * 12 + start.month
            span = [y * 12 + m for y, m, _x in panels]
            if not span:
                break
            if target < min(span):        # 目标更早 → 点左箭头(上一月)
                self._click_cal_arrow(right=False)
            elif target > max(span):      # 目标更晚 → 点右箭头(下一月)
                self._click_cal_arrow(right=True)
            else:
                break                      # 目标月在两面板之间，肯定能选到
            time.sleep(0.6)

        self._click_day(start)
        self._click_day(end)
        time.sleep(0.5)

    def _click_cal_arrow(self, right):
        """点双月日历的翻月箭头：左=上一月(left≈770/802)，右=下一月(left≈1406)。"""
        import pywinauto
        wins = [w for w in self.Desktop(backend='uia').windows() if 'Edge' in w.window_text()]
        if not wins:
            return False
        for el in wins[0].descendants():
            try:
                r = el.rectangle()
                if 400 < r.top < 445 and r.width() < 40 and r.height() < 40:
                    if right and 1390 < r.left < 1450:
                        pywinauto.mouse.click(coords=((r.left + r.right) // 2,
                                                      (r.top + r.bottom) // 2))
                        return True
                    if (not right) and 760 < r.left < 830:
                        pywinauto.mouse.click(coords=((r.left + r.right) // 2,
                                                      (r.top + r.bottom) // 2))
                        return True
            except Exception:
                pass
        return False

    def _month_panels(self):
        """识别双月面板：标题由分开的 'YYYY年' 和 'M月' 控件组成，按 x 配对。"""
        years, months = [], []
        for e in self.win.descendants(control_type='Text'):
            try:
                t = (e.window_text() or '').strip()
                r = e.rectangle()
                if not (400 < r.top < 445):
                    continue
                my = re.match(r'^(\d{4})年$', t)
                mm = re.match(r'^(\d{1,2})月$', t)
                if my:
                    years.append((int(my.group(1)), r.left))
                elif mm:
                    months.append((int(mm.group(1)), r.left))
            except Exception:
                pass
        panels = []
        for my, yx in years:
            # 找 x 最接近且在其右侧的月份控件
            cands = [(m, mx, abs(mx - yx)) for m, mx in months if mx > yx]
            if cands:
                mv, mx, _dist = min(cands, key=lambda t: t[2])
                panels.append((my, mv, mx))   # (年, 月, 该面板标题x)
        panels.sort(key=lambda p: p[2])
        return panels

    def _click_day(self, d):
        """在日历里点击指定日期：按目标月面板的 x 范围选格，避免点到相邻面板。"""
        import pywinauto
        panels = self._month_panels()   # [(year, month, x)]
        # 目标面板 x：优先与目标 (year,month) 精确匹配；否则选 x 最接近的面板
        target_x = None
        for y, m, x in panels:
            if y == d.year and m == d.month:
                target_x = x
                break
        if target_x is None and panels:
            # start/end 跨月时，end 可能落在右侧面板，取 x 最大者兜底
            target_x = max(p[2] for p in panels) if d.month >= max(p[1] for p in panels) \
                else min(p[2] for p in panels)

        cands = []
        for e in self.win.descendants(control_type='Text'):
            if (e.window_text() or '').strip() != str(d.day):
                continue
            r = e.rectangle()
            if r.top < 450:        # 排除页面正文/标题里的数字（日历日期格 top≥450）
                continue
            cands.append(e)
        if target_x is not None:
            # 日期格 x 相对面板标题 x 偏移约 +200（实测标题 947→格 1024~1076），
            # 用面板标题 x 排序把候选按 x 分配到面板：选 x 与目标面板最接近的格。
            # 双月视图左右面板日期格 x 相差约 116px，取按 x 排序后对应位置的格。
            cands.sort(key=lambda e: e.rectangle().left)
            if len(cands) >= 2 and panels:
                # 目标月是较大月→右面板→取 x 较大的候选；较小月→左面板
                tspan = d.year * 12 + d.month
                pspans = [(p[0] * 12 + p[1], p[2]) for p in panels]
                if tspan >= max(s for s, _ in pspans):
                    picked = cands[-1]
                elif tspan <= min(s for s, _ in pspans):
                    picked = cands[0]
                else:
                    picked = cands[0]
            else:
                picked = cands[0]
        else:
            picked = cands[0] if cands else None
        if picked is None:
            raise RuntimeError('日历中未找到日期 %s' % d)
        try:
            picked.click_input()
        except Exception:
            r = picked.rectangle()
            pywinauto.mouse.click(coords=((r.left + r.right) // 2,
                                          (r.top + r.bottom) // 2))
        time.sleep(0.4)

    def _record_timestamps(self):
        """读导出记录页每一行「开始生成时间」，返回按页面顺序的时间字符串列表。"""
        import re
        out = []
        for e in self.win.descendants(control_type='Text'):
            try:
                t = (e.window_text() or '').strip()
                if re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$', t):
                    out.append(t)
            except Exception:
                pass
        return out

    def _wait_download(self, before, timeout=420):
        """等「新」导出记录生成成功，点该行下载，再在 Office 预览点下载文件。

        【2026-12-22 修复】旧版只要看到列表里有'生成成功'就点第一条'下载'，
        即使新任务根本没生成，也会把 12-15 的旧报表反复下载当成功入库。
        【2026-12-23 加固】改为按「本次提交后的新记录行」判定状态并取该行下载按钮，
        避免新行还在「生成中」却因旧行「生成成功」而提前点错。
        """
        import re
        submitted = datetime.now()
        first_ts = self._record_timestamps()
        deadline = time.time() + timeout
        last_status = ''
        hit = None
        while time.time() < deadline:
            time.sleep(8)
            ts_now = self._record_timestamps()
            # 找本次提交后新增的记录时间（最新一条）
            newer = [t for t in ts_now
                     if datetime.strptime(t, '%Y-%m-%d %H:%M:%S') >= submitted - timedelta(seconds=15)]
            cur = '等待中'
            if newer and (not first_ts or newer[0] != first_ts[0]):
                # 以该时间戳所在行为锚（±25px 覆盖同一行不同基线），读本行状态与按钮
                ts_top = None
                for e in self.win.descendants(control_type='Text'):
                    if (e.window_text() or '').strip() == newer[0]:
                        ts_top = e.rectangle().top
                        break
                row = []
                if ts_top is not None:
                    for e in self.win.descendants(control_type='Text'):
                        try:
                            r = e.rectangle()
                            t = (e.window_text() or '').strip()
                            if t and abs(r.top - ts_top) <= 25:
                                row.append(t)
                        except Exception:
                            pass
                cur = ('生成成功' if '生成成功' in row else
                       ('生成中' if '生成中' in row else '等待中'))
                if cur == '生成成功':
                    hit = (ts_top, newer[0])
            if cur != last_status:
                log('导出任务状态：%s（新记录时间 %s）' % (
                    cur, newer[0] if newer else (ts_now[0] if ts_now else '无')))
                last_status = cur
            if hit:
                break
        else:
            raise RuntimeError('导出任务超时未完成（未见本次提交生成的新记录）')
        if not hit:
            raise RuntimeError('导出记录页未生成新报表（最新仍是 %s），平台未受理导出，禁止下载旧报表'
                               % (first_ts[0] if first_ts else '无'))

        # 仅点击新记录那一行的「下载」（导出记录页里「下载」是 Text 控件，非 Button）
        dl_rect = None
        for e in self.win.descendants(control_type='Text'):
            try:
                r = e.rectangle()
                if (e.window_text() or '').strip() == '下载' and abs(r.top - hit[0]) <= 25:
                    dl_rect = r
                    break
            except Exception:
                pass
        if dl_rect is None:
            for b in self.win.descendants(control_type='Button'):
                try:
                    r = b.rectangle()
                    if (b.window_text() or '').strip() == '下载' and abs(r.top - hit[0]) <= 25:
                        dl_rect = r
                        break
                except Exception:
                    pass
        if dl_rect is None:
            raise RuntimeError('新记录行未找到「下载」按钮')
        import pywinauto as _pw
        _pw.mouse.click(coords=((dl_rect.left + dl_rect.right) // 2,
                                (dl_rect.top + dl_rect.bottom) // 2))
        time.sleep(4)

        # Edge Office 预览：点「下载文件」才真正落盘
        for _ in range(12):
            btn = self._find('下载文件', exact=True, ct='Button')
            if btn:
                btn[0].click_input()
                log('Office 预览中点击「下载文件」')
                break
            time.sleep(2)

        deadline = time.time() + 90
        while time.time() < deadline:
            path = self._new_xlsx(before)
            if path and os.path.getsize(path) > 1000:
                log('导出文件已下载：%s' % os.path.basename(path))
                return path
            time.sleep(2)
        raise RuntimeError('导出文件未落盘')


def do_import(xlsx, days):
    rows = parse_reviews(xlsx, days)
    if not rows:
        log('没有符合条件的中差评记录')
        return 0
    sys.path.insert(0, SRC_DIR)
    from server.database import Database
    db = Database(load_db_path())
    n = db.apply_reviews('douyin', rows, days=days)
    log('写入 review_details：%d 条（抖音，近 %d 天中差评）' % (n, days))
    return n


def main():
    ensure_runtime_deps()
    ap = argparse.ArgumentParser(description='抖音差评内容抓取与入库')
    sub = ap.add_subparsers(dest='cmd')

    r = sub.add_parser('run', help='走浏览器导出并入库')
    r.add_argument('--days', type=int, default=14)
    r.add_argument('--file', help='直接用已下载文件（跳过浏览器）')
    r.add_argument('--dry-run', action='store_true', help='只解析不入库')

    im = sub.add_parser('import', help='仅解析已有 xlsx 入库')
    im.add_argument('--file', required=True)
    im.add_argument('--days', type=int, default=14)

    args = ap.parse_args()
    cmd = args.cmd or 'run'

    if cmd == 'import':
        do_import(args.file, args.days)
        return 0   # 修复：do_import 返回条数，直接 return 会被当退出码

    xlsx = getattr(args, 'file', None)
    if not xlsx:
        exporter = ReviewExporter(days=args.days)
        try:
            xlsx = exporter.run()
        finally:
            exporter._close_dedicated_tab(getattr(exporter, 'dedicated_tab', None))
    rows = parse_reviews(xlsx, args.days)
    log('解析到 %d 条近 %d 天中差评' % (len(rows), args.days))
    if getattr(args, 'dry_run', False):
        for x in rows[:10]:
            log('  [%s星] %s | %s | %s'
                % (x['star'], x['store_name'], x['review_time'], x['content'][:36]))
        return 0
    if not rows:
        log('没有符合条件的中差评记录')
        return 0
    sys.path.insert(0, SRC_DIR)
    from server.database import Database
    n = Database(load_db_path()).apply_reviews('douyin', rows, days=args.days)
    log('写入 review_details：%d 条' % n)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback
        tb = traceback.format_exc()
        print(tb, flush=True)
        try:
            p = _log_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'a', encoding='utf-8') as f:
                f.write('%s | FAILED 未捕获异常\n%s\n'
                        % (datetime.now().strftime('%H:%M:%S'), tb))
        except Exception:
            pass
        sys.exit(1)
