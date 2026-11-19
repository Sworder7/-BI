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
        _fields_ = [('pFiles', ctypes.c_uint32), ('pt', ctypes.c_int64 * 2),
                    ('fNC', ctypes.c_uint32), ('fWide', ctypes.c_uint32)]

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
        user32.SetClipboardData(_CLIP_FORMAT_CF_HDROP, handle)
    finally:
        user32.CloseClipboard()


# ---------------------------------------------------------------- 微信窗口
def _connect_wechat():
    '''定位本机微信主窗口，返回 (window, backend 描述)。找不到抛 RuntimeError。'''
    from pywinauto import Application, Desktop
    desktop = Desktop(backend='uia')
    # 优先按标题精确匹配（3.x/4.x 主窗口标题均为「微信」）
    for win in desktop.windows():
        title = win.window_text()
        if title == _WINDOW_TITLE:
            try:
                app = Application(backend='uia').connect(
                    process=win.process_id())
                return app.window(title=_WINDOW_TITLE)
            except Exception:
                continue
    raise RuntimeError('未找到微信主窗口：请确认本机微信 PC 版已启动并登录')


# ---------------------------------------------------------------- 对外接口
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
        time.sleep(1.0)
        win.type_keys('{ENTER}', pause=0.15)
        time.sleep(0.6)

        log.info('微信发送完成：群「%s」← %s', group_name, Path(file_path).name)
        return {'ok': True,
                'message': f'已发送到微信「{group_name.strip()}」'}
    except Exception as exc:
        message = f'微信发送异常：{exc}'
        log.error('%s（群「%s」，文件 %s）', message, group_name, file_path)
        return {'ok': False, 'message': message}
