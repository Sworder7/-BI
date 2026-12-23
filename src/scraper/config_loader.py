"""配置加载与校验（config.ini，标准库 configparser，无第三方依赖）。

抓取模式（config.ini → site.mode）：
- mock         内置演示数据，无需凭证即可联调全链路；
- pzcatering   餐行健·品智连锁餐饮运营系统真实抓取（登录 + 门店清单 + AR 报表链路）。

JSON 形式的字典项在 INI 中按单行 JSON 对象填写。敏感项支持环境变量覆盖：
POS_USERNAME、POS_PASSWORD、POS_WEBHOOK_URL。

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

import configparser
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
              'AppleWebKit/537.36 (KHTML, like Gecko) '
              'Chrome/124.0.0.0 Safari/537.36')
VALID_MODES = ('mock', 'pzcatering')


@dataclass
class LoginConfig:
    page_url: str = '/login.do'
    url: str = '/valid.do'
    method: str = 'POST'
    username: str = ''
    password: str = ''
    extra_fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class SiteConfig:
    name: str = '门店营业额监控'
    base_url: str = ''
    ar_url: str = ''
    mode: str = 'mock'
    timeout: int = 20
    retry: int = 3
    # 请求限速与熔断（保护餐行健服务器）：最小请求间隔秒、连续失败阈值、冷却秒
    request_interval: float = 0.15
    circuit_failure_threshold: int = 15
    circuit_cooldown: float = 60.0
    user_agent: str = DEFAULT_UA
    report_name: str = '421BusinessDailyNew'
    brand_id: str = '1'
    language: str = '1:zh_CN'
    datetype: str = '1'
    shifttypeid: str = '1'
    time_interval: str = '1'
    statistics_mode: str = '1'
    is_bbill: str = '1'
    oms_url: str = 'http://oms.pinzhikeji.net/pzcatering-oms/'
    store_name_prefix: str = '十尾鲜'
    store_exclude_keywords: list[str] = field(
        default_factory=lambda: ['炙座', '测试'])
    login: LoginConfig = field(default_factory=LoginConfig)


@dataclass
class ScheduleConfig:
    interval_minutes: int = 30
    run_on_start: bool = True
    fetch_days: int = 2
    workers: int = 6
    backfill_days: int = 30
    # 回填分批保护：每批天数、批间休息秒、每批抓取线程数上限
    backfill_batch_days: int = 7
    backfill_batch_pause: float = 10.0
    backfill_workers: int = 3
    # 夜间静默时段：每天 [quiet_start_hour, quiet_end_hour) 不执行自动抓取
    # （含启动首轮抓取）；跨午夜如 23→6 表示 23:00 至次日 06:00。手动抓取不受限。
    quiet_start_hour: int = 23
    quiet_end_hour: int = 6


@dataclass
class AlertConfig:
    webhook_url: str = ''
    wow_drop_warning: float = 0.2
    wow_drop_critical: float = 0.3
    zero_revenue: bool = True


@dataclass
class WebConfig:
    host: str = '0.0.0.0'
    port: int = 5000


@dataclass
class AuthConfig:
    """账号与访问控制。"""
    allow_register: bool = True
    default_role: str = 'viewer'
    trust_ips: list[str] = field(default_factory=list)


@dataclass
class DisplayConfig:
    period_days: int = 30
    refresh_seconds: int = 30


@dataclass
class MapConfig:
    """区域地图展示配置：仅支持合规地图服务商（腾讯位置服务）。"""
    provider: str = 'tencent'
    key: str = ''
    center_lat: float = 31.2
    center_lng: float = 119.6
    zoom: int = 7


@dataclass
class RatingsConfig:
    """平台评分抓取配置：商家后台 Cookie（美团/点评共用，抖音来客独立）。"""
    enabled: bool = True
    cookies_meituan: str = ''
    cookies_douyin: str = ''


@dataclass
class MysqlConfig:
    """MySQL 持久化同步配置：本地 SQLite 为运行主库，MySQL 为定时持久化副本。"""
    enabled: bool = False
    host: str = '127.0.0.1'
    port: int = 3306
    user: str = 'shixian_bi'
    password: str = ''
    database: str = 'shixian_bi'
    sync_interval_minutes: int = 30


@dataclass
class ReportConfig:
    """日报快报配置：生成门店营收/储值 TOP10 快报图并发送到微信置顶群。"""
    # 仅作日志标签；实际目标固定为微信会话列表置顶第一项，不按群名匹配
    wechat_group: str = ''
    # 日报保存目录；留空则使用桌面「日报」文件夹
    save_dir: str = ''
    # 生成后是否自动尝试微信发送
    auto_send: bool = True


@dataclass
class AppConfig:
    site: SiteConfig
    schedule: ScheduleConfig
    alert: AlertConfig
    web: WebConfig
    display: DisplayConfig
    map: MapConfig
    auth: AuthConfig = field(default_factory=AuthConfig)
    ratings: RatingsConfig = field(default_factory=RatingsConfig)
    mysql: MysqlConfig = field(default_factory=MysqlConfig)
    report: ReportConfig = field(default_factory=ReportConfig)


def _json_dict(parser: configparser.ConfigParser, section: str,
               option: str) -> dict:
    raw = (parser.get(section, option, fallback='') or '').strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError(f'config.ini [{section}] {option} 应为 JSON 对象')
        return value
    except json.JSONDecodeError as exc:
        raise ValueError(
            f'config.ini [{section}] {option} 不是合法 JSON：{exc}') from exc


def _int(parser: configparser.ConfigParser, section: str, option: str,
         default: int) -> int:
    try:
        return parser.getint(section, option, fallback=default)
    except ValueError as exc:
        raise ValueError(
            f'config.ini [{section}] {option} 应为整数：{exc}') from exc


def _float(parser: configparser.ConfigParser, section: str, option: str,
           default: float) -> float:
    try:
        return parser.getfloat(section, option, fallback=default)
    except ValueError as exc:
        raise ValueError(
            f'config.ini [{section}] {option} 应为数值：{exc}') from exc


def _bool(parser: configparser.ConfigParser, section: str, option: str,
          default: bool) -> bool:
    try:
        return parser.getboolean(section, option, fallback=default)
    except ValueError as exc:
        raise ValueError(
            f'config.ini [{section}] {option} 应为 true/false：{exc}') from exc


def _csv_list(parser: configparser.ConfigParser, section: str,
              option: str) -> list[str]:
    raw = (parser.get(section, option, fallback='') or '').strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(',') if item.strip()]


def load_config(path: str | Path) -> AppConfig:
    """读取并校验 config.ini。"""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f'配置文件不存在：{path}')
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding='utf-8')
    login = LoginConfig(
        page_url=parser.get('login', 'page_url', fallback='/login.do'),
        url=parser.get('login', 'url', fallback='/valid.do'),
        method=parser.get('login', 'method', fallback='POST'),
        username=parser.get('login', 'username', fallback=''),
        password=parser.get('login', 'password', fallback=''),
        extra_fields=_json_dict(parser, 'login', 'extra_fields'),
    )
    site = SiteConfig(**{
        'name': parser.get('site', 'name', fallback='门店营业额监控'),
        'base_url': parser.get('site', 'base_url', fallback=''),
        'ar_url': parser.get('site', 'ar_url', fallback=''),
        'mode': parser.get('site', 'mode', fallback='mock'),
        'timeout': _int(parser, 'site', 'timeout', 20),
        'retry': _int(parser, 'site', 'retry', 3),
        'request_interval': _float(parser, 'site', 'request_interval', 0.15),
        'circuit_failure_threshold': _int(parser, 'site', 'circuit_failure_threshold', 15),
        'circuit_cooldown': _float(parser, 'site', 'circuit_cooldown', 60.0),
        'user_agent': parser.get('site', 'user_agent', fallback=DEFAULT_UA),
        'report_name': parser.get('site', 'report_name',
                                  fallback='421BusinessDailyNew'),
        'brand_id': parser.get('site', 'brand_id', fallback='1'),
        'language': parser.get('site', 'language', fallback='1:zh_CN'),
        'datetype': parser.get('site', 'datetype', fallback='1'),
        'shifttypeid': parser.get('site', 'shifttypeid', fallback='1'),
        'time_interval': parser.get('site', 'time_interval', fallback='1'),
        'oms_url': parser.get(
            'site', 'oms_url', fallback='http://oms.pinzhikeji.net/pzcatering-oms/'),
        'statistics_mode': parser.get('site', 'statistics_mode', fallback='1'),
        'is_bbill': parser.get('site', 'is_bbill', fallback='1'),
        'store_name_prefix': parser.get('site', 'store_name_prefix',
                                        fallback='十尾鲜'),
        'store_exclude_keywords':
            _csv_list(parser, 'site', 'store_exclude_keywords')
            or ['炙座', '测试'],
        'login': login,
    })
    schedule = ScheduleConfig(
        interval_minutes=_int(parser, 'schedule', 'interval_minutes', 30),
        run_on_start=_bool(parser, 'schedule', 'run_on_start', True),
        fetch_days=_int(parser, 'schedule', 'fetch_days', 2),
        workers=_int(parser, 'schedule', 'workers', 6),
        backfill_days=_int(parser, 'schedule', 'backfill_days', 30),
        backfill_batch_days=max(1, _int(parser, 'schedule', 'backfill_batch_days', 7)),
        backfill_batch_pause=max(0.0, _float(parser, 'schedule', 'backfill_batch_pause', 10.0)),
        backfill_workers=max(1, _int(parser, 'schedule', 'backfill_workers', 3)),
        quiet_start_hour=max(0, min(23, _int(parser, 'schedule', 'quiet_start_hour', 23))),
        quiet_end_hour=max(0, min(23, _int(parser, 'schedule', 'quiet_end_hour', 6))),
    )
    alert = AlertConfig(
        webhook_url=parser.get('alert', 'webhook_url', fallback=''),
        wow_drop_warning=_float(parser, 'alert', 'wow_drop_warning', 0.2),
        wow_drop_critical=_float(parser, 'alert', 'wow_drop_critical', 0.4),
        zero_revenue=_bool(parser, 'alert', 'zero_revenue', True),
    )
    web = WebConfig(
        host=parser.get('web', 'host', fallback='0.0.0.0'),
        port=_int(parser, 'web', 'port', 5000),
    )
    auth = AuthConfig(
        allow_register=_bool(parser, 'auth', 'allow_register', True),
        default_role=parser.get('auth', 'default_role', fallback='viewer'),
        trust_ips=_csv_list(parser, 'auth', 'trust_ips'),
    )
    display = DisplayConfig(
        period_days=_int(parser, 'display', 'period_days', 30),
        refresh_seconds=_int(parser, 'display', 'refresh_seconds', 30),
    )
    site.login.username = os.environ.get('POS_USERNAME', site.login.username)
    site.login.password = os.environ.get('POS_PASSWORD', site.login.password)
    alert.webhook_url = os.environ.get('POS_WEBHOOK_URL', alert.webhook_url)
    map_cfg = MapConfig(
        provider=(parser.get('map', 'provider', fallback='tencent')
                  or 'tencent').strip().lower(),
        key=(parser.get('map', 'key', fallback='') or '').strip(),
        center_lat=float(parser.get('map', 'center_lat', fallback='31.20')
                         or 31.2),
        center_lng=float(parser.get('map', 'center_lng', fallback='119.60')
                         or 119.6),
        zoom=_int(parser, 'map', 'zoom', 7),
    )
    _validate(site)
    ratings = RatingsConfig(
        enabled=_bool(parser, 'ratings', 'enabled', True),
        cookies_meituan=(parser.get('ratings', 'cookies_meituan', fallback='')
                         or '').strip(),
        cookies_douyin=(parser.get('ratings', 'cookies_douyin', fallback='')
                        or '').strip(),
    )
    mysql = MysqlConfig(
        enabled=_bool(parser, 'mysql', 'enabled', False),
        host=(parser.get('mysql', 'host', fallback='127.0.0.1') or '127.0.0.1').strip(),
        port=_int(parser, 'mysql', 'port', 3306),
        user=(parser.get('mysql', 'user', fallback='shixian_bi') or 'shixian_bi').strip(),
        password=parser.get('mysql', 'password', fallback='') or '',
        database=(parser.get('mysql', 'database', fallback='shixian_bi')
                  or 'shixian_bi').strip(),
        sync_interval_minutes=max(1, _int(parser, 'mysql', 'sync_interval_minutes', 30)),
    )
    report = ReportConfig(
        wechat_group=(parser.get('report', 'wechat_group', fallback='') or '').strip(),
        save_dir=(parser.get('report', 'save_dir', fallback='') or '').strip(),
        auto_send=_bool(parser, 'report', 'auto_send', True),
    )
    return AppConfig(site=site, schedule=schedule, alert=alert, web=web,
                     display=display, map=map_cfg, auth=auth, ratings=ratings,
                     mysql=mysql, report=report)


def _validate(site: SiteConfig) -> None:
    mode = (site.mode or '').lower()
    if mode not in VALID_MODES:
        raise ValueError(
            f'site.mode 只能是 {VALID_MODES} 之一，当前为：{site.mode}')
    if mode == 'mock':
        return
    if not site.base_url:
        raise ValueError('pzcatering 模式必须配置 site.base_url（主站地址）')
    if not site.ar_url:
        raise ValueError('pzcatering 模式必须配置 site.ar_url（AR 报表服务地址）')
    if not site.login.username or not site.login.password:
        raise ValueError(
            '请配置 login 的账号密码（或设置环境变量 POS_USERNAME / POS_PASSWORD）')
