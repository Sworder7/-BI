# -*- coding: utf-8 -*-
'''微信恢复+发送一体脚本：恢复微信后立即在存活窗口期内发送日报。

用法：python scripts/wechat_recover_and_send.py --file 路径.png
（固定发送到微信会话列表置顶第一项，--group 仅作日志标签，可留空）
'''
import ctypes
import ctypes.wintypes as wt
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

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
                out.append((h, (r.left, r.top, r.right, r.bottom)))
        return True

    u.EnumWindows(cb, 0)
    return out


def main():
    group = '测试群'
    file_path = None
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == '--group' and i + 1 < len(args):
            group = args[i + 1]
            i += 2
        elif args[i] == '--file' and i + 1 < len(args):
            file_path = args[i + 1]
            i += 2
        else:
            i += 1

    if not file_path:
        from server.daily_report import report_dir
        import re
        pics = sorted(report_dir().glob('门店快报_*.png'))
        if not pics:
            print('ERROR: 日报目录里没有门店快报图片')
            return 1
        file_path = str(pics[-1])
    print(f'目标文件: {file_path} → 微信置顶群（置顶第一项）')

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
        # 只挑可见、面积 >300x300 的主窗口，辅助小窗一律排除
        cand = [(h, r) for h, r in wechat_windows()
                if u.IsWindowVisible(h)
                and (r[2] - r[0]) > 300 and (r[3] - r[1]) > 300]
        if cand:
            cand.sort(key=lambda hr: -((hr[1][2] - hr[1][0]) * (hr[1][3] - hr[1][1])))
            print(f'  t+{i*2}s 出现窗口: {cand[:2]}')
            target = cand[0]
            break
    if target is None:
        print('FAIL: 120秒内微信没有创建任何窗口')
        return 1

    hwnd, rect = target
    print(f'step4: 恢复并前置窗口 hwnd={hwnd}')
    u.ShowWindow(hwnd, 9)
    u.SetForegroundWindow(hwnd)
    time.sleep(3)

    print('step5: UIA 读取窗口')
    from pywinauto import Application
    btn = None
    for i in range(10):
        try:
            app = Application(backend='uia').connect(handle=hwnd, timeout=3)
            w = app.window(handle=hwnd)
            b = w.child_window(title='进入微信', control_type='Button')
            if b.exists(timeout=2):
                btn = b
                break
            if len(w.children()) > 3:
                btn = 'MAIN_OK'
                break
        except Exception:
            pass
        time.sleep(2)
    if btn is None:
        print('FAIL: UIA 无法读取窗口')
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
    else:
        print('step6: 已在主界面，无需点击')

    print('step7: 发送日报（同一存活窗口期内）')
    from server.wechat_sender import send_file_to_chat
    result = send_file_to_chat(group, file_path)
    ok = result.get('ok')
    print('RESULT:', 'SENT_OK' if ok else f"SENT_FAIL: {result.get('message')}")
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
