# 十尾鲜 BI 工作台（shixian-bi）

门店营业数据 BI 监控系统：抓取餐行健（pzcatering）各门店营业日报，聚合到本地 SQLite，
通过 Flask 仪表盘展示 KPI、趋势、渠道构成、门店明细、评分日报（美团/大众点评/抖音）与告警。

> **来源说明**：`src/` 下 `scraper/` 与 `server/` 包由生产环境 PyInstaller exe 反编译恢复
>（pycdc + pycdas 校准），部分函数以运行中服务为基准逐个校准；`scripts/` 下三个评分脚本
> 与 `web/` 前端为原始源码。生产部署仍以打包 exe 为准，本仓库用于源码管理与后续演进。

## 目录结构

```
shixian-bi/
├── src/
│   ├── run.py               # 入口：初始化 DB、调度器、天气、评分、启动 Flask
│   ├── app_paths.py         # 打包/源码双模式路径解析
│   ├── scraper/             # 抓取层
│   │   ├── config_loader.py # config.ini 解析（含换机核对）
│   │   ├── crawler.py       # 餐行健 AR 报表逐门店逐日抓取
│   │   ├── pipeline.py      # 抓取编排：解析→清洗→入库→告警
│   │   ├── anomaly.py       # 异常检测（营业额骤降/零报等）
│   │   ├── alerter.py       # 告警分级与落库
│   │   └── logging_setup.py # 日志配置（logs/app.log）
│   └── server/              # 服务层
│       ├── database.py      # SQLite 访问与查询（KPI/明细/趋势/渠道）
│       ├── webapp.py        # Flask 应用与全部 /api/* 接口
│       ├── auth.py          # 仪表盘登录（首个注册者为管理员）
│       ├── scheduler.py     # 定时抓取调度
│       ├── ratings.py       # 平台评分（导入/商家后台）
│       └── weather.py       # 门店城市天气（腾讯位置服务）
├── scripts/                 # 评分日报自动化（Windows 任务计划：美团 09:00/12:30，抖音 12:00/16:30/19:30）
│   ├── 评分日报.py / 评分日报.ini           # 美团经营参谋星级评价报表
│   ├── 抖音评分日报.py / 抖音评分日报.ini    # 抖音来客·生意经报表集市
│   └── 回填评分.py                          # 历史评分回填
├── web/                     # 仪表盘前端（离线可用）
│   ├── index.html           # 单页应用（Chart.js，全部门店/城市/渠道视图）
│   ├── demo-data.js         # 接口不可达时的演示快照
│   ├── vendor/              # 离线图表库
│   └── geo/                 # 评分日报渲染 JSON（运行时生成，不入库）
├── sql/
│   └── mysql_schema.sql     # MySQL 持久化建表脚本（9 张规范化表 + 水位线表）
├── docs/
│   └── ARCHITECTURE.md      # 架构说明文档
├── config.example.ini       # 配置模板（含敏感凭证的 config.ini 不入库）
└── requirements.txt
```

## MySQL 持久化（可选）

本地 SQLite 为主库；启用 `[mysql]` 段后，**每次抓取/回填成功入库后立即同步一次**
（含 `crawl_snapshots` 数据快照，`pipeline.post_fetch_hooks` 钩子触发），同时
`MysqlSyncService` 后台线程按 `sync_interval_minutes` 周期兜底同步（补齐天气/评分
等非抓取写入并防漏）。同步方式：维度表全量 UPSERT、追加表按 rowid 水位线增量，
`ON DUPLICATE KEY UPDATE` 幂等不重复；并发触发时同一时刻只跑一轮。
首次启用步骤：

1. 安装 MySQL 8 并执行 `sql/mysql_schema.sql` 建库建表（或同步服务首次连接自动建表）；
2. `config.ini` 中 `[mysql] enabled = true` 并填入 host/user/password；
3. 重启程序，日志出现「MySQL 持久化同步启动」即生效。

## 快速开始

```bash
pip install -r requirements.txt
cp config.example.ini config.ini   # 填入餐行健账号密码等凭证
python src/run.py
# 浏览器打开 http://127.0.0.1:5000
```

## 生产部署

生产环境使用 PyInstaller 打包的 `十尾鲜BI工作台.exe`（onedir），目录布局：
`exe + _internal/`，其中 `_internal/web/` 即本仓库 `web/`。修改前端或评分脚本后
直接替换对应文件即可生效（静态文件直读磁盘，无需重启）。

## 数据说明（均不入 Git 仓库）

- `data/monitor.db`：营业/评分/告警 SQLite 数据库
- `data/rating_archive*/`：评分报表按业务日归档
- `logs/`：app.log 与评分任务日志
- `web/geo/*.json`：评分日报渲染 JSON，任务完成后自动生成
