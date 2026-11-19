-- =====================================================================
-- 十尾鲜 BI 工作台 · MySQL 持久化建表脚本（规范化设计）
-- ---------------------------------------------------------------------
-- 说明：
--   1. 本文件与 src/server/mysql_sync.py 内嵌的 _SCHEMA_SQL 保持一致，
--      同步服务在首次连接时会自动执行（CREATE TABLE IF NOT EXISTS），
--      此文件供人工查阅、手工初始化或迁移评审使用。
--   2. 运行时主库仍为本地 SQLite（data/monitor.db），本库由
--      MysqlSyncService 按 config.ini [mysql] sync_interval_minutes
--      周期自动同步，写入全部使用 INSERT ... ON DUPLICATE KEY UPDATE
--      （幂等，不重复写入）。
--   3. 字符集 utf8mb4，存储引擎 InnoDB；金额 DECIMAL(14,2)，
--      日期 DATE，时间 DATETIME（对应 SQLite 的 'YYYY-MM-DD HH:MM:SS' 文本）。
-- =====================================================================

CREATE DATABASE IF NOT EXISTS shixian_bi
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;
USE shixian_bi;

-- ---------------------------------------------------------------------
-- 1. stores 门店字典（维度表）
--    主键 store_id；首次抓取自动登记，城市由店名推断。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stores (
  store_id   VARCHAR(32)  NOT NULL COMMENT 'POS 门店编号',
  store_name VARCHAR(128) NOT NULL COMMENT '门店名称',
  city       VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '归属城市（店名推断）',
  biz_type   VARCHAR(16)  NOT NULL DEFAULT '' COMMENT '经营类型：直营/加盟/联营',
  first_seen DATETIME     NULL COMMENT '首次入库时间',
  last_seen  DATETIME     NULL COMMENT '最近出现时间',
  PRIMARY KEY (store_id),
  KEY idx_stores_name (store_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='门店字典';

-- ---------------------------------------------------------------------
-- 2. revenue_records 营业日报主表
--    id 沿用 SQLite rowid（保持源-目标可追溯）；自然键 UNIQUE(store_id, biz_date)。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS revenue_records (
  id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '技术主键（MySQL 自增，与源库 rowid 无对应关系）',
  store_id        VARCHAR(32)   NOT NULL COMMENT '门店编号',
  biz_date        DATE          NOT NULL COMMENT '营业日期',
  revenue         DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '实收金额',
  orders          INT UNSIGNED  NOT NULL DEFAULT 0 COMMENT '订单数',
  avg_ticket      DECIMAL(10,2) NOT NULL DEFAULT 0 COMMENT '客单价',
  revenue_gross   DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '应收金额',
  dish_revenue    DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '菜品收入',
  discount_amount DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '折扣金额',
  `tables`        SMALLINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '开台数',
  guests          INT UNSIGNED  NOT NULL DEFAULT 0 COMMENT '客流量',
  open_rate       DECIMAL(6,4)  NULL COMMENT '开台率（0~1）',
  seat_rate       DECIMAL(6,4)  NULL COMMENT '座位利用率（0~1）',
  recharge        DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '会员充值金额',
  recharge_count  INT UNSIGNED  NOT NULL DEFAULT 0 COMMENT '充值笔数',
  metrics_json    JSON          NULL COMMENT '品类/支付渠道明细（JSON）',
  fetched_at      DATETIME      NULL COMMENT '抓取时间',
  source          VARCHAR(16)   NOT NULL DEFAULT '' COMMENT '来源：crawl/backfill/mock',
  PRIMARY KEY (id),
  UNIQUE KEY uq_revenue_store_date (store_id, biz_date),
  KEY idx_revenue_date (biz_date),
  KEY idx_revenue_source (source)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='营业日报主表';

-- ---------------------------------------------------------------------
-- 3. fetch_logs 抓取运行流水（追加表，水位线同步）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fetch_logs (
  id          BIGINT UNSIGNED NOT NULL COMMENT '源库 rowid',
  started_at  DATETIME NULL COMMENT '开始时间',
  finished_at DATETIME NULL COMMENT '结束时间',
  status      VARCHAR(16) NOT NULL COMMENT 'success/failed',
  mode        VARCHAR(16) NOT NULL DEFAULT '' COMMENT 'mock/pzcatering',
  records     INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本轮记录数',
  message     TEXT NULL COMMENT '结果消息',
  PRIMARY KEY (id),
  KEY idx_fetch_logs_status (status, finished_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='抓取运行流水';

-- ---------------------------------------------------------------------
-- 4. alerts 告警（追加表；UNIQUE 与源库一致，天然去重）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS alerts (
  id         BIGINT UNSIGNED NOT NULL COMMENT '源库 rowid',
  created_at DATETIME NOT NULL COMMENT '产生时间',
  level      VARCHAR(16) NOT NULL COMMENT 'warning/critical',
  rule       VARCHAR(64) NOT NULL COMMENT '告警规则标识',
  store_id   VARCHAR(32) NULL COMMENT '门店编号（系统级告警为 NULL）',
  store_name VARCHAR(128) NOT NULL DEFAULT '' COMMENT '门店名称',
  biz_date   DATE NULL COMMENT '营业日期',
  message    TEXT NOT NULL COMMENT '告警内容',
  `value`    DECIMAL(14,4) NULL COMMENT '触发数值（周同比等）',
  PRIMARY KEY (id),
  UNIQUE KEY uq_alert_dedup (store_id, rule, biz_date),
  KEY idx_alerts_level (level, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='告警记录';

-- ---------------------------------------------------------------------
-- 5. intraday_snapshots 当日分时快照（追加表，复合自然键）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS intraday_snapshots (
  biz_date    DATE NOT NULL COMMENT '营业日期',
  ts          DATETIME NOT NULL COMMENT '采样时间',
  store_id    VARCHAR(32) NOT NULL DEFAULT 'all' COMMENT '门店编号（all=全门店）',
  revenue     DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '截至采样累计实收',
  orders      INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '累计订单数',
  store_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '参与门店数',
  source      VARCHAR(16) NOT NULL DEFAULT 'page' COMMENT '来源：page/crawl',
  PRIMARY KEY (biz_date, ts, store_id),
  KEY idx_intraday_date (biz_date, store_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='当日分时快照';

-- ---------------------------------------------------------------------
-- 6. crawl_snapshots 逐批次抓取快照（追加表，水位线同步，审计/导出用）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS crawl_snapshots (
  id              BIGINT UNSIGNED NOT NULL COMMENT '源库 rowid',
  batch_ts        DATETIME NOT NULL COMMENT '批次时间',
  biz_date        DATE NOT NULL COMMENT '营业日期',
  store_id        VARCHAR(32) NOT NULL COMMENT '门店编号',
  store_name      VARCHAR(128) NOT NULL DEFAULT '' COMMENT '门店名称',
  biz_type        VARCHAR(16) NOT NULL DEFAULT '' COMMENT '经营类型',
  revenue         DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '实收金额',
  revenue_gross   DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '应收金额',
  discount_amount DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '折扣金额',
  orders          INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '订单数',
  guests          INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '客流量',
  `tables`        SMALLINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '开台数',
  avg_ticket      DECIMAL(10,2) NOT NULL DEFAULT 0 COMMENT '客单价',
  recharge        DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '充值金额',
  recharge_count  INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '充值笔数',
  source          VARCHAR(16) NOT NULL DEFAULT 'crawl' COMMENT '数据来源',
  fetched_at      DATETIME NULL COMMENT '抓取时间',
  PRIMARY KEY (id),
  KEY idx_crawl_date (biz_date, store_id),
  KEY idx_crawl_batch (batch_ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='逐批次抓取快照';

-- ---------------------------------------------------------------------
-- 7. city_weather 城市天气缓存（维度表，city 主键）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS city_weather (
  city       VARCHAR(64) NOT NULL COMMENT '城市名',
  cond       VARCHAR(32) NOT NULL DEFAULT '' COMMENT '中文天气描述',
  temp_c     VARCHAR(16) NOT NULL DEFAULT '' COMMENT '气温（℃）',
  fetched_at DATETIME NULL COMMENT '获取时间',
  PRIMARY KEY (city)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='城市天气缓存';

-- ---------------------------------------------------------------------
-- 8. store_ratings 三平台门店评分
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS store_ratings (
  store_id     VARCHAR(32) NOT NULL COMMENT '门店编号',
  platform     VARCHAR(16) NOT NULL COMMENT 'meituan/dianping/douyin',
  rating       DECIMAL(3,2) NULL COMMENT '评分（0~5）',
  review_count INT UNSIGNED NULL COMMENT '评价数',
  fetched_at   DATETIME NULL COMMENT '更新时间',
  source       VARCHAR(16) NOT NULL DEFAULT 'import' COMMENT 'import/gateway/daily-report',
  PRIMARY KEY (store_id, platform),
  KEY idx_ratings_platform (platform, fetched_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='三平台门店评分';

-- ---------------------------------------------------------------------
-- 9. sync_state 同步水位线（MySQL 侧记录，断点续传依据）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sync_state (
  table_name     VARCHAR(64) NOT NULL COMMENT '源表名',
  last_rowid     BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '已同步的最大源 rowid',
  last_synced_at DATETIME NULL COMMENT '最近同步完成时间',
  PRIMARY KEY (table_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='同步水位线';
