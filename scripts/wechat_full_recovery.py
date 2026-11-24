# -*- coding: utf-8 -*-
'''微信全流程恢复脚本：杀干净→启动→等窗口→自动进微信→验证UIA健康。

用法：python scripts/wechat_full_recovery.py
成功标志：最后一行打印 RECOVERY_OK
'''
import ctypes
import ctypes.wintypes as wt
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

u = ctypes.windll.user32
k = ctypes.windll.kernel32


def exe_name(pid):
    hproc = k.OpenProcess(0x1000, False, pid)
    name = ctypes.create_unicode_buffer(260)
    size = wt.DWORD(260)
    ok = k.QueryFullProcessImageNameW(hproc, 0, name, ctypes.byref(size))
    k.CloseHandle(hproc)
    return name.value.lower() if ok else ''


def wechat_windows():
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def cb(h, l):
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        exe = exe_name(pid.value)
        if 'weixin' in exe or 'wechat' in exe:
            r = wt.RECT()
            if u.GetWindowRect(h, ctypes.byref(r)):
                out.append((h, bool(u.IsWindowVisible(h)),
                            (r.left, r.top, r.right, r.bottom)))
        return True

    u.EnumWindows(cb, 0)
    return out


def main():
    print('step1: 杀干净微信进程')
    subprocess.run(['taskkill', '/F', '/IM', 'Weixin.exe'], capture_output=True)
    subprocess.run(['taskkill', '/F', '/IM', 'WeChatAppEx.exe'], capture_output=True)
    time.sleep(10)

    print('step2: 启动微信')
    subprocess.Popen([r'C:\Program Files\Tencent\Weixin\Weixin.exe'])

    print('step3: 轮询等待窗口（最多120秒）')
    target = None
    for i in range(60):
        time.sleep(2)
        wins = wechat_windows()
        if wins:
            print(f'  t+{i*2}s 出现窗口: {wins}')
            target = wins[0]
            break
    if target is None:
        print('FAIL: 120秒内微信没有创建任何窗口')
        return 1

    hwnd, vis, rect = target
    print(f'step4: 恢复并前置窗口 hwnd={hwnd}')
    u.ShowWindow(hwnd, 9)
    u.SetForegroundWindow(hwnd)
    time.sleep(3)

    print('step5: UIA 找「进入微信」按钮（找10次）')
    from pywinauto import Application
    btn = None
    for i in range(10):
        try:
            app = Application(backend='uia').connect(handle=hwnd, timeout=3)
            w = app.window(handle=hwnd)
            b = w.child_window(title='进入微信', control_type='Button')
            if b.exists(timeout=2):
                btn = b
                print(f'  t{i} 找到「进入微信」按钮')
                break
            kids = w.children()
            print(f'  t{i}: 无按钮, children={len(kids)}')
            if kids and len(kids) > 3:
                print('  UIA 树健康（可能已直接进入主界面）')
                btn = 'MAIN_OK'
                break
        except Exception as e:
            print(f'  t{i}: {type(e).__name__}: {e}')
        time.sleep(2)

    if btn is None:
        print('FAIL: UIA 无法读到窗口内容（渲染/UIA 挂起）')
        return 1

    if btn != 'MAIN_OK':
        rc = btn.rectangle()
        cx, cy = (rc.left + rc.right) // 2, (rc.top + rc.bottom) // 2
        print(f'step6: 点击「进入微信」({cx},{cy})')
        u.SetForegroundWindow(hwnd)
        time.sleep(0.5)
        u.SetCursorPos(cx, cy)
        time.sleep(0.3)
        u.mouse_event(2, 0, 0, 0, 0)
        u.mouse_event(4, 0, 0, 0, 0)
        time.sleep(8)

    print('step7: 验证健康并发送')
    from server.wechat_sender import _connect_wechat, _window_healthy
    win = _connect_wechat()
    if _window_healthy(win):
        print('RECOVERY_OK: 微信主窗口健康')
        return 0
    print('FAIL: 窗口出现但 UIA 树仍空')
    return 1


if __name__ == '__main__':
    sys.exit(main())
