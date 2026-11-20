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
def _connect_wechat():
    '''定位本机微信主窗口并返回 wrapper。找不到抛 RuntimeError。

    流程：先按标题候选枚举出微信进程，再在进程内按类名精确定位主窗口
    （避免「Weixin」辅助窗口导致连错窗口后操作失败）。'''
    from pywinauto import Application, Desktop
    desktop = Desktop(backend='uia')
    pids = []
    for win in desktop.windows():
        if win.window_text() in _WINDOW_TITLES:
            try:
                pids.append(win.process_id())
            except Exception:
                continue
    for pid in pids:
        try:
            app = Application(backend='uia').connect(process=pid)
        except Exception:
            continue
        for cls in _MAIN_CLASSES:
            try:
                main = app.window(class_name=cls)
                if main.exists(timeout=1):
                    return main
            except Exception:
                continue
    raise RuntimeError('未找到微信主窗口：请确认本机微信 PC 版已登录，'
                       '且主窗口保持打开（不要最小化到任务栏托盘）')


# ---------------------------------------------------------------- 对外接口
def _grab_chat_area(win):
    '''截取微信窗口聊天区域（右侧 2/3），用于发送前后对比验证。'''
    from PIL import ImageGrab
    rect = win.rectangle()
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    box = (rect.left + width // 3, rect.top + 60,
           rect.right - 10, rect.bottom - 150)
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


def send_file_to_chat(group_name: str, file_path: str) -> dict:
    '''把文件发送到指定微信会话（群聊/单聊均可，按名称搜索）。

    返回 {'ok': bool, 'message': str}，永不抛异常。
    '''
    file_path = str(Path(file_path).resolve())
    if not Path(file_path).exists():
        return {'ok': False, 'message': f'文件不存在：{file_path}'}
    if not group_name or not group_name.strip():
        return {'ok': False, 'message': '群名称为空，请先在配置 [report] wechat_group 中填写'}

    try:
        win = _connect_wechat()
    except Exception as exc:
        log.warning('微信发送失败：%s', exc)
        return {'ok': False, 'message': str(exc)}

    try:
        win.set_focus()
        time.sleep(0.6)

        last_error = ''
        for attempt in range(1, 3):  # 最多尝试 2 次
            before = _grab_chat_area(win)

            # 打开搜索并键入群名
            win.type_keys('^f', pause=0.15)
            time.sleep(0.4)
            win.type_keys(group_name.strip(), pause=0.08)
            time.sleep(1.4)
            # 回车进入搜索命中的第一个会话
            win.type_keys('{ENTER}', pause=0.15)
            time.sleep(0.9)

            # 粘贴文件并回车发送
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
                         '群「%s」← %s', attempt, group_name,
                         Path(file_path).name)
                return {'ok': True,
                        'message': f'已发送到微信「{group_name.strip()}」'}
            last_error = ('发送后聊天区无变化（粘贴可能未生效，'
                          f'第 {attempt} 次尝试）')
            log.warning('%s：群「%s」', last_error, group_name)
            time.sleep(1.0)

        return {'ok': False,
                'message': last_error + '；请确认微信已登录、窗口未被最小'
                           '化，或手动转发桌面「日报」文件夹中的图片'}
    except Exception as exc:
        message = f'微信发送异常：{exc}'
        log.error('%s（群「%s」，文件 %s）', message, group_name, file_path)
        return {'ok': False, 'message': message}
