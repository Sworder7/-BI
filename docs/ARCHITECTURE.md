# 十尾鲜 BI 工作台 · 架构说明文档

> 本文基于仓库当前源码（提交 `9bff3d5`）生成，面向新成员快速理解项目结构。
> 阅读顺序建议：先看「一、整体定位」和「六、运行流程」，再按目录对照「七、逐文件详解」。

---

## 一、整体定位

**十尾鲜 BI 工作台（shixian-bi）** 是一套**本地部署的门店营业数据监控系统**：

- 从餐行健（pzcatering）POS 后台抓取 12 家门店的营业日报（营业额、订单、客单价、开台率、锅底/餐标品类、支付渠道、会员充值等）
- 聚合到本地 SQLite，通过 Flask 仪表板展示 KPI、趋势、渠道构成、门店明细、天气、三平台评分（美团/点评/抖音）与告警
- 定时自动运行（默认 30 分钟一轮），异常时发企业微信告警
- 评分日报由三个独立脚本配合 Windows 任务计划程序每日自动回填

**运行环境**：Windows 单机（生产形态为 PyInstaller 打包的 `十尾鲜BI工作台.exe`，onedir）。程序、数据库、日志全部在本机；数据源在外部云端。电脑关机则抓取与页面同时停止。

**来源说明**：`src/` 下 `scraper/` 与 `server/` 包由生产 exe 反编译恢复（pycdc 骨架 + pycdas 逐指令校准）；`scripts/` 三个评分脚本与 `web/` 前端为原始源码。

## 二、核心功能

| 功能 | 实现位置 | 说明 |
|---|---|---|
| 营业数据抓取 | `scraper/crawler.py` + `pipeline.py` | AR 报表引擎逐门店逐日抓取，线程池并发，含重试与失败率熔断 |
| 演示模式 | `crawler.PosCrawler` / `--mock` | 内置 12 家门店 30 天模拟数据，无外部依赖 |
| 异常检测与告警 | `scraper/anomaly.py` + `alerter.py` | 周同比骤降、零营业等规则，分级落库 + 企业微信 webhook |
| 仪表板 API | `server/webapp.py` | 22 条 HTTP 接口（数据查询/登录/手动抓取/快照导出/关机） |
| 账号体系 | `server/auth.py` | 独立 SQLite 用户表，首个注册者为管理员 |
| 定时调度 | `server/scheduler.py` | 守护线程按间隔触发抓取周期 |
| 天气缓存 | `server/weather.py` | wttr.in 城市实时天气，按抓取周期同频刷新，防抖 |
| 平台评分 | `server/ratings.py` + `scripts/` | 美团后台接口（node 签名）+ xlsx/csv 导入 + 每日自动下载回填 |
| 历史快照 | `pipeline._save_snapshot` + `crawl_snapshots` 表 | 每日 JSON 快照（`data/history/`）+ 逐批次入库快照，支持导出 |
| 前端可视化 | `web/index.html` | 单页应用，Chart.js 离线渲染，含地图与同期对齐曲线 |

## 三、技术栈与依赖（requirements.txt）

| 依赖 | 用途 |
|---|---|
| Flask 3.1 | Web 服务与 API |
| requests | POS 后台 / wttr.in / 美团网关 HTTP 请求 |
| beautifulsoup4 + soupsieve | 备用 HTML 解析（评分导入等场景） |
| numpy | 数值聚合 |
| openpyxl | 评分 xlsx 报表读取 |
| typing_extensions | 低版本 Python 兼容 |

标准库重度使用：`sqlite3`、`threading`、`concurrent.futures`（线程池）、`configparser`、`xml`（评分报表解析）、`subprocess`（调用 node 签名）、`argparse`、`socket`、`urllib`。

## 四、目录结构

