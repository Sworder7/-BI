'''微信本地发送模块：把日报图片发送到【会话列表置顶第一项】。

实现方式（无需第三方微信库，纯 Win32 API + 截图验证）：
1. EnumWindows 按「标题+类名」定位微信主窗口（4.x 新版: Qt51514QWindowIcon，
   不暴露 UIA 控件树，故全面弃用 UIA）
2. 【2026-11-26 最新逻辑】目标群由用户手动置顶到会话列表第一位；
   脚本只点击置顶第一项（不搜索群名、不遍历其它会话、不校验群名）
3. 先清空输入框残留 → 文件放入剪贴板（CF_HDROP）→ 点输入框 → Ctrl+V
   → 点「发送」按钮 → 发送后再清空输入框
4. 【2026-12-21 用户要求】切换窗口全部改为物理点击：鼠标点击任务栏
   微信按钮激活窗口，不再调用 SetForegroundWindow 抢焦点；激活后立即点
   置顶会话发送，中间不做任何 API 切窗口试探
5. 每步截图差分验证：粘贴后输入区无变化会重试，发送后聊天区无变化会重试

安全红线（用户明确要求）：
- 本模块任何代码路径都不得关闭/重启微信进程；窗口不可用报错返回
- 切换窗口只物理点击任务栏微信按钮，且仅在确认非前台时点一次；
  不调用 SetForegroundWindow，不连点任务栏按钮（连点会最小化）
- 只发置顶第一项，绝不乱点其它会话

所有失败均返回 dict(ok=False, message=...) 并记录日志，绝不抛出异常中断调用方。
'''
from __future__ import annotations

import ctypes
import time
from pathlib import Path

from scraper.logging_setup import get_logger

log = get_logger('wechat')

# 微信主窗口标题候选（3.x/4.x 主窗口标题均为「微信」；Weixin 为 4.x 辅助窗）
_WINDOW_TITLES = ('微信', 'Weixin', 'WeChat')
_MAIN_CLASSES = ('mmui::MainWindow', 'WeChatMainWndForPC', 'Qt51514QWindowIcon')
_CLIP_FORMAT_CF_HDROP = 15
_GMEM_MOVEABLE = 0x0002

# 相对窗口左上角的基准坐标（按 796x648 默认窗口实测，2026-11-25）
_SEARCH_BOX = (165, 41)          # 左栏顶部搜索框中心
_INPUT_AREA = None               # 输入框点击点按窗口尺寸动态计算
_LOGIN_BTN = (148, 289)          # 登录确认窗「进入微信」按钮（窗口约 296x388）
_LOGIN_WIN_SIZE = (420, 460)     # 小于该尺寸视为登录确认窗

# 标题模板（各群标题截图二值化），用于防止发错群
# 本文件位于 src/server/，项目根目录需再上溯一级
_ROOT = Path(__file__).resolve().parent.parent.parent
_DATA_DIR = _ROOT / 'data'
_TITLE_TEMPLATE_PATH = _DATA_DIR / 'wechat_title_template.png'  # 默认：店长对接群
_TITLE_MATCH_MIN = 0.45          # 标题模板匹配阈值（命中文字像素占比）


def _template_for_group(group: str) -> Path:
    '''按目标群名选择标题模板：data/wechat_title_<群名>.png，
    没有专用模板时回落到默认（店长对接群）模板。'''
    custom = _DATA_DIR / f'wechat_title_{group}.png'
    return custom if custom.exists() else _TITLE_TEMPLATE_PATH


class _HwndWin:
    '''轻量窗口包装（替代 pywinauto UIA wrapper，只暴露 handle/set_focus）。'''

    def __init__(self, hwnd):
        self.handle = hwnd

    def set_focus(self):
        _force_foreground(self.handle)


def _u():
    return ctypes.windll.user32


def _rect(hwnd):
    import ctypes.wintypes as wt
    r = wt.RECT()
    _u().GetWindowRect(hwnd, ctypes.byref(r))
    return r


def _is_visible(hwnd) -> bool:
    return bool(_u().IsWindowVisible(hwnd))


# ---------------------------------------------------------------- 剪贴板
def _copy_file_to_clipboard(path: str) -> None:
    '''把单个文件以 CF_HDROP 格式放入剪贴板（可被微信 Ctrl+V 粘贴）。'''
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    # 64 位进程必须显式声明指针类型的原型，否则句柄被截断为 32 位导致锁定失败
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)

    class DROPFILES(ctypes.Structure):
        # 标准 DROPFILES 共 20 字节：pFiles(4)+POINT(2×LONG=8)+fNC(4)+fWide(4)。
        # pt 必须用 c_int32（LONG），用 c_int64 会触发 8 字节对齐使结构体变 24
        # 字节、fWide 错位，微信/DragQueryFile 将解析出 0 个文件导致粘贴无效。
        _fields_ = [('pFiles', ctypes.c_uint32), ('pt', ctypes.c_int32 * 2),
                    ('fNC', ctypes.c_uint32), ('fWide', ctypes.c_uint32)]

    assert ctypes.sizeof(DROPFILES) == 20, \
        f'DROPFILES 结构体大小异常：{ctypes.sizeof(DROPFILES)}（应为 20）'

    # 双空终止的 UTF-16 路径
    text = path + '\x00'
    payload = text.encode('utf-16-le') + b'\x00\x00'
    header_size = ctypes.sizeof(DROPFILES)
    total = header_size + len(payload)

    if not user32.OpenClipboard(0):
        raise OSError('剪贴板打开失败（可能被其他程序占用）')
    try:
        if not user32.EmptyClipboard():
            raise OSError('剪贴板清空失败')
        handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, total)
        if not handle:
            raise OSError('剪贴板内存分配失败')
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise OSError('剪贴板内存锁定失败')
        try:
            header = DROPFILES(pFiles=header_size, fWide=1)
            ctypes.memmove(ptr, ctypes.byref(header), header_size)
            ctypes.memmove(ptr + header_size, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(_CLIP_FORMAT_CF_HDROP, handle):
            # 失败时句柄仍归调用方，需释放防止泄漏
            kernel32.GlobalFree(handle)
            raise OSError('剪贴板写入文件数据失败')
    finally:
        user32.CloseClipboard()


def _copy_text_to_clipboard(text: str) -> None:
    '''把文本以 CF_UNICODETEXT 放入剪贴板（用于向微信搜索框粘贴群名）。
    2026-11-25 实测：新版微信搜索框对 SendInput UNICODE 直键入无响应
    （被输入法环境拦截），粘贴方式可靠。'''
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)

    payload = text.encode('utf-16-le') + b'\x00\x00'
    if not user32.OpenClipboard(0):
        raise OSError('剪贴板打开失败（可能被其他程序占用）')
    try:
        if not user32.EmptyClipboard():
            raise OSError('剪贴板清空失败')
        handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(payload))
        if not handle:
            raise OSError('剪贴板内存分配失败')
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise OSError('剪贴板内存锁定失败')
        try:
            ctypes.memmove(ptr, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):   # CF_UNICODETEXT
            kernel32.GlobalFree(handle)
            raise OSError('剪贴板写入文本失败')
    finally:
        user32.CloseClipboard()


