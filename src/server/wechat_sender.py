'''微信本地发送模块：把日报图片自动发送到指定的微信群。

实现方式（无需第三方微信库，兼容微信 PC 3.x / 4.x）：
1. 通过 pywinauto 找到并激活本机已登录的微信主窗口
2. Ctrl+F 打开搜索 → 键入群名 → 回车进入该会话
3. 把文件放入剪贴板（CF_HDROP）→ Ctrl+V 粘贴 → 回车发送

所有失败均返回 dict(ok=False, message=...) 并记录日志，绝不抛出异常中断调用方。
'''
from __future__ import annotations

import ctypes
import time
from pathlib import Path

from scraper.logging_setup import get_logger

log = get_logger('wechat')

# 微信主窗口标题/类名候选（3.x: WeChatMainWndForPC；4.x: Qt*QWindowIcon）
_WINDOW_TITLE = '微信'
# 微信 4.x 进程内可能存在标题为「Weixin」的辅助/瞬时窗口，真正的主窗口
# 标题通常为「微信」；按类名定位最稳（4.x=mmui::MainWindow，3.x=WeChatMainWndForPC）
_WINDOW_TITLES = ('微信', 'Weixin', 'WeChat')
_MAIN_CLASSES = ('mmui::MainWindow', 'WeChatMainWndForPC')
_CLIP_FORMAT_CF_HDROP = 15
_GMEM_MOVEABLE = 0x0002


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


# ---------------------------------------------------------------- 微信窗口
def _wechat_pids():
    '''进程快照枚举微信主进程 PID（Weixin.exe/WeChat.exe）。
    微信缩到托盘时主窗口隐藏，按桌面枚举连不上，须按进程兜底。'''
    import ctypes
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
    '''Win32 EnumWindows 直接按「标题+类名」找微信主窗口句柄（含隐藏窗口）。

    排除类名含 ToolSaveBits 的工具小窗（独立聊天弹窗/QMUI 等悬浮窗，
    它们与主窗口同名同类前缀，但不是承载会话列表的主界面）；
    可见窗口优先，面积大者优先。'''
    import ctypes
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    result = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def cb(h, _l):
        cls = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(h, cls, 64)
        txt = ctypes.create_unicode_buffer(128)
        u.GetWindowTextW(h, txt, 128)
        cname = cls.value
        if txt.value in _WINDOW_TITLES and 'ToolSaveBits' not in cname and \
                (cname in _MAIN_CLASSES or cname.startswith('Qt')):
            r = wt.RECT()
            u.GetWindowRect(h, ctypes.byref(r))
            area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
            result.append((not _is_visible(h), -area, h))
        return True

    u.EnumWindows(cb, 0)
    result.sort()
    return [h for _vis, _area, h in result]


def _connect_wechat():
    '''定位本机微信主窗口并返回 wrapper。找不到抛 RuntimeError。

    Win32 EnumWindows 直连（覆盖可见/隐藏/最小化全部状态），
    候选按「可见优先、面积大者优先」排序后逐个尝试。'''
    from pywinauto import Application
    for hwnd in _find_main_hwnds():
        try:
            app = Application(backend='uia').connect(handle=hwnd)
            return app.window(handle=hwnd)
        except Exception:
            continue
    raise RuntimeError('未找到微信主窗口：请确认本机微信 PC 版已登录')


def _is_visible(hwnd) -> bool:
    return bool(ctypes.windll.user32.IsWindowVisible(hwnd))


def _window_healthy(win, require_fg: bool = False) -> bool:
    '''窗口可见、非最小化、UIA 树非空（白屏挂起时为空）。
    require_fg=True 时额外要求前台归属微信（键入前校验用）。'''
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    r = wt.RECT()
    u.GetWindowRect(win.handle, ctypes.byref(r))
    if not u.IsWindowVisible(win.handle) or u.IsIconic(win.handle) \
            or r.left <= -30000:
        return False
    if require_fg and u.GetForegroundWindow() != win.handle:
        return False
    try:
        return bool(win.children())
    except Exception:
        return False