```
shixian-bi/
├── src/                      # 主程序源码（运行时工作目录）
│   ├── run.py                # 唯一入口（176 行）
│   ├── app_paths.py          # 打包/源码双模式路径解析
│   ├── scraper/              # 抓取层（不依赖 server）
│   │   ├── __init__.py
│   │   ├── config_loader.py  # config.ini → AppConfig（10 个 dataclass）
│   │   ├── crawler.py        # 餐行健 AR 报表抓取 + mock 数据（626 行，最大模块）
│   │   ├── pipeline.py       # 抓取编排：抓取→入库→快照→告警→日志
│   │   ├── anomaly.py        # 异常检测规则
│   │   ├── alerter.py        # 告警分级落库 + webhook
│   │   └── logging_setup.py  # 统一日志
│   └── server/               # 服务层
│       ├── __init__.py
│       ├── database.py       # SQLite 全部建表与查询（884 行）
│       ├── webapp.py         # Flask 应用与 22 条 /api/*（547 行）
│       ├── auth.py           # 登录账号体系（独立 users.db）
│       ├── scheduler.py      # 定时抓取线程
│       ├── ratings.py        # 三平台评分服务与导入（407 行）
│       └── weather.py        # 城市天气服务
├── scripts/                  # 评分日报自动化（独立运行，不 import src 包）
│   ├── 评分日报.py / .ini         # 美团经营参谋星级评价报表（943 行）
│   ├── 抖音评分日报.py / .ini      # 抖音来客·生意经报表集市（1184 行）
│   └── 回填评分.py                 # 历史评分 xlsx 批量回填（198 行）
├── web/                      # 前端（静态，离线可用）
│   ├── index.html            # 单页应用（4115 行）
│   ├── demo-data.js          # 接口不可达时的演示快照（运行时由后端生成）
│   ├── vendor/               # 离线 Chart.js（chart.umd.min.js × 2 版本）
│   └── geo/                  # 评分日报渲染 JSON（运行时生成，.gitkeep 占位）
├── docs/                     # 文档（本文件）
├── config.example.ini        # 配置模板（真实 config.ini 含凭证，不入库）
├── requirements.txt
├── README.md
└── .gitignore
```

## 五、模块划分与依赖关系

整体分四层，**依赖严格单向**（上层 → 下层）：

```
                    ┌──────────────────────────────┐
  入口层            │  run.py（argparse + 组装）      │
                    └──┬───────────┬───────────┬────┘
                     │           │           │
        ┌────────────▼──┐  ┌─────▼──────┐  ┌─▼──────────────┐
  服务层 │ server/webapp │  │ scheduler  │  │ weather/ratings│
        │   auth        │  └─────┬──────┘  └─┬──────────────┘
        └───────┬───────┘        │           │
                │   ┌────────────▼───────┐   │
  编排层        │   │ scraper/pipeline   │◄──┘ (被 weather/ratings 间接触发)
                │   └──────┬─────────────┘
                │          │
        ┌───────▼──────────▼───────────────────┐
  抓取层 │ crawler（AR 报表/mock） anomaly alerter│
        │ config_loader  logging_setup          │
        └───────┬──────────────────────────────┘
                │
  数据层        ▼
        server/database.py（SQLite）──► data/monitor.db
```

关键依赖规则：

1. **`scraper/` 不 import 任何 `server/` 模块**（`database.Database` 仅作类型注解引用，运行时无依赖），保证抓取层可独立测试。
2. `server/webapp.py` 与 `server/ratings.py` 反向引用 `scraper.config_loader` 的 dataclass（作类型注解）与 `scraper.logging_setup`（日志）——属于"共享基础设施"，不构成循环。
3. `scripts/` 三个脚本**完全独立**：自带配置解析、DB 访问与解析逻辑，直接读写 `data/monitor.db` 与 `web/geo/*.json`，不 import `src/` 下任何代码（便于单独放入任务计划运行）。
4. 前端只通过 HTTP 接口与后端交互，与 Python 代码零耦合；后端只服务 `web/` 静态文件。

## 六、主要运行流程（调用链路）

### 1. 启动链（`python src/run.py` 或双击 exe）