# ---------------------------------------------------------------- 微信窗口
def _wechat_pids():
    '''进程快照枚举微信主进程 PID（Weixin.exe/WeChat.exe）。'''
    k = ctypes.windll.kernel32

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [('dwSize', ctypes.c_uint32), ('cntUsage', ctypes.c_uint32),
                    ('th32ProcessID', ctypes.c_uint32),
                    ('th32DefaultHeapID', ctypes.c_void_p),
                    ('th32ModuleID', ctypes.c_uint32),
                    ('cntThreads', ctypes.c_uint32),
                    ('th32ParentProcessID', ctypes.c_uint32),
                    ('pcPriClassBase', ctypes.c_long),
                    ('dwFlags', ctypes.c_uint32),
                    ('szExeFile', ctypes.c_char * 260)]

    snap = k.CreateToolhelp32Snapshot(2, 0)   # TH32CS_SNAPPROCESS
    pids = []
    if snap:
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if k.Process32First(snap, ctypes.byref(entry)):
            while True:
                name = entry.szExeFile.decode(errors='ignore').lower()
                if name in ('weixin.exe', 'wechat.exe'):
                    pids.append(entry.th32ProcessID)
                if not k.Process32Next(snap, ctypes.byref(entry)):
                    break
        k.CloseHandle(snap)
    return pids


def _find_main_hwnds():
    '''Win32 EnumWindows 按「标题+类名」找微信主窗口句柄（含隐藏窗口）。

    排除类名含 ToolSaveBits 的工具小窗（独立聊天弹窗等悬浮窗）；
    可见窗口优先，面积大者优先。'''
    u = _u()
    result = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)
    def cb(h, _l):
        cls = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(h, cls, 64)
        txt = ctypes.create_unicode_buffer(128)
        u.GetWindowTextW(h, txt, 128)
        cname = cls.value
        if txt.value in _WINDOW_TITLES and 'ToolSaveBits' not in cname and \
                (cname in _MAIN_CLASSES or cname.startswith('Qt')):
            r = _rect(h)
            area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
            result.append((not _is_visible(h), -area, h))
        return True

    u.EnumWindows(cb, 0)
    result.sort()
    return [h for _vis, _area, h in result]


def _connect_wechat():
    '''定位本机微信主窗口并返回轻量 wrapper。找不到抛 RuntimeError。
    2026-11-26：若主窗口被压成 160x28（新版微信白屏常见形态），
    先 SW_RESTORE 恢复再连接——全程不动微信进程。'''
    u = _u()
    # 【2026-12-11 修复】先把隐藏/最小化的主窗口恢复再连接：
    # 托盘 toggle 会把主窗口设为 IsWindowVisible=0，旧逻辑两个循环都要求可见，
    # 于是直接抛「未找到微信主窗口」。这里对有效尺寸的主窗口一律先 SW_RESTORE。
    hwnds = _find_main_hwnds()
    for hwnd in hwnds:
        r = _rect(hwnd)
        if r.right - r.left > 200 and (not _is_visible(hwnd) or u.IsIconic(hwnd)):
            # 【2026-12-21 实测修复】隐藏窗口(IsWindowVisible=0)用 SW_SHOW，
            # 最小化窗口(IsIconic=1)用 SW_RESTORE；SW_RESTORE 对隐藏窗口无效，
            # 会误判「未找到微信主窗口」。
            u.ShowWindow(hwnd, 5 if not _is_visible(hwnd) else 9)
            time.sleep(1.2)
    for hwnd in _find_main_hwnds():
        if _is_visible(hwnd) and not u.IsIconic(hwnd):
            r = _rect(hwnd)
            if r.right - r.left > 200:
                return _HwndWin(hwnd)
    # 压成小窗（白屏形态）：SW_RESTORE 后再试
    for hwnd in _find_main_hwnds():
        r = _rect(hwnd)
        if 0 < (r.right - r.left) < 500:
            u.ShowWindow(hwnd, 9)      # SW_RESTORE
            time.sleep(1.5)
            r = _rect(hwnd)
            if r.right - r.left > 200:
                return _HwndWin(hwnd)
    raise RuntimeError('未找到微信主窗口：请确认本机微信 PC 版已登录')


