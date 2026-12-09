'''定时调度：按间隔循环执行抓取，异常不中断后续周期。
另含 DailyScheduler：每天指定时刻执行一次任务（如评分抓取）。'''
from __future__ import annotations
import threading
from datetime import datetime, timedelta
from typing import Callable

from scraper.config_loader import AppConfig
from scraper.logging_setup import get_logger
from server.database import utc_now_str

log = get_logger('scheduler')
_TIME_FMT = '%Y-%m-%d %H:%M:%S'


def _in_quiet_hours(now: datetime, start: int, end: int) -> bool:
    '''当前小时是否落在每天静默时段 [start, end) 内。

    支持跨午夜（如 start=23, end=6 → 23:00 至次日 06:00）；
    start == end 视为不启用静默。'''
    if start == end:
        return False
    hour = now.hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _next_quiet_end(now: datetime, end: int) -> datetime:
    '''静默期内下一个恢复时刻（当天或次日 end:00）。'''
    moment = now.replace(hour=end, minute=0, second=0, microsecond=0)
    if moment <= now:
        moment += timedelta(days=1)
    return moment


class MonitorScheduler(threading.Thread):
    '''守护线程：每隔 interval_minutes 调用一次 worker。'''

    def __init__(self, cfg: AppConfig, worker: Callable[[], dict]):
        super().__init__(name='monitor-scheduler', daemon=True)
        self.cfg = cfg
        self.worker = worker
        self.interval = max(1, cfg.schedule.interval_minutes) * 60
        self.quiet_start = cfg.schedule.quiet_start_hour
        self.quiet_end = cfg.schedule.quiet_end_hour
        self._stop = threading.Event()
        self.last_run_at = None
        self.last_result = None
        self.last_error = None
        self._current_started_at = None

    def quiet_label(self) -> str:
        return '%02d:00-%02d:00' % (self.quiet_start, self.quiet_end)

    def is_quiet(self, now: datetime | None = None) -> bool:
        '''当前是否处于夜间静默时段（只有自动抓取受此限制）。'''
        return _in_quiet_hours(now or datetime.now(),
                               self.quiet_start, self.quiet_end)

    def quiet_info(self, now: datetime | None = None) -> dict:
        '''给页面展示的静默状态：每日时段、当前是否生效、恢复时刻。'''
        moment = now or datetime.now()
        active = self.is_quiet(moment)
        return {
            'start': self.quiet_start,
            'end': self.quiet_end,
            'label': self.quiet_label(),
            'active': active,
            'resume_at': (_next_quiet_end(moment, self.quiet_end)
                          .strftime(_TIME_FMT) if active else None),
        }

    def run(self) -> None:
        log.info('定时任务启动，间隔 %d 分钟；夜间静默 %s 不自动抓取',
                 self.interval // 60, self.quiet_label())
        while not self._stop.wait(self.interval):
            if self.is_quiet():
                log.info('夜间静默 %s，跳过本轮自动抓取', self.quiet_label())
                continue
            try:
                self.run_once()
            except Exception as exc:
                self.last_error = str(exc)
                log.error('定时抓取失败：%s', exc)
        log.info('定时任务已停止')

    def run_once(self, force: bool = False) -> dict:
        '''执行一次抓取（可在启动时直接调用）。

        静默时段内自动调用会跳过（不访问餐行健）；显式命令如 --once
        可传 force=True 强制执行。last_run_at 在 worker 结束后无论成败
        都会记录：失败时页面也能看到「下次抓取」倒计时。'''
        if not force and self.is_quiet():
            info = self.quiet_info()
            log.info('夜间静默 %s，跳过抓取；%s 恢复',
                     self.quiet_label(), info['resume_at'])
            return {'skipped': True, 'reason': 'quiet_hours',
                    'resume_at': info['resume_at']}
        self._current_started_at = utc_now_str()
        try:
            result = self.worker()
            self.last_result = result
            self.last_error = None
            return result
        finally:
            self.last_run_at = self._current_started_at
            self._current_started_at = None

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        next_run = None
        now = datetime.now()
        if self.is_quiet(now):
            # 静默期内不会抓取：页面倒计时应指向恢复时刻，而不是早已过期的
            # last_run + interval（否则前端按 20 秒反复刷新，造成无意义请求）
            next_run = _next_quiet_end(now, self.quiet_end).strftime(_TIME_FMT)
        else:
            base = self.last_run_at or self._current_started_at
            if base:
                try:
                    moment = datetime.strptime(base, _TIME_FMT) + timedelta(
                        seconds=self.interval)
                    if self.is_quiet(moment):
                        # 下一次计划时间落在静默期 → 顺延到次日恢复时刻
                        moment = _next_quiet_end(moment, self.quiet_end)
                    next_run = moment.strftime(_TIME_FMT)
                except ValueError:
                    pass
        return {
            'running': self.is_alive(),
            'interval_minutes': self.interval // 60,
            'last_run_at': self.last_run_at,
            'last_error': self.last_error,
            'next_run_at': next_run,
            'quiet_hours': self.quiet_info(now),
        }


class DailyScheduler(threading.Thread):
    '''每日定时任务：在每天指定时刻执行一次 fn（如评分抓取）。

    启动时若当天的时刻已经过去且今天尚未执行过，先补跑一次——避免
    服务在 8:00 之后启动导致当天评分缺失。
    '''

    def __init__(self, hour: int, minute: int, fn: Callable[[], None],
                 task_name: str = '每日任务'):
        super().__init__(name='daily-scheduler', daemon=True)
        self.hour = hour
        self.minute = minute
        self.fn = fn
        self.task_name = task_name
        self._stop = threading.Event()
        self.last_run_date = None
        self.last_error = None

    def _next_run_moment(self, now: datetime) -> datetime:
        moment = now.replace(hour=self.hour, minute=self.minute,
                             second=0, microsecond=0)
        if moment <= now:
            moment += timedelta(days=1)
        return moment

    def _execute(self) -> None:
        self.last_run_date = datetime.now().strftime('%Y-%m-%d')
        try:
            log.info('%s开始执行', self.task_name)
            self.fn()
            log.info('%s执行完成', self.task_name)
        except Exception as exc:
            self.last_error = str(exc)
            log.error('%s执行失败：%s', self.task_name, exc)

    def run(self) -> None:
        log.info('%s调度启动：每天 %02d:%02d 执行一次', self.task_name,
                 self.hour, self.minute)
        # 启动补跑：当天时刻已过且今天没跑过 → 立即执行一次
        now = datetime.now()
        today = now.strftime('%Y-%m-%d')
        if (now.hour, now.minute) >= (self.hour, self.minute) \
                and self.last_run_date != today:
            self._execute()
        while not self._stop.wait(
                (self._next_run_moment(datetime.now()) - datetime.now())
                .total_seconds()):
            self._execute()

    def stop(self) -> None:
        self._stop.set()
