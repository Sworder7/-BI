'''MySQL 数据持久化同步服务。

运行时主库仍为本地 SQLite（data/monitor.db），本模块按可配置周期
（config.ini [mysql] sync_interval_minutes）把全部业务数据同步到 MySQL：

同步策略（保证完整、可查询、不重复写入）：
  - 维度/小表（stores、city_weather、store_ratings、revenue_records）：
    每周期全量读取，按自然键 INSERT ... ON DUPLICATE KEY UPDATE（幂等，
    覆盖回填/充值补抓等对旧行的原地更新）；
  - 追加表（fetch_logs、alerts、intraday_snapshots、crawl_snapshots）：
    按 SQLite rowid 水位线增量同步，断点续传（水位线存 MySQL sync_state）；
  - 分块 executemany（每块 500 行），逐表提交，单表失败不影响其他表；
  - 连接异常指数退避重试（最多 3 次），全部失败仅记日志，不影响主流程。

建表 SQL 见 sql/mysql_schema.sql；首次连接自动执行 CREATE TABLE IF NOT EXISTS
（不含 CREATE DATABASE，请先用管理员账号建库并授权）。
'''
from __future__ import annotations

import threading
import time

import pymysql

from scraper.logging_setup import get_logger
from server.database import utc_now_str

log = get_logger('mysql_sync')

CHUNK = 500
_RETRY_SLEEP_MAX = 15

# ---------------------------------------------------------------- 建表 DDL
_SCHEMA_SQL = '''
CREATE TABLE IF NOT EXISTS stores (
  store_id   VARCHAR(32)  NOT NULL,
  store_name VARCHAR(128) NOT NULL,
  city       VARCHAR(64)  NOT NULL DEFAULT '',
  biz_type   VARCHAR(16)  NOT NULL DEFAULT '',
  first_seen DATETIME     NULL,
  last_seen  DATETIME     NULL,
  PRIMARY KEY (store_id),
  KEY idx_stores_name (store_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS revenue_records (
  id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '技术主键（MySQL 自增，与源库 rowid 无对应关系）',
  store_id        VARCHAR(32)   NOT NULL,
  biz_date        DATE          NOT NULL,
  revenue         DECIMAL(14,2) NOT NULL DEFAULT 0,
  orders          INT UNSIGNED  NOT NULL DEFAULT 0,
  avg_ticket      DECIMAL(10,2) NOT NULL DEFAULT 0,
  revenue_gross   DECIMAL(14,2) NOT NULL DEFAULT 0,
  dish_revenue    DECIMAL(14,2) NOT NULL DEFAULT 0,
  discount_amount DECIMAL(14,2) NOT NULL DEFAULT 0,
  `tables`        SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  guests          INT UNSIGNED  NOT NULL DEFAULT 0,
  open_rate       DECIMAL(6,4)  NULL,
  seat_rate       DECIMAL(6,4)  NULL,
  recharge        DECIMAL(14,2) NOT NULL DEFAULT 0,
  recharge_count  INT UNSIGNED  NOT NULL DEFAULT 0,
  metrics_json    JSON          NULL,
  fetched_at      DATETIME      NULL,
  source          VARCHAR(16)   NOT NULL DEFAULT '',
  PRIMARY KEY (id),
  UNIQUE KEY uq_revenue_store_date (store_id, biz_date),
  KEY idx_revenue_date (biz_date),
  KEY idx_revenue_source (source)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS fetch_logs (
  id          BIGINT UNSIGNED NOT NULL,
  started_at  DATETIME NULL,
  finished_at DATETIME NULL,
  status      VARCHAR(16) NOT NULL,
  mode        VARCHAR(16) NOT NULL DEFAULT '',
  records     INT UNSIGNED NOT NULL DEFAULT 0,
  message     TEXT NULL,
  PRIMARY KEY (id),
  KEY idx_fetch_logs_status (status, finished_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS alerts (
  id         BIGINT UNSIGNED NOT NULL,
  created_at DATETIME NOT NULL,
  level      VARCHAR(16) NOT NULL,
  rule       VARCHAR(64) NOT NULL,
  store_id   VARCHAR(32) NULL,
  store_name VARCHAR(128) NOT NULL DEFAULT '',
  biz_date   DATE NULL,
  message    TEXT NOT NULL,
  `value`    DECIMAL(14,4) NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_alert_dedup (store_id, rule, biz_date),
  KEY idx_alerts_level (level, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS intraday_snapshots (
  biz_date    DATE NOT NULL,
  ts          DATETIME NOT NULL,
  store_id    VARCHAR(32) NOT NULL DEFAULT 'all',
  revenue     DECIMAL(14,2) NOT NULL DEFAULT 0,
  orders      INT UNSIGNED NOT NULL DEFAULT 0,
  store_count INT UNSIGNED NOT NULL DEFAULT 0,
  source      VARCHAR(16) NOT NULL DEFAULT 'page',
  PRIMARY KEY (biz_date, ts, store_id),
  KEY idx_intraday_date (biz_date, store_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS crawl_snapshots (
  id              BIGINT UNSIGNED NOT NULL,
  batch_ts        DATETIME NOT NULL,
  biz_date        DATE NOT NULL,
  store_id        VARCHAR(32) NOT NULL,
  store_name      VARCHAR(128) NOT NULL DEFAULT '',
  biz_type        VARCHAR(16) NOT NULL DEFAULT '',
  revenue         DECIMAL(14,2) NOT NULL DEFAULT 0,
  revenue_gross   DECIMAL(14,2) NOT NULL DEFAULT 0,
  discount_amount DECIMAL(14,2) NOT NULL DEFAULT 0,
  orders          INT UNSIGNED NOT NULL DEFAULT 0,
  guests          INT UNSIGNED NOT NULL DEFAULT 0,
  `tables`        SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  avg_ticket      DECIMAL(10,2) NOT NULL DEFAULT 0,
  recharge        DECIMAL(14,2) NOT NULL DEFAULT 0,
  recharge_count  INT UNSIGNED NOT NULL DEFAULT 0,
  source          VARCHAR(16) NOT NULL DEFAULT 'crawl',
  fetched_at      DATETIME NULL,
  PRIMARY KEY (id),
  KEY idx_crawl_date (biz_date, store_id),
  KEY idx_crawl_batch (batch_ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS city_weather (
  city       VARCHAR(64) NOT NULL,
  cond       VARCHAR(32) NOT NULL DEFAULT '',
  temp_c     VARCHAR(16) NOT NULL DEFAULT '',
  fetched_at DATETIME NULL,
  PRIMARY KEY (city)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS store_ratings (
  store_id     VARCHAR(32) NOT NULL,
  platform     VARCHAR(16) NOT NULL,
  rating       DECIMAL(3,2) NULL,
  review_count INT UNSIGNED NULL,
  fetched_at   DATETIME NULL,
  source       VARCHAR(16) NOT NULL DEFAULT 'import',
  PRIMARY KEY (store_id, platform),
  KEY idx_ratings_platform (platform, fetched_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS sync_state (
  table_name     VARCHAR(64) NOT NULL,
  last_rowid     BIGINT UNSIGNED NOT NULL DEFAULT 0,
  last_synced_at DATETIME NULL,
  PRIMARY KEY (table_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
'''