def _shot(hwnd):
    '''截取微信窗口画面。以前台屏幕抓取（ImageGrab）为主——2026-11-25 实测
    新版微信 4.x 的 PrintWindow 时好时坏（DWM 硬件渲染窗口经常返回空白）；
    屏幕抓取要求窗口在前台且未被遮挡，调用方须先 _force_foreground。
    返回 PIL RGB Image；截图空白时抛 OSError。'''
    from PIL import Image, ImageGrab
    u = _u()
    r = _rect(hwnd)
    width, height = r.right - r.left, r.bottom - r.top
    if r.left <= -30000 or width <= 0 or height <= 0:
        raise OSError(f'微信窗口矩形无效（可能已最小化）：'
                      f'({r.left},{r.top},{r.right},{r.bottom})')
    total = width * height

    def _is_blank(img):
        hist = img.convert('L').histogram()
        return max(hist) / total > 0.95   # 单一颜色占比 >95% 视为空白

    # 主力：屏幕抓取（窗口须在前台）
    if u.GetForegroundWindow() == hwnd:
        img = ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom)).convert('RGB')
        if not _is_blank(img):
            return img
    # 兜底 1：PrintWindow PW_RENDERFULLCONTENT
    g = ctypes.windll.gdi32
    hdc = u.GetWindowDC(hwnd)
    mem = g.CreateCompatibleDC(hdc)
    bmp = g.CreateCompatibleBitmap(hdc, width, height)
    g.SelectObject(mem, bmp)
    try:
        class BIH(ctypes.Structure):
            _fields_ = [('biSize', ctypes.c_uint32), ('biWidth', ctypes.c_int32),
                        ('biHeight', ctypes.c_int32), ('biPlanes', ctypes.c_uint16),
                        ('biBitCount', ctypes.c_uint16), ('biCompression', ctypes.c_uint32),
                        ('biSizeImage', ctypes.c_uint32), ('biXPelsPerMeter', ctypes.c_int32),
                        ('biYPelsPerMeter', ctypes.c_int32), ('biClrUsed', ctypes.c_uint32),
                        ('biClrImportant', ctypes.c_uint32)]
        bi = BIH(ctypes.sizeof(BIH), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(width * height * 4)
        for flag in (2, 1):
            u.PrintWindow(hwnd, mem, flag)
            if g.GetDIBits(mem, bmp, 0, height, buf, ctypes.byref(bi), 0):
                img = Image.frombuffer('RGBA', (width, height), buf.raw,
                                       'raw', 'BGRA', 0, 1).convert('RGB')
                if not _is_blank(img):
                    return img
        raise OSError('微信窗口截图为空白（渲染挂起或被安全软件遮挡）')
    finally:
        g.DeleteObject(bmp)
        g.DeleteDC(mem)


def _shot_resilient(hwnd, win=None):
    '''截图（带重试）：偶发空白时直接重截，绝不点托盘/切窗口。

    【2026-12-17 修复】旧版截图一空白就点右下角托盘微信图标两下"自愈"，
    但托盘图标是【显示/隐藏 toggle】——微信窗口本来就正常显示（用户实测画面
    正常、PrintWindow 能稳定截到图），双击托盘反而把窗口隐藏了，后续截图必然
    全部失败，最终报"托盘自愈后截图仍为空白"。这正是用户 12-12 反馈的
    "一切窗口就白屏"同一病根，只是残留在截图验证路径里。
    现在改为：只重试 _shot（它内部已有 屏幕抓取 + PrintWindow 多重兜底），
    不点托盘、不切前台、不重连窗口。

    【2026-12-23 修复】微信 4.x 在 DWM 硬件渲染下 PrintWindow 经常返回空白，
    且其它窗口（如 WorkBuddy）覆盖屏幕时 ImageGrab 也会抓到遮挡画面。旧版
    4 次全失败就抛异常、把整单发送判失败（12:31 定时发送就是这样废掉的）。
    改为返回 None 让调用方降级到「严格前台连续性校验」，既不因截图不可用
    漏发，也不放宽前台校验、绝不误发到其它窗口。'''
    last_exc = None
    for i in range(4):
        try:
            return _shot(hwnd)
        except Exception as exc:
            last_exc = exc
            log.info('截图空白（%s），直接重截(%d/4)，不切窗口…', exc, i + 1)
            time.sleep(1.0)
    log.warning('截图连续 4 次不可用（%s），降级为前台连续性校验', last_exc)
    return None


def _shot_bw(hwnd):
    '''截图并二值化（深色文字 → 白色前景），用于模板匹配。'''
    return _shot(hwnd).convert('L').point(lambda p: 255 if p < 140 else 0)


def _window_healthy(win, require_fg: bool = False) -> bool:
    '''窗口可见、非最小化、PrintWindow 截图有实际内容（替代旧版 UIA 树
    检查——微信 4.x 新版不暴露 UIA 控件树，旧检查会误判不健康）。
    require_fg=True 时额外要求前台归属微信。
    【快速通道】刚点过托盘恢复时只做轻量校验（可见+非最小化），
    不做截图校验（避免白屏误判），但不能对隐藏窗口假装健康。'''
    hwnd = getattr(win, 'handle', win)
    u = _u()
    if _just_recovered():
        return bool(u.IsWindow(hwnd) and _is_visible(hwnd) and not u.IsIconic(hwnd))
    if not u.IsWindow(hwnd):
        return False
    if not _is_visible(hwnd) or u.IsIconic(hwnd):
        return False
    r = _rect(hwnd)
    if r.left <= -30000:
        return False
    if require_fg and u.GetForegroundWindow() != hwnd:
        return False
    try:
        _shot(hwnd)
        return True
    except Exception:
        return False


def _taskbar_wechat_point():
    '''定位任务栏上的微信应用按钮（不是右下角托盘图标），返回中心坐标。

    【2026-12-23 实测修复】微信主窗口隐藏时，任务栏应用区没有
    「微信 - N 个运行窗口」按钮，只有托盘区一个名为「微信」的图标
    （x≈1676~1700）；旧逻辑要求 '运行窗口' in name，导致定位返回 None，
    物理点击激活彻底失效、报「微信不在前台」。改为只认任务栏应用区
    (left < 1600) 的名称以「微信」开头的按钮，避开托盘 toggle。'''
    try:
        from pywinauto import Desktop
        u = _u()
        tray = u.FindWindowW('Shell_TrayWnd', None)
        if not tray:
            return None
        w = Desktop(backend='uia').window(handle=tray)
        for d in w.descendants(control_type='Button'):
            name = (d.element_info.name or '').strip()
            r = d.element_info.rectangle
            if r.left >= 1600:      # 排除系统托盘区（含托盘微信图标）
                continue
            if name.startswith('微信'):
                return ((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    except Exception as exc:
        log.info('任务栏微信按钮定位失败：%s', exc)
    return None


def _physical_click(x: int, y: int) -> None:
    '''真实鼠标单击（物理点击），不走任何窗口置前 API。'''
    u = _u()
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.2)
    u.mouse_event(2, 0, 0, 0, 0)   # LEFTDOWN
    u.mouse_event(4, 0, 0, 0, 0)   # LEFTUP


def _foreground_stable(hwnd, checks: int = 2, gap: float = 0.4) -> bool:
    '''连续确认微信保持前台，避免 WorkBuddy 等窗口瞬时抢回焦点。'''
    u = _u()
    for _ in range(checks):
        if u.GetForegroundWindow() != hwnd:
            return False
        time.sleep(gap)
    return u.GetForegroundWindow() == hwnd


def _force_foreground(hwnd) -> bool:
    '''把微信窗口切到前台：只做物理点击，绝不调用 SetForegroundWindow。

    【2026-12-21 用户要求】所有切窗口动作改为物理点击：
    1) 已是前台直接返回成功；
    2) 否则点任务栏「微信 - N 个运行窗口」一次（非前台时单击只会激活，
       不会最小化；最小化时会自动恢复）；
    3) 任务栏按钮找不到且窗口可见时，点标题栏左侧安全区兜底。
    失败如实返回 False，不再反复抢焦点。

    【2026-12-23 加固】WorkBuddy 等窗口可能在物理点击后短暂抢回前台。
    激活成功需通过 _foreground_stable 连续确认；若被抢回，最多再物理点击
    任务栏 2 轮（每轮点击前都确认微信不在前台，避免连点最小化）。'''
    u = _u()
    if not u.IsWindow(hwnd):
        return False
    if u.GetForegroundWindow() == hwnd and _foreground_stable(hwnd):
        return True
    # 隐藏窗口不会在任务栏生成应用按钮，先 SW_SHOW 显示（只恢复显示状态，不抢焦点）
    if not _is_visible(hwnd):
        u.ShowWindow(hwnd, 5)           # SW_SHOW
        time.sleep(1.0)
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)           # SW_RESTORE
        time.sleep(0.8)
    pt = _taskbar_wechat_point()
    for _round in range(3):
        if u.GetForegroundWindow() == hwnd:
            if _foreground_stable(hwnd):
                return True
            continue
        if pt:
            _physical_click(*pt)
        elif _is_visible(hwnd) and not u.IsIconic(hwnd):
            r = _rect(hwnd)
            x = r.left + min(200, max(60, (r.right - r.left) // 3))
            y = r.top + 24
            if not _point_on_wechat(None, x, y):
                return False
            _physical_click(x, y)
        else:
            return False
        for _ in range(8):
            time.sleep(0.4)
            if u.GetForegroundWindow() == hwnd and _foreground_stable(hwnd):
                return True
        time.sleep(0.8)
    return False


# 屏幕右下角托盘区微信图标（1920x1080 实测，2026-11-26 用户口述）
# 托盘从左到右：微信(1663) / 安全软件(1700) / 显示器 / 音量 / 输入法…
# 【2026-12-21 实测修正】托盘布局变化：微信图标实际在 x≈1688，旧值 1663
# 已偏到「通知 V 形」按钮上，导致白屏自愈点击无效。双击 1688,1060 实测
# 可把白屏微信恢复（空白占比 0.973→0.733）。
_TRAY_WECHAT_ICON = (1688, 1060)

# 【托盘恢复快速通道】2026-11-26 修订：
# - 托盘图标是显示/隐藏 toggle，必须用【快速双击】(间隔0.1s，系统合并为一次
#   双击操作)才能恢复；旧的 0.6s 两次独立单击=两次 toggle，会把窗口切回隐藏，
#   导致「点击置顶落点不在微信窗口内」发送失败。
# - 快速通道只用于跳过「切窗口」（避免再白屏），但窗口可见/前台仍须校验：
#   双击恢复后窗口应已显示在前台，若没有则说明恢复失败，不能假装在前台去点击。
_TRAY_RECOVER_AT = 0.0
_TRAY_RECOVER_WINDOW = 20.0        # 秒：覆盖恢复→点击→粘贴→发送→校验的完整链路


def _just_recovered() -> bool:
    '''是否刚点过托盘图标完成白屏恢复（快速通道窗口期内）。'''
    return (time.monotonic() - _TRAY_RECOVER_AT) < _TRAY_RECOVER_WINDOW


def _clear_tray_recovery() -> None:
    '''发送结束后清除快速通道标记，避免污染下一次发送。'''
    global _TRAY_RECOVER_AT
    _TRAY_RECOVER_AT = 0.0


def _click_tray_wechat() -> None:
    '''【快速双击】屏幕右下角托盘微信图标（一次双击操作，间隔 0.1s）。
    只点托盘图标，不碰微信进程，也不点任务栏应用图标。
    2026-11-26 修订：旧版 0.6s 间隔的两次单击会被识别为两次 toggle，
    把窗口切回隐藏——这是「点图标把微信关了/落点失败」的根因。'''
    global _TRAY_RECOVER_AT
    u = _u()
    u.SetCursorPos(*_TRAY_WECHAT_ICON)
    time.sleep(0.2)
    u.mouse_event(2, 0, 0, 0, 0)   # LEFTDOWN
    u.mouse_event(4, 0, 0, 0, 0)   # LEFTUP
    time.sleep(0.1)                # 双击间隔 <0.5s，系统合并为一次双击
    u.mouse_event(2, 0, 0, 0, 0)   # LEFTDOWN
    u.mouse_event(4, 0, 0, 0, 0)   # LEFTUP
    time.sleep(1.5)                # 等微信渲染恢复
    _TRAY_RECOVER_AT = time.monotonic()
    log.info('已快速双击托盘微信图标，进入快速通道：后续跳过切窗口动作')


def _heal_blank_screen(hwnd) -> bool:
    '''检测并自愈微信白屏（2026-12-21 用户要求把白屏处置流程固化进脚本）。

    流程与给用户的口诀一致：先确认是真白屏 → 快速双击托盘 → 验证恢复。

    安全约束（务必保留，历史教训）：
    - 托盘图标是【显示/隐藏 toggle】。对隐藏/最小化窗口双击会「显示→隐藏」
      来回切，反而把窗口弄丢；所以仅在窗口【可见+非最小化+前台+尺寸正常】
      时才考虑自愈，其余情况一律跳过（显示恢复交给 _restore_and_focus）。
    - 绝不在截图偶发空白时点托盘（旧版 _shot_resilient 一空白就点托盘，把
      正常窗口隐藏，是恶性白屏元凶）。这里用【连续 3 帧空白率>0.90】确认
      真白屏，且恢复后复查；只点一次，不反复 toggle。
    - 本函数只在发送流程开始时调用一次，不放进 _shot_resilient。

    返回 True=画面正常（本来就好或已恢复）；False=仍白屏但已停止尝试。'''
    u = _u()
    if not u.IsWindow(hwnd):
        return False
    # 前提校验：隐藏/最小化/尺寸异常/不在前台 → 都不点托盘
    if not _is_visible(hwnd) or u.IsIconic(hwnd):
        log.info('白屏自愈跳过：窗口隐藏或最小化（交给显示恢复）')
        return True
    r = _rect(hwnd)
    if r.right - r.left < 200 or r.bottom - r.top < 200:
        log.info('白屏自愈跳过：窗口尺寸异常（%dx%d）',
                 r.right - r.left, r.bottom - r.top)
        return False
    if u.GetForegroundWindow() != hwnd:
        log.info('白屏自愈跳过：微信不在前台（不点托盘，避免误伤）')
        return True

    from PIL import ImageGrab
    def blank_ratio():
        try:
            img = ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom)).convert('L')
            return max(img.histogram()) / (img.size[0] * img.size[1])
        except Exception:
            return 0.0

    ratios = []
    for _ in range(3):
        ratios.append(blank_ratio())
        time.sleep(0.4)
    peak = max(ratios)
    if peak < 0.90:
        log.info('白屏自愈：画面正常（空白率最高 %.2f），无需处理', peak)
        return True

    # 确认真白屏 → 快速双击托盘恢复
    log.warning('检测到微信白屏（空白率 %.2f），快速双击托盘图标自愈', peak)
    _click_tray_wechat()
    time.sleep(1.0)
    # 托盘双击是 toggle，复查窗口是否仍可见、尺寸正常，再决定是否重截
    if (not u.IsWindow(hwnd) or not _is_visible(hwnd) or u.IsIconic(hwnd)
            or u.GetForegroundWindow() != hwnd):
        log.warning('白屏自愈：托盘双击后窗口状态异常，停止尝试以免反复 toggle')
        return False
    after = blank_ratio()
    if after < 0.90:
        log.info('白屏自愈成功（空白率 %.2f → %.2f）', peak, after)
        return True
    log.warning('白屏自愈后仍空白（%.2f），不重复点托盘以免 toggle 来回切', after)
    return False


def _restore_and_focus(win) -> bool:
    '''把微信恢复到可交互状态：最小化/隐藏就 SW_RESTORE 一次，再物理点击激活一次。

    【2026-12-12 按用户要求简化】用户实测「打开微信窗口本来就是正常的，
    一旦切窗口立刻白屏」。旧版会做截图健康检查、点右下角托盘 toggle、反复
    重连窗口，这些自愈动作非空即白。现在只保留必要的显示恢复与一次物理点击激活，
    其余"自愈式"切窗口试探全部去掉。绝不关闭/重启微信进程。'''
    hwnd = getattr(win, 'handle', win)
    u = _u()
    if not u.IsWindow(hwnd):
        return False
    if not _is_visible(hwnd):
        # 【2026-12-21 实测修复】隐藏窗口（IsWindowVisible=False 且未最小化）
        # 必须用 SW_SHOW；SW_RESTORE 对隐藏窗口无效，会导致任务栏程序按钮消失、
        # 只剩托盘图标，物理点击切窗口全部失效。这是本次发送失败的根因。
        log.info('微信窗口隐藏，SW_SHOW 显示后直接使用')
        u.ShowWindow(hwnd, 5)           # SW_SHOW
        time.sleep(1.2)
    elif u.IsIconic(hwnd):
        log.info('微信窗口最小化，SW_RESTORE 恢复后直接使用')
        u.ShowWindow(hwnd, 9)           # SW_RESTORE
        time.sleep(1.2)
    return _force_foreground(hwnd)


# ---------------------------------------------------------------- 键鼠输入
def _point_on_wechat(win, x: int, y: int) -> bool:
    '''校验屏幕坐标 (x, y) 的落点根窗口属于微信进程（WindowFromPoint
    返回最深子窗口，取 GA_ROOT 后按进程归属判断——搜索浮层是独立弹窗
    Qt51514QWindowToolSaveBits，只按主窗句柄比较会误拦）。'''
    import ctypes.wintypes as wt
    u = _u()
    pt = wt.POINT(int(x), int(y))
    hwnd = u.WindowFromPoint(pt)
    if not hwnd:
        return False
    root = u.GetAncestor(hwnd, 2)    # GA_ROOT = 2
    pid = wt.DWORD()
    u.GetWindowThreadProcessId(root or hwnd, ctypes.byref(pid))
    return pid.value in _wechat_pids()


def _click_at(win, x: int, y: int) -> bool:
    '''前台校验通过后，在 (x, y) 做一次真实鼠标点击。返回落点是否属于微信。'''
    u = _u()
    if u.GetForegroundWindow() != win.handle and not _force_foreground(win.handle):
        return False
    if not _point_on_wechat(win, x, y):
        return False
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.25)
    u.mouse_event(2, 0, 0, 0, 0)   # LEFTDOWN
    u.mouse_event(4, 0, 0, 0, 0)   # LEFTUP
    time.sleep(1.0)
    return True


