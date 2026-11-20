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


class MonitorScheduler(threading.Thread):
    '''守护线程：每隔 interval_minutes 调用一次 worker。'''

    def __init__(self, cfg: AppConfig, worker: Callable[[], dict]):
        super().__init__(name='monitor-scheduler', daemon=True)
        self.cfg = cfg
        self.worker = worker
        self.interval = max(1, cfg.schedule.interval_minutes) * 60
        self._stop = threading.Event()
        self.last_run_at = None
        self.last_result = None
        self.last_error = None
        self._current_started_at = None

    def run(self) -> None:
        log.info('定时任务启动，间隔 %d 分钟', self.interval // 60)
        while not self._stop.wait(self.interval):
            try:
                self.run_once()
            except Exception as exc:
                self.last_error = str(exc)
                log.error('定时抓取失败：%s', exc)
        log.info('定时任务已停止')

    def run_once(self) -> dict:
        '''执行一次抓取（可在启动时直接调用）。

        last_run_at 在 worker 结束后无论成败都会记录：失败时页面也能
        看到「下次抓取」倒计时，而不是因为 next_run_at 为空无从预期。'''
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
        base = self.last_run_at or self._current_started_at
        if base:
            try:
                moment = datetime.strptime(base, _TIME_FMT) + timedelta(seconds=self.interval)
                next_run = moment.strftime(_TIME_FMT)
            except ValueError:
                pass
        return {
            'running': self.is_alive(),
            'interval_minutes': self.interval // 60,
            'last_run_at': self.last_run_at,
            'last_error': self.last_error,
            'next_run_at': next_run,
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
