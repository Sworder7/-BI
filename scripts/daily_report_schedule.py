# -*- coding: utf-8 -*-
'''按日期类型的门店快报定时生成+发送调度器。

调度规则（由 Windows 计划任务「十尾鲜门店快报定时发送」每天 6 个时点触发，
本脚本按当天日期类型判断该时点是否需要执行）：
- 工作日（周一~周五且非法定节假日；法定调休补班日按工作日）：
    12:30、16:30 各一次
- 周末及法定节假日：
    12:30、14:30、16:30、18:30、20:30、21:30 各一次

防重复触发（三层）：
1. data/report_schedule_state.json 记录 {日期: {时刻: {ok, message, ts}}}，
   成功(ok=true)的日期+时刻组合不再重复执行；
2. 计划任务设置 MultipleInstances=IgnoreNew，同一实例运行中不重复拉起；
3. 只匹配「当前时刻向前 10 分钟内」的调度点，机器晚唤醒也只归入最近一个时点。

日期类型判断：
1. 优先用 chinesecalendar 库（内置国务院历年放假安排，含调休补班）；
2. 库缺失或数据未覆盖该年份时退回「周一~周五=工作日」规则；
3. data/holiday_overrides.json 可手工强制指定（workdays/holidays 列表）。

日报生成与微信发送复用 scripts/send_wechat_report.py（子进程隔离，遵守
「pywinauto 发送必须在子进程执行」的约定），目标群读 config.ini [report]
wechat_group。
'''
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

STATE_PATH = ROOT / 'data' / 'report_schedule_state.json'
OVERRIDES_PATH = ROOT / 'data' / 'holiday_overrides.json'

SLOTS_WEEKDAY = ('12:30', '16:30')
SLOTS_HOLIDAY = ('12:30', '14:30', '16:30', '18:30', '20:30', '21:30')
SLOT_TOLERANCE_MIN = 10      # 触发时刻最多允许晚到多少分钟仍算命中该时点


def log(msg: str) -> None:
    print(f'{datetime.now():%Y-%m-%d %H:%M:%S} | {msg}', flush=True)


def load_overrides() -> dict:
    if OVERRIDES_PATH.exists():
        try:
            return json.loads(OVERRIDES_PATH.read_text(encoding='utf-8'))
        except Exception as exc:
            log(f'warning: holiday_overrides.json 读取失败({exc})，忽略')
    return {}


def is_workday(d: date) -> bool:
    overrides = load_overrides()
    key = d.isoformat()
    if key in overrides.get('holidays', []):
        return False
    if key in overrides.get('workdays', []):
        return True
    try:
        import chinese_calendar
        return bool(chinese_calendar.is_workday(d))
    except Exception:
        return d.weekday() < 5      # 兜底：周一~周五


def slots_for_today(today: date) -> tuple:
    return SLOTS_WEEKDAY if is_workday(today) else SLOTS_HOLIDAY


def match_slot(now: datetime, slots: tuple, tolerance: int) -> str | None:
    '''返回当前时刻命中的调度点（当前时刻落在 [slot, slot+tolerance) 内）。'''
    for slot in slots:
        h, m = map(int, slot.split(':'))
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if start <= now < start + timedelta(minutes=tolerance):
            return slot
    return None


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding='utf-8'))
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 只保留最近 60 天，防止无限膨胀
    keys = sorted(state.keys())
    for old in keys[:-60]:
        state.pop(old)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                          encoding='utf-8')


# 微信安装路径候选（用于「无微信进程时」拉起；绝不会关闭正在运行的微信）
WECHAT_EXE_CANDIDATES = (
    r'C:\Program Files\Tencent\Weixin\Weixin.exe',
    r'C:\Program Files\Tencent\WeChat\WeChat.exe',
    r'C:\Program Files (x86)\Tencent\WeChat\WeChat.exe',
)


def _start_wechat_and_wait(timeout_s: int = 150) -> bool:
    '''微信完全没在运行时拉起微信，并等待出现可交互主窗口（自动点击
    「进入微信」登录确认按钮）。绝不动任何已运行的微信进程。'''
    import os
    exe = next((p for p in WECHAT_EXE_CANDIDATES if os.path.exists(p)), None)
    if exe is None:
        log('未找到微信安装路径，无法自动启动')
        return False
    from server.wechat_sender import _wechat_pids, _connect_wechat, \
        _window_healthy, _click_rel, _rect
    log(f'微信未运行，启动 {exe} …')
    subprocess.Popen([exe], cwd=os.path.dirname(exe),
                     creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0))
    deadline = datetime.now() + timedelta(seconds=timeout_s)
    login_clicked = False
    while datetime.now() < deadline:
        time.sleep(5)
        try:
            win = _connect_wechat()
        except Exception:
            continue
        hwnd = win.handle
        r = _rect(hwnd)
        w, h = r.right - r.left, r.bottom - r.top
        # 小窗口 = 登录确认窗：点「进入微信」自动登录（账号已记住）
        if w < 420 and h < 460:
            if not login_clicked:
                log('微信在登录确认窗，点击「进入微信」…')
                _force_fg_then_click(hwnd, win)
                login_clicked = True
            continue
        if _window_healthy(win):
            log('微信主窗口已就绪')
            return True
    return False