def _restart_wechat_renderer() -> None:
    '''杀掉微信渲染子进程（WeChatAppEx.exe，主进程会自动重生渲染器）。
    主窗口白屏挂起且任务栏唤醒无效时的最后手段，2026-11-24 实测有效：
    渲染器重生后 UIA 树立即恢复。聊天记录/登录状态不受影响。'''
    import subprocess
    subprocess.run(['taskkill', '/F', '/IM', 'WeChatAppEx.exe'],
                   capture_output=True)
    time.sleep(6)


def _restore_and_focus(win) -> bool:
    '''把微信恢复到可交互状态：显示窗口 → 置前台 → 校验 UIA 树；
    白屏挂起（渲染进程休眠/死掉）时重启微信渲染子进程唤醒。
    返回是否成功。'''
    u = ctypes.windll.user32
    restarted = False
    for _ in range(4):
        if _window_healthy(win):
            return True
        if u.IsIconic(win.handle) or not u.IsWindowVisible(win.handle):
            u.ShowWindow(win.handle, 9)      # SW_RESTORE（同时处理最小化与隐藏）
            time.sleep(1.5)
        win.set_focus()
        time.sleep(1.0)
        if _window_healthy(win):
            return True
        if not restarted:
            # 白屏挂起：重启渲染进程唤醒（每次调用最多一次）
            _restart_wechat_renderer()
            restarted = True
            win.set_focus()
            time.sleep(1.0)
            if _window_healthy(win):
                return True
    return False


# ---------------------------------------------------------------- 窗口状态校验
def _win_rect(win):
    '''用 GetWindowRect 取微信窗口真实矩形（UIA rectangle 在窗口最小化时
    会给出最小化前的陈旧值，不能用于坐标计算）。'''
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    r = wt.RECT()
    u.GetWindowRect(win.handle, ctypes.byref(r))
    return r


def _point_on_wechat(win, x: int, y: int) -> bool:
    '''校验屏幕坐标 (x, y) 的落点根窗口确实属于微信（WindowFromPoint 返回
    最深子窗口句柄，必须取 GA_ROOT 再比较）。防止点击/键入落到覆盖窗口上。'''
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    pt = wt.POINT(int(x), int(y))
    hwnd = u.WindowFromPoint(pt)
    return bool(hwnd) and u.GetAncestor(hwnd, 2) == win.handle  # GA_ROOT = 2


def _click_at(win, x: int, y: int) -> bool:
    '''前台校验通过后，在 (x, y) 做一次真实鼠标点击。返回落点是否属于微信。'''
    u = ctypes.windll.user32
    if u.GetForegroundWindow() != win.handle and not _restore_and_focus(win):
        return False
    if not _point_on_wechat(win, x, y):
        return False
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.25)
    u.mouse_event(2, 0, 0, 0, 0)   # MOUSEEVENTF_LEFTDOWN
    u.mouse_event(4, 0, 0, 0, 0)   # MOUSEEVENTF_LEFTUP
    time.sleep(1.2)
    return True


# ---------------------------------------------------------------- 对外接口
def _grab_chat_area(win):
    '''截取微信窗口聊天区域（右侧 2/3），用于发送前后对比验证。
    矩形取 GetWindowRect（UIA rectangle 在窗口最小化时返回陈旧值）。'''
    from PIL import ImageGrab
    r = _win_rect(win)
    width = r.right - r.left
    height = r.bottom - r.top
    if r.left <= -30000 or width <= 0 or height <= 0:
        raise OSError(f'微信窗口矩形无效（可能已最小化）：'
                      f'({r.left},{r.top},{r.right},{r.bottom})')
    box = (r.left + width // 3, r.top + 60,
           r.right - 10, r.bottom - 150)
    if box[2] <= box[0] or box[3] <= box[1]:
        raise OSError(f'微信窗口矩形异常，无法截图验证：'
                      f'({r.left},{r.top},{r.right},{r.bottom})')
    return ImageGrab.grab(bbox=box).convert('RGB')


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


def _find_session_item(win, group: str):
    '''在会话列表中找名称精确匹配目标群的 ListItem（找得到就不走搜索，
    直接点击进入会话最稳）。找不到返回 None。'''
    for d in win.descendants(control_type='ListItem'):
        nm = (d.element_info.name or '').strip()
        if nm.split('\n')[0] == group:
            return d
    return None