```
main()                                          run.py:61
 ├─ ensure_runtime_dirs()                       app_paths.py:37   建 data/logs，缺 config.ini 时从模板复制
 ├─ load_config(args.config)                    config_loader.py:178  解析 + 校验（mode 必须 mock/pzcatering）
 ├─ setup_logging(BASE/'logs')                  logging_setup.py:13  控制台 + logs/app.log 双输出
 ├─ Database(BASE/'data'/'monitor.db')          database.py:171  连接 + 建表 + 迁移
 ├─【分支退出命令】
 │   --backfill N    → run_backfill（仅 pzcatering 模式）
 │   --ratings-import FILE → import_file → print 匹配结果
 │   --recharge N    → run_recharge_backfill
 ├─ WeatherService(db, ttl=interval_minutes)    weather.py:88
 ├─ RatingsService(db, cfg)                     ratings.py:177
 ├─ MonitorScheduler(cfg, lambda: run_fetch_cycle(cfg, db, weather, ratings))
 ├─ scheduler.run_once()  首次抓取（失败不退出，标记 first_ok）
 │   └─ mock 模式额外 write_demo_data() → web/demo-data.js
 ├─ --once → sys.exit(0/1)
 ├─ scheduler.start()  启动定时线程
 ├─ --no-web → while True: sleep（只抓不服务）
 └─ create_app(...) → app.run(threaded=True)    webapp.py:58
     └─ 启动时打印仪表板地址（0.0.0.0 时遍历 lan_addresses() 列局域网 IP）
```

### 2. 定时抓取链（核心业务循环）

```
MonitorScheduler.run（每 interval 分钟）                       scheduler.py
 └─ run_once() → run_fetch_cycle(cfg, db, weather, ratings)   pipeline.py:25
     ├─ mode == 'mock'      → PosCrawler.fetch_with_retry（随机模拟 12 店 × 30 天）
     ├─ mode == 'pzcatering' → _fetch_pzcatering
     │    └─ PzcateringCrawler(cfg.site, workers).fetch_recent(days, on_progress)
     │         ├─ login()          全局单次登录（_login_lock + 3 次重试）
     │         ├─ fetch_stores()   门店清单缓存 + 前缀过滤 + 排除关键字
     │         ├─ ThreadPoolExecutor 并发 fetch_store_day(store, date)
     │         │    每店每日：OpenReport → SetParameters → RunReportEx
     │         │    → 轮询 GetStatus（30×0.6s，状态 5=无营业返回 None）
     │         │    → GetRenderedReportLink → GET XML → _parse_report（正则解析）
     │         └─ _attach_recharge  逐日 fetch_recharge_day 回填充值（2 次重试）
     │    失败率 > 50% → RuntimeError（当日整轮失败）
     ├─ db.upsert_revenue(rows)          database.py:190  按 (store_id, biz_date) UPSERT
     ├─ _save_snapshot → data/history/revenue_<日期>.json
     ├─ db.record_crawl_snapshot(...)    逐批次快照入库
     ├─ latest_date == 今天 → db.record_intraday()
     ├─ weather.refresh_async() / ratings.refresh_async()   后台线程，异常仅告警日志
     ├─ detect(db, cfg.alert)            anomaly.py:21  规则检测
     │    └─ emit_alert(...)            alerter.py:15  insert_alert 落库 + 企业微信 webhook
     └─ insert_fetch_log('success'/'failed') + 返回统计 dict
```

### 3. 浏览器请求链

```
web/index.html（加载即 fetch /api/status、/api/overview、/api/series …）
 └─ Flask @app.get('/api/xxx')                        webapp.py
     ├─ session 校验（未登录 401；/api/auth/* 与静态文件豁免）
     ├─ _parse_window(args)  统一解析 days/start/end（上限 90 天）
     ├─ Database.query_records / overview / series / table / channels / ticker / alerts …
     └─ jsonify 返回 → 前端 Chart.js 渲染
特殊接口：
 POST /api/crawl      手动触发一轮 run_fetch_cycle（后台线程）
 GET  /api/intraday   当日分时快照（同期对齐曲线）
 GET  /api/snapshots  按批次查 crawl_snapshots；/export 导出 JSON
 GET  /api/weather    WeatherService.snapshot（过期自动后台刷新）
 GET  /api/ratings    db.ratings_all + scripts 写入的 web/geo/*.json
 POST /api/shutdown   关闭整个程序（先 scheduler.stop()）
```