# ------------------------------------------------------------ 表同步规格
# mode: 'full' 全量 UPSERT（小表/需覆盖原地更新）；'append' rowid 水位线增量
# dt_cols/date_cols：需要把 '' 规整为 NULL 的 DATETIME/DATE 列
_TABLE_SPECS = [
    {
        'name': 'stores',
        'mode': 'full',
        'select': 'SELECT store_id, store_name, city, biz_type, first_seen, last_seen FROM stores',
        'upsert': ('INSERT INTO stores (store_id, store_name, city, biz_type, first_seen, last_seen) '
                   'VALUES (%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE store_name=VALUES(store_name), city=VALUES(city), '
                   'biz_type=VALUES(biz_type), last_seen=VALUES(last_seen)'),
        'dt_cols': ('first_seen', 'last_seen'),
    },
    {
        'name': 'revenue_records',
        'mode': 'full',
        # 不绑定源库 id：id 由 MySQL 自增分配，幂等性靠 UNIQUE(store_id, biz_date)。
        # 这样源库 rowid 重建（如 SQLite 重新初始化）也不会因主键冲突吞掉新数据。
        'select': ('SELECT store_id, biz_date, revenue, orders, avg_ticket, revenue_gross, '
                   'dish_revenue, discount_amount, `tables`, guests, open_rate, seat_rate, recharge, '
                   'recharge_count, metrics_json, fetched_at, source FROM revenue_records ORDER BY rowid'),
        'upsert': ('INSERT INTO revenue_records (store_id, biz_date, revenue, orders, avg_ticket, '
                   'revenue_gross, dish_revenue, discount_amount, `tables`, guests, open_rate, seat_rate, '
                   'recharge, recharge_count, metrics_json, fetched_at, source) '
                   'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE revenue=VALUES(revenue), orders=VALUES(orders), '
                   'avg_ticket=VALUES(avg_ticket), '
                   'revenue_gross=VALUES(revenue_gross), dish_revenue=VALUES(dish_revenue), '
                   'discount_amount=VALUES(discount_amount), `tables`=VALUES(`tables`), guests=VALUES(guests), '
                   'open_rate=VALUES(open_rate), seat_rate=VALUES(seat_rate), recharge=VALUES(recharge), '
                   'recharge_count=VALUES(recharge_count), metrics_json=VALUES(metrics_json), '
                   'fetched_at=VALUES(fetched_at), source=VALUES(source)'),
        'date_cols': ('biz_date',),
        'dt_cols': ('fetched_at',),
        'json_cols': ('metrics_json',),
    },
    {
        'name': 'fetch_logs',
        'mode': 'append',
        'select': ('SELECT id, started_at, finished_at, status, mode, records, message '
                   'FROM fetch_logs WHERE rowid > ? ORDER BY rowid'),
        'upsert': ('INSERT INTO fetch_logs (id, started_at, finished_at, status, mode, records, message) '
                   'VALUES (%s,%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE started_at=VALUES(started_at), finished_at=VALUES(finished_at), '
                   'status=VALUES(status), mode=VALUES(mode), records=VALUES(records), message=VALUES(message)'),
        'dt_cols': ('started_at', 'finished_at'),
    },
    {
        'name': 'alerts',
        'mode': 'append',
        'select': ('SELECT id, created_at, level, rule, store_id, store_name, biz_date, '
                   'message, value FROM alerts WHERE rowid > ? ORDER BY rowid'),
        'upsert': ('INSERT INTO alerts (id, created_at, level, rule, store_id, store_name, biz_date, '
                   'message, `value`) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE created_at=VALUES(created_at), level=VALUES(level), '
                   'store_name=VALUES(store_name), message=VALUES(message), `value`=VALUES(`value`)'),
        'date_cols': ('biz_date',),
        'dt_cols': ('created_at',),
    },
    {
        'name': 'intraday_snapshots',
        'mode': 'append',
        'select': ('SELECT rowid AS _src_id, biz_date, ts, store_id, revenue, orders, store_count, source '
                   'FROM intraday_snapshots WHERE rowid > ? ORDER BY rowid'),
        'upsert': ('INSERT INTO intraday_snapshots (biz_date, ts, store_id, revenue, orders, store_count, source) '
                   'VALUES (%s,%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE revenue=VALUES(revenue), orders=VALUES(orders), '
                   'store_count=VALUES(store_count), source=VALUES(source)'),
        'date_cols': ('biz_date',),
        'dt_cols': ('ts',),
    },
    {
        'name': 'crawl_snapshots',
        'mode': 'append',
        'select': ('SELECT id, batch_ts, biz_date, store_id, store_name, biz_type, '
                   'revenue, revenue_gross, discount_amount, orders, guests, tables, avg_ticket, '
                   'recharge, recharge_count, source, fetched_at '
                   'FROM crawl_snapshots WHERE rowid > ? ORDER BY rowid'),
        'upsert': ('INSERT INTO crawl_snapshots (id, batch_ts, biz_date, store_id, store_name, biz_type, '
                   'revenue, revenue_gross, discount_amount, orders, guests, `tables`, avg_ticket, recharge, '
                   'recharge_count, source, fetched_at) '
                   'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE batch_ts=VALUES(batch_ts), biz_date=VALUES(biz_date), '
                   'store_name=VALUES(store_name), revenue=VALUES(revenue), revenue_gross=VALUES(revenue_gross), '
                   'discount_amount=VALUES(discount_amount), orders=VALUES(orders), guests=VALUES(guests), '
                   '`tables`=VALUES(`tables`), avg_ticket=VALUES(avg_ticket), recharge=VALUES(recharge), '
                   'recharge_count=VALUES(recharge_count), fetched_at=VALUES(fetched_at)'),
        'date_cols': ('biz_date',),
        'dt_cols': ('batch_ts', 'fetched_at'),
    },
    {
        'name': 'city_weather',
        'mode': 'full',
        'select': 'SELECT city, cond, temp_c, fetched_at FROM city_weather',
        'upsert': ('INSERT INTO city_weather (city, cond, temp_c, fetched_at) VALUES (%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE cond=VALUES(cond), temp_c=VALUES(temp_c), '
                   'fetched_at=VALUES(fetched_at)'),
        'dt_cols': ('fetched_at',),
    },
    {
        'name': 'store_ratings',
        'mode': 'full',
        'select': ('SELECT store_id, platform, rating, review_count, fetched_at, source FROM store_ratings'),
        'upsert': ('INSERT INTO store_ratings (store_id, platform, rating, review_count, fetched_at, source) '
                   'VALUES (%s,%s,%s,%s,%s,%s) '
                   'ON DUPLICATE KEY UPDATE rating=VALUES(rating), review_count=VALUES(review_count), '
                   'fetched_at=VALUES(fetched_at), source=VALUES(source)'),
        'dt_cols': ('fetched_at',),
    },
]


