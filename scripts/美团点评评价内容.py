# -*- coding: utf-8 -*-
"""十尾鲜 BI · 美团/大众点评差评内容抓取（美团经营宝「顾客评价 → 评价下载」）

与《抖音评价内容.py》互补：抖音走「抖音来客导出评价 xlsx -> 解析入库」；
本脚本走美团经营宝「顾客评价 -> 评价下载」：
  保持平台(美团/点评两个都勾)、门店(全选82家)默认
  -> 日历选 T-7 ~ T-1（当天数据次日才完整）
  -> 查询 -> 下载数据 -> 下载列表等「下载成功」-> 点下载
  -> 解析 xlsx（精确星级分、平台列）-> 筛 1-3 星 -> 映射 store_id -> 入库

命令：
  python 美团点评评价内容.py run [--days 7] [--dry-run]     # 自动导出并入库
  python 美团点评评价内容.py import --file XLSX [--platform meituan|dianping] [--days 7]
"""
import argparse
import glob
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE) if os.path.isdir(os.path.join(BASE, 'src')) else \
    r'D:\十尾鲜BI\shixian-bi'
SRC_DIR = os.path.join(ROOT, 'src')
# 【2026-12-23 修复】旧外层壳 URL 现在默认落在「异常评价拦截」子页，找不到「评价下载」tab；
# 直链评价管理页可稳定出现「评价下载」按钮。
PORTAL_URL = 'https://ecom.meituan.com/emis/evaluation/poi'