### 4. 评分日报链（每日自动，scripts/ 独立进程）

```
Windows 任务计划 09:00 / 12:30（美团）、12:00 / 16:30 / 19:30（抖音）
 └─ python scripts/评分日报.py（或 抖音评分日报.py）
     ├─ load_config()          读同名 .ini（路径/校验/下载参数）
     ├─ run_job(cfg, biz_date=昨天, trigger='schedule')
     │    ├─ archived() 幂等检查（已成功则跳过）
     │    ├─ acquire()  美团：优先直链下载（Referer 免 Cookie），失败走 Edge UI 自动化
     │    │             抖音：生意经报表集市，UI 自动化创建下载任务（最长等 600s）
     │    ├─ validate() 报表日期/门店数/评分区间校验
     │    ├─ persist()  门店名匹配（norm_name）→ 写 monitor.db.store_ratings
     │    └─ write_json() → web/geo/rating_daily.json（前端「昨日评分日报」板块直读）
     └─ 运行流水记入 monitor.db（run_begin/run_update）
回填评分.py：手动运行，读历史 xlsx 目录批量执行 persist。
```

### 5. 告警链

```
anomaly.detect(db, cfg.alert)
 ├─ 营业额周同比骤降：_week_over_week ≥ 阈值 → warning / critical 分级
 └─ 零营业等静态规则
alerter.emit_alert(db, level, rule, store_id, store_name, biz_date, message, value, webhook_url)
 ├─ db.insert_alert()   落 alerts 表（UNIQUE 去重：store_id+rule+biz_date）
 └─ _push_webhook()     企业微信机器人（cfg.alert.webhook_url）
```

## 七、逐文件详解

### src/ 根目录（入口与路径）

#### `src/run.py`（176 行）—— 唯一入口
- **职责**：命令行解析、组件组装、启动/退出流程。
- **关键接口**：
  - `main() -> None`：完整启动流程见「六-1」。支持 `--mock`（强制演示）、`--once`（抓一次退出）、`--backfill N`（回填营业额）、`--recharge N`（补充值）、`--ratings-import FILE`（导入评分）、`--no-web`（只抓不服务）、`--host/--port/--config`。
  - `lan_addresses() -> list[str]`：UDP 探测 + `getaddrinfo` 枚举本机 IPv4，过滤 `127.*` 与 `169.254.*`，用于打印局域网访问地址。
- **关联**：import 全部其余模块；是依赖图的顶端。

#### `src/app_paths.py`（47 行）—— 双模式路径解析
- **职责**：让同一份代码在「源码运行」和「PyInstaller 打包」下都找到正确的资源与数据目录。
- **关键接口**：`app_root()`（frozen 时取 exe 所在目录，否则 `__file__` 所在目录）、`resource_dir()`（`sys._MEIPASS` 兜底）、`web_dir()`（优先 `app_root()/web`，否则打包资源内）、`ensure_runtime_dirs()`（建 `data/`、`logs/`，config.ini 缺失时从模板复制）。
- **关联**：被 `run.py`、`webapp.py` 引用。

### src/scraper/ —— 抓取层

#### `scraper/__init__.py`
包声明与一句话 docstring（"门店营业额监控工作台 · 爬虫与告警包"），无逻辑。

#### `scraper/config_loader.py`（283 行）—— 配置中心
- **职责**：把 `config.ini` 解析为强类型配置对象并校验。
- **关键接口**：
  - 10 个 dataclass：`LoginConfig`（POS 登录）、`SiteConfig`（mode/UA/超时/重试/门店前缀与排除词）、`ScheduleConfig`（间隔/fetch_days/workers）、`AlertConfig`（阈值/webhook）、`WebConfig`、`AuthConfig`、`DisplayConfig`、`MapConfig`（地图 key）、`RatingsConfig`（cookies）、`AppConfig`（聚合根）。
  - `load_config(path) -> AppConfig`：文件不存在抛 `FileNotFoundError`；类型转换由 `_json_dict/_int/_float/_bool/_csv_list` 五个私有 helper 完成。
  - `_validate(site)`：校验 mode ∈ ('mock', 'pzcatering') 等合法性。
