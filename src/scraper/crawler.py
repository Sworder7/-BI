# Source Generated with Decompyle++
# File: scraper/crawler.pyc (Python 3.12)

'''爬虫：演示数据生成 + 餐行健·品智系统真实抓取。

模式（config.ini → site.mode）：
- mock        内置演示数据；
- pzcatering  餐行健真实抓取：
                1. 主站会话登录（GET login.do → POST valid.do）；
                2. 门店清单（POST reportQueryCondition/getOgnNew.do）；
                3. AR 报表链路逐门店逐日抓取（ReportWebService.asmx：
                   OpenReport → SetParameters → RunReportEx → GetStatus
                   → GetRenderedReportLink → 拉取 XML 渲染结果）。

工程约束（实测结论）：
- AR 服务（8800 端口）与主站（8899 端口）虽同 IP，但复用登录过主站的
  Session 请求 AR 会稳定返回 Tomcat 404，因此 AR 走独立线程本地会话；
- AR 服务存在间歇性 404，所有 ASMX 调用均带指数退避重试；
- 营业日报表按日期范围合并总计，逐日数据必须按「单门店 + 单日」逐次跑；
  同一 token 重复换参无效，每次需重新 OpenReport。
'''
from __future__ import annotations
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Optional

import requests
from closed_stores import CLOSED_STORE_NAMES
from scraper.config_loader import SiteConfig
from scraper.logging_setup import get_logger
from scraper.ratelimit import ThrottledAdapter, configure as configure_rate_limit

log = get_logger('crawler')
MOCK_DAYS = 30
BIZ_TYPE_MAP = {'2': '直营', '3': '加盟', '4': '联营'}
KEY_ROWS = {
    'revenue_gross': '收入合计',
    'revenue_net': '实收合计',
    'dish_revenue': '菜品合计',
    'discount_amount': '优免合计',
}
CATEGORY_ROWS = ['锅底', '餐标', '线上特惠套餐', '单点小食']
PAYMENT_ROWS = [
    '微信支付实收',
    '支付宝支付实收',
    '新美大实收',
    '抖音券实收',
    '会员预存实收',
    '交通银行单人自助实收',
    '云闪付实收',
    '美团外卖实收',
    '淘宝闪购实收',
    '高德券实收',
]
RECHARGE_REPORT = '43CityPayMentSummary'
RECHARGE_TYPES = '3,1,2'
RECHARGE_CHANNELS = '3,16,17,1,6,10,12'
RECHARGE_CZLY = '收银系统,微信点餐小程序,会员卡小程序,微生活软POS,微生活硬POS,商家后台'


class CrawlerError(Exception):
    '''抓取流程异常（登录失败、页面结构变化、数据为空等）。'''
    pass


@dataclass
class RevenueRow:
    '''单条营业额记录（门店 × 营业日）。'''
    store_id: str
    store_name: str
    biz_date: str
    revenue: float
    orders: int
    avg_ticket: float
    source: str = 'pzcatering'
    revenue_gross: float = 0
    dish_revenue: float = 0
    discount_amount: float = 0
    tables: int = 0
    guests: int = 0
    open_rate: Optional[float] = None
    seat_rate: Optional[float] = None
    biz_type: str = ''
    # None 表示本轮充值报表抓取失败（保留库中旧值）；0 表示报表确认当日无充值
    recharge: Optional[float] = None
    recharge_count: Optional[int] = None
    categories: dict[str, float] = field(default_factory=dict)
    payments: dict[str, float] = field(default_factory=dict)


MOCK_STORES: list[tuple[str, str, float]] = [
    ('s01', '十尾鲜·常州武进科教城店', 18500),
    ('s02', '十尾鲜·金华银泰店', 15200),
    ('s03', '十尾鲜·杭州湖滨银泰店', 24300),
    ('s04', '十尾鲜·苏州圆融店', 19800),
    ('s05', '十尾鲜·南京新城市店', 17600),
    ('s06', '十尾鲜·宁波天一店', 21000),
    ('s07', '十尾鲜·无锡恒隆店', 16400),
    ('s08', '十尾鲜·上海五角场店', 26800),
    ('s09', '十尾鲜·合肥之心城店', 14300),
    ('s10', '十尾鲜·温州万象城店', 18900),
    ('s11', '十尾鲜·嘉兴万达店', 13500),
    ('s12', '十尾鲜·绍兴银泰店', 15800),
]


def _to_float(value: Any) -> float:
    '''宽松数值解析：剥离货币符号、千分位等非数字字符。'''
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r'[^\d.\-]', '', str(value))
    if cleaned in ('', '-', '.', '.-', '-.'):
        return 0
    try:
        return float(cleaned)
    except ValueError:
        return 0


def _to_int(value: Any) -> int:
    return int(round(_to_float(value)))


def _pct(value: Any) -> Optional[float]:
    """'49.36%' → 0.4936；无法解析返回 None。"""
    text = str(value or '').strip().rstrip('%')
    if not text:
        return None
    try:
        return float(text) / 100
    except ValueError:
        return None


@dataclass
class StoreInfo:
    store_id: str
    store_name: str
    biz_type: str = ''


