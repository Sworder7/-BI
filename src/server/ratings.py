# Source Generated with Decompyle++
# File: server/ratings.pyc (Python 3.12)

'''平台评分：商家后台 Cookie 抓取 + Excel/CSV 导入。

platform 取值：meituan（美团）/ dianping（大众点评）/ douyin（抖音）。

数据获取途径（按优先级）：
1. Cookie 自动抓取（RatingsService）：
   - 美团与大众点评共用商家后台（ecom.meituan.com），配置一次 Cookie 即可
     同时拿两个平台评分；抖音走抖音来客（待接入）。
   - 抓取链路：getCityPoiListSimple 拉账号绑定的门店列表（自动获得 poiId，
     无需手工映射）→ queryPoiSummaryPCNew（platform=0 美团 / 1 点评）逐店
     拉评分汇总。
   - 反爬应对：请求需带 mtgsig 签名，由 _h5g/sign.js 在本地 jsdom 中运行
     美团 H5guard 生成，并用 Node fetch 发出（Python TLS 指纹被 WAF 拦截，
     子进程 curl 在打包环境中也不稳定，统一走 node）。运行依赖：本机安装
     Node.js 18+，部署目录包含 _h5g/（sign.js + H5guard.js + node_modules）。
   - poiName 与库内门店名做归一化匹配（去品牌前缀/括号后双向包含，唯一命中
     才入库），未匹配的记录日志。
2. 导入：run.py --ratings-import <xlsx|csv>，按门店名称或 store_id 匹配，
   列支持中文表头（门店名称/美团评分/大众点评评分/抖音评分）。

页面 /api/ratings 只读 store_ratings 表；抓取与导入的刷新节奏与营业额
抓取周期一致（由 run_fetch_cycle 的同频钩子触发）。
'''
from __future__ import annotations
import csv
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path

from scraper.logging_setup import get_logger
from server.database import Database, utc_now_str

log = get_logger('ratings')
PLATFORMS = ('meituan', 'dianping', 'douyin')
PLATFORM_LABELS = {'meituan': '美团', 'dianping': '大众点评', 'douyin': '抖音'}
GW_BASE = 'https://ecom.meituan.com/emis/gw/rpc/'
POI_LIST_METHOD = 'TFeedbackListNewService/getCityPoiListSimple'
SUMMARY_METHOD = 'TFeedbackListNewService/queryPoiSummaryPCNew'
_HEADER_ALIASES = {
    '美团评分': 'meituan',
    '美团': 'meituan',
    '大众点评评分': 'dianping',
    '大众点评': 'dianping',
    '点评评分': 'dianping',
    '抖音评分': 'douyin',
    '抖音': 'douyin',
}