- **关联**：被所有层引用；`VALID_MODES` 决定 pipeline 分支。

#### `scraper/crawler.py`（626 行）—— 数据采集核心
- **职责**：餐行健 AR 报表引擎的全部交互 + mock 数据生成。
- **关键接口**：
  - `RevenueRow`（dataclass，17 字段）：单店单日全量指标，是抓取层→数据层的标准传输对象。
  - `StoreInfo`：门店元数据（id/名称/经营类型直营·加盟·联营）。
  - `CrawlerError`：抓取层统一异常（可触发重试）。
  - `PosCrawler.fetch_with_retry()`：mock 模式，`random.Random(20261023)` 确定性随机，周末系数 1.28，部分门店近 3 天人为下调（用于触发演示告警）。
  - `PzcateringCrawler`（真实模式）：
    - `login()`：全局单次登录（`_login_lock`），3 次重试；
    - `fetch_stores()`：门店清单，缓存 + `force` 刷新，前缀/排除关键字过滤；
    - `fetch_store_day(store, biz_date)`：AR 报表全流程（OpenReport→SetParameters→RunReportEx→轮询 GetStatus 30×0.6s→GetRenderedReportLink→下载 XML）；
    - `_parse_report()`（staticmethod）：正则解析报表 XML 的 TextBox 属性，抽取实收/订单/开台率/品类/支付渠道，报表结构变化时抛中文错误；
    - `fetch_recharge_day()` + `_parse_recharge()`：会员充值汇总报表（同款 AR 流程）；
    - `fetch_recent(days, on_progress)`：日期×门店任务矩阵 + 线程池（默认 6，上限 12）+ 进度回调 + 2 次重试；
    - `_attach_recharge()`：按日批量拉充值并回填到 `RevenueRow.recharge/recharge_count`；
    - `_ar_post()`：AR 接口通用 POST，指数退避重试（`min(2**attempt + random, 15)` 秒）。
- **关联**：被 `pipeline.py` 调用；配置来自 `config_loader.SiteConfig`；工具函数 `_to_float/_to_int/_pct` 供解析使用。

#### `scraper/pipeline.py`（208 行）—— 编排中枢
- **职责**：把"抓取→入库→快照→联动刷新→检测告警→运行日志"串成原子周期。
- **关键接口**：
  - `run_fetch_cycle(cfg, db, weather=None, ratings=None) -> dict`：返回 `{records, inserted, updated, alerts, latest_date, failures}`；抓取失败时写 failed 日志 + 发 critical 告警 + 抛 `RuntimeError`；
  - `run_backfill(cfg, db, days)`：历史营业额回填（不走 weather/ratings/intraday，失败不发告警）；
  - `run_recharge_backfill(cfg, db, days)`：逐日补会员充值（`db.apply_recharge`）；
  - `_fetch_pzcatering()`：**失败率熔断**——失败数 > 总任务数一半即抛错；
  - `_save_snapshot()`：当日全量写 `data/history/revenue_<biz_date>.json`（OSError 只警告不中断）。
- **关联**：调用 `crawler`（数据）、`anomaly.detect`（规则）、`alerter.emit_alert`（告警）、`logging_setup`（日志）、`database.Database`（入库，类型注解）。

#### `scraper/anomaly.py`（80 行）—— 异常检测
- **关键接口**：`detect(db, rules: AlertConfig) -> list[dict]`：取近 8 天数据，对每店算 `_week_over_week`（周同比），超阈值产出告警字典（级别 warning/critical 由配置分档）。
- **关联**：只读 `Database`，被 `pipeline` 调用。

#### `scraper/alerter.py`（41 行）—— 告警出口
- **关键接口**：`emit_alert(db, level, rule, store_id=None, ...)`：先 `db.insert_alert` 落库（UNIQUE 键天然去重），再 `_push_webhook` 推企业微信（失败仅日志）。
- **关联**：被 `pipeline` 与 `crawler`（登录失败等严重错误）调用。

