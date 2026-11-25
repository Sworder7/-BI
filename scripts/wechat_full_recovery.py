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
    # 2026-11-25 用户红线：默认绝不杀微信进程。只有显式设置
    # WECHAT_RECOVERY_ALLOW_KILL=1 时才允许（保留给微信彻底卡死的急救场景）
    import os
    if os.environ.get('WECHAT_RECOVERY_ALLOW_KILL') == '1':
        print('step1: 杀干净微信进程（已显式授权）')
        subprocess.run(['taskkill', '/F', '/IM', 'Weixin.exe'], capture_output=True)
        subprocess.run(['taskkill', '/F', '/IM', 'WeChatAppEx.exe'], capture_output=True)
        time.sleep(10)
    else:
        print('step1: 跳过杀进程（默认不关闭微信，用户红线）')
        if not wechat_windows():
            print('  微信无窗口，直接启动')
            subprocess.Popen([r'C:\Program Files\Tencent\Weixin\Weixin.exe'])
            time.sleep(5)
        else:
            print('  微信已有窗口，直接使用现有窗口')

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

    # step5（2026-11-25 改）：新版微信 4.x 不暴露 UIA 控件树，改按窗口尺寸
    # 判断登录确认窗（<420x460），坐标点击「进入微信」（窗口 296x388 基准）
    print('step5: 按窗口尺寸判断登录窗/主窗')
    btn = 'MAIN_OK'
    hwnd_w = rect[2] - rect[0]
    hwnd_h = rect[3] - rect[1]
    if hwnd_w < 420 and hwnd_h < 460:
        print(f'  窗口 {hwnd_w}x{hwnd_h} = 登录确认窗，坐标点击「进入微信」')
        btn = 'LOGIN'
    else:
        print(f'  窗口 {hwnd_w}x{hwnd_h} = 主窗')

    if btn == 'LOGIN':
        cx, cy = rect[0] + 148, rect[1] + 289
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
