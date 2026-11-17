# Source Generated with Decompyle++
# File: server/scheduler.pyc (Python 3.12)

'''定时调度：按间隔循环执行抓取，异常不中断后续周期。'''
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
        '''执行一次抓取（可在启动时直接调用）。'''
        result = self.worker()
        self.last_result = result
        self.last_error = None
        self.last_run_at = utc_now_str()
        return result

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        next_run = None
        if self.last_run_at:
            try:
                moment = datetime.strptime(self.last_run_at, _TIME_FMT) + timedelta(seconds=self.interval)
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