def _click_rel(win, rx, ry):
    '''按窗口相对坐标点击。返回是否成功。'''
    hwnd = getattr(win, 'handle', win)
    r = _rect(hwnd)
    return _click_at(win, r.left + rx, r.top + ry)


_KEYBDINPUT_UP_FLAG = 0x0002
_KEYBDINPUT_UNICODE = 0x0004


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', ctypes.c_ushort), ('wScan', ctypes.c_ushort),
                ('dwFlags', ctypes.c_uint), ('time', ctypes.c_uint),
                ('dwExtraInfo', ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [('ki', _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint), ('u', _INPUTUNION)]


def _send_key_inputs(inputs):
    u = _u()
    arr = (_INPUT * len(inputs))(*inputs)
    u.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))


def _type_unicode(text: str) -> None:
    '''用 SendInput KEYEVENTF_UNICODE 键入任意文本（含中文）。'''
    seq = []
    for ch in text:
        code = ord(ch)
        seq.append(_INPUT(1, _INPUTUNION(_KEYBDINPUT(0, code, _KEYBDINPUT_UNICODE, 0, 0))))
        seq.append(_INPUT(1, _INPUTUNION(_KEYBDINPUT(0, code,
                   _KEYBDINPUT_UNICODE | _KEYBDINPUT_UP_FLAG, 0, 0))))
    if seq:
        _send_key_inputs(seq)