#### `scraper/logging_setup.py`（34 行）—— 统一日志
- **关键接口**：`setup_logging(log_dir)`：根 logger `store_monitor` 配置控制台 + `logs/app.log`（格式 `时间 | 级别 | 模块 | 消息`）；`get_logger(name)`：取 `store_monitor.<name>` 子 logger。
- **关联**：所有模块的日志都经此获取；`webapp._tail_log` 直接读 `app.log` 展示在仪表板。

### src/server/ —— 服务层

#### `server/__init__.py`
包声明（"数据层与网页服务包"），无逻辑。

#### `server/database.py`（884 行）—— 数据层全部
- **职责**：SQLite 连接管理、建表迁移、全部读写查询。
- **表结构（SCHEMA，9 张表）**：

  | 表 | 用途 |
  |---|---|
  | `stores` | 门店字典（首次抓取自动登记，含城市/经营类型） |
  | `revenue_records` | 营业日报主表，UNIQUE(store_id, biz_date) |
  | `fetch_logs` | 每轮抓取运行流水 |
  | `alerts` | 告警，UNIQUE(store_id, rule, biz_date) 去重 |
  | `intraday_snapshots` | 当日分时快照（同期对齐曲线数据源） |
  | `crawl_snapshots` | 逐批次原始抓取快照（审计/导出） |
  | `city_weather` | 天气缓存（city 主键） |
  | `store_ratings` | 三平台评分，UNIQUE(store_id, platform) |

- **关键接口**（按组）：
  - 写入：`upsert_revenue(rows)`（主入口，含 stores 自动登记）、`apply_recharge`、`insert_fetch_log`、`insert_alert`、`record_intraday`、`record_crawl_snapshot`、`upsert_weather`、`upsert_ratings`；
  - 聚合查询：`overview`（KPI）、`series`（趋势）、`table`（门店明细）、`channels`（渠道构成，含支付渠道→美团/抖音/储值等归类 `_channel_sums`）、`ticker`（首页滚动条）、`intraday`/`day_total`、`alert_counts`/`store_alert_levels`；
  - 明细查询：`query_records`、`crawl_snapshots`/`crawl_snapshot_batches`、`weather_all`、`ratings_all`、`stores`、`last_fetch_log`、`status`、`distinct_cities`、`store_ids_by_name`（评分匹配用）、`demo_data`。
- **内部机制**：`_migrate`（MIGRATIONS 表结构升级）、`_city_of`（从店名推断城市：直辖市/地级市/县级市三张内置表 + overrides）、`utc_now_str/today_str` 时间工具（被多处 import）。
- **关联**：服务层全部模块与 scripts 脚本的数据底座。

#### `server/webapp.py`（547 行）—— HTTP 层
- **职责**：Flask 应用工厂 + 全部路由 + 静态文件服务 + 演示数据导出。
- **关键接口**：`create_app(cfg, db, scheduler=None, weather=None, ratings=None)`。路由 22 条：
  - 登录组 `/api/auth/me|register|login|logout|password|users`（委托 `auth.UserStore`，首个注册者为管理员）；
  - 数据组 `/api/overview|series|table|channels|alerts|intraday|ticker|weather|ratings|stores|status|logs|mapconfig`；
  - 快照组 `/api/snapshots/batches|snapshots|snapshots/export`；
  - 操作组 `POST /api/crawl`（后台线程手动抓一轮）、`POST /api/shutdown`；
  - 静态组 `/`（index.html）、`/vendor/*`、`/geo/*`、`/demo-data.js`。
- **内部**：`_parse_window`（查询窗口统一解析，上限 90 天）、`_status`（系统状态汇总）、`_tail_log`（读 app.log 尾部）。
- **`write_demo_data(db, days)`**：把 mock 数据写成 `web/demo-data.js`（前端接口失败时的兜底演示快照）。
- **关联**：组合 Database + UserStore + WeatherService + RatingsService + MonitorScheduler。

#### `server/auth.py`（207 行）—— 账号体系
- **职责**：仪表板登录。独立 SQLite（`users.db`），与业务库分离。
- **关键接口**：`UserStore` 类：`create`（首个用户自动 role=admin）、`verify`（加盐哈希校验 + active 检查）、`set_password`、`set_active`、`list_users`、`get_by_username`；`load_or_create_secret(path)`（Flask session 密钥持久化）；`AuthError(code, message)` 业务异常。
- **关联**：仅被 `webapp.py` 使用。