class PosCrawler:
    '''演示数据爬虫（mock 模式）。'''

    def __init__(self, cfg: SiteConfig):
        self.cfg = cfg

    def fetch_revenue(self) -> list[RevenueRow]:
        return self._fetch_mock()

    def fetch_with_retry(self, attempts: Optional[int] = None) -> list[RevenueRow]:
        rows = self.fetch_revenue()
        if not rows:
            raise CrawlerError('演示数据生成结果为空')
        return rows

    def _fetch_mock(self) -> list[RevenueRow]:
        rng = random.Random(20261023)
        today = date.today()
        rows = []
        for store_id, name, base in MOCK_STORES:
            for offset in range(MOCK_DAYS - 1, -1, -1):
                biz = today - timedelta(days=offset)
                factor = 1.28 if biz.weekday() >= 5 else 1
                factor *= rng.uniform(0.86, 1.14)
                if store_id == 's01' and offset <= 2:
                    factor *= {0: 0.52, 1: 0.56, 2: 0.6}[offset]
                if store_id == 's02' and offset <= 2:
                    factor *= {0: 0.74, 1: 0.77, 2: 0.8}[offset]
                revenue = round(base * factor, 2)
                ticket = rng.uniform(45.9, 62)
                orders = max(1, int(revenue / ticket))
                recharge = round(rng.uniform(0, 1) ** 2 * 6000, 2)
                rows.append(RevenueRow(store_id, name, biz.isoformat(), revenue,
                                       orders, round(revenue / orders, 2), 'mock',
                                       recharge=recharge,
                                       recharge_count=int(recharge // 300)))
        return rows


class PzcateringCrawler:
    '''餐行健·品智系统爬虫：登录、门店清单、AR 报表逐店逐日抓取。'''

    def __init__(self, cfg: SiteConfig, workers: int = 6):
        self.cfg = cfg
        self.workers = max(1, min(int(workers), 12))
        # 配置全局请求限速闸门（进程级共享，所有会话统一节流与熔断）
        configure_rate_limit(min_interval=cfg.request_interval,
                             failure_threshold=cfg.circuit_failure_threshold,
                             cooldown=cfg.circuit_cooldown)
        self._main = requests.Session()
        self._main.headers.update({'User-Agent': cfg.user_agent})
        self._main.mount('http://', ThrottledAdapter())
        self._main.mount('https://', ThrottledAdapter())
        self._local = threading.local()
        self._stores = None
        self._login_lock = threading.Lock()
        self._logged_in = False

    def _main_url(self, path: str) -> str:
        return self.cfg.base_url.rstrip('/') + '/' + path.lstrip('/')

    def login(self) -> None:
        '''登录主站；已登录则跳过。失败抛 CrawlerError。'''
        with self._login_lock:
            if self._logged_in:
                return
            last_error = CrawlerError('未知错误')
            for attempt in range(1, 4):
                try:
                    self._main.get(self._main_url(self.cfg.login.page_url),
                                   timeout=self.cfg.timeout)
                    payload = dict(self.cfg.login.extra_fields or {})
                    payload['username'] = self.cfg.login.username
                    payload['password'] = self.cfg.login.password
                    resp = self._main.post(self._main_url(self.cfg.login.url),
                                           data=payload,
                                           headers={'X-Requested-With': 'XMLHttpRequest'},
                                           timeout=self.cfg.timeout)
                    if resp.status_code >= 400:
                        raise CrawlerError(f'登录接口返回 HTTP {resp.status_code}')
                    result = resp.json()
                    if result.get('result') != 1:
                        raise CrawlerError(f'登录失败：{result.get("message") or result}')
                    self._logged_in = True
                    log.info('餐行健登录成功：%s', self.cfg.login.username)
                    return
                except ValueError:
                    raise CrawlerError('登录响应不是 JSON，可能被防火墙或验证码拦截')
                except (requests.RequestException, CrawlerError) as exc:
                    last_error = exc
                    if attempt < 3:
                        time.sleep(2 ** attempt)
            raise last_error

    def ensure_session(self) -> None:
        if not self._logged_in:
            self.login()

    def _ar_session(self) -> requests.Session:
        '''线程本地 AR 会话：不复用登录过主站的 Session（实测会 404）。'''
        sess = getattr(self._local, 'session', None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({'User-Agent': self.cfg.user_agent})
            sess.mount('http://', ThrottledAdapter())
            sess.mount('https://', ThrottledAdapter())
            self._local.session = sess
        return sess

    def _ar_post(self, op: str, payload: dict, timeout: Optional[int] = None) -> dict:
        '''调用 ASMX 操作，带指数退避重试；返回响应中的 d 字段。'''
        url = self.cfg.ar_url.rstrip('/') + '/' + op
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        timeout = timeout or self.cfg.timeout
        last_error = CrawlerError('未知错误')
        for attempt in range(1, self.cfg.retry + 2):
            sess = self._ar_session()
            try:
                resp = sess.post(url, json=payload, headers=headers, timeout=timeout)
                if resp.status_code >= 500:
                    raise CrawlerError(f'{op} 返回 HTTP {resp.status_code}')
                if not resp.text.strip().startswith('{'):
                    self._local.session = None
                    raise CrawlerError(f'{op} 返回非 JSON（HTTP {resp.status_code}）')
                data = resp.json()
                if 'd' not in data:
                    raise CrawlerError(f'{op} 响应缺少 d 字段')
                return data['d']
            except (requests.RequestException, CrawlerError, ValueError) as exc:
                last_error = exc
                if attempt <= self.cfg.retry:
                    time.sleep(min(2 ** attempt + random.random(), 15))
        raise CrawlerError(f'{op} 重试 {self.cfg.retry} 次后仍失败：{last_error}')

    def fetch_stores(self, force: bool = False) -> list[StoreInfo]:
        '''拉取门店清单并按品牌/关键词过滤；结果带缓存。'''
        if self._stores is not None and not force:
            return self._stores
        self.ensure_session()
        form = {
            'ppid': self.cfg.brand_id,
            'jyms': '',
            'mdtype': '',
            'qyid': '',
            'qyids': '',
            'ywlx': '',
            'syid': '',
            'tableCategory': '',
            'shifttypeid': self.cfg.shifttypeid,
            'fsid': '',
            'stid': '',
            'datatype': '',
            'datetype': self.cfg.datetype,
            'menustarttime': '',
            'menuendtime': '',
            'mdsid': '',
            'sysid': '',
            **{'fssid': '', 'ywlxs': '', 'reservation': ''},
        }
        resp = self._main.post(self._main_url('/reportQueryCondition/getOgnNew.do'),
                               data=form,
                               headers={'X-Requested-With': 'XMLHttpRequest'},
                               timeout=self.cfg.timeout)
        resp.raise_for_status()
        try:
            items = resp.json()
        except ValueError:
            raise CrawlerError('门店清单接口返回非 JSON')
        if not isinstance(items, list):
            raise CrawlerError('门店清单接口结构异常')
        stores = []
        for item in items:
            name = str(item.get('name') or '').strip()
            sid = str(item.get('id') or '').strip()
            if not sid or not name:
                continue
            if self.cfg.store_name_prefix and not name.startswith(self.cfg.store_name_prefix):
                continue
            if any(kw and kw in name for kw in self.cfg.store_exclude_keywords):
                continue
            # 已闭店门店：抓取源头直接跳过（含从未入库、一直白抓的门店）
            if name in CLOSED_STORE_NAMES:
                continue
            stores.append(StoreInfo(sid, name, BIZ_TYPE_MAP.get(str(item.get('ogntype')), '')))
        if not stores:
            raise CrawlerError('门店清单为空，请检查 store_name_prefix / store_exclude_keywords 配置')
        self._stores = stores
        log.info('门店清单获取成功：%d 家', len(stores))
        return stores

    def _build_param(self, store_id: str, biz_date: str) -> str:
        '''构造 AR 报表 parameter 序列化串（与浏览器表单序列化一致）。'''
        return (f'mdsid={store_id}&sysid=&fssid=&ywlxs=&menustarttime={biz_date}'
                f'&menuendtime={biz_date}&ppid={self.cfg.brand_id}&mdid={store_id}'
                f'&shifttypeid={self.cfg.shifttypeid}&datetype={self.cfg.datetype}'
                f'&reservation=&timeInterval={self.cfg.time_interval}'
                f'&statisticsMode={self.cfg.statistics_mode}&isBbill={self.cfg.is_bbill}')

    def _ar_release(self, token: str) -> None:
        '''尽力释放 AR 渲染 token。

        lifeTime=600 秒内 token 在服务端持续占用渲染槽；批量抓取 160 个
        任务不释放会把槽占满，导致后续报表（如充值大表）排队渲染超时。
        释放接口名随服务端版本而异，逐个尝试、失败静默（不影响主流程）。
        '''
        for op in ('CloseReport', 'DisposeReport', 'DeleteReport', 'Close'):
            try:
                self._ar_post(op, {'token': token}, timeout=10)
                return
            except Exception:
                continue

    def fetch_store_day(self, store: StoreInfo, biz_date: str) -> Optional[RevenueRow]:
        '''抓取单门店单营业日数据；报表无数据返回 None。'''
        params = [
            {'Name': 'statisticsMode', 'Value': self.cfg.statistics_mode},
            {'Name': 'statisticfree', 'Value': '1'},
            {'Name': 'parameter', 'Value': self._build_param(store.store_id, biz_date)},
            {'Name': 'startDate', 'Value': biz_date},
            {'Name': 'endDate', 'Value': biz_date},
            {'Name': 'timeInterval', 'Value': self.cfg.time_interval},
            {'Name': 'iswaimai', 'Value': 0},
            {'Name': 'isBbill', 'Value': int(self.cfg.is_bbill)},
            {'Name': 'language', 'Value': self.cfg.language},
            {'Name': 'shifttypeid', 'Value': self.cfg.shifttypeid},
            {'Name': 'timestamp', 'Value': str(uuid.uuid4())},
        ]
        opened = self._ar_post('OpenReport', {
            'version': 4,
            'culture': 'en_US',
            'reportPath': self.cfg.report_name,
            'acceptedFormats': [8],
            'lifeTime': 90,
        })
        token = opened.get('Token')
        if not token:
            raise CrawlerError('OpenReport 未返回 Token')
        try:
            self._ar_post('SetParameters', {'token': token, 'parametersSetAtClient': params})
            self._ar_post('RunReportEx', {'token': token, 'settings': '{"RenderMode":"Galley"}'},
                          timeout=max(self.cfg.timeout, 60))
            # 先查后睡：RunReportEx 返回后单店小报表通常已渲染完成，首轮直接查
            # 可省去固定 0.6s 空等。总查询次数上限仍为 30（先查 1 次 + 睡查 29 次），
            # 与旧逻辑一致，GetStatus 请求数绝不增加——纯砍等待，不给餐行健加压。
            for i in range(30):
                if i > 0:
                    time.sleep(0.6)
                status = self._ar_post('GetStatus', {'token': token})
                load_state = status.get('LoadState')
                pages = status.get('AvailablePages', 0)
                if load_state == 2 and pages > 0:
                    break
                if load_state == 2 and pages == 0:
                    return None
                if load_state == 5:
                    log.info('门店 %s %s 无营业数据（报表无数据源），跳过', store.store_name, biz_date)
                    return None
                if load_state == 4:
                    raise CrawlerError('报表渲染被取消')
            else:
                raise CrawlerError('报表渲染超时')
            link = self._ar_post('GetRenderedReportLink', {'token': token})
            uri = (link.get('ReportLink') or {}).get('Uri')
            if not uri:
                raise CrawlerError('未获取到渲染链接')
            resp = self._ar_session().get(uri, timeout=max(self.cfg.timeout, 60))
            resp.raise_for_status()
            return self._parse_report(resp.content, store, biz_date)
        finally:
            self._ar_release(token)

    @staticmethod
    def _parse_report(xml_bytes: bytes, store: StoreInfo, biz_date: str) -> Optional[RevenueRow]:
        '''解析 AR XML 渲染结果；无明细行返回 None（当日无数据）。'''
        text = xml_bytes.decode('utf-8', errors='replace')
        details = []
        for tag in re.findall(r'<Detail\b([^>]*?)/?>', text):
            attrs = {}
            for m in re.finditer(r'(\w+)="([^"]*)"', tag):
                attrs[m.group(1)] = m.group(2)
            if not attrs:
                continue
            details.append(attrs)
        if not details:
            return None
        by_name = {}
        for attrs in details:
            name = attrs.get('TextBox4', '')
            if not name or name in by_name:
                continue
            by_name[name] = attrs

        def amount(row_name: str) -> float:
            attrs = by_name.get(row_name)
            if attrs:
                return _to_float(attrs.get('TextBox7'))
            return 0

        if '实收合计' not in by_name:
            raise CrawlerError('报表结构变化：未找到「实收合计」行')
        totals_text = ''
        for m in re.finditer(r'TextBox19="([^"]*)"', text):
            if '订单数' in m.group(1):
                totals_text = m.group(1)
                break

        def _grab(pattern: str) -> str:
            m = re.search(pattern, totals_text)
            return m.group(1) if m else ''

        orders = _to_int(_grab(r'订单数：\s*([\d.]+)'))
        tables = _to_int(_grab(r'开台桌数：\s*([\d.]+)'))
        guests = _to_int(_grab(r'堂食客流：\s*([\d.]+)'))
        open_rate = _pct(_grab(r'开台率：\s*([\d.]+%)'))
        seat_rate = _pct(_grab(r'上座率：\s*([\d.]+%)'))
        revenue_net = amount('实收合计')
        categories = {name: amount(name) for name in CATEGORY_ROWS if name in by_name}
        payments = {name: amount(name) for name in PAYMENT_ROWS if name in by_name}
        return RevenueRow(**{
            'store_id': store.store_id,
            'store_name': store.store_name,
            'biz_date': biz_date,
            'revenue': round(revenue_net, 2),
            'orders': orders,
            'avg_ticket': round(revenue_net / orders, 2) if orders > 0 else 0,
            'source': 'pzcatering',
            'revenue_gross': round(amount('收入合计'), 2),
            'dish_revenue': round(amount('菜品合计'), 2),
            'discount_amount': round(amount('优免合计'), 2),
            'tables': tables,
            'guests': guests,
            'open_rate': open_rate,
            'seat_rate': seat_rate,
            'biz_type': store.biz_type,
            'categories': categories,
            'payments': payments,
        })

    def fetch_recharge_day(self, biz_date: str,
                           stores: Optional[list[StoreInfo]] = None) -> dict[str, dict[str, float]]:
        '''单次抓取指定营业日的会员充值。

        渲染轮询上限 4 分钟：AR 充值大表（全品牌 80 门店合并）渲染时长
        随服务端负载波动（实测 1 秒～10 分钟以上）。不循环重试——失败
        时本轮该日记 None（入库保留旧值），由下一个 30 分钟周期自动补齐；
        避免单轮抓取被慢渲染拖到半小时以上。'''
        return self._fetch_recharge_day_once(biz_date, stores)

    def _fetch_recharge_day_once(self, biz_date: str,
                                 stores: Optional[list[StoreInfo]] = None) -> dict[str, dict[str, float]]:
        '''抓取单日全部门店的会员充值，返回 {store_id: {count, amount, reward}}。

        报表是品牌级、多门店合并出表，一次调用即可覆盖全部门店，
        因此按「日」调用而非按「门店 × 日」，比营业日报表省两个数量级。

        口径：`parameter` 串不带 `payid`（表示全部支付方式）。带上 payid=1
        会只统计单一支付方式，实测同窗口由 58 家 / 256,078.10 元坍缩为
        43 家 / 62,851.80 元。
        '''
        self.ensure_session()
        if stores is None:
            stores = self.fetch_stores()
        if not stores:
            return {}
        mdid = ','.join(s.store_id for s in stores)
        params = [
            {'Name': 'haszb', 'Value': 0},
            {'Name': 'parameter',
             'Value': f'mdid={mdid}&exchangetype={RECHARGE_TYPES}&exchangechannel={RECHARGE_CHANNELS}'},
            {'Name': 'startDate', 'Value': biz_date},
            {'Name': 'endDate', 'Value': biz_date},
            {'Name': 'language', 'Value': '1:zh_CN'},
            {'Name': 'timestamp', 'Value': str(uuid.uuid4())},
            {'Name': 'ctognid', 'Value': mdid},
            {'Name': 'ctpayid', 'Value': ''},
            {'Name': 'sourceType', 'Value': 0},
            {'Name': 'czlyPar', 'Value': RECHARGE_CZLY},
            {'Name': 'omsUrl', 'Value': self.cfg.oms_url},
        ]
        opened = self._ar_post('OpenReport', {
            'version': 4,
            'culture': 'en_US',
            'reportPath': RECHARGE_REPORT,
            'acceptedFormats': [8],
            'lifeTime': 90,
        })
        token = opened.get('Token')
        if not token:
            raise CrawlerError('充值报表 OpenReport 未返回 Token')
        log.info('会员充值 %s：报表已打开，提交渲染参数', biz_date)
        try:
            self._ar_post('SetParameters', {'token': token, 'parametersSetAtClient': params})
            self._ar_post('RunReportEx', {'token': token, 'settings': '{"RenderMode":"Galley"}'},
                          timeout=max(self.cfg.timeout, 90))
            # 全品牌 80 门店合并大表渲染时长波动大（服务端负载时段相关），
            # 轮询上限 4 分钟；超时失败不拖累整体抓取，下一周期自动补齐
            for i in range(120):
                time.sleep(2.0)
                status = self._ar_post('GetStatus', {'token': token})
                load_state = status.get('LoadState')
                if i in (0, 4, 14, 29, 59, 119):
                    log.info('会员充值 %s 渲染中：%ds LoadState=%s Pages=%s',
                             biz_date, (i + 1) * 2, load_state, status.get('AvailablePages'))
                # 渲染完成：LoadState=2 且已有页（实测秒级即完成，此前缺失
                # 该分支导致渲染早就结束却空轮询到超时，是充值慢的根因）
                if load_state == 2 and status.get('AvailablePages'):
                    break
                # LoadState=2 无页 / LoadState=5 无数据源：平台未出数或报表
                # 不可用，并非「当日全品牌 0 充值」。此前返回空 dict 会被
                # 上层当成「报表确认无充值」把全部门店写 0，覆盖已有真实
                # 值（2026-11-22 储值 79,572 元即因此被清零）。改为抛异常，
                # 上层记 None → 入库保留旧值，下个周期自动重试。
                if load_state == 2 and not status.get('AvailablePages'):
                    raise CrawlerError('会员充值报表渲染完成但无数据页（平台未出数，保留旧值）')
                if load_state == 5:
                    log.info('会员充值报表 %s 无数据源，本轮保留库中旧值', biz_date)
                    raise CrawlerError('会员充值报表无数据源（平台未出数，保留旧值）')
                if load_state == 4:
                    raise CrawlerError('会员充值报表渲染被取消')
            else:
                raise CrawlerError('会员充值报表渲染超时')
            link = self._ar_post('GetRenderedReportLink', {'token': token})
            uri = (link.get('ReportLink') or {}).get('Uri')
            if not uri:
                raise CrawlerError('会员充值报表未获取到渲染链接')
            resp = self._ar_session().get(uri, timeout=max(self.cfg.timeout, 60))
            resp.raise_for_status()
            by_name = self._parse_recharge(resp.content)
            if not by_name:
                raise CrawlerError('会员充值报表渲染有页但解析为空（保留旧值）')
            log.info('会员充值 %s：渲染完成，解析到 %d 家门店', biz_date, len(by_name))
            return {s.store_id: by_name[s.store_name] for s in stores if s.store_name in by_name}
        finally:
            self._ar_release(token)

    # 会员充值档位（报表「6.12.2」支付方式子块 TextBox25=单笔金额）
    RECHARGE_TIERS = ('200', '300', '500', '598', 'other')

    @staticmethod
    def _tier_of(amount: float) -> str:
        '''单笔充值金额 → 档位；200/300/500/598 精确匹配，其余归「其他档」。'''
        key = f'{amount:g}'
        return key if key in PzcateringCrawler.RECHARGE_TIERS[:4] else 'other'

    @classmethod
    def _parse_recharge(cls, xml_bytes: bytes) -> dict[str, dict[str, float]]:
        '''解析会员充值汇总表 XML，返回 {门店名称: {count, amount, reward, tiers}}。

        行结构：TextBox13=门店名称、TextBox3=充值笔数、TextBox11 连续三段
        「充值实收额 / 奖励金额 / 充值金额」，取最后一段为净充值金额。
        档位来源：每门店在 Tablix1_支付方式1_Collection 子块中按支付方式列出
        单笔充值（TextBox12=笔数、TextBox25=金额），按金额归入 200/300/500/598/其他档。
        子块顺序与门店行顺序一一对应（最后一块为合计，忽略）。
        '''
        text = xml_bytes.decode('utf-8-sig', errors='replace')
        if '<Tablix1_RowGroup1_Collection>' not in text:
            return {}
        segment = text.split('<Tablix1_RowGroup1_Collection>', 1)[1]
        segment = segment.split('</Tablix1_RowGroup1_Collection>', 1)[0]
        rows = re.split(r'<Tablix1_RowGroup1 TextBox15="\d+">', segment)[1:]

        # 支付方式子块：每门店一块（末尾多一块为合计），块内每行 = 一笔充值
        blocks = re.findall(
            r'<Tablix1_支付方式1_Collection>(.*?)</Tablix1_支付方式1_Collection>',
            text, re.S)
        tier_blocks = []
        for block in blocks:
            pairs = re.findall(
                r'TextBox12="([\d.]*)"[^>]*TextBox19="笔数"[^>]*/>'
                r'.*?TextBox25="(-?[\d.]*)"[^>]*TextBox24="金额"', block, re.S)
            counts = {}
            for cnt, amt in pairs:
                c, a = _to_int(cnt), _to_float(amt)
                if c <= 0 or a <= 0:
                    continue
                tier = cls._tier_of(a)
                counts[tier] = counts.get(tier, 0) + c
            tier_blocks.append(counts)

        result = {}
        for idx, body in enumerate(rows):
            name = re.search(r'TextBox13 TextBox13="([^"]*)"', body)
            if not name:
                continue
            count = re.search(r'TextBox3 TextBox3="([\d.]*)"', body)
            amounts = re.findall(r'TextBox11 TextBox11="(-?[\d.]*)"', body)
            net = _to_float(amounts[-1]) if amounts else 0
            reward = _to_float(amounts[1]) if len(amounts) > 1 else 0
            tiers = tier_blocks[idx] if idx < len(tier_blocks) else {}
            result[name.group(1)] = {
                'count': float(_to_int(count.group(1) if count else 0)),
                'amount': round(net, 2),
                'reward': round(reward, 2),
                'tiers': {k: tiers.get(k, 0) for k in cls.RECHARGE_TIERS},
            }
        return result

    def fetch_recharge_tiers_day(self, biz_date: str,
                                 stores: Optional[list[StoreInfo]] = None
                                 ) -> dict[str, dict[str, int]]:
        '''抓取单日会员充值明细（报表 6.12.2 = 4320CityPayMent）。

        返回 {门店名称: {'200':n, '300':n, '500':n, '598':n, 'other':n}}。
        明细表每行一笔充值（TextBox39=充值金额、TextBox51=交易门店），
        按金额精确归入档位；失败抛 CrawlerError，由上层保留旧值。
        '''
        self.ensure_session()
        if stores is None:
            stores = self.fetch_stores()
        if not stores:
            return {}
        mdid = ','.join(s.store_id for s in stores)
        params = [
            {'Name': 'haszb', 'Value': 1},
            {'Name': 'parameter',
             'Value': f'mdid={mdid}&exchangetype={RECHARGE_TYPES}&exchangechannel={RECHARGE_CHANNELS}'},
            {'Name': 'startDate', 'Value': biz_date},
            {'Name': 'endDate', 'Value': biz_date},
            {'Name': 'tjr', 'Value': ''},
            {'Name': 'zffs', 'Value': ''},
            {'Name': 'ctognid', 'Value': ''},
            {'Name': 'ctbillid', 'Value': ''},
            {'Name': 'language', 'Value': '1:zh_CN'},
            {'Name': 'sourceType', 'Value': 0},
            {'Name': 'omsUrl', 'Value': self.cfg.oms_url},
            {'Name': 'czlyPar', 'Value': RECHARGE_CZLY},
            {'Name': 'timestamp', 'Value': str(uuid.uuid4())},
        ]
        opened = self._ar_post('OpenReport', {
            'version': 4, 'culture': 'en_US', 'reportPath': '4320CityPayMent',
            'acceptedFormats': [8], 'lifeTime': 90})
        token = opened.get('Token')
        if not token:
            raise CrawlerError('6.12.2 会员充值明细表 OpenReport 未返回 Token')
        try:
            self._ar_post('SetParameters', {'token': token, 'parametersSetAtClient': params})
            self._ar_post('RunReportEx', {'token': token,
                                          'settings': '{"RenderMode":"Galley"}'},
                          timeout=max(self.cfg.timeout, 180))
            for i in range(120):
                time.sleep(2.0)
                status = self._ar_post('GetStatus', {'token': token})
                load_state = status.get('LoadState')
                if load_state == 2 and status.get('AvailablePages'):
                    break
                if load_state in (4, 5):
                    raise CrawlerError(f'6.12.2 明细表渲染终止（LoadState={load_state}）')
            else:
                raise CrawlerError('6.12.2 明细表渲染超时')
            link = self._ar_post('GetRenderedReportLink', {'token': token})
            uri = (link.get('ReportLink') or {}).get('Uri')
            if not uri:
                raise CrawlerError('6.12.2 明细表未获取到渲染链接')
            resp = self._ar_session().get(uri, timeout=max(self.cfg.timeout, 120))
            resp.raise_for_status()
            parsed = self._parse_recharge_tiers(resp.content)
            if not parsed:
                raise CrawlerError('6.12.2 明细表解析为空')
            log.info('6.12.2 明细 %s：解析到 %d 家门店', biz_date, len(parsed))
            return parsed
        finally:
            self._ar_release(token)

    @staticmethod
    def _parse_recharge_tiers(xml_bytes: bytes) -> dict[str, dict[str, int]]:
        '''解析 6.12.2 充值明细 XML → {门店名: {档位: 笔数}}。'''
        text = xml_bytes.decode('utf-8-sig', errors='replace')
        details = re.findall(r'<Detail ([^>]+)/>', text)
        result: dict[str, dict[str, int]] = {}
        for row in details:
            store = re.search(r'TextBox51="([^"]*)"', row)
            amount = re.search(r'TextBox39="(-?[\d.]*)"', row)
            if not store or not amount:
                continue
            amt = _to_float(amount.group(1))
            if amt <= 0:
                continue
            tier = PzcateringCrawler._tier_of(amt)
            by_tier = result.setdefault(store.group(1),
                                        {k: 0 for k in PzcateringCrawler.RECHARGE_TIERS})
            by_tier[tier] += 1
        return result

    def fetch_recent(self, days: Optional[int] = None, store_ids: Optional[list[str]] = None,
                     workers: Optional[int] = None,
                     on_progress: Optional[Callable[[int, int], None]] = None,
                     on_stage: Optional[Callable[[str, int], None]] = None,
                     batch_days: int = 0, batch_pause: float = 0.0
                     ) -> tuple[list[RevenueRow], list[str]]:
        '''并行抓取全部门店最近 N 天数据（含会员充值回填）；
        返回 (记录列表, 失败详情列表)。

        分批保护：batch_days>0 时把日期切成每批 batch_days 天逐批改抓，
        每批之间休息 batch_pause 秒。这样同一时刻最多只有「批内天数」个
        充值渲染线程与 pool_workers 个营业额任务在跑，避免一次性把 N 天
        × 门店数的海量请求压到餐行健服务器（此前 113 天回填曾一次发
        6600+ 任务导致对方服务器崩溃）。batch_days=0 时保持旧行为（单批）。
        '''
        self.ensure_session()
        stores = self.fetch_stores()
        if store_ids:
            wanted = set(store_ids)
            stores = [s for s in stores if s.store_id in wanted]
        days = days or 1
        today = date.today()
        dates = [(today - timedelta(days=i)).isoformat() for i in range(days)]
        rows: list[RevenueRow] = []
        failures: list[str] = []
        done = 0
        total_tasks = len(dates) * len(stores)
        lock = threading.Lock()
        pool_workers = max(1, min(workers or self.workers, 12))

        # 切批：batch_days<=0 表示不分批（单批=全部日期，兼容日常抓取）
        batch_size = len(dates) if batch_days <= 0 else max(1, int(batch_days))
        batches = [dates[i:i + batch_size] for i in range(0, len(dates), batch_size)]
        log.info('抓取分 %d 批进行（每批至多 %d 天，批间休息 %.1f 秒，并发 %d 线程）',
                 len(batches), batch_size, batch_pause, pool_workers)

        def _work(store: StoreInfo, biz_date: str) -> tuple[Optional[RevenueRow], str]:
            for attempt in (1, 2):
                try:
                    return self.fetch_store_day(store, biz_date), ''
                except Exception as exc:
                    if attempt == 2:
                        return None, f'{store.store_name} {biz_date}: {exc}'
                    time.sleep(1.5)
            return None, ''

        for bi, batch_dates in enumerate(batches):
            if bi > 0 and batch_pause > 0:
                log.info('第 %d/%d 批完成，休息 %.1f 秒后继续（保护服务器）',
                         bi, len(batches), batch_pause)
                time.sleep(batch_pause)
            batch_started = time.time()
            batch_tasks = [(store, d) for d in batch_dates for store in stores]

            # 仅本批日期启动充值渲染线程，避免 113 天一次性铺开 113 个渲染线程
            recharge_jobs = self._start_recharge_jobs(batch_dates, stores)
            with ThreadPoolExecutor(max_workers=pool_workers,
                                    thread_name_prefix='pos-fetch') as pool:
                futures = [pool.submit(_work, s, d) for s, d in batch_tasks]
                for fut in as_completed(futures):
                    row, err = fut.result()
                    with lock:
                        done += 1
                        if row is not None:
                            rows.append(row)
                        if err:
                            failures.append(err)
                        if on_progress:
                            on_progress(done, total_tasks)

            self._collect_recharge(rows, batch_dates, failures,
                                   recharge_jobs, batch_started, on_stage=on_stage)
            log.info('第 %d/%d 批完成：%d 天 × %d 门店，累计成功 %d 条',
                     bi + 1, len(batches), len(batch_dates), len(stores), len(rows))

        rows.sort(key=lambda r: (r.biz_date, r.store_id))
        log.info('批量抓取完成：成功 %d 条，失败 %d 条（%d 门店 × %d 天）',
                 len(rows), len(failures), len(stores), len(dates))
        return rows, failures

    def _start_recharge_jobs(self, dates: list[str],
                             stores: list[StoreInfo]) -> dict[str, threading.Thread]:
        '''与营业额并行启动充值抓取线程（老服务即为并行抓取）：
        充值大表渲染与营业额批量抓取重叠执行，总时长取两者最大值，
        而不是串行相加。结果与异常写入实例级 holder，由 _collect_recharge 收割。'''
        self._recharge_results: dict[str, dict] = {}
        self._recharge_errors: dict[str, Exception] = {}

        def _job(day: str) -> None:
            try:
                self._recharge_results[day] = self.fetch_recharge_day(day, stores)
            except Exception as exc:
                self._recharge_errors[day] = exc

        jobs = {}
        for day in dates:
            t = threading.Thread(target=_job, args=(day,), name=f'recharge-{day}',
                                 daemon=True)
            t.start()
            jobs[day] = t
        return jobs

    def _collect_recharge(self, rows: list[RevenueRow], dates: list[str],
                          failures: list[str],
                          recharge_jobs: dict[str, threading.Thread],
                          started: float,
                          on_stage: Optional[Callable[[str, int], None]] = None) -> None:
        '''等待充值线程结束并把结果直接回填到记录（同进程，与其他数据
        统一参与抓取与快照）。

        2026-11-20 修正历史：
        1. 此前剥离到独立子进程（scripts/fetch_recharge.py）存在时序缺陷
           ——apply_recharge 只能更新已存在记录、且随后 upsert_revenue 用
           默认 0 覆盖充值字段，导致充值反复丢失；
        2. 渲染轮询缺失「LoadState=2 且有页」完成分支，渲染秒级完成却
           空转到超时，是充值慢的根因；
        3. 串行抓取使总时长 = 营业额 + 充值相加，现改为并行取最大值。

        等待预算：自充值线程启动起 360 秒封顶；单日失败记 None，入库时
        保留库中旧值，下个周期自动补齐。'''
        if not rows:
            return
        deadline = started + 360
        for i, day in enumerate(dates):
            t = recharge_jobs.get(day)
            if t is None:
                continue
            if on_stage:
                on_stage(f'会员充值 {day}', 80 + int(i * 12 / max(1, len(dates))))
            t.join(timeout=max(1.0, deadline - time.time()))
            if t.is_alive():
                failures.append(f'会员充值 {day}: 渲染等待超时（本轮保留库中旧值）')
                log.warning('会员充值 %s 等待超时（超过预算 %d 秒），本轮该日充值'
                            '保留库中旧值，下个抓取周期自动重试',
                            day, int(time.time() - started))
                continue
            exc = self._recharge_errors.get(day)
            if exc is not None:
                failures.append(f'会员充值 {day}: {exc}')
                log.warning('会员充值抓取失败 %s：%s（本轮该日充值保留库中旧值，'
                            '下个抓取周期自动重试）', day, exc)
                continue
            got = self._recharge_results.get(day) or {}
            # 全天空结果防御：正常报表至少含部分有充值门店，整天解析为空
            # 说明报表异常而非「全品牌 0 充值」，本轮保留库中旧值
            if not got:
                failures.append(f'会员充值 {day}: 报表解析为空（本轮保留库中旧值）')
                log.warning('会员充值 %s 解析结果为空，本轮全部门店保留库中旧值', day)
                continue
            filled = 0
            for r in rows:
                if r.biz_date != day:
                    continue
                info = got.get(r.store_id)
                if info:
                    r.recharge = round(float(info.get('amount') or 0), 2)
                    r.recharge_count = int(info.get('count') or 0)
                else:
                    # 报表确认该店当日无充值：真实 0
                    r.recharge = 0.0
                    r.recharge_count = 0
                filled += 1
            total_amt = sum(r.recharge or 0 for r in rows if r.biz_date == day)
            log.info('会员充值 %s 已并入本批：%d 家门店，合计 %.2f 元',
                     day, filled, total_amt)