def _tap_vk(vk: int, pause: float = 0.15) -> None:
    '''普通虚拟键按下抬起（Ctrl 组合由调用方处理）。'''
    u = _u()
    u.keybd_event(vk, 0, 0, 0)
    time.sleep(0.05)
    u.keybd_event(vk, 0, _KEYBDINPUT_UP_FLAG, 0)
    time.sleep(pause)


def _ctrl_v() -> None:
    u = _u()
    u.keybd_event(0x11, 0, 0, 0)          # Ctrl down
    _tap_vk(0x56, pause=0.1)              # V
    u.keybd_event(0x11, 0, _KEYBDINPUT_UP_FLAG, 0)   # Ctrl up
    time.sleep(0.3)


# ---------------------------------------------------------------- 截图验证
def _diff_ratio(before, after) -> float:
    '''两张截图的像素差异比例（0~1）。'''
    if before.size != after.size:
        return 1.0
    import itertools
    b, a = before.tobytes(), after.tobytes()
    diff = sum(1 for x, y in itertools.islice(
        zip(b, a), 0, None, 7) if abs(x - y) > 12)
    total = len(b) // 7
    return diff / max(total, 1)


def _load_title_template(path: Path | None = None):
    '''加载群标题二值化模板；缺失返回 None。'''
    path = path or _TITLE_TEMPLATE_PATH
    if not path.exists():
        return None
    from PIL import Image
    return Image.open(path).convert('L')