MANUAL = {
    '城北万象城店': '52', '大运城店': '59', '上海方圆荟店': '68',
    '嘉定宝龙店': '79', '前湾印象城店': '78', '新街口大洋百货店': '4',
    '启东吾悦广场店': '36', '江桥万达店': '44', '温州平阳店': '47',
    '上海松江大橘邻里店': '43', '上海招商花园店': '31',
    '温州乐清天元广场店': '42', '上海华泾龙湖店': '51',
    '启东吕四店': '49', '海安中央广场店': '29',
    '无锡八佰伴中心店': '2', '昆山招商花园里店': '32',
    '科教城北广场店': '75', '万象天地店': '53', '浒关大润发店': '69',
    # 【2026-12-23 补】美团/点评导出带城市/区域前缀，与 BI 门店名不同；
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
    return os.path.join(BASE, 'logs', 'meituan_review.log')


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
    env = os.environ.get('BI_DB_PATH')
    if env:
        return os.path.normpath(os.path.expandvars(env))
    return os.path.join(SRC_DIR, 'data', 'monitor.db')


def norm_name(s):
    t = str(s or '')
    for w in ('十尾鲜自助小火锅', '十尾鲜', '自助小火锅'):
        t = t.replace(w, '')
    # 去掉套餐/团购尾巴（|、【、[ 之后），但保留门店名外的（）括号
    t = re.split(r'[|｜【\[]', t)[0]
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


# ---------------------------------------------------------------- xlsx 导入
def parse_star(v):
    m = re.search(r'(\d(?:\.\d)?)', str(v or ''))
    return float(m.group(1)) if m else None


def parse_xlsx(path, days=7, platform=None):
    """解析美团/点评「评价下载」导出的 xlsx（全门店，含精确星级分）。

    实测列（2026-12-08）：评价时间/评价ID/评价门店/平台/星级分/评价详情/
    用户昵称/最新回复内容/最新回复时间 等 30 列。platform=None 时按文件内
    「平台」列自动拆分（美团/点评），否则只保留指定平台。
    """
    import openpyxl
    import warnings
    warnings.filterwarnings('ignore')
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    header = [str(c.value or '').strip() for c in ws[1]]
    idx = {h: i for i, h in enumerate(header)}
    need = ['评价时间', '评价门店', '星级分', '评价详情']
    missing = [c for c in need if c not in idx]
    if missing:
        raise RuntimeError('导出文件缺少列：%s（实际表头：%s）' % (missing, header))

    import sqlite3
    con = sqlite3.connect(load_db_path())
    name_map = build_name_map(con)
    con.close()

    since = (date.today() - timedelta(days=days - 1)).isoformat()
    result, unmatched = {}, set()
    for values in ws.iter_rows(min_row=2, values_only=True):
        def g(col):
            i = idx.get(col)
            return values[i] if i is not None and i < len(values) else None

        plat = str(g('平台') or '').strip()
        plat = 'dianping' if plat == '点评' else ('meituan' if plat == '美团' else '')
        if not plat or (platform and plat != platform):
            continue
        star = parse_star(g('星级分'))
        if star is None or star > 3:
            continue
        rtime = str(g('评价时间') or '').strip().replace('/', '-')
        if rtime[:10] < since:
            continue
        store_name = str(g('评价门店') or '').strip()
        hit = match_store(store_name, name_map)
        if not hit:
            unmatched.add(store_name)
            continue
        rid = str(g('评价ID') or '').strip()
        row = {
            'store_id': hit[0], 'store_name': store_name,
            'review_id': rid or '%s_%s_%s' % (plat, rtime, str(g('用户昵称') or '')[:12]),
            'star': star, 'content': str(g('评价详情') or '').strip(),
            'nickname': str(g('用户昵称') or '').strip(), 'review_time': rtime,
            'reply_content': str(g('最新回复内容') or '').strip(),
            'reply_time': str(g('最新回复时间') or '').strip(),
            'images': '', 'source': '%s_export' % plat,
        }
        result.setdefault(plat, []).append(row)
    wb.close()
    if unmatched:
        log('警告：%d 个门店未匹配：%s'
            % (len(unmatched), ', '.join(sorted(unmatched)[:8])))
    return result


# ---------------------------------------------------------------- 导出自动化
DOWNLOAD_URL = ('https://ecom.meituan.com/meishi/?cate=6103'
                '#https://ecom.meituan.com/2564/meishi/evolution/download?noArrow=true')


class ReviewExporter:
    """借用已登录 Edge，走「评价下载」全门店导出流程，返回落盘 xlsx 路径。

    实测要点（2026-12-08）：
      - 平台「美团/点评」默认两个都勾，不要动；
      - 门店默认「已选择82家门店」全选，不要动；
      - 日期框是只读的，必须点日历选起止日（set_edit_text 不生效）；
      - 导出异步任务需到「下载列表」等「下载成功」后点该行「下载」。
    """

    def __init__(self, days=7, download_dir=None):
        from pywinauto import Desktop
        self.Desktop = Desktop
        self.days = days
        self.download_dir = download_dir or os.path.expanduser(r'~\Downloads')
        self.win = None

    def _edge(self):
        wins = [w for w in self.Desktop(backend='uia').windows()
                if 'Edge' in w.window_text()]
        if not wins:
            raise RuntimeError('未找到已打开的 Edge 窗口（需保持美团经营宝登录）')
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
                    # 【2026-12-23 修复】Edge 打开 Office 预览时，Excel 功能区也有
                    # TabItem（top≈171），必须只取浏览器标签栏（top≈8）的标签，
                    # 否则会把功能区当标签误点、误判新标签或误关 BI 看板。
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
        els[min(index, len(els) - 1)].click_input()
        time.sleep(0.8)

    def _dismiss_tips(self):
        """关掉「温馨提示：浏览器升级」弹窗（可能反复出现）。"""
        for _ in range(6):
            btn = self._find('我已知晓', exact=True, ct='Button')
            if not btn:
                break
            btn[0].click_input()
            time.sleep(0.5)

    def _goto(self, url):
        """Ctrl+L 粘贴 URL 导航（比 set_edit_text 稳定；空白/无标题标签也能生效）。"""
        self._edge()
        import ctypes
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
        data = (url + '\x00').encode('utf-16-le') + b'\x00\x00'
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
        self._focus()
        u.keybd_event(0x11, 0, 0, 0)
        u.keybd_event(0x4C, 0, 0, 0)
        u.keybd_event(0x4C, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.4)
        u.keybd_event(0x11, 0, 0, 0)
        u.keybd_event(0x56, 0, 0, 0)
        u.keybd_event(0x56, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.4)
        u.keybd_event(0x0D, 0, 0, 0)
        u.keybd_event(0x0D, 0, 2, 0)
        time.sleep(8)
        self.win = self._edge()
        self._dismiss_tips()

    def _month_panels(self):
        """日历双月面板：返回 [(year, month, left_x), ...] 按 x 排序。"""
        out = []
        for e in self.win.descendants():
            try:
                t = (e.window_text() or '').strip()
                m = re.match(r'^(\d{4})年\s*(\d{1,2})月$', t)
                if m:
                    out.append((int(m.group(1)), int(m.group(2)), e.rectangle().left))
            except Exception:
                pass
        return sorted(out, key=lambda x: x[2])

    def _click_day(self, d):
        """在日历面板中点击指定日期（按月份标题的 x 归属消歧）。"""
        panels = self._month_panels()
        target = next((p for p in panels if p[0] == d.year and p[1] == d.month), None)
        cands = []
        for e in self.win.descendants(control_type='Button'):
            if (e.window_text() or '').strip() != str(d.day):
                continue
            r = e.rectangle()
            if r.top < 300:      # 排除页面正文数字
                continue
            if target is None or abs(r.left - target[2]) < 260:
                cands.append(e)
        if not cands:
            raise RuntimeError('日历中未找到日期 %s（面板：%s）' % (d, panels))
        cands[0].click_input()
        time.sleep(0.5)

    def _pick_dates(self, start, end):
        """打开日历，选起止日（T-7 ~ T-1，当天数据次日才完整）。"""
        # 【2026-12-23 修复】页面改版后日期框从 (1100~1400, 200~300) 移到
        # (1037/1178, 167)，改为按 YYYY-MM-DD 内容识别，不再依赖固定坐标。
        import re
        edits = [e for e in self.win.descendants(control_type='Edit')
                 if re.match(r'^\d{4}-\d{2}-\d{2}$', (e.window_text() or '').strip())
                 and 80 < e.rectangle().top < 400]
        edits.sort(key=lambda e: e.rectangle().left)
        if len(edits) < 2:
            raise RuntimeError('未找到评价时间日期框')
        edits[0].click_input()          # 弹出日历
        time.sleep(1.2)
        # 目标月若不在面板，点上一月箭头翻页（最多 3 次）
        for _ in range(3):
            panels = self._month_panels()
            if any(y == start.year and m == start.month for y, m, _ in panels):
                break
            arrows = self._find('‹', exact=True) or self._find('上一月')
            if not arrows:
                break
            arrows[0].click_input()
            time.sleep(0.6)
        self._click_day(start)
        self._click_day(end)
        time.sleep(0.5)
        edits2 = [e for e in self.win.descendants(control_type='Edit')
                  if 1100 < e.rectangle().left < 1400
                  and 200 < e.rectangle().top < 300]
        got = [e.window_text() for e in edits2]
        log('评价时间已选：%s ~ %s（界面：%s）' % (start, end, got))

    def _new_xlsx(self, before):
        after = set(glob.glob(os.path.join(self.download_dir, '*.xlsx')))
        new = after - before
        return max(new, key=os.path.getmtime) if new else None

    def run(self):
        self._edge()
        self._focus()
        # 【2026-12-23 修复】Edge 标签过多时 --new-tab 常不激活，导致 Ctrl+L 把
        # 导航打到别的标签（如抖音导出记录页）。改为复用当前活动标签，但强制校验
        # 它不是 BI 看板标签；不新开标签也不会留下重复标签。
        cur_title = self._edge().window_text()
        if cur_title.startswith('十尾鲜门店数据BI监控系统'):
            raise RuntimeError('当前活动标签是 BI 看板，拒绝覆盖')
        self.dedicated_tab = None
        log('打开美团经营宝评价管理页（复用当前标签）')
        self._goto(PORTAL_URL)
        # 切到「评价下载」tab（页面加载有快有慢，轮询等待最多 30 秒）
        tab = None
        for _ in range(15):
            tab = self._find('评价下载', exact=True, ct='Button')
            if tab:
                break
            time.sleep(2)
        if not tab:
            raise RuntimeError('未找到「评价下载」tab（等待 30 秒仍未出现）')
        tab[0].click_input()
        time.sleep(2)
        self._dismiss_tips()
        # 平台默认两勾、门店默认全选，均不动；只设日期
        end = date.today() - timedelta(days=1)          # T+1 口径
        start = end - timedelta(days=self.days - 1)
        self._pick_dates(start, end)
        # 查询确认条数
        self._click('查询', exact=True, ct='Button')
        time.sleep(4)
        self._dismiss_tips()
        # 提交导出
        before = set(glob.glob(os.path.join(self.download_dir, '*.xlsx')))
        self._click('下载数据', exact=True)
        log('导出任务已提交，等待生成…')

        # 到下载列表：按 top 把同一行的 DataItem 聚起来，只认「文件名日期匹配 +
        # 状态=下载成功」的精确行，再从该行取「下载」按钮。
        # 【2026-12-15 修复】旧版用 abs(top-target_row)<45 容差匹配同一行，
        # 但同一日期范围常同时存在「下载中」和「下载成功」两行（实测 top 差 39px），
        # 导致误把「下载中」那行的灰色下载点了，xlsx 永远不落盘。改为按行精确归组。
        self._goto(DOWNLOAD_URL)
        label = start.strftime('%Y.%m.%d')
        target_start = start.strftime('%Y.%m.%d')
        target_end = end.strftime('%Y.%m.%d')
        min_end = (end - timedelta(days=2)).strftime('%Y.%m.%d')
        import re

        def rows_snapshot():
            cells = {}
            for e in self.win.descendants(control_type='DataItem'):
                try:
                    t = (e.window_text() or '').strip()
                    r = e.rectangle()
                    # 同一行的 top 完全相同（实测 315/354/393/432），8px 归组足够
                    cells.setdefault(round(r.top / 8), []).append((r.left, t, e))
                except Exception:
                    pass
            return cells

        def span_of(texts):
            for t in texts:
                mm = re.search(r'评价下载(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})', t)
                if mm:
                    return mm.group(1), mm.group(2)
            return None

        deadline = time.time() + 480
        fallback_at = time.time() + 120   # 2 分钟仍无新报表则复用覆盖窗口的旧成功报表
        hit = None
        while time.time() < deadline:
            cells = rows_snapshot()
            cands = []
            for row in cells.values():
                texts = [t for left, t, e in row]
                if '下载成功' not in texts:
                    continue
                span = span_of(texts)
                if span:
                    cands.append((span[0], span[1], row))
            # 优先精确匹配本次提交日期；其次按结束日期倒序选最新覆盖窗口的成功报表
            cands.sort(key=lambda x: (x[1], x[0]), reverse=True)
            exact = [c for c in cands if c[0] == target_start and c[1] == target_end]
            if exact:
                hit = exact[0][2]
                log('导出任务已生成且状态「下载成功」（%s ~ %s）' % (target_start, target_end))
                break
            if time.time() >= fallback_at:
                cover = [c for c in cands if c[0] <= target_end and c[1] >= min_end]
                if cover:
                    s, e2, hit = cover[0]
                    log('新导出卡在「下载中」，复用已成功报表 %s ~ %s（目标 %s ~ %s，可能缺少最近 1~2 天）'
                        % (s, e2, target_start, target_end))
                    break
            btn = self._find('刷新状态', exact=True, ct='Button')
            if btn:
                btn[0].click_input()
            time.sleep(8)
        if not hit:
            raise RuntimeError('导出任务超时未生成或未变为「下载成功」，且无可用历史成功报表')
        dl = [e for left, t, e in hit if t == '下载' and left > 1650]
        if not dl:
            raise RuntimeError('成功行未找到「下载」按钮')
        dl[0].click_input()
        log('已点击下载，等待 xlsx 落盘…')
        deadline = time.time() + 120
        while time.time() < deadline:
            path = self._new_xlsx(before)
            if path and os.path.getsize(path) > 1000:
                log('导出文件已下载：%s' % os.path.basename(path))
                self._close_dedicated_tab(self.dedicated_tab)
                return path
            time.sleep(3)
        raise RuntimeError('导出文件未落盘')


def do_import(xlsx, platform, days):
    grouped = parse_xlsx(xlsx, days, platform=platform)
    if not grouped:
        log('没有符合条件的中差评记录')
        return 0
    sys.path.insert(0, SRC_DIR)
    from server.database import Database
    db = Database(load_db_path())
    total = 0
    for plat, rows in grouped.items():
        n = db.apply_reviews(plat, rows, days=days)
        log('写入 review_details：%d 条（%s，近 %d 天中差评）' % (n, plat, days))
        total += n
    return total


def main():
    ensure_runtime_deps()
    ap = argparse.ArgumentParser(description='美团/点评差评内容抓取与入库')
    sub = ap.add_subparsers(dest='cmd')
    r = sub.add_parser('run', help='走浏览器读取评价列表并入库')
    r.add_argument('--days', type=int, default=14)
    r.add_argument('--dry-run', action='store_true')
    im = sub.add_parser('import', help='仅解析已有 xlsx 入库')
    im.add_argument('--file', required=True)
    im.add_argument('--platform', choices=('meituan', 'dianping'),
                    help='只导入指定平台；不填则按文件内「平台」列自动拆分')
    im.add_argument('--days', type=int, default=14)
    args = ap.parse_args()

    if args.cmd == 'import':
        do_import(args.file, getattr(args, 'platform', None), args.days)
        return 0   # 【2026-12-15 修复】do_import 返回条数，旧版直接 return 导致
                   # sys.exit(条数) 被计划任务判为失败（如写入82条→退出码82）

    days = getattr(args, 'days', 7)
    exporter = ReviewExporter(days=days)
    try:
        xlsx = exporter.run()
    finally:
        exporter._close_dedicated_tab(getattr(exporter, 'dedicated_tab', None))
    if getattr(args, 'dry_run', False):
        log('dry-run：导出文件 %s' % xlsx)
        return 0
    do_import(xlsx, None, days)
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