#### `server/scheduler.py`（66 行）—— 定时调度
- **关键接口**：`MonitorScheduler(threading.Thread)`：daemon 线程，`run()` 用 `Event.wait(interval)` 精确等待（可被 `stop()` 立即打断）；`run_once()` 执行一次 worker 并记录 `last_run_at/last_result/last_error`；`status()` 返回运行状态 + 下次执行时间估算。
- **关联**：worker 是 `run.py` 注入的闭包 `lambda: run_fetch_cycle(...)`；`webapp` 的 `/api/status` 读其状态。

#### `server/weather.py`（139 行）—— 天气缓存
- **关键接口**：
  - `fetch_city(city) -> dict|None`：请求 `wttr.in/<city>?format=j1`，异常吞掉返回 None（单城市失败不影响其他城市）；注意 import 写法为普通 `import urllib.parse` + `import urllib.request`（两者都挂到 `urllib` 包上）。
  - `zh_condition(desc)`：17 项英文→中文天气映射（thunder→雷阵雨…）。
  - `WeatherService`：`snapshot()` 只读缓存 + 过期（TTL×1.5）触发后台刷新；`refresh_async()` 防抖（`_lock` + `_refreshing` 标记）；`_run()` 线程池 4 并发拉全部城市后 `db.upsert_weather`。
- **关联**：TTL 与抓取间隔同频（`run.py` 注入 `cfg.schedule.interval_minutes`）；pipeline 每轮末尾触发 `refresh_async`。

#### `server/ratings.py`（407 行）—— 平台评分
- **职责**：三平台（meituan/dianping/douyin）评分的在线抓取与文件导入。
- **关键接口**：
  - `RatingsService.refresh_async()`：防抖后台线程 → `_run()`；
  - `fetch_meituan_dianping()`：美团商家后台网关 RPC——`find_sign_dir()` 定位 `_h5g` 签名目录（app_root/_h5g 等三处候选，需含 sign.js + H5guard.js）→ `_mt_batch()` 调用 node 执行 sign.js 批量签名 → 门店 POI 列表 + 双平台 summary → `_norm_name/_match_store_id` 模糊匹配本库门店（唯一命中才写入）→ `db_upsert`；
  - `import_file(db, path)`：xlsx/csv 手动导入（`_read_xlsx` 用 openpyxl，`_read_csv` 编码探测 utf-8-sig/gbk/utf-8），返回 `{matched, updated, unmatched, unmatched_count}`；
  - `_normalize_row`：中文表头别名映射（`_HEADER_ALIASES`）；`_parse_rating`：'--'/'4.8分'/'4.5/5' 等格式统一为 0-5 float 或 None；
  - `backend_status()`：三平台连接状态（供 /api/status）。
- **关联**：cookies 来自 `cfg.ratings`；写 `store_ratings` 表；抖音评分实际由 `scripts/抖音评分日报.py` 每日回填，本模块抖音分支为预留。

### scripts/ —— 评分日报自动化（独立进程，不依赖 src/）

三个脚本共享同一套自包含架构：`load_config → run_job → acquire(下载) → validate(校验) → persist(入库) → write_json(前端渲染)`，运行流水全部记入 `monitor.db`（run_begin/run_update），幂等（当日已成功则跳过）。

#### `scripts/评分日报.py`（943 行）+ `评分日报.ini` —— 美团
- 数据源：美团经营参谋「门店星级评价报表」。
- 下载策略两级：`_fetch_direct`（报表直链 + Referer 免 Cookie）优先，失败走 `_ui_download`（Edge 界面自动化，坐标按 1920×1080 基准缩放）。
- ini 控制下载目录/文件通配、存档路径、校验规则（min_stores=20、评分区间）、重试保留策略。
- 任务计划 09:00/12:30 触发。