def _match_template(region_bw, tmpl_bw, coarse_step: int = 2) -> float:
    '''在二值化区域图中滑动匹配模板，返回最高命中分
    （模板文字像素被区域文字像素覆盖的比例，0~1）。纯 PIL 实现。'''
    rw, rh = region_bw.size
    tw, th = tmpl_bw.size
    if rw < tw or rh < th:
        return 0.0
    tpx = tmpl_bw.load()
    rpx = region_bw.load()
    t_total = sum(1 for ty in range(th) for tx in range(tw) if tpx[tx, ty])
    if t_total == 0:
        return 0.0
    best = 0.0
    # 粗搜索（步长 2，模板与区域均抽样）→ 精修
    best_pos = (0, 0)
    for y in range(0, rh - th + 1, coarse_step):
        for x in range(0, rw - tw + 1, coarse_step):
            hit = 0
            for ty in range(0, th, coarse_step):
                for tx in range(0, tw, coarse_step):
                    if tpx[tx, ty] and rpx[x + tx, y + ty]:
                        hit += 1
            t_sample = sum(1 for ty in range(0, th, coarse_step)
                           for tx in range(0, tw, coarse_step) if tpx[tx, ty])
            if t_sample and hit / t_sample > best:
                best = hit / t_sample
                best_pos = (x, y)
    # 精修：粗命中邻域内逐像素
    bx, by = best_pos
    for y in range(max(0, by - 2), min(rh - th, by + 3)):
        for x in range(max(0, bx - 2), min(rw - tw, bx + 3)):
            hit = sum(1 for ty in range(th) for tx in range(tw)
                      if tpx[tx, ty] and rpx[x + tx, y + ty])
            if hit / t_total > best:
                best = hit / t_total
    return best


def _title_matches(hwnd, group: str) -> bool:
    '''截图标题区做模板匹配，确认当前会话就是目标群（防发错群的最后闸门）。'''
    tmpl_path = _template_for_group(group)
    tmpl = _load_title_template(tmpl_path)
    if tmpl is None:
        log.warning('缺少标题模板 %s，跳过标题校验（有发错群风险）',
                    tmpl_path.name)
        return True
    try:
        img = _shot_bw(hwnd)
    except Exception as exc:
        # 点击会话后偶发白屏（新版微信 4.x 渲染问题）：点托盘图标两下自愈后重截
        log.info('标题校验截图空白（%s），点右下角托盘微信图标自愈后重试…', exc)
        _click_tray_wechat()
        time.sleep(2.0)      # 恢复后不切窗口，直接重截
        try:
            img = _shot_bw(hwnd)
        except Exception as exc2:
            log.warning('托盘自愈后标题校验截图仍失败：%s', exc2)
            return False
    r = _rect(hwnd)
    w, h = r.right - r.left, r.bottom - r.top
    # 标题在左栏右侧聊天区顶部（左栏宽约 300px）
    region = img.crop((300, 15, min(w - 80, 980), 70))
    score = _match_template(region, tmpl)
    log.info('标题模板匹配得分 %.3f（阈值 %.2f，群「%s」）', score,
             _TITLE_MATCH_MIN, group)
    return score >= _TITLE_MATCH_MIN


# ---------------------------------------------------------------- 会话导航
# 置顶会话第一项点击位置（相对窗口 796x648 基准）
# 2026-11-26 用户要求：目标群由用户置顶，脚本【只点列表第一项】发送，
# 绝不遍历其它会话、绝不搜索群名。标题不匹配就立即中止，不错发、不乱点。
_PINNED_CHAT_X = 195
_PINNED_CHAT_Y = 97


def _enter_chat(win, group: str) -> tuple[bool, str]:
    '''进入置顶会话：直接点击左侧会话列表第一项，不做健康检查/切窗口试探。
    【2026-12-12 用户要求】打开微信窗口后直接选置顶群发送即可，去掉所有会
    引发白屏的切窗口、按 ESC、托盘自愈动作。目标群由用户手动置顶到第一位。'''
    hwnd = getattr(win, 'handle', win)
    if _u().GetForegroundWindow() != hwnd and not _force_foreground(hwnd):
        return False, '微信不在前台，已取消本次尝试'
    if not _click_rel(win, _PINNED_CHAT_X, _PINNED_CHAT_Y):
        return False, '点击置顶会话第一项失败（落点不在微信窗口内）'
    time.sleep(1.2)
    log.info('已点开置顶会话第一项，准备发送（配置目标群「%s」仅作记录）',
             group)
    return True, ''