def _find_search_entry(win):
    '''找左栏顶部「搜索」Group 控件（微信 4.x 搜索框不是 Edit 控件）。'''
    for d in win.descendants(control_type='Group'):
        if (d.element_info.name or '').strip() == '搜索':
            return d
    return None


def _search_first_hit(win, group: str):
    '''搜索面板键入群名后，找精确匹配的第一条结果（位于左栏 x≈100~300
    且 y>80 的浮层区域；精确名称匹配可区分背后的会话列表项）。'''
    r = _win_rect(win)
    hits = []
    for d in win.descendants(control_type='ListItem'):
        nm = (d.element_info.name or '').strip()
        try:
            rc = d.element_info.rectangle
        except Exception:
            continue
        if nm == group and 100 <= rc.left - r.left <= 300 \
                and rc.top - r.top > 80:
            hits.append((rc.top, d))
    hits.sort(key=lambda t: t[0])
    return hits[0][1] if hits else None


def _chat_title_shown(win, group_name: str) -> bool:
    '''右侧会话标题区是否已显示目标群名（防止进错会话盲发）。'''
    r = _win_rect(win)
    width = r.right - r.left
    for d in win.descendants(control_type='Text'):
        try:
            rc = d.element_info.rectangle
        except Exception:
            continue
        nm = (d.element_info.name or '').strip()
        if nm and group_name in nm and rc.left >= r.left + width // 3 \
                and rc.top <= r.top + 130 and rc.bottom >= r.top:
            return True
    return False


