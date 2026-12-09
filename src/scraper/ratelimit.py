"""全局请求限速与熔断保护。

背景：回填/批量抓取会向餐行健服务器短时间内发起大量请求（实测一次 113 天
回填约 6600 个抓取任务、数万次 HTTP 调用），曾导致对方服务器压力骤增。
本模块在 requests.Session 层提供统一的节流闸门：

- ThrottledAdapter：挂到每个 session 的 HTTPAdapter，所有请求 send 前统一
  经过全局 RateLimiter，保证任意两次请求的最小间隔；
- RateLimiter：线程安全的最小间隔限速 + 连续失败熔断（5xx/网络错误达阈值
  后进入冷却，暂停所有请求一段时间再恢复；404 属业务无数据不计入）；
- 进程级共享单例：主站会话与所有线程本地 AR 会话共用同一个闸门，无论多少
  并发线程，全局请求速率都受同一个上限约束。

用法：PzcateringCrawler 在 __init__ 中调用 configure(...) 设置参数，并把
ThrottledAdapter() mount 到 self._main 与每个 _ar_session 上即可；其他模块
（如 traffic.py）只要复用 crawler 的 session，就自动受保护。
"""
from __future__ import annotations

import threading
import time

import requests

from scraper.logging_setup import get_logger

log = get_logger('ratelimit')


class RateLimiter:
    """线程安全技术：最小请求间隔 + 连续失败熔断。

    acquire() 在每次请求发起前调用：
      - 若处于熔断冷却期，持锁 sleep 到冷却结束（暂停所有请求，保护服务器）；
      - 保证全局任意两次请求的发起时刻间隔 >= min_interval。
    on_success()/on_failure() 反馈结果，连续失败达阈值时打开熔断。
    """

    def __init__(self, min_interval: float = 0.15,
                 failure_threshold: int = 15, cooldown: float = 60.0):
        self.min_interval = max(0.0, float(min_interval))
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown = max(0.0, float(cooldown))
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._trips = 0

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            if self._open_until > now:
                wait = self._open_until - now
                log.warning('请求熔断中：连续失败 %d 次，全体暂停 %.1f 秒',
                            self._consecutive_failures, wait)
                time.sleep(wait)  # 持锁：所有线程一起等待，服务器得到喘息
                now = time.monotonic()
            # 冷却结束：半开，清零失败计数，放行后续请求
            if self._open_until:
                self._open_until = 0.0
                self._consecutive_failures = 0
            wait = self._next_at - now
            if wait > 0:
                time.sleep(wait)  # 持锁 sleep 保证严格串行间隔
                now = time.monotonic()
            self._next_at = max(now, self._next_at) + self.min_interval

    def on_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0

    def on_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.failure_threshold:
                self._open_until = time.monotonic() + self.cooldown
                self._trips += 1
                log.warning('请求熔断触发：连续失败 %d 次（阈值 %d），冷却 %.1f 秒',
                            self._consecutive_failures,
                            self.failure_threshold, self.cooldown)

    def state(self) -> dict:
        with self._lock:
            return {
                'min_interval': self.min_interval,
                'failure_threshold': self.failure_threshold,
                'cooldown': self.cooldown,
                'consecutive_failures': self._consecutive_failures,
                'circuit_open': self._open_until > time.monotonic(),
                'trips': self._trips,
            }


# 进程级共享闸门：主站会话 + 所有线程本地 AR 会话统一计数
_gate = RateLimiter()


def configure(min_interval: float = None, failure_threshold: int = None,
              cooldown: float = None) -> RateLimiter:
    """更新全局闸门参数（仅覆盖显式传入的项），返回闸门实例。"""
    global _gate
    if min_interval is not None:
        _gate.min_interval = max(0.0, float(min_interval))
    if failure_threshold is not None:
        _gate.failure_threshold = max(1, int(failure_threshold))
    if cooldown is not None:
        _gate.cooldown = max(0.0, float(cooldown))
    return _gate


def get_gate() -> RateLimiter:
    return _gate


class ThrottledAdapter(requests.adapters.HTTPAdapter):
    """限速适配器：send 前 acquire，按响应状态反馈成功/失败。

    - HTTP >= 500 或网络异常（超时/连接错误）→ 记为失败，累计触发熔断；
    - 其它状态（含 404，属 AR 业务「无数据」且内部会重试）→ 记为成功。
    """

    def send(self, request, **kwargs):
        gate = get_gate()
        gate.acquire()
        try:
            resp = super().send(request, **kwargs)
            if resp.status_code >= 500:
                gate.on_failure()
            else:
                gate.on_success()
            return resp
        except requests.RequestException:
            gate.on_failure()
            raise