def _parse_rating(value) -> float | None:
    """评分解析：允许 '4.8'、'4.8分'、'4.8/5' 等写法；空/非法返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in ('--', '-', '/'):
        return None
    for token in text.replace('／', '/').split('/'):
        token = token.strip().rstrip('分')
        try:
            num = float(token)
        except ValueError:
            continue
        if 0 <= num <= 5:
            return round(num, 2)
    return None


def _gw_url(method: str, params: dict | None = None) -> str:
    '''拼网关 RPC URL：_tm 毫秒时间戳 + 业务参数 + 安全参数。'''
    query = {'_tm': str(int(time.time() * 1000))}
    if params:
        query.update({k: str(v) for k, v in params.items()})
    query.update({'yodaReady': 'h5', 'csecplatform': '4', 'csecversion': '4.3.0'})
    qs = '&'.join(f'{k}={v}' for k, v in query.items())
    return f'{GW_BASE}{method}?{qs}'


def find_sign_dir() -> Path | None:
    '''定位签名工程 _h5g（含 sign.js / H5guard.js / node_modules）。

    源码运行：项目根/_h5g；打包运行：exe 所在目录/_h5g（build.py 随包复制）。
    '''
    from app_paths import app_root
    here = Path(__file__).resolve().parent.parent
    for cand in (Path(app_root()) / '_h5g', here / '_h5g', here.parent / '_h5g'):
        if not (cand / 'sign.js').exists():
            continue
        if not (cand / 'H5guard.js').exists():
            continue
        return cand
    return None


def _mt_batch(urls: list[str], cookie: str, sign_dir: Path) -> list[dict]:
    '''批量「签名 + 请求」：一次 node 进程完成全部 URL。

    sign.js 请求模式经 Node fetch 发出（TLS 指纹可过美团 WAF，Python 侧
    的 requests/urllib 与部分子进程 curl 会被拦或异常），返回列表元素：
    {status, body, error}。任一签名失败不影响其他 URL。
    '''
    node = shutil.which('node')
    if not node:
        raise RuntimeError('未找到 Node.js，评分抓取需要本机安装 Node.js')
    env = {**os.environ, 'MTG_COOKIE': cookie}
    timeout = 40 + 30 * len(urls)
    proc = subprocess.run([node, str(sign_dir / 'sign.js'), *urls],
                          capture_output=True, encoding='utf-8', errors='replace',
                          timeout=timeout, cwd=str(sign_dir), env=env)
    if proc.returncode != 0:
        raise RuntimeError(f'签名/请求失败（exit {proc.returncode}）：{(proc.stderr or "")[:200]}')
    payload = json.loads((proc.stdout or '').strip())
    results = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(results, list) or len(results) != len(urls):
        raise RuntimeError('请求结果数量与 URL 不符')
    return results


def _norm_name(name: str) -> str:
    '''门店名归一化：去品牌词/括号/分隔符，仅保留核心字。'''
    text = (name or '').strip()
    for word in ('十尾鲜自助小火锅', '十尾鲜', '自助小火锅'):
        text = text.replace(word, '')
    text = re.sub(r'[（）()\s·、，,]', '', text)
    return text


def _match_store_id(poi_name: str, name_map: dict[str, str]) -> str | None:
    '''poiName -> 库内 store_id：归一化后双向包含且唯一命中才匹配。'''
    core = _norm_name(poi_name)
    if not core:
        return None
    hits = []
    for store_name, store_id in name_map.items():
        norm = _norm_name(store_name)
        if not norm:
            continue
        if core in norm or norm in core:
            hits.append(store_id)
    if len(hits) == 1:
        return hits[0]
    return None


def _extract_summary(payload: dict) -> dict:
    '''queryPoiSummaryPCNew 响应 -> {score, review_count, mid_bad_count}；
    无数据返回空 dict。

    响应可能是 {"data": {...}} 或 {"data": {"data": {...}}} 双层嵌套，逐层剥开。
    midBadCount 为中差评数（美团/点评评价统计），缺失时返回 None。
    '''
    obj = payload
    for _ in range(2):
        if isinstance(obj, dict) and isinstance(obj.get('data'), dict) and 'score' not in obj:
            obj = obj['data']
    if not isinstance(obj, dict) or 'score' not in obj:
        return {}
    try:
        score = float(str(obj.get('score', '')).strip())
        if not 0 <= score <= 5:
            return {}
        try:
            review_count = int(str(obj.get('totalCount', '')).strip() or 0)
        except (TypeError, ValueError):
            review_count = None
        try:
            mid_bad = obj.get('midBadCount')
            mid_bad = int(mid_bad) if mid_bad is not None else None
        except (TypeError, ValueError):
            mid_bad = None
        return {'score': round(score, 2), 'review_count': review_count,
                'mid_bad_count': mid_bad}
    except (TypeError, ValueError):
        return {}


class RatingsService:
    '''评分抓取服务：与营业额抓取同频，在后台线程刷新 store_ratings。'''

    def __init__(self, db: Database, cfg):
        self.db = db
        self.cfg = cfg.ratings
        self._lock = threading.Lock()
        self._refreshing = False
        self._status = {
            'meituan': self._blank('meituan'),
            'dianping': self._blank('dianping'),
            'douyin': self._blank('douyin'),
        }

    @staticmethod
    def _blank(platform: str) -> dict:
        return {
            'label': PLATFORM_LABELS[platform],
            'connected': False,
            'last_fetch': None,
            'last_error': None,
            'stores': 0,
        }

    def backend_status(self) -> dict:
        return json.loads(json.dumps(self._status))

    def refresh_async(self) -> None:
        '''后台刷新评分；已有刷新在进行时直接返回（防抖）。'''
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self._run, daemon=True, name='ratings-refresh').start()

    def _run(self) -> None:
        try:
            if not self.cfg.enabled:
                with self._lock:
                    self._refreshing = False
                return
            if self.cfg.cookies_meituan:
                try:
                    summary = self.fetch_meituan_dianping()
                    for platform in ('meituan', 'dianping'):
                        st = self._status[platform]
                        st.update(connected=True, last_fetch=utc_now_str(),
                                  last_error=None, stores=summary['matched'])
                except Exception as exc:
                    for platform in ('meituan', 'dianping'):
                        st = self._status[platform]
                        st.update(last_fetch=utc_now_str(), last_error=str(exc)[:200])
                    log.warning('美团/点评评分抓取失败：%s\n%s', exc, traceback.format_exc())
            else:
                for platform in ('meituan', 'dianping'):
                    self._status[platform]['last_error'] = '未配置 Cookie'
            if self.cfg.cookies_douyin:
                self._status['douyin']['last_error'] = '抖音评分抓取待接入'
        finally:
            with self._lock:
                self._refreshing = False

    def fetch_meituan_dianping(self) -> dict:
        '''拉取账号绑定门店的美团与大众点评评分并入库。

        返回 {pois, matched, unmatched, updated}。
        '''
        cookie = self.cfg.cookies_meituan
        sign_dir = find_sign_dir()
        if not sign_dir:
            raise RuntimeError('未找到签名工程 _h5g（sign.js + H5guard.js）')
        name_map = self.db.store_ids_by_name()
        res = _mt_batch([_gw_url(POI_LIST_METHOD)], cookie, sign_dir)[0]
        if res.get('error'):
            raise RuntimeError(f'门店列表请求失败：{res["error"]}')
        if res.get('status') != 200:
            raise RuntimeError(f'门店列表请求异常：HTTP {res.get("status")}')
        payload = json.loads(res.get('body') or '{}')
        pois = []
        for city in (payload.get('data') or []):
            for poi in (city.get('poiList') or []):
                poi_id = str(poi.get('poiId') or poi.get('poiIdStr') or '').strip()
                if not poi_id:
                    continue
                pois.append({'poi_id': poi_id, 'poi_name': poi.get('poiName', '')})
        if not pois:
            raise RuntimeError('门店列表为空（Cookie 可能已失效或账号无绑定门店）')
        log.info('美团账号绑定 %d 家门店', len(pois))
        rating_urls = [_gw_url(SUMMARY_METHOD, {'platform': p, 'poiId': poi['poi_id']})
                       for poi in pois for p in (0, 1)]
        results = _mt_batch(rating_urls, cookie, sign_dir)
        items = []
        unmatched = []
        matched_stores = set()
        now = utc_now_str()
        for idx, poi in enumerate(pois):
            store_id = _match_store_id(poi['poi_name'], name_map)
            if not store_id:
                unmatched.append(poi['poi_name'])
            for offset, platform in ((0, 'meituan'), (1, 'dianping')):
                res = results[idx * 2 + offset]
                if res.get('error') or res.get('status') != 200:
                    log.warning('评分获取失败 %s/%s：%s', poi['poi_name'],
                                PLATFORM_LABELS[platform],
                                res.get('error') or f'HTTP {res.get("status")}')
                    continue
                summary = _extract_summary(json.loads(res.get('body') or '{}'))
                if not summary or store_id is None:
                    continue
                items.append({'store_id': store_id, 'platform': platform,
                              'rating': summary['score'],
                              'review_count': summary['review_count'],
                              'mid_bad_count': summary.get('mid_bad_count'),
                              'fetched_at': now, 'source': 'backend'})
                matched_stores.add(store_id)
        updated = db_upsert(self.db, items)
        result = {'pois': len(pois), 'matched': len(matched_stores),
                  'unmatched': unmatched, 'updated': updated}
        if items:
            log.info('评分抓取完成：%d 家门店 / %d 条评分，未匹配 %s',
                     result['matched'], updated,
                     unmatched if len(unmatched) <= 5 else f'{len(unmatched)} 家')
        return result


def db_upsert(db: Database, items: list[dict]) -> int:
    return db.upsert_ratings(items)


def import_file(db: Database, path: str | Path) -> dict:
    '''从 xlsx / csv 导入评分，按门店名称（或 store_id 列）匹配。

    返回 {matched, unmatched, updated}；未匹配的门店名列出前若干个供核对。
    '''
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f'评分文件不存在：{path}')
    name_map = db.store_ids_by_name()
    rows = []
    if path.suffix.lower() in ('.xlsx', '.xlsm'):
        rows = _read_xlsx(path)
    else:
        rows = _read_csv(path)
    items = []
    unmatched = []
    now = utc_now_str()
    for row in rows:
        store_id = str(row.get('store_id') or '').strip()
        name = str(row.get('store_name') or '').strip()
        if not store_id and name:
            store_id = name_map.get(name, '')
        if not store_id:
            if name:
                unmatched.append(name)
            continue
        for platform in PLATFORMS:
            rating = _parse_rating(row.get(platform))
            if rating is None:
                continue
            items.append({'store_id': store_id, 'platform': platform,
                          'rating': rating, 'review_count': None,
                          'fetched_at': now, 'source': 'import'})
    updated = db.upsert_ratings(items)
    log.info('评分导入：%d 家门店 / %d 条评分，未匹配 %d 个名称',
             len({i['store_id'] for i in items}), updated, len(unmatched))
    return {'matched': len({i['store_id'] for i in items}), 'updated': updated,
            'unmatched': unmatched[:20], 'unmatched_count': len(unmatched)}


def _read_csv(path: Path) -> list[dict]:
    '''读 CSV（自动识别 UTF-8/GBK 与分隔符），表头映射为平台键。'''
    raw = path.read_bytes()
    for encoding in ('utf-8-sig', 'gbk', 'utf-8'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode('utf-8', errors='replace')
    sample = text[:4096]
    delimiter = ';' if sample.count(';') > sample.count(',') else ','
    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    return [_normalize_row(r) for r in reader]


def _read_xlsx(path: Path) -> list[dict]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError('读取 xlsx 需要 openpyxl：pip install openpyxl，或改用 csv 格式的评分文件') from exc
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    header = [str(c or '').strip() for c in rows[0]]
    out = []
    for values in rows[1:]:
        out.append(_normalize_row(dict(zip(header, values))))
    return out


def _normalize_row(raw: dict) -> dict:
    '''原始行 -> {store_name, store_id, meituan, dianping, douyin}。'''
    row = {}
    for key, value in raw.items():
        label = str(key or '').strip()
        if label in ('门店名称', '门店', '店名'):
            row['store_name'] = value
            continue
        if label in ('门店ID', 'store_id'):
            row['store_id'] = value
            continue
        if label not in _HEADER_ALIASES:
            continue
        row[_HEADER_ALIASES[label]] = value
    return row


def backend_status() -> dict:
    '''评分后端接入状态（无 RatingsService 时的兜底：全部未接入）。'''
    return {
        'meituan': {
            'label': PLATFORM_LABELS['meituan'],
            'connected': False },
        'dianping': {
            'label': PLATFORM_LABELS['dianping'],
            'connected': False },
        'douyin': {
            'label': PLATFORM_LABELS['douyin'],
            'connected': False } }
