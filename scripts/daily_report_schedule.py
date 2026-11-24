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


def ensure_wechat_ready() -> bool:
    '''发送前确认微信可交互；不健康则跑全量恢复脚本（子进程）后再验一次。'''
    try:
        from server.wechat_sender import _connect_wechat, _window_healthy
        win = _connect_wechat()
        if _window_healthy(win):
            return True
    except Exception as exc:
        log(f'微信连接失败（{exc}），启动全量恢复…')
    else:
        log('微信窗口不健康（渲染/UIA 挂起），启动全量恢复…')
    recovery = ROOT / 'scripts' / 'wechat_full_recovery.py'
    proc = subprocess.run(
        [sys.executable, str(recovery)], cwd=str(ROOT),
        capture_output=True, text=True, encoding='utf-8',
        errors='replace', timeout=300)
    tail = ((proc.stdout or '') + (proc.stderr or '')).strip()[-300:]
    log(f'恢复脚本退出码 {proc.returncode}，输出尾部: {tail}')
    if proc.returncode != 0:
        return False
    try:
        from server.wechat_sender import _connect_wechat, _window_healthy
        return _window_healthy(_connect_wechat())
    except Exception:
        return False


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

    log(f'{day_type}（{today}）调度点 {slot}：开始生成并发送日报 → '
        f'config [report] wechat_group')
    if args.dry_run:
        log('dry-run：到此为止，不实际生成/发送')
        return 0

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
    msg = '发送成功' if ok else (err[-300:] or f'退出码 {proc.returncode}')

    state.setdefault(today.isoformat(), {})[slot] = {
        'ok': ok, 'message': msg, 'ts': f'{now:%Y-%m-%d %H:%M:%S}'}
    save_state(state)
    log(f'{today} {slot} 结果: {"成功" if ok else "失败"} {msg}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