#### `scripts/抖音评分日报.py`（1184 行）+ `抖音评分日报.ini` —— 抖音
- 数据源：抖音来客「生意经·报表集市」，`_UI` 类封装控件级界面自动化（主要按控件定位，坐标兜底），下载任务最长等 600s。
- 与美团脚本错峰：12:00/16:30/19:30 触发（美团为 09:00/12:30，避免两个模块抢 Edge 前台）。

#### `scripts/回填评分.py`（198 行）
- 手动运行的历史 xlsx 批量回填工具：`read_xlsx → norm → to_float → main` 循环写库。

### web/ —— 前端

#### `web/index.html`（4115 行）—— 单页应用
- **布局**：工具栏（门店/时间筛选）→ KPI 卡片区（`#kpis`，含近 7 天告警）→ 门店总表（天气列、三平台评分列——中式涨跌配色：升红降绿、可排序、告警列）→ 图表区（Chart.js 趋势/渠道构成）→ 昨日评分日报（美团 + 抖音两板块）→ 告警专区（严重/普通分级）→ 页脚口径说明。
- **数据获取**：全量 `fetch('/api/xxx')`；接口不可达时回退 `demo-data.js` 演示快照。
- **特色实现**：当日分时曲线做「同期对齐」（快照累计值按真实分钟前向填充）；地图视图由 `/api/mapconfig` 提供 key。
- **关联**：所有数据来自 webapp 路由；`web/geo/*.json` 由 scripts 生成、前端直读。

#### `web/demo-data.js`
演示快照（JS 全局变量形式），由 `webapp.write_demo_data()` 在 mock 模式首抓后生成/更新。

#### `web/vendor/chart.umd*.min.js`
Chart.js 离线副本（两个版本），保证无外网环境可用。

### 根目录文件

| 文件 | 说明 |
|---|---|
| `config.example.ini` | 全量配置模板，**只含占位符**（真实凭证不入库）。运行前复制为 `config.ini` 填入餐行健账号密码、美团 Cookie 等 |
| `requirements.txt` | 7 个第三方依赖 |
| `README.md` | 项目简介、来源声明、快速开始、生产部署（exe onedir：`_internal/web/` 即本仓库 `web/`，改前端/脚本直接替换生效） |
| `.gitignore` | 运行时数据（data/、logs/、web/geo/*.json）、凭证（config.ini）、打包产物、缓存 |
| `docs/` | 本文档 |

## 八、配置要点（config.ini → AppConfig）

| 节 | 关键字段 | 影响范围 |
|---|---|---|
| `[site]` | `mode`（mock/pzcatering）、timeout、retry、workers、store_name_prefix、store_exclude_keywords | crawler/pipeline 行为 |
| `[login]` | page_url/url/username/password/extra_fields | PzcateringCrawler.login |
| `[schedule]` | interval_minutes、fetch_days、workers | scheduler 间隔、回填天数、抓取并发 |
| `[alert]` | 周同比阈值分级、webhook_url | anomaly/alerter |
| `[ratings]` | enabled、cookies_meituan、cookies_douyin | ratings 服务 |
| `[web]/[auth]/[display]/[map]` | 端口、登录策略、展示天数、地图 key | webapp 前端 |

## 九、数据流总览

```
餐行健 POS ──► PzcateringCrawler ──► RevenueRow ──► pipeline ──► monitor.db (revenue_records 等 9 表)
                                                    │
wttr.in ──► WeatherService ──► city_weather ────────┤
美团后台 ──► RatingsService(node签名) ─┐            │
评分日报脚本 ──► store_ratings + web/geo/*.json ─────┤
                                                    ▼
                                          Flask /api/* ──► web/index.html
                                                    │
                               anomaly.detect ──► alerts 表 + 企业微信 webhook
```

## 十、给新成员的三条建议

1. **跑通演示模式最快**：`pip install -r requirements.txt && python src/run.py --mock --once`，无任何外部依赖即可看到全链路（入库/告警/快照导出）。
2. **改数据口径先看两处**：`database.py` 的 `SCHEMA` + `_channel_sums`（渠道归类），前端页脚的口径说明与其一一对应。
3. **生产热更新**：exe 部署下静态文件（web/、scripts/）直读磁盘，替换即生效；改 Python 逻辑则需重新打包。