def _clean(row: dict, spec: dict) -> tuple:
    '''按列名规整一行数据：跳过 _src_id 等内部列，空串日期/时间转 NULL。

    注意 dict 顺序即 SELECT 列顺序（Python 3.7+ 保证），输出元组顺序
    与 spec['upsert'] 的占位符一一对应。
    '''
    dt_cols = spec.get('dt_cols', ())
    date_cols = spec.get('date_cols', ())
    json_cols = spec.get('json_cols', ())
    values = []
    for col, value in row.items():
        if col.startswith('_'):
            continue
        if col in dt_cols or col in date_cols or col in json_cols:
            if value is None or (isinstance(value, str) and not value.strip()):
                value = None
        values.append(value)
    return tuple(values)


class MysqlSyncService(threading.Thread):
    '''后台定时同步线程：SQLite（源）→ MySQL（持久化副本）。'''

    def __init__(self, cfg, db):
        super().__init__(name='mysql-sync', daemon=True)
        self.cfg = cfg.mysql
        self.db = db
        self.interval = max(1, int(cfg.mysql.sync_interval_minutes)) * 60
        self.last_sync_at = ''
        self.last_result = ''
        self.last_error = ''
        self._stop = threading.Event()
        # 同步互斥：定时线程、抓取后即时同步、手动触发可能并发，同一时刻只允许一轮同步
        self._sync_lock = threading.Lock()

    # ------------------------------------------------------------ 线程主体
    def run(self) -> None:
        log.info('MySQL 持久化同步启动：host=%s:%s/%s，间隔 %d 分钟',
                 self.cfg.host, self.cfg.port, self.cfg.database,
                 self.interval // 60)
        self._run_cycle(quiet=False)
        while not self._stop.wait(self.interval):
            self._run_cycle(quiet=True)
        log.info('MySQL 持久化同步已停止')

    def stop(self) -> None:
        self._stop.set()

    def sync_once(self) -> None:
        '''执行一次完整同步（抓取完成后即时同步、--once 等场景使用）。'''
        self._run_cycle(quiet=True)

    # ------------------------------------------------------------ 同步周期
    def _run_cycle(self, quiet: bool) -> None:
        # 已有同步在跑时直接跳过本轮（下一次抓取/定时周期会补齐，幂等不会漏）
        if not self._sync_lock.acquire(blocking=False):
            log.info('MySQL 同步正在进行中，本轮即时同步跳过')
            return
        try:
            self._run_cycle_locked(quiet)
        finally:
            self._sync_lock.release()

    def _run_cycle_locked(self, quiet: bool) -> None:
        started = time.monotonic()
        stats = {}
        try:
            conn = self._connect()
        except Exception as exc:
            self.last_error = str(exc)
            log.error('MySQL 同步跳过本轮（连接失败）：%s', exc)
            return
        try:
            with conn.cursor() as cur:
                self._ensure_schema(cur)
                for spec in _TABLE_SPECS:
                    try:
                        stats[spec['name']] = self._sync_table(cur, spec)
                        conn.commit()
                    except Exception as exc:
                        conn.rollback()
                        log.error('MySQL 表 %s 同步失败（本轮跳过）：%s',
                                  spec['name'], exc)
        except Exception as exc:
            self.last_error = str(exc)
            log.error('MySQL 同步周期异常：%s', exc)
        finally:
            conn.close()
        self.last_sync_at = utc_now_str()
        self.last_error = ''
        moved = {k: v for k, v in stats.items() if v}
        total = sum(stats.values())
        self.last_result = f'{total} 行（{moved or "无新增"}）'
        if moved or not quiet:
            log.info('MySQL 同步完成：%d 行 [%s]，耗时 %.1fs',
                     total,
                     '，'.join(f'{k}:{v}' for k, v in stats.items()),
                     time.monotonic() - started)

    # ------------------------------------------------------------ 连接与建表
    def _connect(self):
        last = None
        for attempt in (1, 2, 3):
            try:
                return pymysql.connect(
                    host=self.cfg.host, port=int(self.cfg.port),
                    user=self.cfg.user, password=self.cfg.password,
                    database=self.cfg.database, charset='utf8mb4',
                    autocommit=False, connect_timeout=10,
                )
            except pymysql.MySQLError as exc:
                last = exc
                delay = min(2 ** attempt, _RETRY_SLEEP_MAX)
                log.warning('MySQL 连接失败（第 %d 次，%d 秒后重试）：%s',
                            attempt, delay, exc)
                time.sleep(delay)
        raise RuntimeError(f'MySQL 连接失败（已重试 3 次）：{last}')

    def _ensure_schema(self, cur) -> None:
        for statement in _SCHEMA_SQL.split(';'):
            stmt = statement.strip()
            if stmt:
                cur.execute(stmt)

    # ------------------------------------------------------------ 单表同步
    def _sync_table(self, cur, spec: dict) -> int:
        '''从 SQLite 读源数据，UPSERT 到 MySQL；返回本表处理行数。

        cur 为 MySQL 游标（写入/水位线）；源查询通过 self.db.connect()
        新开 SQLite 只读连接（WAL 模式，与抓取线程并发安全）。
        '''
        name = spec['name']
        with self.db.connect() as src:
            src_cur = src.cursor()
            if spec['mode'] == 'full':
                src_cur.execute(spec['select'])
                rows = [dict(r) for r in src_cur.fetchall()]
            else:
                # 水位线倒退检测：SQLite 的 rowid 从 1 开始计数，若源库被重建或
                # 数据被清除，新 rowid 会小于已记录的水位线。此时 MySQL 中残留
                # 的旧行会与新数据产生主键冲突/重复，必须清空该表全量重放，
                # 保持 MySQL 是 SQLite 的忠实镜像。
                src_cur.execute(f'SELECT COALESCE(MAX(rowid), 0) FROM {name}')
                max_rowid = int(src_cur.fetchone()[0] or 0)
                watermark = self._get_watermark(cur, name)
                if max_rowid < watermark:
                    log.warning('检测到源表 %s 的 rowid 倒退（%d < 水位线 %d），'
                                '源库可能已重建或数据被清除：清空 MySQL 对应表并全量重放',
                                name, max_rowid, watermark)
                    cur.execute(f'TRUNCATE TABLE {name}')
                    watermark = 0
                rows = []
                if max_rowid:
                    src_cur.execute(spec['select'], (watermark,))
                    rows = [dict(r) for r in src_cur.fetchall()]

        values = [_clean(r, spec) for r in rows]
        for i in range(0, len(values), CHUNK):
            cur.executemany(spec['upsert'], values[i:i + CHUNK])

        if spec['mode'] == 'append':
            self._set_watermark(cur, name, max_rowid or 0)
        return len(values)

    def _get_watermark(self, cur, name: str) -> int:
        cur.execute('SELECT last_rowid FROM sync_state WHERE table_name=%s',
                    (name,))
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def _set_watermark(self, cur, name: str, rowid: int) -> None:
        cur.execute(
            'INSERT INTO sync_state (table_name, last_rowid, last_synced_at) '
            'VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE '
            'last_rowid=VALUES(last_rowid), last_synced_at=VALUES(last_synced_at)',
            (name, rowid, utc_now_str()))

    # ------------------------------------------------------------ 状态
    def status(self) -> dict:
        return {
            'running': self.is_alive(),
            'interval_minutes': self.interval // 60,
            'host': f'{self.cfg.host}:{self.cfg.port}',
            'database': self.cfg.database,
            'last_sync_at': self.last_sync_at,
            'last_result': self.last_result,
            'last_error': self.last_error,
        }
