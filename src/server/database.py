"""SQLite 数据层：门店、营业额记录、抓取日志、告警。

每个操作独立开启连接，避免多线程共享连接；WAL 模式提升并发读写性能。
既有数据库自动迁移补列（ALTER TABLE ADD COLUMN）。

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from closed_stores import ALL_CLOSED_IDS_SQL, CLOSED_STORE_IDS

SCHEMA = "\nCREATE TABLE IF NOT EXISTS stores (\n    store_id   TEXT PRIMARY KEY,\n    store_name TEXT NOT NULL,\n    city       TEXT DEFAULT '',\n    biz_type   TEXT DEFAULT '',\n    first_seen TEXT DEFAULT '',\n    last_seen  TEXT DEFAULT ''\n);\nCREATE TABLE IF NOT EXISTS revenue_records (\n    id              INTEGER PRIMARY KEY AUTOINCREMENT,\n    store_id        TEXT NOT NULL,\n    biz_date        TEXT NOT NULL,\n    revenue         REAL NOT NULL DEFAULT 0,\n    orders          INTEGER NOT NULL DEFAULT 0,\n    avg_ticket      REAL NOT NULL DEFAULT 0,\n    revenue_gross   REAL NOT NULL DEFAULT 0,\n    dish_revenue    REAL NOT NULL DEFAULT 0,\n    discount_amount REAL NOT NULL DEFAULT 0,\n    tables          INTEGER NOT NULL DEFAULT 0,\n    guests          INTEGER NOT NULL DEFAULT 0,\n    open_rate       REAL,\n    seat_rate       REAL,\n    recharge        REAL NOT NULL DEFAULT 0,\n    recharge_count  INTEGER NOT NULL DEFAULT 0,\n    metrics_json    TEXT NOT NULL DEFAULT '{}',\n    fetched_at      TEXT NOT NULL,\n    source          TEXT NOT NULL DEFAULT '',\n    UNIQUE (store_id, biz_date)\n);\nCREATE INDEX IF NOT EXISTS idx_records_date ON revenue_records(biz_date);\nCREATE TABLE IF NOT EXISTS fetch_logs (\n    id          INTEGER PRIMARY KEY AUTOINCREMENT,\n    started_at  TEXT,\n    finished_at TEXT,\n    status      TEXT,\n    mode        TEXT,\n    records     INTEGER DEFAULT 0,\n    message     TEXT DEFAULT ''\n);\nCREATE TABLE IF NOT EXISTS alerts (\n    id          INTEGER PRIMARY KEY AUTOINCREMENT,\n    created_at  TEXT NOT NULL,\n    level       TEXT NOT NULL,\n    rule        TEXT NOT NULL,\n    store_id    TEXT,\n    store_name  TEXT DEFAULT '',\n    biz_date    TEXT,\n    message     TEXT NOT NULL,\n    value       REAL,\n    UNIQUE (store_id, rule, biz_date)\n);\nCREATE TABLE IF NOT EXISTS intraday_snapshots (\n    biz_date    TEXT NOT NULL,\n    ts          TEXT NOT NULL,\n    store_id    TEXT NOT NULL DEFAULT 'all',\n    revenue     REAL NOT NULL DEFAULT 0,\n    orders      INTEGER NOT NULL DEFAULT 0,\n    store_count INTEGER NOT NULL DEFAULT 0,\n    source      TEXT NOT NULL DEFAULT 'page',\n    PRIMARY KEY (biz_date, ts, store_id)\n);\nCREATE INDEX IF NOT EXISTS idx_snapshot_date ON intraday_snapshots(biz_date, store_id);\n\nCREATE TABLE IF NOT EXISTS crawl_snapshots (\n    id             INTEGER PRIMARY KEY AUTOINCREMENT,\n    batch_ts       TEXT NOT NULL,\n    biz_date       TEXT NOT NULL,\n    store_id       TEXT NOT NULL,\n    store_name     TEXT NOT NULL DEFAULT '',\n    biz_type       TEXT NOT NULL DEFAULT '',\n    revenue        REAL NOT NULL DEFAULT 0,\n    revenue_gross  REAL NOT NULL DEFAULT 0,\n    discount_amount REAL NOT NULL DEFAULT 0,\n    orders         INTEGER NOT NULL DEFAULT 0,\n    guests         INTEGER NOT NULL DEFAULT 0,\n    tables         INTEGER NOT NULL DEFAULT 0,\n    avg_ticket     REAL NOT NULL DEFAULT 0,\n    recharge       REAL NOT NULL DEFAULT 0,\n    recharge_count INTEGER NOT NULL DEFAULT 0,\n    rating_meituan  REAL,\n    rating_dianping REAL,\n    rating_douyin   REAL,\n    mid_bad_count   INTEGER,\n    douyin_mid_bad  INTEGER,\n    source         TEXT NOT NULL DEFAULT 'crawl',\n    fetched_at     TEXT NOT NULL\n);\nCREATE INDEX IF NOT EXISTS idx_crawl_snap_date ON crawl_snapshots(biz_date, store_id, id);\nCREATE INDEX IF NOT EXISTS idx_crawl_snap_batch ON crawl_snapshots(batch_ts);\n\nCREATE TABLE IF NOT EXISTS city_weather (\n    city        TEXT PRIMARY KEY,\n    cond        TEXT NOT NULL DEFAULT '',\n    temp_c      TEXT NOT NULL DEFAULT '',\n    fetched_at  TEXT NOT NULL\n);\n\nCREATE TABLE IF NOT EXISTS store_ratings (\n    store_id      TEXT NOT NULL,\n    platform      TEXT NOT NULL,\n    rating        REAL,\n    review_count  INTEGER,\n    mid_bad_count INTEGER,\n    fetched_at    TEXT NOT NULL,\n    source        TEXT NOT NULL DEFAULT 'import',\n    PRIMARY KEY (store_id, platform)\n);\n"

MIGRATIONS = {
    'stores': {
        'biz_type': "TEXT DEFAULT ''",
    },
    'intraday_snapshots': {
        'source': "TEXT NOT NULL DEFAULT 'page'",
    },
    'store_ratings': {
        'mid_bad_count': 'INTEGER',
        'mid_reply_rate': 'REAL',
    },
    'crawl_snapshots': {
        'rating_meituan': 'REAL',
        'rating_dianping': 'REAL',
        'rating_douyin': 'REAL',
        'mid_bad_count': 'INTEGER',
        'douyin_mid_bad': 'INTEGER',
        'mid_reply_rate': 'REAL',
    },
    'revenue_records': {
        'revenue_gross': 'REAL NOT NULL DEFAULT 0',
        'dish_revenue': 'REAL NOT NULL DEFAULT 0',
        'discount_amount': 'REAL NOT NULL DEFAULT 0',
        'tables': 'INTEGER NOT NULL DEFAULT 0',
        'guests': 'INTEGER NOT NULL DEFAULT 0',
        'open_rate': 'REAL',
        'seat_rate': 'REAL',
        'recharge': 'REAL NOT NULL DEFAULT 0',
        'recharge_count': 'INTEGER NOT NULL DEFAULT 0',
        'metrics_json': "TEXT NOT NULL DEFAULT '{}'",
    },
}

LEVEL_ORDER = {
    'critical': 2,
    'warning': 1,
    '': 0,
}

CHANNEL_GROUPS: dict[str, list[str]] = {
    '美团': ['新美大实收', '美团外卖实收'],
    '抖音': ['抖音券实收'],
    '会员预存实收': ['会员预存实收'],
    '微信': ['微信支付实收'],
    '支付宝': ['支付宝支付实收'],
}
CHANNEL_OTHER = '其他'
CHANNEL_COLORS = {
    '美团': '#f59e0b',
    '抖音': '#0ea5e9',
    '会员预存实收': '#8b5cf6',
    '微信': '#22c55e',
    '支付宝': '#1677ff',
    CHANNEL_OTHER: '#94a3b8',
}


def _channel_sums(payments):
    """把支付明细行按渠道分组汇总。"""
    sums = {group: 0 for group in CHANNEL_GROUPS}
    sums[CHANNEL_OTHER] = 0
    for name, amount in (payments or {}).items():
        value = float(amount or 0)
        for group, keys in CHANNEL_GROUPS.items():
            if name in keys:
                sums[group] += value
                break
        else:
            sums[CHANNEL_OTHER] += value
    return sums


def _payments_of(record):
    """从记录的 metrics_json 中取支付明细。"""
    try:
        metrics = json.loads(record.get('metrics_json') or '{}')
        payments = metrics.get('payments')
        if isinstance(payments, dict):
            return payments
        return {}
    except (TypeError, ValueError):
        return {}


BRAND_PREFIX = '十尾鲜'
PREFECTURE_CITIES = ('上海', '南京', '无锡', '常州', '苏州', '南通', '泰州', '盐城', '扬州', '镇江', '徐州', '淮安', '连云港', '宿迁', '杭州', '宁波', '温州', '绍兴', '金华', '台州', '嘉兴', '湖州', '衢州', '丽水', '舟山', '武汉')
COUNTY_CITIES = ('张家港', '常熟', '昆山', '江阴', '宜兴', '启东', '如皋', '海门', '海安', '靖江', '兴化', '东台', '温岭', '临海', '乐清', '瑞安', '龙港', '平阳', '义乌', '诸暨', '余姚', '慈溪', '上虞', '海宁', '桐乡', '平湖', '萧山', '余杭', '临平', '富阳', '临安', '姑苏', '吴中', '相城', '虎丘', '吴江')
CITY_OVERRIDES = {
    '歌林公园': '常州',
}


def utc_now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def today_str():
    return date.today().isoformat()


def _city_of(store_name):
    """从门店名提取城市。

    命名规则为「十尾鲜」+ 城市 + 商圈/商场名，先匹配地级市，再匹配县级市/市辖区。
    例：十尾鲜昆山中骏店 → 昆山；十尾鲜上海青浦万达茂 → 上海；
    十尾鲜南通启东吕四 → 南通；十尾鲜歌林公园 → 常州（名称无城市，查表）。
    """
    name = store_name
    if name.startswith(BRAND_PREFIX):
        name = name[len(BRAND_PREFIX):]
    if name in CITY_OVERRIDES:
        return CITY_OVERRIDES[name]
    for city in PREFECTURE_CITIES:
        if name.startswith(city):
            return city
    for city in COUNTY_CITIES:
        if name.startswith(city):
            return city
    for city in PREFECTURE_CITIES + COUNTY_CITIES:
        if city in name:
            return city
    return ''


def _migrate(conn):
    """为既有数据库补齐新增列与表结构升级。"""
    _migrate_intraday(conn)
    for table, columns in MIGRATIONS.items():
        existing = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        for column, ddl in columns.items():
            if column not in existing:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {ddl}')
    # 会员充值档位笔数（来自报表 6.12.2 会员充值明细表逐笔解析）
    # 200/300/500/598/other 五档；按日期+门店+档位唯一
    conn.execute('''CREATE TABLE IF NOT EXISTS recharge_tiers (
        biz_date TEXT NOT NULL,
        store_id TEXT NOT NULL,
        tier     TEXT NOT NULL,
        count    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (biz_date, store_id, tier)
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_rc_tiers_date ON recharge_tiers(biz_date)')
    # 门店储值月度目标与完成率（目标由导入脚本写入，completion 由每次抓取后
    # refresh_target_completions 计算快照并持久化）
    # plan_month：计划所属月份 YYYY-MM；与当前月份不一致时完成率显示「--」
    conn.execute('''CREATE TABLE IF NOT EXISTS recharge_targets (
        store_id   TEXT PRIMARY KEY,
        target     REAL NOT NULL DEFAULT 0,
        completion REAL,
        plan_month TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )''')
    # 门店营收月度目标与完成率（目标由销售计划导入模板写入）
    # day_targets：逐日计划值 JSON（{"1": v1, ..., "31": v31}，供「当日完成率」用）
    conn.execute('''CREATE TABLE IF NOT EXISTS revenue_targets (
        store_id       TEXT PRIMARY KEY,
        target         REAL NOT NULL DEFAULT 0,
        day_targets    TEXT DEFAULT '',
        completion     REAL,
        day_completion REAL,
        plan_month     TEXT DEFAULT '',
        updated_at     TEXT DEFAULT ''
    )''')
    # 旧库补齐当日目标/当日完成率/计划月份列
    rev_cols = {row[1] for row in conn.execute('PRAGMA table_info(revenue_targets)')}
    if 'day_targets' not in rev_cols:
        conn.execute("ALTER TABLE revenue_targets ADD COLUMN day_targets TEXT DEFAULT ''")
    if 'day_completion' not in rev_cols:
        conn.execute('ALTER TABLE revenue_targets ADD COLUMN day_completion REAL')
    if 'plan_month' not in rev_cols:
        conn.execute("ALTER TABLE revenue_targets ADD COLUMN plan_month TEXT DEFAULT ''")
    chg_cols = {row[1] for row in conn.execute('PRAGMA table_info(recharge_targets)')}
    if 'plan_month' not in chg_cols:
        conn.execute("ALTER TABLE recharge_targets ADD COLUMN plan_month TEXT DEFAULT ''")
    # 门店经营档案：人工维护字段，与抓取数据分离；每行按 store_id 存档
    conn.execute('''CREATE TABLE IF NOT EXISTS store_profiles (
        store_id      TEXT PRIMARY KEY,
        manager       TEXT DEFAULT '',
        seats         INTEGER DEFAULT 0,
        area          REAL DEFAULT 0,
        staff         INTEGER DEFAULT 0,
        turnover_rate REAL DEFAULT 0,
        qsc           REAL DEFAULT 0,
        updated_at    TEXT DEFAULT ''
    )''')


def _migrate_intraday(conn):
    """分时快照从「按日汇总」升级为「按日按店」，旧数据归入 store_id='all'。

    旧表主键为 (biz_date, ts)，无法直接加列改主键，只能重建后回填。
    """
    cols = {row[1] for row in conn.execute('PRAGMA table_info(intraday_snapshots)')}
    if not cols or 'store_id' in cols:
        return
    conn.executescript("""
        ALTER TABLE intraday_snapshots RENAME TO intraday_snapshots_old;
        CREATE TABLE intraday_snapshots (
            biz_date    TEXT NOT NULL,
            ts          TEXT NOT NULL,
            store_id    TEXT NOT NULL DEFAULT 'all',
            revenue     REAL NOT NULL DEFAULT 0,
            orders      INTEGER NOT NULL DEFAULT 0,
            store_count INTEGER NOT NULL DEFAULT 0,
            source      TEXT NOT NULL DEFAULT 'page',
            PRIMARY KEY (biz_date, ts, store_id)
        );
        INSERT INTO intraday_snapshots (biz_date, ts, store_id, revenue, orders, store_count, source)
            SELECT biz_date, ts, 'all', revenue, orders, store_count, 'page' FROM intraday_snapshots_old;
        DROP TABLE intraday_snapshots_old;
        CREATE INDEX IF NOT EXISTS idx_snapshot_date ON intraday_snapshots(biz_date, store_id);
        """)


class Database:
    """SQLite 存储；每个方法独立连接，调用方无需关心线程安全。"""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            _migrate(conn)
            # 评价内容明细（差评弹窗数据源）：与评分/差评数量表独立，
            # 由抖音评价导出日报每日定时刷新，美团后续接入同表。
            conn.execute('''
                CREATE TABLE IF NOT EXISTS review_details (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    store_id      TEXT NOT NULL,
                    platform      TEXT NOT NULL,
                    review_id     TEXT,
                    star          INTEGER,
                    content       TEXT,
                    nickname      TEXT,
                    review_time   TEXT,
                    reply_content TEXT,
                    reply_time    TEXT,
                    images        TEXT,
                    source        TEXT DEFAULT '',
                    fetched_at    TEXT NOT NULL,
                    UNIQUE (store_id, platform, review_id)
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_review_store_time '
                         'ON review_details(store_id, platform, review_time)')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=30000')
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def upsert_revenue(self, rows):
        """营业额记录 upsert；同一门店同一日期重复抓取只更新不重复。"""
        fetched_at = utc_now_str()
        with self.connect() as conn:
            existing = {f"{r['store_id']}|{r['biz_date']}"
                        for r in conn.execute('SELECT store_id, biz_date FROM revenue_records')}
            inserted = updated = 0
            for row in rows:
                key = f"{row.store_id}|{row.biz_date}"
                if key in existing:
                    updated += 1
                else:
                    inserted += 1
                metrics = json.dumps({
                    'categories': getattr(row, 'categories', {}) or {},
                    'payments': getattr(row, 'payments', {}) or {},
                }, ensure_ascii=False)
                conn.execute(
                    'INSERT INTO revenue_records\n'
                    '                       (store_id, biz_date, revenue, orders, avg_ticket,\n'
                    '                        revenue_gross, dish_revenue, discount_amount,\n'
                    '                        tables, guests, open_rate, seat_rate,\n'
                    '                        recharge, recharge_count, metrics_json,\n'
                    '                        fetched_at, source)\n'
                    '                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n'
                    '                       ON CONFLICT(store_id, biz_date) DO UPDATE SET\n'
                    '                         revenue=excluded.revenue, orders=excluded.orders,\n'
                    '                         avg_ticket=excluded.avg_ticket,\n'
                    '                         revenue_gross=excluded.revenue_gross,\n'
                    '                         dish_revenue=excluded.dish_revenue,\n'
                    '                         discount_amount=excluded.discount_amount,\n'
                    '                         tables=excluded.tables, guests=excluded.guests,\n'
                    '                         open_rate=excluded.open_rate, seat_rate=excluded.seat_rate,\n'
                    # 充值为 None 表示本轮报表抓取失败：COALESCE 保留库中旧值，
                    # 由下个抓取周期自动补齐；成功则写入真实值（含报表确认的 0）
                    '                         recharge=COALESCE(?, recharge),\n'
                    '                         recharge_count=COALESCE(?, recharge_count),\n'
                    '                         metrics_json=excluded.metrics_json,\n'
                    '                         fetched_at=excluded.fetched_at, source=excluded.source',
                    (row.store_id, row.biz_date,
                     float(row.revenue), int(row.orders), float(row.avg_ticket),
                     float(getattr(row, 'revenue_gross', 0) or 0),
                     float(getattr(row, 'dish_revenue', 0) or 0),
                     float(getattr(row, 'discount_amount', 0) or 0),
                     int(getattr(row, 'tables', 0) or 0),
                     int(getattr(row, 'guests', 0) or 0),
                     getattr(row, 'open_rate', None),
                     getattr(row, 'seat_rate', None),
                     # INSERT 值：None→0（NOT NULL 约束）；随后两个 COALESCE
                     # 参数传原值，None 时保留库中旧充值
                     (float(row.recharge) if row.recharge is not None else 0),
                     (int(row.recharge_count) if row.recharge_count is not None else 0),
                     metrics, fetched_at, row.source,
                     row.recharge, row.recharge_count))
                conn.execute(
                    'INSERT INTO stores (store_id, store_name, city, biz_type,\n'
                    '                                       first_seen, last_seen)\n'
                    '                       VALUES (?, ?, ?, ?, ?, ?)\n'
                    '                       ON CONFLICT(store_id) DO UPDATE SET\n'
                    '                         store_name=excluded.store_name, city=excluded.city,\n'
                    '                         biz_type=excluded.biz_type, last_seen=excluded.last_seen',
                    (row.store_id, row.store_name, _city_of(row.store_name),
                     getattr(row, 'biz_type', '') or '', fetched_at, fetched_at))
            return {'inserted': inserted, 'updated': updated}

    def apply_recharge(self, biz_date, values):
        """把某营业日的会员充值写入既有记录（未命中门店记 0），返回更新条数。"""
        with self.connect() as conn:
            ids = {r['store_id'] for r in conn.execute(
                'SELECT store_id FROM revenue_records WHERE biz_date = ?', (biz_date,))}
            updated = 0
            for sid in ids:
                amount, count = values.get(sid, (0, 0))
                conn.execute(
                    'UPDATE revenue_records SET recharge = ?, recharge_count = ?'
                    ' WHERE store_id = ? AND biz_date = ?',
                    (float(amount or 0), int(count or 0), sid, biz_date))
                updated += 1
            return updated

    def apply_recharge_tiers(self, biz_date, tiers_by_store):
        '''写入单日各门店充值档位笔数：{store_id: {tier: count}}。

        先删该日旧档位再插入，保证重抓幂等；只影响 recharge_tiers 表。
        '''
        with self.connect() as conn:
            conn.execute('DELETE FROM recharge_tiers WHERE biz_date=?', (biz_date,))
            n = 0
            for sid, tiers in tiers_by_store.items():
                for tier, cnt in tiers.items():
                    c = int(cnt or 0)
                    if c > 0:
                        conn.execute(
                            'INSERT INTO recharge_tiers(biz_date,store_id,tier,count) '
                            'VALUES(?,?,?,?)', (biz_date, sid, tier, c))
                        n += 1
            return n

    def apply_guests(self, biz_date, guests_by_store):
        """把报表 6.6.2 折算的客流写回既有营业记录，返回更新条数。

        guests_by_store: {store_id: 客流数}；该营业日有营业额记录但报表未返回
        明细的门店按 0 处理，避免旧值残留。仅更新 guests 字段，不动营业额/订单。
        """
        with self.connect() as conn:
            ids = {r['store_id'] for r in conn.execute(
                'SELECT store_id FROM revenue_records WHERE biz_date = ?', (biz_date,))}
            updated = 0
            for sid in ids:
                conn.execute(
                    'UPDATE revenue_records SET guests = ?'
                    ' WHERE store_id = ? AND biz_date = ?',
                    (int(guests_by_store.get(sid, 0) or 0), sid, biz_date))
                updated += 1
            return updated

    def apply_reviews(self, platform, rows, days=7):
        """写入某平台的差评明细（仅 1-3 星），替换该平台的近 N 天窗口数据。

        rows: [{store_id, review_id, star, content, nickname, review_time,
                reply_content, reply_time, images, source}, ...]
        删除范围限定 platform + 近 days 天（按 review_time 过滤），
        避免按平台全删时误删窗口外的历史评价。
        """
        fetched_at = utc_now_str()
        with self.connect() as conn:
            since = (date.today() - timedelta(days=days - 1)).isoformat()
            conn.execute(
                'DELETE FROM review_details WHERE platform=? AND review_time >= ?',
                (platform, since))
            inserted = 0
            for r in rows:
                if not r.get('store_id'):
                    continue
                conn.execute(
                    'INSERT OR REPLACE INTO review_details\n'
                    ' (store_id, platform, review_id, star, content, nickname,\n'
                    '  review_time, reply_content, reply_time, images, source, fetched_at)\n'
                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                    (str(r['store_id']), platform, r.get('review_id'),
                     r.get('star'), r.get('content'), r.get('nickname'),
                     r.get('review_time'), r.get('reply_content'),
                     r.get('reply_time'), r.get('images'),
                     r.get('source', ''), fetched_at))
                inserted += 1
            return inserted

    def recent_reviews(self, store_id, platform=None, days=7):
        """查询某门店近 N 天的差评明细，按评价时间倒序。

        platform 可为单一平台字符串或列表（美团列需同时展示 meituan+dianping）。
        """
        since = (date.today() - timedelta(days=days - 1)).isoformat()
        with self.connect() as conn:
            sql = ('SELECT store_id, platform, star, content, nickname,\n'
                   '       review_time, reply_content, reply_time, images\n'
                   '  FROM review_details\n'
                   ' WHERE store_id=? AND review_time >= ?')
            args = [str(store_id), since]
            if platform:
                if isinstance(platform, (list, tuple)):
                    if platform:
                        sql += ' AND platform IN (%s)' % ','.join('?' * len(platform))
                        args.extend(platform)
                else:
                    sql += ' AND platform=?'
                    args.append(platform)
            sql += ' ORDER BY review_time DESC'
            return [dict(r) for r in conn.execute(sql, args)]

    def review_week_stats(self, store_id='all'):
        """近7天 / 前7天中差评条数（review_details，1-3星评价明细）。

        以今天为锚点：近7天 = [today-6, today]，前7天 = [today-13, today-7]。
        store_id='all' 时汇总全部在录门店，否则只算该店。
        """
        today = date.today()
        l7s = (today - timedelta(days=6)).isoformat()
        p7s = (today - timedelta(days=13)).isoformat()
        p7e = (today - timedelta(days=7)).isoformat()
        where = ''
        args = []
        if store_id and store_id != 'all':
            where = ' AND d.store_id = ?'
            args.append(str(store_id))
        sql = (
            'SELECT d.store_id, COALESCE(s.store_name, d.store_id) AS store_name,\n'
            '       SUM(CASE WHEN substr(d.review_time,1,10) >= ? THEN 1 ELSE 0 END) AS last7,\n'
            '       SUM(CASE WHEN substr(d.review_time,1,10) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS prev7\n'
            '  FROM review_details d\n'
            '  LEFT JOIN stores s ON s.store_id = d.store_id\n'
            ' WHERE 1 = 1' + where + '\n'
            ' GROUP BY d.store_id'
        )
        with self.connect() as conn:
            rows = conn.execute(sql, [l7s, p7s, p7e] + args).fetchall()
        by_store = []
        for r in rows:
            l7, p7 = int(r['last7'] or 0), int(r['prev7'] or 0)
            by_store.append({
                'store_id': r['store_id'], 'store_name': r['store_name'],
                'last7': l7, 'prev7': p7,
                'mom': round((l7 - p7) / p7, 4) if p7 > 0 else None,
            })
        by_store.sort(key=lambda x: (-x['last7'], x['store_name']))
        total_l7 = sum(x['last7'] for x in by_store)
        total_p7 = sum(x['prev7'] for x in by_store)
        return {
            'last7': total_l7, 'prev7': total_p7,
            'mom': round((total_l7 - total_p7) / total_p7, 4) if total_p7 > 0 else None,
            'last7_start': l7s, 'prev7_start': p7s, 'prev7_end': p7e,
            'by_store': by_store,
        }

    def insert_fetch_log(self, started_at, finished_at, status, mode, records, message):
        with self.connect() as conn:
            conn.execute(
                'INSERT INTO fetch_logs\n'
                '                   (started_at, finished_at, status, mode, records, message)\n'
                '                   VALUES (?, ?, ?, ?, ?, ?)',
                (started_at, finished_at, status, mode, records, message))

    def insert_alert(self, level, rule, store_id=None, store_name='', message='',
                     biz_date=None, value=None, created_at=None):
        """写入告警；同店同规则同日去重，返回是否为新告警。

        created_at 可选：历史回填时传对应周一的日期，保留真实产生时间；
        看板「上周告警」口径按 biz_date 落在上一个完整自然周过滤。
        """
        with self.connect() as conn:
            cur = conn.execute(
                'INSERT OR IGNORE INTO alerts\n'
                '                   (created_at, level, rule, store_id, store_name, biz_date, message, value)\n'
                '                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (created_at or utc_now_str(), level, rule, store_id,
                 store_name, biz_date, message, value))
            return cur.rowcount > 0

    def has_alert_on(self, rule_like, biz_date):
        """指定规则前缀 + biz_date 是否已有告警（周环比每周一次去重用）。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM alerts WHERE rule LIKE ? AND biz_date = ? LIMIT 1",
                (rule_like, biz_date)).fetchone()
            return row is not None

    def delete_alerts(self, rule_like=None):
        """删除告警；rule_like 为空则全删。返回删除条数（重建前清空用）。"""
        with self.connect() as conn:
            if rule_like:
                cur = conn.execute('DELETE FROM alerts WHERE rule LIKE ?', (rule_like,))
            else:
                cur = conn.execute('DELETE FROM alerts')
            return cur.rowcount

    def query_records(self, start=None, end=None, store_id='all'):
        sql = ("SELECT r.store_id, r.biz_date, r.revenue, r.orders, r.avg_ticket,\n"
               "                        r.revenue_gross, r.dish_revenue, r.discount_amount,\n"
               "                        r.tables, r.guests, r.open_rate, r.seat_rate,\n"
               "                        r.recharge, r.recharge_count,\n"
               "                        r.metrics_json,\n"
               "                        r.fetched_at, r.source, COALESCE(s.store_name, r.store_id) AS store_name,\n"
               "                        COALESCE(s.biz_type, '') AS biz_type\n"
               "                 FROM revenue_records r\n"
               "                 LEFT JOIN stores s ON s.store_id = r.store_id\n"
               "                 WHERE 1 = 1")
        params = []
        if start:
            sql += ' AND r.biz_date >= ?'
            params.append(start)
        if end:
            sql += ' AND r.biz_date <= ?'
            params.append(end)
        if store_id and store_id != 'all':
            sql += ' AND r.store_id = ?'
            params.append(store_id)
        # 已闭店门店：前端查询统一隐藏（历史数据仍保留在库）
        if CLOSED_STORE_IDS:
            sql += f' AND r.store_id NOT IN ({ALL_CLOSED_IDS_SQL})'
        sql += ' ORDER BY r.biz_date, r.store_id'
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def _day_records(self, day):
        """查询单个营业日期的全部记录（环比前一日等场景复用）。"""
        return self.query_records(start=day, end=day)

    def record_intraday(self, biz_date, ts=None, source='page'):
        """把库内该营业日的当前累计值记一条分时快照，供今日分时曲线使用。

        同时写入全门店汇总行（store_id='all'）与逐店行，切换单店视图时才能
        取到该店自身的累计曲线。同一分钟重复调用只更新不新增（主键去重）。
        source 记录快照来源：crawl=抓取批次落点，page=页面访问补拍，便于区分
        「定时抓取的准确落点」与「页面轮询的插值点」。
        返回写入行数，该日无记录时返回 0。
        """
        rows = self._day_records(biz_date)
        if not rows:
            return 0
        stamp = ts or datetime.now().strftime('%Y-%m-%d %H:%M')
        revenue = round(sum(r['revenue'] for r in rows), 2)
        orders = sum(r['orders'] for r in rows)
        store_count = len({r['store_id'] for r in rows})
        payload = [(biz_date, stamp, 'all', revenue, orders, store_count, source)]
        for r in rows:
            payload.append((biz_date, stamp, r['store_id'],
                            round(r['revenue'] or 0, 2), int(r['orders'] or 0), 1, source))
        with self.connect() as conn:
            conn.executemany(
                'INSERT INTO intraday_snapshots\n'
                '                       (biz_date, ts, store_id, revenue, orders, store_count, source)\n'
                '                   VALUES (?, ?, ?, ?, ?, ?, ?)\n'
                '                   ON CONFLICT(biz_date, ts, store_id) DO UPDATE SET\n'
                '                       revenue = excluded.revenue,\n'
                '                       orders = excluded.orders,\n'
                '                       store_count = excluded.store_count,\n'
                '                       source = excluded.source',
                payload)
        return len(payload)

    def intraday(self, biz_date, store_id=None):
        """某营业日的分时累计快照，按时间升序；store_id 缺省取全门店汇总。"""
        sid = store_id or 'all'
        with self.connect() as conn:
            rows = conn.execute(
                'SELECT ts, revenue, orders, store_count FROM intraday_snapshots\n'
                '                   WHERE biz_date = ? AND store_id = ? ORDER BY ts',
                (biz_date, sid)).fetchall()
        return [dict(r) for r in rows]

    def day_total(self, biz_date, store_id=None):
        """某营业日的累计合计，作为分时图缺失时的兜底数值。"""
        rows = self._day_records(biz_date)
        if rows and store_id != 'all':
            rows = [r for r in rows if r['store_id'] == store_id]
        if not rows:
            return {'revenue': 0, 'orders': 0, 'store_count': 0}
        return {'revenue': round(sum(r['revenue'] for r in rows), 2),
                'orders': sum(r['orders'] for r in rows),
                'store_count': len({r['store_id'] for r in rows})}

    def record_crawl_snapshot(self, rows, batch_ts=None, source='crawl'):
        """把一次抓取批次内每家门店每张报表的原始数值整行落库。

        与 intraday_snapshots（分时曲线用的当日累计）不同，这张表保存的是
        「抓取那一刻每家门店每张报表的完整指标」，含已完结的历史日，可用于
        复盘任意时刻的库内状态与数据分析。同一批次内的行以 batch_ts 关联。
        """
        if not rows:
            return 0
        stamp = batch_ts or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        now = utc_now_str()
        # 快照同时固化抓取那一刻的平台评分与中差评数（美团/点评合并口径
        # mid_bad_count；抖音独立 douyin_mid_bad），随 30 分钟抓取一起存档
        ratings_map = {}
        try:
            ratings_map = self.ratings_all()
        except Exception:
            pass
        payload = []
        for r in rows:
            rt = ratings_map.get(r.store_id) or {}
            mt = rt.get('meituan') or {}
            dp = rt.get('dianping') or {}
            dy = rt.get('douyin') or {}
            mid_bad = mt.get('mid_bad_count')
            if mid_bad is None:
                mid_bad = dp.get('mid_bad_count')
            reply_rate = mt.get('mid_reply_rate')
            if reply_rate is None:
                reply_rate = dp.get('mid_reply_rate')
            payload.append((
                stamp, r.biz_date, r.store_id,
                r.store_name or '', getattr(r, 'biz_type', '') or '',
                round(r.revenue or 0, 2),
                round(getattr(r, 'revenue_gross', 0) or 0, 2),
                round(getattr(r, 'discount_amount', 0) or 0, 2),
                int(r.orders or 0),
                int(getattr(r, 'guests', 0) or 0),
                int(getattr(r, 'tables', 0) or 0),
                round(r.avg_ticket or 0, 2),
                round(getattr(r, 'recharge', 0) or 0, 2),
                int(getattr(r, 'recharge_count', 0) or 0),
                mt.get('rating'), dp.get('rating'), dy.get('rating'),
                mid_bad, dy.get('mid_bad_count'), reply_rate,
                source, now))
        with self.connect() as conn:
            conn.executemany(
                'INSERT INTO crawl_snapshots\n'
                '                       (batch_ts, biz_date, store_id, store_name, biz_type,\n'
                '                        revenue, revenue_gross, discount_amount,\n'
                '                        orders, guests, tables, avg_ticket,\n'
                '                        recharge, recharge_count,\n'
                '                        rating_meituan, rating_dianping, rating_douyin,\n'
                '                        mid_bad_count, douyin_mid_bad, mid_reply_rate,\n'
                '                        source, fetched_at)\n'
                '                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                payload)
        return len(payload)

    def crawl_snapshots(self, start=None, end=None, store_id=None, batch_ts=None, limit=5000):
        """按营业日区间 / 门店 / 批次时间查询抓取快照明细，时间倒序。"""
        sql = ('SELECT batch_ts, biz_date, store_id, store_name, biz_type,\n'
               '                        revenue, revenue_gross, discount_amount,\n'
               '                        orders, guests, tables, avg_ticket,\n'
               '                        recharge, recharge_count, source, fetched_at\n'
               '                 FROM crawl_snapshots WHERE 1 = 1')
        params = []
        if start:
            sql += ' AND biz_date >= ?'
            params.append(start)
        if end:
            sql += ' AND biz_date <= ?'
            params.append(end)
        if store_id and store_id != 'all':
            sql += ' AND store_id = ?'
            params.append(store_id)
        if batch_ts:
            sql += ' AND batch_ts = ?'
            params.append(batch_ts)
        sql += ' ORDER BY id DESC LIMIT ?'
        params.append(int(limit))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def distinct_cities(self):
        """库内出现过的门店城市（去重、升序），天气抓取的输入。"""
        with self.connect() as conn:
            return [r[0] for r in conn.execute(
                "SELECT DISTINCT city FROM stores WHERE city != '' ORDER BY city")]

    def upsert_weather(self, items):
        """写回一批城市天气（city 主键去重，覆盖旧值）。"""
        if not items:
            return None
        with self.connect() as conn:
            conn.executemany(
                'INSERT INTO city_weather (city, cond, temp_c, fetched_at)\n'
                '                   VALUES (?, ?, ?, ?)\n'
                '                   ON CONFLICT(city) DO UPDATE SET\n'
                '                     cond = excluded.cond, temp_c = excluded.temp_c,\n'
                '                     fetched_at = excluded.fetched_at',
                [(i['city'], i['cond'], i['temp_c'], i['fetched_at']) for i in items])

    def weather_all(self):
        """全部城市最近一次天气缓存：city -> {cond, temp_c, fetched_at}。"""
        with self.connect() as conn:
            rows = conn.execute(
                'SELECT city, cond, temp_c, fetched_at FROM city_weather').fetchall()
        return {r[0]: {'cond': r[1], 'temp_c': r[2], 'fetched_at': r[3]} for r in rows}

    def upsert_ratings(self, items):
        """写回平台评分（store_id + platform 主键去重），返回写入行数。

        platform 取值：meituan（美团）/ dianping（大众点评）/ douyin（抖音）。
        mid_bad_count：新中差评数；mid_reply_rate：新中差评回复率（百分比数值，如 85.7）。
        两者为 None 表示本轮没有该数据，保留库中旧值。
        """
        if not items:
            return 0
        with self.connect() as conn:
            conn.executemany(
                'INSERT INTO store_ratings\n'
                '                       (store_id, platform, rating, review_count, mid_bad_count, mid_reply_rate, fetched_at, source)\n'
                '                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)\n'
                '                   ON CONFLICT(store_id, platform) DO UPDATE SET\n'
                '                     rating = excluded.rating,\n'
                '                     review_count = excluded.review_count,\n'
                '                     mid_bad_count = coalesce(excluded.mid_bad_count, mid_bad_count),\n'
                '                     mid_reply_rate = coalesce(excluded.mid_reply_rate, mid_reply_rate),\n'
                '                     fetched_at = excluded.fetched_at,\n'
                '                     source = excluded.source',
                [(i['store_id'], i['platform'], i.get('rating'), i.get('review_count'),
                  i.get('mid_bad_count'), i.get('mid_reply_rate'), i['fetched_at'],
                  i.get('source', 'import')) for i in items])
        return len(items)

    def channel_trend(self, store_id, platform, days=14, end=None):
        """某门店近 N 天美团/抖音实收与环比走势（点击明细表环比数字时弹窗展示）。

        口径与明细表环比列一致：实收来自 revenue_records.metrics_json 的支付渠道
        分组，环比 =（当日实收 - 7 天前同星期实收）/ 7 天前实收；基准缺失或为 0
        时不臆造 0%。横轴只保留窗口内有记录的日期，避免无数据日拉平曲线。
        end 可指定截止业务日（前端传表格的昨日基准日），避免当天尚未抓取的
        0 值记录混入曲线。total 取 revenue 实收，spend 取实收÷客流，recharge
        取 revenue_records.recharge（会员储值）。返回 {'store_id', 'platform', 'channel_label', 'dates',
        'series': {'revenue': [...], 'base_revenue': [...], 'mom': [...]},
        'latest': {...}}；base_revenue 为每个日期对应 7 天前那天的实收。
        """
        channel = {'meituan': '美团', 'mt': '美团',
                   'douyin': '抖音', 'dy': '抖音',
                   'total': '营业额', 'spend': '客单价',
                   'recharge': '会员储值'}.get(platform)
        empty = {'store_id': str(store_id), 'platform': platform,
                 'channel_label': channel or '', 'dates': [],
                 'series': {'revenue': [], 'base_revenue': [], 'mom': []},
                 'latest': {}, 'week': {'last7': 0.0, 'prev7': 0.0, 'mom': None}}
        if not channel:
            return empty
        end_date = date.today()
        if end:
            try:
                end_date = date.fromisoformat(str(end)[:10])
            except (TypeError, ValueError):
                pass
        # 多取 7 天作为环比基准（当日 vs 7 天前）
        since = (end_date - timedelta(days=days + 6)).isoformat()
        records = self.query_records(start=since, end=end_date.isoformat(),
                                     store_id=store_id)
        by_day = {}
        # 客单价按天先累加实收与客流，再相除（与明细表 latest_spend 口径一致）
        spend_rev, spend_guests = {}, {}
        for rec in records:
            day = rec['biz_date']
            if platform == 'total':
                # 营业额环比：直接取 revenue_records.revenue（实收），
                # 与明细表「环比」列同源，不走支付渠道拆分。
                value = rec.get('revenue') or 0.0
            elif platform == 'recharge':
                # 会员储值：取 revenue_records.recharge（当期新增充值，含撤销冲减）
                value = rec.get('recharge') or 0.0
            elif platform == 'spend':
                value = None
                spend_rev[day] = spend_rev.get(day, 0.0) + (rec.get('revenue') or 0.0)
                spend_guests[day] = spend_guests.get(day, 0) + (rec.get('guests') or 0)
            else:
                value = _channel_sums(_payments_of(rec)).get(channel, 0.0)
            if value is not None:
                by_day[day] = by_day.get(day, 0.0) + value
        if platform == 'spend':
            for day in spend_rev:
                guests = spend_guests.get(day, 0)
                by_day[day] = round(spend_rev[day] / guests, 1) if guests > 0 else None
        recent_start = (end_date - timedelta(days=days - 1)).isoformat()
        # 客单价当日客流为 0 时值为 None，排除该日避免画出空点
        dates = sorted(d for d in by_day
                       if d >= recent_start and by_day[d] is not None)
        if not dates:
            return empty

        def mom_of(day):
            try:
                base_day = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
            except (TypeError, ValueError):
                return None
            base = by_day.get(base_day)
            cur = by_day.get(day)
            if base is None or cur is None or base <= 0:
                return None
            return round((cur - base) / base, 4)

        revenues = [round(by_day[d], 2) for d in dates]
        moms = [mom_of(d) for d in dates]
        # 每个日期对应「7 天前那一天」的实收（弹窗白色基准线用）。
        # 查询时已多取 7 天，故基准日一般都在 by_day 内；缺失留 None 断点。
        base_revenues = []
        for d in dates:
            try:
                base_day = (date.fromisoformat(d) - timedelta(days=7)).isoformat()
            except (TypeError, ValueError):
                base_revenues.append(None)
                continue
            base = by_day.get(base_day)
            base_revenues.append(round(base, 2) if base is not None else None)
        latest_day = dates[-1]
        # 近7天汇总与「近7天 vs 前7天」环比（供门店报告数字卡片展示）。
        # 查询已覆盖 end 前 20 天，两个窗口均有完整数据；按日期窗口求和而非
        # 按横轴切片，避免门店个别日期缺记录时窗口错位。
        def window_sum(start_day, end_day):
            return round(sum(v for d, v in by_day.items()
                             if start_day <= d <= end_day and v is not None), 2)

        last7_from = (end_date - timedelta(days=6)).isoformat()
        prev7_from = (end_date - timedelta(days=13)).isoformat()
        prev7_to = (end_date - timedelta(days=7)).isoformat()
        last7 = window_sum(last7_from, end_date.isoformat())
        prev7 = window_sum(prev7_from, prev7_to)
        week_mom = round((last7 - prev7) / prev7, 4) if prev7 > 0 else None
        return {
            'store_id': str(store_id), 'platform': platform,
            'channel_label': channel, 'dates': dates,
            'series': {'revenue': revenues, 'base_revenue': base_revenues,
                       'mom': moms},
            'latest': {'date': latest_day, 'revenue': revenues[-1],
                       'base_revenue': base_revenues[-1], 'mom': moms[-1]},
            'week': {'last7': last7, 'prev7': prev7, 'mom': week_mom},
        }

    def rating_trend(self, store_id, days=15):
        """某门店近 N 天三平台评分走势（点击明细表评分数字时弹窗展示）。

        数据源 rating_daily_scores（评分日报历史）。返回：
          {'store_id', 'dates': [YYYY-MM-DD, ... 升序],
           'series': {platform: [rating 或 None, ...]},  # 与 dates 对齐
           'current': {platform: 最新评分}}  # 截至最新业务日
        仅在有数据的日期落点，缺失日期用 None 占位以保持横轴连续。
        """
        since = (date.today() - timedelta(days=days - 1)).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                'SELECT biz_date, platform, rating FROM rating_daily_scores\n'
                ' WHERE store_id=? AND biz_date>=? AND platform IN (?,?,?)\n'
                ' ORDER BY biz_date ASC',
                (str(store_id), since, 'meituan', 'dianping', 'douyin')).fetchall()
        # 以实际有数据的业务日为横轴（升序），避免无数据日拉平曲线
        date_set = sorted(set(r[0] for r in rows))
        series = {p: [] for p in ('meituan', 'dianping', 'douyin')}
        val_map = {(r[0], r[1]): r[2] for r in rows}
        for d in date_set:
            for p in series:
                series[p].append(val_map.get((d, p)))
        current = {}
        for p, vals in series.items():
            got = [v for v in vals if v is not None]
            if got:
                current[p] = got[-1]
        return {'store_id': str(store_id), 'dates': date_set,
                'series': series, 'current': current}

    def ratings_all(self):
        """全部平台评分缓存：store_id -> platform -> {rating, review_count,
        mid_bad_count, mid_reply_rate, fetched_at, source}；无评分记录的门店不出现在结果里。"""
        with self.connect() as conn:
            rows = conn.execute(
                'SELECT store_id, platform, rating, review_count, mid_bad_count,'
                ' mid_reply_rate, fetched_at, source'
                ' FROM store_ratings').fetchall()
        out = {}
        for store_id, platform, rating, count, mid_bad, reply_rate, fetched_at, source in rows:
            out.setdefault(store_id, {})[platform] = {
                'rating': rating, 'review_count': count,
                'mid_bad_count': mid_bad,
                'mid_reply_rate': reply_rate,
                'fetched_at': fetched_at, 'source': source}
        return out

    def ratings_on(self, biz_date):
        """按业务日期取评分快照（评分日报口径），供明细表跟随窗口日期切换。

        返回 {'date', 'prev_date', 'stores', 'chg'}：
          stores: store_id -> platform -> {rating, review_count, mid_bad_count,
                                           mid_reply_rate, fetched_at, source}
          chg:    {'rating': {sid: {platform: 分差}},
                   'mid_bad': {sid: {'meituan'|'douyin': 条数差}},
                   'reply':   {sid: {'meituan'|'douyin': 百分点差}}}
        涨跌基准取该业务日之前最近一个有数据的统计日；该业务日无日报数据
        （例如当日 08:00 尚未抓取）时返回 None，由调用方回退实时缓存。
        """
        with self.connect() as conn:
            rows = conn.execute(
                'SELECT store_id, platform, rating, mid_bad_count, mid_reply_rate,'
                ' updated_at, source FROM rating_daily_scores WHERE biz_date=?',
                (biz_date,)).fetchall()
            if not rows:
                return None
            prev_date = conn.execute(
                'SELECT MAX(biz_date) FROM rating_daily_scores WHERE biz_date<?',
                (biz_date,)).fetchone()[0]
            prev_rows = []
            if prev_date:
                prev_rows = conn.execute(
                    'SELECT store_id, platform, rating, mid_bad_count, mid_reply_rate'
                    ' FROM rating_daily_scores WHERE biz_date=?', (prev_date,)).fetchall()

        stores = {}
        for store_id, platform, rating, mid_bad, reply_rate, at, source in rows:
            stores.setdefault(store_id, {})[platform] = {
                'rating': rating, 'review_count': None,
                'mid_bad_count': mid_bad,
                'mid_reply_rate': reply_rate,
                'fetched_at': at, 'source': source}

        prev = {(sid, pf): (rt, mb, rr) for sid, pf, rt, mb, rr in prev_rows}
        rating_chg, mid_bad_chg, reply_chg = {}, {}, {}
        for (store_id, platform), (p_rating, p_mid, p_reply) in prev.items():
            cur = stores.get(store_id, {}).get(platform)
            if not cur:
                continue
            key = 'douyin' if platform == 'douyin' else 'meituan'
            if cur['rating'] is not None and p_rating is not None:
                delta = round(float(cur['rating']) - float(p_rating), 2)
                if delta:
                    rating_chg.setdefault(store_id, {})[platform] = delta
            if cur['mid_bad_count'] is not None and p_mid is not None:
                delta = int(cur['mid_bad_count']) - int(p_mid)
                if delta:
                    mid_bad_chg.setdefault(store_id, {})[key] = delta
            if cur['mid_reply_rate'] is not None and p_reply is not None:
                delta = round(float(cur['mid_reply_rate']) - float(p_reply), 1)
                if delta:
                    reply_chg.setdefault(store_id, {})[key] = delta
        return {'date': biz_date, 'prev_date': prev_date, 'stores': stores,
                'chg': {'rating': rating_chg, 'mid_bad': mid_bad_chg,
                        'reply': reply_chg}}

    def ratings_range(self, biz_date, start_date):
        """近 7 天窗口口径评分快照：评分取 biz_date 当日值，涨跌按窗口首日
        start_date 与 biz_date 的分值对比（如 18 日 vs 24 日）；
        新中差评数改为窗口 [start_date, biz_date] 内逐日快照的累计值。

        返回结构与 ratings_on 一致；biz_date 当日无日报数据时返回 None。
        mid_bad/reply 涨跌为「较上一统计日」逐日口径，累计模式下不返回，
        前端因此不显示中差评涨跌箭头。
        """
        snap = self.ratings_on(biz_date)
        if snap is None:
            return None
        with self.connect() as conn:
            mid_rows = conn.execute(
                'SELECT store_id, platform, SUM(mid_bad_count)'
                ' FROM rating_daily_scores WHERE biz_date BETWEEN ? AND ?'
                ' GROUP BY store_id, platform',
                (start_date, biz_date)).fetchall()
            start_rows = conn.execute(
                'SELECT store_id, platform, rating'
                ' FROM rating_daily_scores WHERE biz_date=?',
                (start_date,)).fetchall()
        win_mid = {(sid, pf): tot for sid, pf, tot in mid_rows}
        start_rating = {(sid, pf): rt for sid, pf, rt in start_rows}
        # 中差评：当日单日值 → 窗口累计值（窗口内无任何数据的门店保持 None）
        for sid in snap['stores']:
            for pf, cell in snap['stores'][sid].items():
                tot = win_mid.get((sid, pf))
                if tot is not None:
                    cell['mid_bad_count'] = int(tot)
        # 评分涨跌：窗口首日 vs 昨日（如 18 日与 24 日的分值对比）
        rating_chg = {}
        for sid in snap['stores']:
            for pf, cell in snap['stores'][sid].items():
                base = start_rating.get((sid, pf))
                if base is not None and cell['rating'] is not None:
                    delta = round(float(cell['rating']) - float(base), 2)
                    if delta:
                        rating_chg.setdefault(sid, {})[pf] = delta
        snap['prev_date'] = start_date
        snap['chg'] = {'rating': rating_chg, 'mid_bad': {}, 'reply': {}}
        return snap

    def store_ids_by_name(self):
        """门店名称 -> store_id 映射（评分导入按名称匹配用）。"""
        with self.connect() as conn:
            return {name: sid for name, sid in conn.execute(
                "SELECT store_name, store_id FROM stores WHERE store_name != ''")}

    def crawl_snapshot_batches(self, limit=50):
        """抓取批次列表：每批的行数、覆盖日期与门店数，供前端选择批次。"""
        with self.connect() as conn:
            rows = conn.execute(
                'SELECT batch_ts, COUNT(*) AS rows_n,\n'
                '                          COUNT(DISTINCT store_id) AS store_n,\n'
                '                          MIN(biz_date) AS min_date, MAX(biz_date) AS max_date,\n'
                '                          source\n'
                '                   FROM crawl_snapshots GROUP BY batch_ts, source\n'
                '                   ORDER BY batch_ts DESC LIMIT ?',
                (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    WEEKDAY_CN = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')

    def ticker(self, base_date=None, days_back=None):
        """按门店返回「昨日营业额 + 上周同一星期几的对比百分比」。

        数据来源：revenue_records 的日营业汇总（与页面其余板块同源）。
        base_date 缺省取昨天；若昨天整库无记录，则向前回退至最近有数据的一天，
        并在返回结果中标注 actual_today 与 fallback 天数，供前端提示。
        ref_date 固定为 base_date 减 7 天，即同一星期几、周对比口径。
        """
        today = date.today()
        if not base_date:
            probe = today - timedelta(days=1)
            hit = None
            for i in range(days_back or 7):
                day = probe - timedelta(days=i)
                if self._day_records(day.isoformat()):
                    hit = day
                    break
            base_date = hit.isoformat() if hit else (today - timedelta(days=1)).isoformat()
        base_day = date.fromisoformat(base_date)
        ref_day = base_day - timedelta(days=7)
        cur_rows = {r['store_id']: r for r in self._day_records(base_day.isoformat())}
        ref_rows = {r['store_id']: r for r in self._day_records(ref_day.isoformat())}
        items = []
        for sid, cur in cur_rows.items():
            revenue = round(cur['revenue'] or 0, 2)
            base = ref_rows.get(sid)
            base_rev = round(base['revenue'], 2) if base else None
            pct = None
            if base_rev is not None and base_rev > 0:
                pct = round((revenue - base_rev) / base_rev * 100, 1)
            items.append({
                'store_id': sid,
                'store_name': cur['store_name'],
                'city': cur.get('city', ''),
                'biz_type': cur.get('biz_type', ''),
                'revenue': revenue,
                'orders': cur['orders'],
                'base_revenue': base_rev,
                'pct': pct,
            })
        items.sort(key=lambda i: (i['pct'] is None, i['revenue']), reverse=True)
        with_base = sum(1 for i in items if i['pct'] is not None)
        total = round(sum(i['revenue'] for i in items), 2)
        total_base = round(sum(i['base_revenue'] or 0 for i in items), 2)
        total_pct = round((total - total_base) / total_base * 100, 1) if total_base > 0 else None
        return {
            'base_date': base_date,
            'base_weekday': self.WEEKDAY_CN[date.fromisoformat(base_date).weekday()],
            'ref_date': ref_day.isoformat(),
            'ref_weekday': self.WEEKDAY_CN[ref_day.weekday()],
            'today': today.isoformat(),
            'fallback_days': (today - timedelta(days=1) - date.fromisoformat(base_date)).days,
            'store_count': len(cur_rows),
            'compare_count': with_base,
            'total_revenue': total,
            'total_base_revenue': total_base,
            'total_pct': total_pct,
            'items': items,
        }

    def stores(self):
        sql = 'SELECT store_id, store_name, city, biz_type FROM stores'
        if CLOSED_STORE_IDS:
            sql += f' WHERE store_id NOT IN ({ALL_CLOSED_IDS_SQL})'
        sql += ' ORDER BY store_id'
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql)]

    def store_profiles(self):
        """门店经营档案（人工维护）：店长/餐位数/面积/人力/离职率/QSC。"""
        with self.connect() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM store_profiles')]

    def save_store_profile(self, store_id, fields):
        """新增或更新单店档案；fields 仅含白名单字段。"""
        with self.connect() as conn:
            conn.execute('''INSERT INTO store_profiles
                (store_id, manager, seats, area, staff, turnover_rate, qsc, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(store_id) DO UPDATE SET
                    manager=excluded.manager, seats=excluded.seats, area=excluded.area,
                    staff=excluded.staff, turnover_rate=excluded.turnover_rate,
                    qsc=excluded.qsc, updated_at=excluded.updated_at''',
                (store_id, fields.get('manager', ''), fields.get('seats', 0),
                 fields.get('area', 0), fields.get('staff', 0),
                 fields.get('turnover_rate', 0), fields.get('qsc', 0),
                 datetime.now().strftime('%Y-%m-%d %H:%M:%S')))

    def last_fetch_log(self, status=None):
        sql = 'SELECT * FROM fetch_logs'
        params = []
        if status:
            sql += ' WHERE status = ?'
            params.append(status)
        sql += ' ORDER BY id DESC LIMIT 1'
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    @staticmethod
    def last_week_bounds():
        """上一个完整自然周（周一~周日）的起止 ISO 日期。"""
        today = date.today()
        this_monday = today - timedelta(days=today.weekday())
        return ((this_monday - timedelta(days=7)).isoformat(),
                (this_monday - timedelta(days=1)).isoformat())

    def alerts(self, limit=50, store_id='all', last_week=False):
        sql = ("SELECT a.id, a.created_at, a.level, a.rule, a.store_id,\n"
               "                        COALESCE(s.store_name, a.store_name, '系统') AS store_name,\n"
               "                        a.biz_date, a.message, a.value\n"
               "                 FROM alerts a\n"
               "                 LEFT JOIN stores s ON s.store_id = a.store_id\n"
               "                 WHERE 1 = 1")
        params = []
        if last_week:
            ws, we = self.last_week_bounds()
            sql += ' AND a.biz_date BETWEEN ? AND ?'
            params.extend([ws, we])
        if store_id and store_id != 'all':
            sql += ' AND a.store_id = ?'
            params.append(store_id)
        sql += ' ORDER BY a.id DESC LIMIT ?'
        params.append(limit)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def alert_counts(self, days=7, store_id='all', last_week=False):
        if last_week:
            ws, we = self.last_week_bounds()
            where = 'biz_date BETWEEN ? AND ?'
            params = [ws, we]
        else:
            cutoff = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
            where = 'created_at >= ?'
            params = [cutoff]
        if store_id and store_id != 'all':
            where += ' AND store_id = ?'
            params.append(store_id)
        with self.connect() as conn:
            by_level = conn.execute(
                f'SELECT level, COUNT(*) AS c FROM alerts WHERE {where} GROUP BY level',
                params).fetchall()
            store_count = conn.execute(
                f"SELECT COUNT(DISTINCT store_id) AS c FROM alerts\n"
                f"                    WHERE {where} AND store_id IS NOT NULL AND store_id != '__system__'",
                params).fetchone()['c']
        counts = {'alert_count': 0, 'critical_count': 0,
                  'warning_count': 0, 'alert_store_count': store_count}
        for row in by_level:
            counts[f"{row['level']}_count"] = row['c']
            counts['alert_count'] += row['c']
        return counts

    def store_alert_levels(self, days=7, last_week=False):
        """每门店告警最高级别；默认最近 N 天，last_week=True 则取上一个完整自然周。"""
        if last_week:
            ws, we = self.last_week_bounds()
            where = 'biz_date BETWEEN ? AND ?'
            params = [ws, we]
        else:
            cutoff = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
            where = 'created_at >= ?'
            params = [cutoff]
        with self.connect() as conn:
            rows = conn.execute(
                f'SELECT store_id, level FROM alerts WHERE {where} AND store_id IS NOT NULL',
                params).fetchall()
        best = {}
        for row in rows:
            sid = row['store_id']
            if sid is None:
                continue
            if LEVEL_ORDER.get(row['level'], 0) > LEVEL_ORDER.get(best.get(sid, ''), 0):
                best[sid] = row['level']
        return best

    def overview(self, start, end, store_id='all'):
        """KPI 汇总：窗口期总额、最新日总额（较前一日环比）、告警统计。

        start/end 为 YYYY-MM-DD 闭区间。最新日取窗口内实际有数据的最晚日期，
        环比取该日前一日历日（可能落在窗口外）。
        """
        records = self.query_records(start=start, end=end, store_id=store_id)
        kpi = {
            'start': start, 'end': end,
            'is_single_day': start == end, 'store_filter': store_id,
            'total_revenue': 0, 'total_orders': 0, 'store_count': 0, 'record_count': 0,
            'latest_date': '', 'latest_total': 0, 'prev_total': 0, 'mom': None,
            'avg_ticket': 0, 'total_guests': 0, 'total_tables': 0,
            'total_recharge': 0, 'total_recharge_count': 0,
            'recharge_store_count': 0, 'latest_recharge': 0, 'latest_recharge_count': 0,
            'latest_store_count': 0, 'latest_partial': False,
            'mom_base_date': '', 'in_progress': False,
            # 上期窗口（同长度向前平移）：单日今日窗口 → 上期就是昨日
            'prev_window_start': '', 'prev_window_end': '',
            'prev_window_revenue': 0, 'prev_window_mom': None,
            'prev_window_recharge_count': 0, 'prev_window_recharge_count_mom': None,
            'base_window_start': '', 'base_window_end': '',
        }
        # 上期窗口 = 当前窗口向前平移自身跨度；环比基准 = 上期窗口再向前平移 7 天（上期的上周同日）。
        # 即单日 12-09：上期=12-08，环比算 12-08 vs 12-01（与看板「上周同日」口径一致）。
        span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        pw_end = date.fromisoformat(start) - timedelta(days=1)
        pw_start = pw_end - timedelta(days=span - 1)
        bw_end = pw_end - timedelta(days=7)
        bw_start = pw_start - timedelta(days=7)
        pwr = self.query_records(start=pw_start.isoformat(), end=pw_end.isoformat(),
                                 store_id=store_id)
        bwr = self.query_records(start=bw_start.isoformat(), end=bw_end.isoformat(),
                                 store_id=store_id)
        prev_window_revenue = sum(r['revenue'] for r in pwr)
        base_window_revenue = sum(r['revenue'] for r in bwr)
        prev_window_rc_count = sum(r.get('recharge_count') or 0 for r in pwr)
        base_window_rc_count = sum(r.get('recharge_count') or 0 for r in bwr)
        kpi['prev_window_start'] = pw_start.isoformat()
        kpi['prev_window_end'] = pw_end.isoformat()
        kpi['base_window_start'] = bw_start.isoformat()
        kpi['base_window_end'] = bw_end.isoformat()
        kpi['prev_window_revenue'] = round(prev_window_revenue, 2)
        kpi['prev_window_recharge_count'] = prev_window_rc_count
        if base_window_revenue > 0:
            kpi['prev_window_mom'] = round(
                (prev_window_revenue - base_window_revenue) / base_window_revenue, 4)
        if base_window_rc_count > 0:
            kpi['prev_window_recharge_count_mom'] = round(
                (prev_window_rc_count - base_window_rc_count) / base_window_rc_count, 4)
        if records:
            orders = sum(r['orders'] for r in records)
            revenue = sum(r['revenue'] for r in records)
            by_date = {}
            stores_on = {}
            for r in records:
                d = r['biz_date']
                by_date[d] = by_date.get(d, 0) + r['revenue']
                stores_on.setdefault(d, set()).add(r['store_id'])
            dates = sorted(by_date)
            latest_date = dates[-1]
            latest_total = by_date[latest_date]
            peak_stores = len({r['store_id'] for r in self.query_records(start=start, end=end)})
            latest_stores = len(stores_on[latest_date])
            prev_cal_date = (date.fromisoformat(latest_date) - timedelta(days=1)).isoformat()
            prev_cal_day = self._day_records(prev_cal_date)
            prev_cal_stores = len({r['store_id'] for r in prev_cal_day})
            ref_stores = max(peak_stores, prev_cal_stores)
            latest_partial = latest_stores < max(1, round(ref_stores * 0.6))
            base_date = latest_date
            if latest_partial:
                full = [d for d in dates
                        if len(stores_on[d]) >= max(1, round(peak_stores * 0.6))]
                if full:
                    base_date = full[-1]
            prev_date = (date.fromisoformat(base_date) - timedelta(days=1)).isoformat()
            prev_total = sum(r['revenue'] for r in
                             self.query_records(start=prev_date, end=prev_date, store_id=store_id))
            base_total = by_date.get(base_date, latest_total)
            in_progress = latest_date == date.today().isoformat()
            mom = None
            if not latest_partial and not in_progress and prev_total > 0:
                mom = round((latest_total - prev_total) / prev_total, 4)
            kpi.update({
                'total_revenue': round(revenue, 2),
                'total_orders': orders,
                'store_count': len({r['store_id'] for r in records}),
                'record_count': len(records),
                'latest_date': latest_date,
                'latest_total': round(latest_total, 2),
                'prev_total': round(prev_total, 2),
                'latest_store_count': latest_stores,
                'latest_partial': latest_partial,
                'in_progress': in_progress,
                'mom_base_date': base_date,
                'base_total': round(base_total, 2),
                'mom': mom,
                'avg_ticket': round(revenue / orders, 1) if orders else 0,
                'total_guests': sum(r['guests'] or 0 for r in records),
                'total_tables': sum(r['tables'] or 0 for r in records),
                'total_recharge': round(sum(r.get('recharge') or 0 for r in records), 2),
                'total_recharge_count': sum(r.get('recharge_count') or 0 for r in records),
                'recharge_store_count': len({r['store_id'] for r in records
                                             if (r.get('recharge') or 0) != 0}),
                'latest_recharge': round(sum(r.get('recharge') or 0 for r in records
                                             if r['biz_date'] == latest_date), 2),
                'latest_recharge_count': sum(r.get('recharge_count') or 0 for r in records
                                             if r['biz_date'] == latest_date),
            })
            kpi.update(self.alert_counts(store_id=store_id, last_week=True))
        return {'kpi': kpi}

    def table(self, start, end, store_id='all'):
        """门店明细：窗口期累计、最新日、环比（较该店前一日）、客单价、渠道拆分、告警级别。

        环比取每家门店自身最新日与其前一自然日相比，避免各店最后一天不一致时
        拿「窗口结束日 - 1」硬比导致口径错位。前一日缺数据则环比为空。
        """
        records = self.query_records(start=start, end=end, store_id=store_id)
        grouped = {}
        for rec in records:
            grouped.setdefault(rec['store_id'], []).append(rec)
        prev_by_store = {}
        latest_dates = {}
        for sid, recs in grouped.items():
            recs.sort(key=lambda r: r['biz_date'])
            latest_dates[sid] = recs[-1]['biz_date']
        need_prev = {sid: (date.fromisoformat(d) - timedelta(days=1)).isoformat()
                     for sid, d in latest_dates.items()}
        if need_prev:
            span = sorted(need_prev.values())
            for rec in self.query_records(span[0], span[-1]):
                prev_by_store[(rec.get('store_id'), rec.get('biz_date'))] = (
                    rec['revenue'], rec.get('guests', 0) or 0)
        levels = self.store_alert_levels(last_week=True)
        rows = []
        for sid, recs in grouped.items():
            latest = recs[-1]
            total = sum(r['revenue'] for r in recs)
            orders = sum(r['orders'] for r in recs)
            mom = None
            prev_rev, prev_guests = prev_by_store.get((sid, need_prev.get(sid)), (0, 0))
            if prev_rev > 0:
                mom = round((latest['revenue'] - prev_rev) / prev_rev, 4)
            # 客单价：与客流数同一业务日的实收 ÷ 客流，一位小数；客流为 0 时为空
            latest_guests = latest.get('guests', 0) or 0
            latest_spend = round(latest['revenue'] / latest_guests, 1) if latest_guests > 0 else None
            prev_spend = round(prev_rev / prev_guests, 1) if prev_guests > 0 else None
            chan = {group: 0 for group in CHANNEL_GROUPS}
            chan[CHANNEL_OTHER] = 0
            for rec in recs:
                for group, value in _channel_sums(_payments_of(rec)).items():
                    chan[group] += value
            online = chan['美团'] + chan['抖音']
            recharge = sum(r.get('recharge', 0) or 0 for r in recs)
            recharge_count = sum(r.get('recharge_count', 0) or 0 for r in recs)
            rows.append({
                'store_id': sid,
                'store_name': latest['store_name'],
                'city': _city_of(latest['store_name']),
                'biz_type': latest.get('biz_type', ''),
                'total_revenue': round(total, 2),
                'latest_revenue': round(latest['revenue'], 2),
                'latest_date': latest['biz_date'],
                'mom': mom,
                'total_orders': orders,
                'avg_ticket': round(total / orders, 1) if orders else 0,
                'total_guests': sum(r.get('guests', 0) or 0 for r in recs),
                'latest_orders': latest['orders'],
                'latest_guests': latest_guests,
                'latest_spend': latest_spend,
                'prev_spend': prev_spend,
                'meituan_revenue': round(chan['美团'], 2),
                'douyin_revenue': round(chan['抖音'], 2),
                'member_revenue': round(chan['会员预存实收'], 2),
                'recharge': round(recharge, 2),
                'recharge_count': recharge_count,
                'latest_recharge': round(latest.get('recharge', 0) or 0, 2),
                'online_revenue': round(online, 2),
                'online_pct': round(online / total, 4) if total > 0 else None,
                'alert_level': levels.get(sid, ''),
            })
        rows.sort(key=lambda x: x['total_revenue'], reverse=True)
        return rows

    # ---------------- 储值/营收目标与完成率快照 ----------------
    _TARGET_TABLES = ('recharge_targets', 'revenue_targets')

    def _targets(self, table):
        """门店月度目标：store_id → {'target', 'completion', 'plan_month'}。"""
        with self.connect() as conn:
            recs = conn.execute(
                f'SELECT store_id, target, completion, plan_month FROM {table}'
            ).fetchall()
        return {r['store_id']: dict(r) for r in recs}

    def recharge_targets(self):
        return self._targets('recharge_targets')

    def revenue_targets(self):
        """营收目标：store_id → {'target','day_targets','completion','day_completion','plan_month'}。"""
        with self.connect() as conn:
            recs = conn.execute(
                '''SELECT store_id, target, day_targets,
                          completion, day_completion, plan_month
                   FROM revenue_targets'''
            ).fetchall()
        return {r['store_id']: dict(r) for r in recs}

    def _set_target(self, table, store_id, target, plan_month=''):
        """写入/更新门店月度目标（导入脚本调用），完成率快照保持不变。"""
        with self.connect() as conn:
            conn.execute(
                f'''INSERT INTO {table} (store_id, target, plan_month, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(store_id) DO UPDATE SET
                        target=excluded.target,
                        plan_month=excluded.plan_month,
                        updated_at=excluded.updated_at''',
                (store_id, round(float(target), 2), plan_month, utc_now_str()))

    def set_recharge_target(self, store_id, target, plan_month=''):
        self._set_target('recharge_targets', store_id, target, plan_month)

    def set_revenue_target(self, store_id, target, day_targets=None, plan_month=''):
        """写入/更新门店营收月度目标；day_targets 为逐日计划值 {日: 金额}（可空）。"""
        with self.connect() as conn:
            conn.execute(
                '''INSERT INTO revenue_targets
                       (store_id, target, day_targets, plan_month, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(store_id) DO UPDATE SET
                       target=excluded.target,
                       day_targets=excluded.day_targets,
                       plan_month=excluded.plan_month,
                       updated_at=excluded.updated_at''',
                (store_id, round(float(target), 2),
                 json.dumps(day_targets or {}, ensure_ascii=False)
                 if day_targets else '',
                 plan_month, utc_now_str()))

    def _month_sum_by_store(self, column, start_day, end_day):
        """各门店区间累计值（revenue / recharge），供完成率快照计算。"""
        with self.connect() as conn:
            recs = conn.execute(
                f'''SELECT store_id, SUM({column}) AS total
                    FROM revenue_records
                    WHERE biz_date BETWEEN ? AND ?
                    GROUP BY store_id''', (start_day, end_day)).fetchall()
        return {r['store_id']: round(r['total'] or 0, 2) for r in recs}

    def refresh_target_completions(self):
        """重算并持久化储值/营收完成率快照（每次抓取/同步后调用）。

        月度口径：本月 1 日至今天累计 ÷ 当月目标；
        当日口径（仅营收目标）：各店最新营业日累计营收 ÷ 该日计划值
        （day_targets 里按营业日的「日」取值）；
        仅对 plan_month 等于当前月份的计划计算，旧月份计划不参与（快照清空，
        前端显示「--」）。目标缺失或 ≤ 0 时完成率同样为 NULL。"""
        month_start = date.today().replace(day=1).isoformat()
        today = date.today().isoformat()
        current_month = today[:7]
        sums = {
            'recharge_targets': self._month_sum_by_store(
                'recharge', month_start, today),
            'revenue_targets': self._month_sum_by_store(
                'revenue', month_start, today),
        }
        # 各店最新营业日及其营收（供「当日完成率」快照）
        with self.connect() as conn:
            latest = conn.execute(
                '''SELECT r.store_id, r.biz_date, r.revenue
                   FROM revenue_records r
                   JOIN (SELECT store_id, MAX(biz_date) AS d
                         FROM revenue_records GROUP BY store_id) m
                     ON m.store_id=r.store_id AND m.d=r.biz_date'''
            ).fetchall()
        latest_by_store = {r['store_id']: (r['biz_date'], r['revenue'])
                           for r in latest}
        with self.connect() as conn:
            for table, by_store in sums.items():
                for row in conn.execute(
                        f'SELECT store_id, target, completion, plan_month '
                        f'FROM {table}'):
                    target = float(row['target'] or 0)
                    pct = None
                    if (row['plan_month'] or '') == current_month and target > 0:
                        pct = round(by_store.get(row['store_id'], 0) / target, 4)
                    if row['completion'] == pct:
                        continue
                    conn.execute(
                        f'UPDATE {table} SET completion=?, updated_at=? '
                        'WHERE store_id=?',
                        (pct, utc_now_str(), row['store_id']))
            # 当日完成率快照（仅 revenue_targets）：最新营业日营收 ÷ 当日计划值
            for row in conn.execute(
                    'SELECT store_id, day_targets, day_completion, plan_month '
                    'FROM revenue_targets'):
                day_map = {}
                try:
                    day_map = json.loads(row['day_targets'] or '{}')
                except (TypeError, ValueError):
                    pass
                info = latest_by_store.get(row['store_id'])
                pct = None
                if (row['plan_month'] or '') == current_month and info and day_map:
                    biz_date, revenue = info
                    dtarget = day_map.get(str(date.fromisoformat(biz_date).day))
                    if dtarget and float(dtarget) > 0:
                        pct = round(revenue / float(dtarget), 4)
                if row['day_completion'] == pct:
                    continue
                conn.execute(
                    'UPDATE revenue_targets SET day_completion=?, updated_at=? '
                    'WHERE store_id=?',
                    (pct, utc_now_str(), row['store_id']))

    def channels(self, start, end, store_id='all'):
        """渠道构成：窗口期内实收按支付渠道分组汇总，含总体占比与门店拆分。"""
        records = self.query_records(start=start, end=end, store_id=store_id)
        totals = {group: 0 for group in CHANNEL_GROUPS}
        totals[CHANNEL_OTHER] = 0
        by_store = {}
        total_revenue = 0
        for rec in records:
            for group, value in _channel_sums(_payments_of(rec)).items():
                totals[group] += value
            total_revenue += rec['revenue']
            item = by_store.setdefault(rec['store_id'], {
                'store_id': rec['store_id'], 'store_name': rec['store_name'], 'revenue': 0,
                **{group: 0 for group in list(CHANNEL_GROUPS) + [CHANNEL_OTHER]},
            })
            item['revenue'] += rec['revenue']
            for group, value in _channel_sums(_payments_of(rec)).items():
                item[group] += value
        channel_total = sum(totals.values())
        denom = total_revenue if total_revenue > 0 else 0
        groups = []
        for group, amount in sorted(totals.items(), key=lambda kv: kv[1], reverse=True):
            groups.append({
                'key': group, 'label': group, 'amount': round(amount, 2),
                'pct': round(amount / denom, 4) if denom else 0,
                'color': CHANNEL_COLORS.get(group, '#94a3b8'),
            })
        online_amount = totals['美团'] + totals['抖音']
        store_rows = []
        for item in by_store.values():
            revenue = item['revenue']
            online = item['美团'] + item['抖音']
            store_rows.append({
                'store_id': item['store_id'], 'store_name': item['store_name'],
                'revenue': round(revenue, 2),
                'meituan': round(item['美团'], 2), 'douyin': round(item['抖音'], 2),
                'member': round(item['会员预存实收'], 2), 'other': round(item[CHANNEL_OTHER], 2),
                'online_pct': round(online / revenue, 4) if revenue > 0 else None,
            })
        store_rows.sort(key=lambda x: x['revenue'], reverse=True)
        online = {
            'meituan': round(totals['美团'], 2), 'douyin': round(totals['抖音'], 2),
            'amount': round(online_amount, 2),
            'pct': round(online_amount / denom, 4) if denom else None,
        }
        member = {
            'amount': round(totals['会员预存实收'], 2),
            'pct': round(totals['会员预存实收'] / denom, 4) if denom else None,
        }
        return {'total_revenue': round(total_revenue, 2), 'channel_total': round(channel_total, 2),
                'groups': groups, 'online': online, 'member': member, 'by_store': store_rows}

    def series(self, start, end, store_id='all'):
        """趋势序列：窗口期内每日合计、每日单店均值、选中门店明细。"""
        records = self.query_records(start=start, end=end)
        dates = sorted({r['biz_date'] for r in records})
        by_date = {}
        store_names = {}
        for r in records:
            by_date.setdefault(r['biz_date'], {})[r['store_id']] = r['revenue']
            store_names[r['store_id']] = r['store_name']
        total = []
        average = []
        for d in dates:
            day = by_date.get(d, {})
            if store_id == 'all':
                total.append(round(sum(day.values()), 2))
            else:
                total.append(round(day.get(store_id) or 0, 2))
            average.append(round(sum(day.values()) / len(day), 2) if day else None)
        stores = []
        for sid, name in sorted(store_names.items(), key=lambda kv: kv[1]):
            if sid != 'all' and sid != store_id:
                stores.append({'store_id': sid, 'store_name': name,
                               'data': [day.get(sid) for day in by_date.values()]})
        return {'labels': dates, 'total': total, 'average': average, 'stores': stores}

    def week_compare(self, store_id='all', days=7):
        """近 N 周全门店每日营业额 vs 前 N 周，严格按星期逐日对齐。

        锚点取「昨天」与「库内最新营业日」中较早者：今天数据未抓完，不计入；
        若库内最新日落后于昨天（如节假日未抓），以库内最新日为准避免末尾空档。
        days 会规整为 7 的整数倍（1周=7天、4周=28天、8周=56天），保证上期
        恰好前移整数周，周二对周二、周一才对周一；否则 30/60 天会错位 2/4 天。
        当期 = [anchor-(N-1), anchor]，上期 = [anchor-(2N-1), anchor-N]，
        两条线按下标对齐，日期缺失日补 0。返回值 days 为规整后的实际天数。
        """
        weeks = max(1, int(round((days or 7) / 7)))
        days = weeks * 7
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(biz_date) AS d, MIN(biz_date) AS first "
                               "FROM revenue_records").fetchone()
        latest = row['d'] if row and row['d'] else date.today().isoformat()
        history_start = row['first'] if row else None
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        anchor = min(yesterday, latest)
        a = date.fromisoformat(anchor)
        cur_dates = [(a - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        prev_dates = [(a - timedelta(days=2 * days - 1 - i)).isoformat() for i in range(days)]
        start, end = prev_dates[0], cur_dates[-1]
        records = self.query_records(start=start, end=end, store_id=store_id)
        by_date = {}
        for r in records:
            by_date[r['biz_date']] = by_date.get(r['biz_date'], 0) + r['revenue']
        current = [round(by_date.get(d, 0), 2) for d in cur_dates]
        previous = [round(by_date.get(d, 0), 2) for d in prev_dates]
        cur_total = round(sum(current), 2)
        prev_total = round(sum(previous), 2)
        mom = round((cur_total - prev_total) / prev_total, 4) if prev_total > 0 else None
        return {
            'anchor': anchor, 'days': days,
            'current_dates': cur_dates, 'previous_dates': prev_dates,
            'labels': [d[5:] for d in cur_dates],
            'current': current, 'previous': previous,
            'current_total': cur_total, 'previous_total': prev_total, 'mom': mom,
            'history_start': history_start,
            'prev_missing_days': sum(1 for d in prev_dates
                                     if history_start and d < history_start),
        }

    def recharge_detail(self, start, end, store_id='all', days=None):
        """会员储值弹窗整体数据：窗口期/当日储值金额与笔数、档位笔数、当月完成率。

        days 为弹窗周期筛选（1/7/30/90 天）：days=1 表示当日；7/30/90 以库内
        最新业务日（不晚于昨天）为锚点回算 start/end，与看板主日期窗口无关；
        不给定时沿用传入的 start/end。「当日储值金额/笔数」始终取今天的数据，
        不随所选窗口退化为窗口最后一天（昨天）。
        同时返回同窗口的逐店数据，供弹窗表格随筛选器同步刷新。
        """
        if days:
            days = int(days)
            with self.connect() as conn:
                row = conn.execute(
                    'SELECT MAX(biz_date) AS d FROM revenue_records').fetchone()
            latest_db = row['d'] if row else None
            anchor = date.today() if days == 1 else date.today() - timedelta(days=1)
            if days != 1 and latest_db:
                try:
                    anchor = min(anchor, date.fromisoformat(latest_db))
                except ValueError:
                    pass
            end = anchor.isoformat()
            start = (anchor - timedelta(days=days - 1)).isoformat()
        records = self.query_records(start=start, end=end, store_id=store_id)
        tiers = {k: 0 for k in ('200', '300', '500', '598', 'other')}
        with self.connect() as conn:
            if store_id == 'all':
                rows = conn.execute(
                    'SELECT tier, SUM(count) AS n FROM recharge_tiers '
                    'WHERE biz_date BETWEEN ? AND ? GROUP BY tier', (start, end))
            else:
                rows = conn.execute(
                    'SELECT tier, SUM(count) AS n FROM recharge_tiers '
                    'WHERE biz_date BETWEEN ? AND ? AND store_id=? GROUP BY tier',
                    (start, end, store_id))
            for r in rows:
                if r['tier'] in tiers:
                    tiers[r['tier']] = int(r['n'] or 0)
            tr = conn.execute('SELECT MIN(biz_date) AS d FROM recharge_tiers').fetchone()
            tier_start = tr['d'] if tr else None
        # 「当日」固定取今天，与所选窗口无关；今天尚未抓取到数据时回退到窗口内最新日
        today = date.today().isoformat()
        day_records = self.query_records(start=today, end=today, store_id=store_id)
        if day_records:
            latest_date = today
        else:
            latest_date = max((r['biz_date'] for r in records), default=today)
            day_records = [r for r in records if r['biz_date'] == latest_date]
        latest_amount = sum(r.get('recharge') or 0 for r in day_records)
        latest_count = sum(r.get('recharge_count') or 0 for r in day_records)

        # 同窗口逐店数据：弹窗表格随周期筛选一起刷新
        grouped = {}
        for rec in records:
            grouped.setdefault(rec['store_id'], []).append(rec)
        levels = self.store_alert_levels(last_week=True)
        stores = []
        for sid, recs in grouped.items():
            recs.sort(key=lambda x: x['biz_date'])
            last = recs[-1]
            stores.append({
                'store_id': sid,
                'store_name': last.get('store_name') or sid,
                'recharge': round(sum(r.get('recharge') or 0 for r in recs), 2),
                'recharge_count': sum(r.get('recharge_count') or 0 for r in recs),
                'latest_recharge': round(last.get('recharge') or 0, 2),
                'total_revenue': round(sum(r.get('revenue') or 0 for r in recs), 2),
                'alert_level': levels.get(sid, ''),
            })
        stores.sort(key=lambda s: s['store_name'])

        # 当月储值完成率：按筛选门店汇总，目标与完成率均取 recharge_targets 快照
        targets = self.recharge_targets()
        month = date.today().strftime('%Y-%m')
        ids = ({r['store_id'] for r in records} if store_id == 'all'
               else {store_id})
        t_sum = sum(float(t['target'] or 0) for sid, t in targets.items()
                    if sid in ids and (t.get('plan_month') or '') == month)
        # 当月累计储值（截至今天，不局限当前窗口）
        month_start = date.today().replace(day=1).isoformat()
        month_recs = self.query_records(start=month_start,
                                        end=date.today().isoformat(),
                                        store_id=store_id)
        month_amount = sum(r.get('recharge') or 0 for r in month_recs)
        completion = round(month_amount / t_sum, 4) if t_sum > 0 else None
        return {
            'start': start, 'end': end, 'days': days, 'latest_date': latest_date,
            'window_recharge': round(sum(r.get('recharge') or 0 for r in records), 2),
            'window_count': sum(r.get('recharge_count') or 0 for r in records),
            'latest_recharge': round(latest_amount, 2),
            'latest_count': latest_count,
            'tiers': tiers, 'tier_start': tier_start, 'stores': stores,
            'month_target': round(t_sum, 2), 'month_recharge': round(month_amount, 2),
            'month_completion': completion, 'month': month,
        }

    def status(self):
        success = self.last_fetch_log(status='success')
        latest = self.last_fetch_log()
        if latest:
            return {
                'last_fetch_at': success['finished_at'] if success else None,
                'last_status': latest['status'],
                'last_records': latest['records'],
                'last_message': latest['message'],
            }
        return {'last_fetch_at': None, 'last_status': None, 'last_records': 0, 'last_message': ''}

    def demo_data(self, days=7):
        """导出演示数据快照，供前端在接口不可达时离线降级展示。"""
        today = date.today()
        start = (today - timedelta(days=days - 1)).isoformat()
        end = today.isoformat()
        return {
            'overview': self.overview(start, end),
            'series': self.series(start, end, 'all'),
            'table': self.table(start, end, 'all'),
            'channels': self.channels(start, end, 'all'),
            'alerts': self.alerts(20),
        }