# ---------------------------------------------------------------- 发送后收尾
def _minimize_wechat() -> None:
    '''日报发送成功后把微信主窗口最小化（SW_MINIMIZE=6）。
    只操作窗口显示状态，绝不关闭/重启微信进程。'''
    try:
        u = _u()
        for hwnd in _find_main_hwnds():
            if _is_visible(hwnd) and not u.IsIconic(hwnd):
                r = _rect(hwnd)
                if r.right - r.left > 200:      # 跳过 160x28 的异常收缩小窗
                    u.ShowWindow(hwnd, 6)       # SW_MINIMIZE
                    log.info('微信窗口已最小化（发送后收尾）')
                    return
    except Exception as exc:
        log.warning('微信最小化失败（不影响发送结果）：%s', exc)


# 【2026-12-12 已移除 _dismiss_browser_alert】：该函数会把 Edge 浏览器看板
# 置前去点 alert 确认框，导致微信窗口被切走后渲染挂起白屏。看板结果提示已改为
# 页面内自动消失的轻提示，不再弹系统 alert，脚本也绝不置前任何浏览器窗口。


def _post_send_cleanup() -> None:
    '''发送成功后的收尾：只清标记 + 最小化微信。

    【2026-12-12 按用户要求删除"切服务"动作】旧版会把 Edge 浏览器（BI 看板
    服务）置前去点掉页面上的 alert 确认框——这正是用户说的「切一下服务立刻
    白屏」：Edge 抢到前台后微信 4.x 渲染挂起。看板结果提示已改为页面内自动
    消失的轻提示，不再弹系统 alert，脚本也绝不再置前任何浏览器窗口。'''
    _clear_tray_recovery()   # 清除快速通道标记，避免污染下一次发送
    _minimize_wechat()