def _enter_chat(win, group: str) -> tuple[bool, str]:
    '''进入目标群会话。优先点会话列表里的群，找不到再走搜索框。
    返回 (是否成功, 失败原因)。UIA 控件树有缓存/时序抖动，整段最多重试 3 次，
    每次先用 ESC 收起可能残留的搜索浮层再枚举。'''
    last_err = ''
    u = ctypes.windll.user32
    for _ in range(3):
        # 微信失焦后渲染会挂起（UIA 树变空），每次先恢复再操作；
        # 恢复只求「树活着」，前台归属在键入前单独要求
        if not _window_healthy(win):
            _restore_and_focus(win)
        if not _window_healthy(win):
            return False, '微信窗口渲染挂起且唤醒失败，已取消发送'
        if u.GetForegroundWindow() != win.handle:
            win.set_focus()
            time.sleep(0.5)
        win.type_keys('{ESC}', pause=0.3)
        time.sleep(0.6)
        # 路径 1：会话列表直接点击（无需搜索，最稳）
        item = _find_session_item(win, group)
        if item is not None:
            rc = item.element_info.rectangle
            cx, cy = (rc.left + rc.right) // 2, (rc.top + rc.bottom) // 2
            if _click_at(win, cx, cy) and _chat_title_shown(win, group):
                return True, ''
            last_err = (f'点击会话项后右侧标题未出现群名「{group}」，'
                        '已取消发送（防止发错群）')
            continue
        # 路径 2：搜索框（列表中找不到群时兜底）
        entry = _find_search_entry(win)
        if entry is None:
            last_err = '未找到会话列表中的群，也未找到微信「搜索」入口'
            time.sleep(1.2)
            continue
        rc = entry.element_info.rectangle
        if not _click_at(win, (rc.left + rc.right) // 2,
                         (rc.top + rc.bottom) // 2):
            last_err = '点击搜索框失败（落点不在微信窗口内）'
            continue
        time.sleep(0.8)
        # 键入群名前严格要求前台归属微信，否则取消（防止文字误发）
        if u.GetForegroundWindow() != win.handle:
            win.set_focus()
            time.sleep(0.5)
        if u.GetForegroundWindow() != win.handle:
            last_err = '键入群名前微信不在前台，已取消本次尝试'
            continue
        win.type_keys(group, pause=0.08)
        time.sleep(2.0)
        hit = _search_first_hit(win, group)
        if hit is None:
            win.type_keys('{ESC}', pause=0.2)
            last_err = f'搜索结果中未出现群名「{group}」（键入可能未生效）'
            continue
        rc = hit.element_info.rectangle
        if not _click_at(win, (rc.left + rc.right) // 2,
                         (rc.top + rc.bottom) // 2):
            last_err = '点击搜索结果失败（落点不在微信窗口内）'
            continue
        time.sleep(1.0)
        if _chat_title_shown(win, group):
            return True, ''
        last_err = (f'进入会话后右侧标题未出现群名「{group}」，'
                    '已取消发送（防止发错群）')
    return False, last_err


def send_file_to_chat(group_name: str, file_path: str) -> dict:
    '''把文件发送到指定微信会话（群聊/单聊均可，按名称搜索）。

    返回 {'ok': bool, 'message': str}，永不抛异常。

    2026-11-24 大加固（此前群名被当消息误发、图片误发到当前聊天）：
    根因是微信窗口被最小化/被其他窗口覆盖时，UIA 报告的矩形是陈旧值，
    盲打的键鼠输入全部落到覆盖窗口上。现在：
    1. 发送前恢复最小化窗口并校验前台归属，失败即中止
    2. 所有鼠标点击前用 WindowFromPoint 校验落点根窗口属于微信
    3. 进入会话优先点会话列表中的群（不再依赖 Ctrl+F，4.x 不响应且
       搜索输入框不暴露 UIA）；找不到才走搜索框并验证结果
    4. 发送前校验右侧会话标题已显示群名；发送后再校验聊天区变化
    '''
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

    try:
        if not _restore_and_focus(win):
            message = ('微信窗口无法恢复到前台（被其他窗口持续覆盖或最小化），'
                       '已取消发送以防误发')
            log.warning('%s：群「%s」', message, group)
            return {'ok': False, 'message': message}

        last_error = ''
        for attempt in range(1, 3):  # 最多尝试 2 次
            # 截图前确认窗口健康（微信失焦即白屏挂起）
            if not _window_healthy(win) and not _restore_and_focus(win):
                last_error = '微信窗口无法恢复到可交互状态，已取消本次尝试'
                log.warning('%s：群「%s」', last_error, group)
                continue
            before = _grab_chat_area(win)

            ok, err = _enter_chat(win, group)
            if not ok:
                last_error = err
                log.warning('%s：群「%s」', err, group)
                if '标题未出现' in err or '未出现群名' in err:
                    continue      # 会话状态问题，可重试
                break             # 控件缺失类问题，重试也无意义
            time.sleep(0.5)

            # 粘贴文件并回车发送（粘贴/回车前再校验一次前台归属）
            import ctypes as _ct
            if _ct.windll.user32.GetForegroundWindow() != win.handle \
                    and not _restore_and_focus(win):
                last_error = '发送前微信丢失前台，已取消本次尝试'
                log.warning('%s：群「%s」', last_error, group)
                continue
            _copy_file_to_clipboard(file_path)
            time.sleep(0.3)
            win.type_keys('^v', pause=0.15)
            time.sleep(1.2)
            win.type_keys('{ENTER}', pause=0.15)
            time.sleep(2.8)  # 图片消息渲染/上传需要时间，等足再验证防误判重发

            # 验证：聊天区出现明显变化才算真正发出（此前为盲发，粘贴
            # 失败也报成功；2026-11-19 修复 DROPFILES 对齐后加此校验）
            after = _grab_chat_area(win)
            if _diff_ratio(before, after) >= 0.003:
                log.info('微信发送完成（第 %d 次尝试，已验证聊天区变化）：'
                         '群「%s」← %s', attempt, group,
                         Path(file_path).name)
                return {'ok': True,
                        'message': f'已发送到微信「{group}」'}
            last_error = ('发送后聊天区无变化（粘贴可能未生效，'
                          f'第 {attempt} 次尝试）')
            log.warning('%s：群「%s」', last_error, group)
            time.sleep(1.0)

        return {'ok': False,
                'message': last_error + '；请确认微信已登录，或手动转发桌面'
                           '「日报」文件夹中的图片'}
    except Exception as exc:
        message = f'微信发送异常：{exc}'
        log.error('%s（群「%s」，文件 %s）', message, group_name, file_path)
        return {'ok': False, 'message': message}
