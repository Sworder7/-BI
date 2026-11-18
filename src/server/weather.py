# Source Generated with Decompyle++
# File: server/weather.pyc (Python 3.12)

'''城市实时天气：wttr.in JSON 接口 + 中文天气映射 + 数据库缓存。

刷新节奏与营业额抓取同频（config.ini [schedule] interval_minutes，默认 30 分钟）：
每个抓取周期结束后触发一次全城市刷新；页面 /api/weather 只读缓存，缓存过期
（超过一个抓取周期）时由接口在后台补一次刷新，不阻塞页面请求。
单个城市获取失败时保留上一次结果并标记 stale，由前端给出「暂未获取」提示。
'''
from __future__ import annotations
import json
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from scraper.logging_setup import get_logger
from server.database import utc_now_str

log = get_logger('weather')
WTTR_URL = 'https://wttr.in/{city}?format=j1'
TIMEOUT = 12
WORKERS = 4
_STALE_FACTOR = 1.5
_CONDITION_MAP = [
    ('thunder', '雷阵雨'),
    ('sleet', '雨夹雪'),
    ('drizzle', '小雨'),
    ('shower', '阵雨'),
    ('freez', '冻雨'),
    ('rain', '雨'),
    ('snow', '雪'),
    ('fog', '雾'),
    ('mist', '薄雾'),
    ('haze', '霾'),
    ('smoke', '霾'),
    ('dust', '浮尘'),
    ('overcast', '阴'),
    ('partly cloudy', '多云'),
    ('cloudy', '多云'),
    ('sunny', '晴'),
    ('clear', '晴')]


def zh_condition(desc: str) -> str:
    '''把 wttr.in 的英文天气描述转成 晴/多云/阴/雨 等中文短语。'''
    d = (desc or '').strip().lower()
    if not d:
        return ''
    for key, zh in _CONDITION_MAP:
        if key in d:
            return zh
    return (desc or '').strip()


def fetch_city(city: str) -> dict | None:
    '''拉取单个城市实时天气；任何异常都吞掉并返回 None，不影响其他城市。'''
    url = WTTR_URL.format(city=urllib.parse.quote(city))
    req = urllib.request.Request(url, headers={
        'User-Agent': 'curl/8.0',
        'Accept-Language': 'zh-cn'})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
        cur = (data.get('current_condition') or [{}])[0]
        desc = (cur.get('weatherDesc') or [{}])[0].get('value', '')
        return {
            'city': city,
            'cond': zh_condition(desc),
            'temp_c': (cur.get('temp_C') or '').strip(),
            'fetched_at': utc_now_str(),
        }
    except Exception as exc:
        log.warning('天气获取失败 %s：%s', city, exc)
        return None


def _parse_epoch(stamp: str) -> float:
    '''把 utc_now_str 格式的时间串转为 epoch 秒；解析失败返回 0（视为过期）。

    注意：utc_now_str 实际写入的是本地时间，这里也按本地时区解析，
    不能附加 UTC 时区（否则年龄会偏移 8 小时，stale 判定永远失效）。
    '''
    try:
        return datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S').timestamp()
    except (ValueError, TypeError):
        return 0


class WeatherService:
    '''天气缓存服务：TTL 取抓取间隔，与营业额数据同频更新。'''

    def __init__(self, db, ttl_minutes: int = 30):
        self.db = db
        self.ttl = max(5, int(ttl_minutes)) * 60
        self._lock = threading.Lock()
        self._refreshing = False

    def snapshot(self) -> dict:
        '''返回当前天气快照（city -> {cond, temp_c, fetched_at, stale}）。

        只读缓存；任一城市数据年龄超过 TTL 时触发一次后台刷新，
        本次请求仍返回旧值，前端据 stale 标记提示「未及时更新」。
        '''
        data = self.db.weather_all()
        now = datetime.now(timezone.utc).timestamp()
        limit = self.ttl * _STALE_FACTOR
        any_stale = False
        for item in data.values():
            stale = now - _parse_epoch(item['fetched_at']) > limit
            item['stale'] = stale
            any_stale = any_stale or stale
        if not data or any_stale:
            self.refresh_async()
        return data

    def refresh_async(self) -> None:
        '''后台刷新全部城市天气；已有刷新在进行时直接返回（防抖）。'''
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self._run, daemon=True, name='weather-refresh').start()

    def _run(self) -> None:
        try:
            cities = self.db.distinct_cities()
            if not cities:
                with self._lock:
                    self._refreshing = False
                return
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                results = [r for r in pool.map(fetch_city, cities) if r]
            if results:
                self.db.upsert_weather(results)
                log.info('天气更新完成：%d/%d 个城市', len(results), len(cities))
            else:
                log.warning('天气更新失败：0/%d 个城市（网络或数据源异常）', len(cities))
        finally:
            with self._lock:
                self._refreshing = False