def _force_fg_then_click(hwnd, win):
    from server.wechat_sender import _force_foreground
    _force_foreground(hwnd)
    _click_rel(win, 148, 289)


def _try_restore_shrunk_windows() -> bool:
    '''白屏/异常收缩自愈（2026-11-26 最新逻辑）：
    1) 主窗口被压成 160x28 等异常尺寸 → 对所有可见微信 Qt 主窗口
       ShowWindow(SW_RESTORE) 恢复正常尺寸；
    2) 窗口尺寸正常但画面渲染空白（真白屏）→ 按用户经验点击屏幕右下角
       托盘微信图标两下（_click_tray_wechat）恢复。
    绝不关闭任何微信进程，也绝不点任务栏微信图标。
    返回自愈后是否出现健康主窗口。'''
    import ctypes
    import ctypes.wintypes as wt
    from server.wechat_sender import _connect_wechat, _window_healthy, \
        _wechat_pids, _click_tray_wechat
    pids = set(_wechat_pids())
    if not pids:
        return False
    user32 = ctypes.windll.user32
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    targets = []

    def cb(hwnd, lparam):
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buf, 256)
            if 'Qt51514QWindowIcon' in buf.value and \
                    user32.IsWindowVisible(hwnd):
                targets.append(hwnd)
        return True

    user32.EnumWindows(CB(cb), 0)
    restored = False
    for hwnd in targets:
        r = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        if 0 < w < 500 or 0 < h < 300:
            log(f'微信主窗口异常收缩（{w}x{h}），SW_RESTORE 自愈…')
            user32.ShowWindow(hwnd, 9)      # SW_RESTORE
            restored = True
    if restored:
        time.sleep(2)
    try:
        win = _connect_wechat()
        if _window_healthy(win):
            return True
    except Exception:
        pass
    # 尺寸正常但仍白屏 → 点屏幕右下角托盘微信图标两下
    log('微信画面仍空白，点屏幕右下角托盘微信图标两下自愈…')
    _click_tray_wechat()
    time.sleep(2.5)
    try:
        win = _connect_wechat()
        return _window_healthy(win)
    except Exception:
        return False


def ensure_wechat_ready() -> bool:
    '''发送前确认微信可交互。

    安全红线（用户明确要求）：绝不关闭/重启微信进程、绝不点任务栏图标。
    - 微信在运行但窗口不可用 → 先 SW_RESTORE + 点托盘图标两下白屏自愈，
      仍失败才放弃（下个时点重试）
    - 微信完全没运行 → 才尝试拉起微信并等待登录'''
    from server.wechat_sender import _connect_wechat, _window_healthy, \
        _wechat_pids
    try:
        win = _connect_wechat()
        if _window_healthy(win):
            return True
        log('微信窗口存在但截图校验不通过（可能最小化/被遮挡），尝试置前台…')
        from server.wechat_sender import _restore_and_focus
        if _restore_and_focus(win):
            return True
    except Exception as exc:
        log(f'微信连接失败（{exc}），尝试白屏自愈…')
    if _try_restore_shrunk_windows():
        log('白屏自愈成功，微信窗口已恢复')
        return True
    if _wechat_pids():
        # 用户红线：微信在运行就绝不动它（不杀进程、不重启）
        log('微信进程存在但窗口不可用，为避免影响正在使用的微信，'
            '本次不发送（下个时点重试）')
        return False
    return _start_wechat_and_wait()