# ---------------------------------------------------------------- 对外接口
def send_file_to_chat(group_name: str, file_path: str) -> dict:
    '''把文件发送到会话列表【置顶第一项】（2026-11-26 最新逻辑）。

    group_name 仅用于日志和状态记录，实际发送目标由用户置顶决定：
    脚本只点列表第一项，不搜索群名、不校验群名、不遍历其它会话。

    返回 {'ok': bool, 'message': str}，永不抛异常。
    全程不关闭/重启微信进程；切窗口只物理点击任务栏微信按钮；
    粘贴前清空输入框，发送后聊天区差分验证。'''
    file_path = str(Path(file_path).resolve())
    if not Path(file_path).exists():
        return {'ok': False, 'message': f'文件不存在：{file_path}'}
    if not group_name or not group_name.strip():
        return {'ok': False, 'message': '群名称为空，请先在配置 [report] wechat_group 中填写'}

    group = group_name.strip()

    try:
        win = _connect_wechat()
    except Exception as exc:
        log.warning('微信发送失败：%s', exc)
        return {'ok': False, 'message': str(exc)}

    hwnd = win.handle
    try:
        if not _restore_and_focus(win):
            message = ('微信窗口无法恢复到前台（被其他窗口持续覆盖或最小化），'
                       '已取消发送以防误发')
            log.warning('%s：群「%s」', message, group)
            return {'ok': False, 'message': message}

        # 【2026-12-21 白屏自愈】发送前先检测并修复白屏（快速双击托盘）。
        # 自愈可能改变窗口状态，之后重新确认前台；拉不回则放弃发送。
        try:
            _heal_blank_screen(hwnd)
        except Exception as exc:
            log.warning('白屏自愈异常（不影响后续流程）：%s', exc)
        if not _force_foreground(hwnd):
            message = '白屏自愈后微信无法回到前台，已取消发送以防误发'
            log.warning('%s：群「%s」', message, group)
            return {'ok': False, 'message': message}

        last_error = ''
        for attempt in range(1, 3):  # 最多尝试 2 次
            # 【2026-12-12】去掉循环内的截图健康检查：它要求窗口前台且偶发
            # 误判白屏，进而触发不必要的窗口切换。窗口已在循环前恢复并置前，
            # 这里直接进入置顶会话即可。
            ok, err = _enter_chat(win, group)
            if not ok:
                last_error = err
                log.warning('%s：群「%s」', err, group)
                break      # 标题验证不过或导航失败，重试同样路径无意义

            time.sleep(0.5)
            if not _force_foreground(hwnd):
                last_error = '发送前微信丢失前台，已取消本次尝试'
                log.warning('%s：群「%s」', last_error, group)
                continue

            r = _rect(hwnd)
            w, h = r.right - r.left, r.bottom - r.top
            ix = 300 + (w - 300) // 2
            iy = h - 110

            # 关键：先清空输入框残留内容（2026-11-26 实测残留文字会被
            # 误当作图片预览变化，最终发出文本而不是日报图）
            if not _click_at(win, r.left + ix, r.top + iy):
                last_error = '点击聊天输入框失败（落点不在微信窗口内）'
                log.warning('%s：群「%s」', last_error, group)
                continue
            u = _u()
            u.keybd_event(0x11, 0, 0, 0)         # Ctrl+A 全选输入区
            u.keybd_event(0x41, 0, 0, 0)
            u.keybd_event(0x41, 0, 2, 0)
            u.keybd_event(0x11, 0, 2, 0)
            time.sleep(0.2)
            u.keybd_event(0x08, 0, 0, 0)         # Delete 清空
            u.keybd_event(0x08, 0, 2, 0)
            time.sleep(0.4)

            # 清空后的基线截图（聊天区 + 输入区）；截图不可用时降级 None
            base = _shot_resilient(hwnd, win)
            if base is None:
                # 截图 4 次全失败通常是真白屏（12:31 定时任务即此情形）：
                # 按固化流程只点一次托盘自愈，再重取；仍失败才走前台降级。
                try:
                    if _heal_blank_screen(hwnd) and _force_foreground(hwnd):
                        base = _shot_resilient(hwnd, win)
                except Exception as exc:
                    log.warning('截图失败后的白屏自愈异常：%s', exc)
            chat_before = base.crop((300, 60, w - 10, h - 150)) if base else None
            input_before = base.crop((310, h - 160, w - 80, h - 45)) if base else None

            # 粘贴图片到输入框
            _copy_file_to_clipboard(file_path)
            time.sleep(0.3)
            _ctrl_v()
            time.sleep(2.5)

            # 验证输入区出现图片预览；截图不可用时不整单报废，改查前台稳定
            cur = _shot_resilient(hwnd, win)
            input_after = cur.crop((310, h - 160, w - 80, h - 45)) if cur else None
            if input_before is not None and input_after is not None:
                if _diff_ratio(input_before, input_after) < 0.01:
                    last_error = '粘贴后输入区无变化（图片可能未进入输入框）'
                    log.warning('%s：群「%s」', last_error, group)
                    _tap_vk(0x1B, pause=0.2)
                    continue
            elif not _foreground_stable(hwnd, checks=2, gap=0.3):
                last_error = '粘贴后微信丢失前台，无法确认图片进入输入框'
                log.warning('%s：群「%s」', last_error, group)
                _tap_vk(0x1B, pause=0.2)
                continue

            # 【2026-12-21 实测修复】优先用 Enter 发送（微信默认 Enter 发送、
            # Ctrl+Enter 换行）。旧版点击右下角「发送(S)」按钮 (r.left+w-68,
            # r.top+h-40)，但搜狗输入法工具栏常悬浮在窗口右下角遮挡该落点，
            # WindowFromPoint 命中输入法进程(pid≠微信)导致 _point_on_wechat
            # 校验失败、误报"落点不在微信窗口内"。Enter 发送彻底绕开遮挡。
            # 【关键加固 2026-12-21】Enter 前必须确认微信仍在前台。实测
            # WorkBuddy/浏览器抢前台时 _force_foreground 物理点击任务栏可能
            # 失败，旧版失败后仍盲发 Enter → 回车落到别的窗口（图片被贴进
            # WorkBuddy 输入框、触发深度思考），而脚本又因白屏误判"输入区
            # 清空=成功"报假成功。宁可放弃本次也不能误发到其它窗口。
            if not _force_foreground(hwnd):
                last_error = 'Enter 发送前微信不在前台，放弃发送以防误发到其它窗口'
                log.warning('%s：群「%s」', last_error, group)
                _tap_vk(0x1B, pause=0.2)
                continue
            _tap_vk(0x0D, pause=0.3)          # VK_RETURN 发送
            time.sleep(0.4)
            # Enter 后立即失焦 → 回车可能落到别的窗口，判失败
            if u.GetForegroundWindow() != hwnd:
                last_error = 'Enter 后微信立即丢失前台（回车可能发到其它窗口），判为发送失败'
                log.warning('%s：群「%s」', last_error, group)
                continue
            time.sleep(3.1)   # 图片消息渲染/上传需要时间
            # 【2026-12-23 加固】发送验证期间连续确认前台稳定，防止
            # WorkBuddy 等窗口瞬时抢焦点造成截图抓到别的窗口
            if not _foreground_stable(hwnd, checks=3, gap=0.3):
                last_error = '发送验证时微信不在前台，无法确认已发出，判为失败'
                log.warning('%s：群「%s」', last_error, group)
                continue
            # 【2026-12-21 实测修复】发送验证改为多判据：
            # Enter 发送成功后，输入区图片预览会消失（最可靠）；聊天区差分
            # 在微信白屏/渲染空窗期会误判（实测图片已发出却报"聊天区无变化"）。
            # 任一判据成立即认为发送成功，避免误报失败导致重复发送/告警。
            # 【2026-12-23 降级】微信 4.x 的 PrintWindow 在 DWM 下常返空白、
            # ImageGrab 又会被覆盖窗口污染；此时截图全失败不再整单报废，
            # 只要 Enter 前后台连续稳定即判成功（前台校验仍是硬红线）。
            final = _shot_resilient(hwnd, win)
            reason = ''
            if final is not None and input_after is not None:
                input_sent = final.crop((310, h - 160, w - 80, h - 45))
                input_cleared = _diff_ratio(input_after, input_sent) >= 0.01
                chat_after = final.crop((300, 60, w - 10, h - 150))
                chat_changed = (chat_before is not None and
                                _diff_ratio(chat_before, chat_after) >= 0.003)
                verified = input_cleared or chat_changed
                reason = ('输入区预览消失' if input_cleared else '聊天区变化') if verified else ''
            else:
                verified = True
                reason = '截图不可用，按 Enter 前后台连续稳定判定'
            if verified:
                # 发送后清空输入框（Ctrl+A 在中文输入法下可能残留字符，
                # 用空文本覆盖粘贴兜底，避免下次误发残留文字）
                w = r.right - r.left; h = r.bottom - r.top
                _click_at(win, r.left + 300 + (w - 300)//2, r.top + h - 110)
                _copy_text_to_clipboard('')
                u = _u()
                u.keybd_event(0x11, 0, 0, 0); u.keybd_event(0x41, 0, 0, 0)
                u.keybd_event(0x41, 0, 2, 0); u.keybd_event(0x11, 0, 2, 0)
                time.sleep(0.1); _ctrl_v()
                log.info('微信发送完成（第 %d 次尝试，验证：%s）：'
                         '群「%s」← %s', attempt, reason, group,
                         Path(file_path).name)
                _post_send_cleanup()
                return {'ok': True, 'message': f'已发送到微信「{group}」'}
            last_error = '发送后输入区预览未消失且聊天区无变化（可能未发出，请人工确认）'
            log.warning('%s：群「%s」', last_error, group)
            time.sleep(1.0)

        return {'ok': False,
                'message': last_error + '；请确认微信已登录，或手动转发桌面'
                           '「日报」文件夹中的图片'}
    except Exception as exc:
        message = f'微信发送异常：{exc}'
        log.error('%s（群「%s」，文件 %s）', message, group_name, file_path)
        return {'ok': False, 'message': message}