def ensure_fresh_data(max_age_minutes: int = 5) -> tuple[bool, str]:
    '''日报发送前确保数据库已有最新抓取数据。

    数据新鲜度判定：最近一次成功抓取的「最新营业日」等于今天，且完成时间
    在 max_age_minutes 分钟内 → 直接复用；否则强制跑一次完整抓取周期
    （run_fetch_cycle），把最新数据入库后再生成日报。

    返回 (是否可发送, 说明)。抓取失败返回 False，本次不发送历史数据。'''
    from server.database import Database
    from scraper.config_loader import load_config
    from scraper.pipeline import run_fetch_cycle

    base = ROOT / 'src'
    cfg = load_config(base / 'config.ini')
    db = Database(base / 'data' / 'monitor.db')
    today = date.today().isoformat()

    def snapshot() -> tuple[str, str]:
        last = db.last_fetch_log(status='success') or {}
        conn = __import__('sqlite3').connect(db.db_path)
        try:
            latest_day = conn.execute(
                'SELECT MAX(biz_date) FROM revenue_records').fetchone()[0] or ''
        finally:
            conn.close()
        return str(last.get('finished_at') or ''), latest_day

    finished, latest_day = snapshot()
    fresh = False
    if finished:
        try:
            age = (datetime.now() - datetime.strptime(
                finished, '%Y-%m-%d %H:%M:%S')).total_seconds() / 60
            fresh = (latest_day == today and 0 <= age <= max_age_minutes)
            log(f'最近抓取完成 {finished}，数据最新营业日 {latest_day}，'
                f'距今 {age:.1f} 分钟，{"新鲜可复用" if fresh else "需重新抓取"}')
        except ValueError:
            pass
    if fresh:
        return True, f'复用 {finished} 抓取数据（{latest_day}）'

    log('数据不够新，日报前强制抓取最新数据…')
    try:
        result = run_fetch_cycle(cfg, db, trigger='日报前抓取')
    except Exception as exc:
        log(f'日报前抓取失败：{exc}')
        return False, f'日报前抓取失败：{str(exc)[:200]}'
    finished, latest_day = snapshot()
    ok = bool(latest_day) and latest_day >= today
    msg = (f'日报前抓取完成（{result.get("records", 0)} 条，'
           f'最新营业日 {latest_day}）')
    log(msg)
    return (ok, msg if ok else f'抓取后数据仍非当日（{latest_day}），不发送')


def main() -> int:
    parser = argparse.ArgumentParser(description='门店快报定时调度器')
    parser.add_argument('--slot', help='强制指定调度点 HH:MM（调试用）')
    parser.add_argument('--force', action='store_true',
                        help='跳过「已成功」检查强制发送（调试用）')
    parser.add_argument('--dry-run', action='store_true',
                        help='只打印判断结果，不生成不发送')
    args = parser.parse_args()

    now = datetime.now()
    today = now.date()
    slots = slots_for_today(today)
    day_type = '工作日' if is_workday(today) else '周末/节假日'

    if args.slot:
        slot = args.slot
        if slot not in slots:
            log(f'{day_type}（{today}）的调度点为 {slots}，'
                f'不含强制指定的 {slot}，退出')
            return 0
    else:
        slot = match_slot(now, slots, SLOT_TOLERANCE_MIN)
        if slot is None:
            log(f'{day_type}（{today}）调度点 {slots}，'
                f'当前 {now:%H:%M:%S} 不在任何时点的容差窗口内，退出')
            return 0

    state = load_state()
    if not args.force:
        prev = state.get(today.isoformat(), {}).get(slot)
        if prev and prev.get('ok'):
            log(f'{today} {slot} 已于 {prev.get("ts")} 成功发送，跳过（防重复）')
            return 0

    log(f'{day_type}（{today}）调度点 {slot}：先确保数据最新，再生成并发送日报 → '
        f'config [report] wechat_group')
    if args.dry_run:
        log('dry-run：到此为止，不实际抓取/生成/发送')
        return 0

    fresh_ok, fresh_msg = ensure_fresh_data()
    if not fresh_ok:
        state.setdefault(today.isoformat(), {})[slot] = {
            'ok': False, 'message': fresh_msg,
            'ts': f'{now:%Y-%m-%d %H:%M:%S}'}
        save_state(state)
        log(f'{today} {slot} 因数据问题未发送（{fresh_msg}）')
        return 1

    if not ensure_wechat_ready():
        state.setdefault(today.isoformat(), {})[slot] = {
            'ok': False, 'message': '微信恢复失败，未发送',
            'ts': f'{now:%Y-%m-%d %H:%M:%S}'}
        save_state(state)
        log(f'{today} {slot} 微信恢复失败，已登记失败状态（下个时点重试）')
        return 1

    import os
    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    proc = subprocess.run(
        [sys.executable, str(ROOT / 'scripts' / 'send_wechat_report.py'),
         '--generate'],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=600)

    out = (proc.stdout or '').strip()
    err = (proc.stderr or '').strip()
    if out:
        log(f'send_wechat_report 输出: {out[-500:]}')
    ok = proc.returncode == 0
    msg = (f'{fresh_msg}；发送成功' if ok
           else (err[-300:] or f'退出码 {proc.returncode}'))

    state.setdefault(today.isoformat(), {})[slot] = {
        'ok': ok, 'message': msg, 'ts': f'{now:%Y-%m-%d %H:%M:%S}'}
    save_state(state)
    log(f'{today} {slot} 结果: {"成功" if ok else "失败"} {msg}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
