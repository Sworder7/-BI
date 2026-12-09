# Source Generated with Decompyle++
# File: scraper/pipeline.pyc (Python 3.12)

'''抓取流水线：抓取 → 存历史快照 → 入库 → 异常检测 → 告警 → 记录日志。

模式分流：
- mock        PosCrawler 生成演示数据；
- pzcatering  PzcateringCrawler 并行抓取全部门店最近 fetch_days 天。
'''
from __future__ import annotations
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from scraper.alerter import emit_alert
from scraper.anomaly import detect
from scraper.config_loader import AppConfig
from scraper.crawler import PosCrawler, PzcateringCrawler
from scraper.logging_setup import get_logger
from server.database import Database, today_str, utc_now_str

log = get_logger('pipeline')
SYSTEM_STORE_ID = '__system__'

# 抓取完成钩子：抓取/回填成功入库后依次调用，用于把数据即时持久化到外部存储（如 MySQL）。
# 保持 scraper 不依赖 server：具体实现由入口层（run.py）注册，钩子异常不影响抓取结果。
post_fetch_hooks: list[Callable[[dict], None]] = []


def _notify_hooks(result: dict) -> None:
    '''依次触发已注册的抓取完成钩子，单个钩子失败仅告警。'''
    for hook in list(post_fetch_hooks):
        try:
            hook(result)
        except Exception as exc:
            log.warning('抓取完成钩子执行失败：%s', exc)


# 抓取完成钩子：抓取/回填成功入库后依次调用，用于把数据即时持久化到外部存储（如 MySQL）。
# 保持 scraper 不依赖 server：具体实现由入口层（run.py）注册，钩子异常不影响抓取结果。
post_fetch_hooks: list[Callable[[dict], None]] = []

# 抓取进度共享状态：pipeline 各阶段更新，webapp /api/status 读取后展示在页面。
# 线程安全：dict 赋值在 CPython 下原子，读取端取快照即可。
crawl_progress: dict = {
    'running': False,
    'stage': '',
    'progress': 0,
    'detail': '',
    'trigger': '',
    'started_at': None,
    'finished_at': None,
}


def _set_progress(progress: Optional[int] = None, stage: Optional[str] = None,
                  detail: Optional[str] = None, trigger: Optional[str] = None,
                  running: Optional[bool] = None) -> None:
    if progress is not None:
        crawl_progress['progress'] = max(0, min(100, int(progress)))
        crawl_progress['detail'] = detail or crawl_progress['detail']
    if stage is not None:
        crawl_progress['stage'] = stage
    if trigger is not None:
        crawl_progress['trigger'] = trigger
    if running is not None:
        crawl_progress['running'] = running


def _refresh_traffic(cfg: AppConfig, db: Database, dates: list,
                     on_stage: Optional[Callable[[str, int], None]] = None) -> dict:
    '''按营业日抓取报表 6.6.2 折算客流并写回 revenue_records.guests。

    一次报表即可拉取全部门店当天菜品明细；失败只记日志，不影响营业额抓取。
    '''
    from scraper.crawler import PzcateringCrawler
    from scraper.traffic import fetch_traffic_day

    crawler = PzcateringCrawler(cfg.site)
    name_to_id = {s.store_name: s.store_id for s in crawler.fetch_stores()}
    result = {'stores': 0, 'updated': 0, 'failures': []}
    days = sorted(set(dates))
    for idx, day in enumerate(days):
        try:
            by_name = fetch_traffic_day(crawler, day)
            mapping = {name_to_id[name]: int(value)
                       for name, value in by_name.items() if name in name_to_id}
            result['updated'] += db.apply_guests(day, mapping)
            result['stores'] += len(mapping)
            log.info('客流抓取 %s：%d 家门店，合计 %d 人',
                     day, len(mapping), sum(mapping.values()))
        except Exception as exc:
            result['failures'].append(f'{day}: {exc}')
            log.warning('客流抓取失败 %s：%s', day, exc)
        _batch_pause(idx, cfg.schedule, '客流抓取')
        if on_stage:
            on_stage(f'客流 {idx + 1}/{len(days)} 天', 90 + int((idx + 1) * 3 / max(1, len(days))))
    return result


def _refresh_recharge_tiers(cfg: AppConfig, db: Database, dates: list,
                            on_stage: Optional[Callable[[str, int], None]] = None) -> dict:
    '''按营业日抓取报表 6.12.2 会员充值明细，写入各档位笔数。

    失败只记日志，不影响营业额主抓取；档位数据缺失时弹窗按 0 展示。
    '''
    from scraper.crawler import PzcateringCrawler

    crawler = PzcateringCrawler(cfg.site)
    stores = crawler.fetch_stores()
    name_to_id = {s.store_name: s.store_id for s in stores}
    result = {'stores': 0, 'updated': 0, 'failures': []}
    days = sorted(set(dates))
    for idx, day in enumerate(days):
        try:
            by_name = crawler.fetch_recharge_tiers_day(day, stores)
            mapping = {name_to_id[name]: tiers for name, tiers in by_name.items()
                       if name in name_to_id}
            result['updated'] += db.apply_recharge_tiers(day, mapping)
            result['stores'] += len(mapping)
            log.info('充值档位抓取 %s：%d 家门店', day, len(mapping))
        except Exception as exc:
            result['failures'].append(f'{day}: {exc}')
            log.warning('充值档位抓取失败 %s：%s', day, exc)
        _batch_pause(idx, cfg.schedule, '充值档位抓取')
        if on_stage:
            on_stage(f'充值档位 {idx + 1}/{len(days)} 天',
                     95 + int((idx + 1) * 2 / max(1, len(days))))
    return result


def run_fetch_cycle(cfg: AppConfig, db: Database, weather=None, ratings=None,
                    trigger: str = '手动') -> dict:
    '''执行一次完整抓取周期；抓取失败时记录日志并抛出异常。

    trigger 记录触发来源（手动按钮 / 定时调度 / 启动首轮），随进度状态
    展示并写入抓取日志。weather 传入 WeatherService 时，营业额入库成功
    后按同一周期刷新城市天气；评分（ratings）不再随周期抓取，由入口层
    的每日任务（上午 8:00）单独调度。
    '''
    mode = (cfg.site.mode or 'mock').lower()
    started = utc_now_str()
    _set_progress(running=True, stage='准备抓取', progress=1,
                  detail=trigger, trigger=trigger, )
    crawl_progress['started_at'] = started
    crawl_progress['finished_at'] = None
    log.info('抓取开始（触发来源：%s，模式：%s）', trigger, mode)
    try:
        if mode == 'mock':
            rows = _fetch_mock(cfg)
            failures = []
        else:
            _set_progress(stage='登录报表服务', progress=3)
            rows, failures = _fetch_pzcatering(
                cfg, trigger=trigger,
                on_stage=lambda stage, pct: _set_progress(stage=stage, progress=pct))
    except Exception:
        _set_progress(running=False, stage='抓取失败', progress=0)
        crawl_progress['finished_at'] = utc_now_str()
        raise
    if not rows:
        message = '抓取结果为空'
        if failures:
            message += f'：{failures[0]}'
        db.insert_fetch_log(started, utc_now_str(), 'failed', mode, 0, message)
        emit_alert(db, 'critical', 'fetch_failed', SYSTEM_STORE_ID, '系统',
                   f'营业额抓取失败：{message}', today_str(),
                   webhook_url=cfg.alert.webhook_url)
        _set_progress(running=False, stage='抓取失败', progress=0)
        crawl_progress['finished_at'] = utc_now_str()
        log.error('抓取结束（失败）：耗时 %s 秒，%s',
                  _elapsed(started), message)
        raise RuntimeError(message)
    _set_progress(stage='营业额入库', progress=90)
    stats = db.upsert_revenue(rows)
    traffic = {'stores': 0, 'updated': 0, 'failures': []}
    if mode != 'mock':
        _set_progress(stage='客流抓取', progress=92)
        try:
            traffic = _refresh_traffic(
                cfg, db, [r.biz_date for r in rows],
                on_stage=lambda stage, pct: _set_progress(stage=stage, progress=pct))
        except Exception as exc:
            log.warning('客流抓取阶段失败（不影响营业额）：%s', exc)
        _set_progress(stage='充值档位抓取', progress=95)
        try:
            _refresh_recharge_tiers(
                cfg, db, [r.biz_date for r in rows],
                on_stage=lambda stage, pct: _set_progress(stage=stage, progress=pct))
        except Exception as exc:
            log.warning('充值档位抓取阶段失败（不影响营业额）：%s', exc)
    latest_date = max((r.biz_date for r in rows), default='')
    _save_snapshot(db, rows, latest_date)
    db.record_crawl_snapshot(rows, batch_ts=started, source='crawl')
    if latest_date == today_str():
        db.record_intraday(latest_date, source='crawl')
    _set_progress(stage='刷新天气', progress=95)
    try:
        weather.refresh_async()
    except Exception as exc:
        log.warning('天气刷新触发失败：%s', exc)
    _set_progress(stage='异常检测', progress=97)
    alerts = detect(db, cfg.alert)
    for item in alerts:
        emit_alert(db, item['level'], item['rule'], item['store_id'],
                   item['store_name'], item['message'], item['biz_date'],
                   item['value'], webhook_url=cfg.alert.webhook_url)
    # 目标完成率快照：每次抓取/同步入库后重算（储值/营收完成率 = 本月1日
    # 至今累计 ÷ 当月目标），结果持久化到 *_targets.completion 供明细表读取。
    # 失败仅记日志，不影响抓取结果。
    try:
        db.refresh_target_completions()
    except Exception as exc:
        log.warning('目标完成率快照刷新失败：%s', exc)
    recharge_dates_ok = sorted({r.biz_date for r in rows
                                if r.recharge is not None})
    message = (f'新增 {stats["inserted"]} 条，更新 {stats["updated"]} 条，'
               f'触发告警 {len(alerts)} 条')
    if traffic['updated']:
        message += f'，客流更新 {traffic["updated"]} 条'
    if recharge_dates_ok:
        amt = sum(r.recharge or 0 for r in rows if r.recharge is not None)
        message += f'，充值 {len(recharge_dates_ok)} 天合计 {amt:,.2f} 元'
    if failures:
        message += f'，失败 {len(failures)} 条（如：{failures[0][:80]}）'
    if traffic['failures']:
        message += f'，客流失败 {len(traffic["failures"])} 天（如：{traffic["failures"][0][:80]}）'
    db.insert_fetch_log(started, utc_now_str(), 'success', mode, len(rows), message)
    finished = utc_now_str()
    log.info('抓取结束：%d 条记录（%s 模式），耗时 %s 秒，%s',
             len(rows), mode, _elapsed(started), message)
    _set_progress(stage='抓取完成', progress=100, running=False)
    crawl_progress['finished_at'] = finished
    result = {
        'records': len(rows),
        'inserted': stats['inserted'],
        'updated': stats['updated'],
        'alerts': len(alerts),
        'failures': len(failures),
        'traffic_updated': traffic['updated'],
        'latest_date': latest_date,
    }
    _notify_hooks(result)
    return result


def _batch_pause(idx: int, schedule, label: str) -> None:
    '''顺序多日任务的分批休息：每 backfill_batch_days 天休息一次。

    仅在 idx>0 且恰好跨过一批边界时触发；日常抓取（1~2 天）几乎不会触发。
    '''
    size = max(1, schedule.backfill_batch_days)
    pause = max(0.0, schedule.backfill_batch_pause)
    if pause > 0 and idx > 0 and idx % size == 0:
        log.info('%s 已完成 %d 天，休息 %.1f 秒后继续（保护服务器）',
                 label, idx, pause)
        time.sleep(pause)


def _elapsed(started: str) -> int:
    '''按「YYYY-MM-DD HH:MM:SS」本地时间串计算已用秒数；解析失败返回 0。'''
    try:
        begin = datetime.strptime(started, '%Y-%m-%d %H:%M:%S')
        return max(0, int((datetime.now() - begin).total_seconds()))
    except ValueError:
        return 0


def _fetch_mock(cfg: AppConfig) -> list:
    crawler = PosCrawler(cfg.site)
    return crawler.fetch_with_retry()


def _fetch_pzcatering(cfg: AppConfig, days: Optional[int] = None,
                      trigger: str = '',
                      on_stage: Optional[Callable[[str, int], None]] = None,
                      backfill: bool = False
                      ) -> tuple[list, list[str]]:
    # 回填走低并发 + 分批；日常抓取维持原并发（但请求仍受全局限速闸门保护）
    if backfill:
        workers = cfg.schedule.backfill_workers
        batch_days = cfg.schedule.backfill_batch_days
        batch_pause = cfg.schedule.backfill_batch_pause
    else:
        workers = cfg.schedule.workers
        batch_days = 0
        batch_pause = 0.0
    crawler = PzcateringCrawler(cfg.site, workers=workers)
    use_days = days or cfg.schedule.fetch_days
    total_hint = {'n': 0}

    def _progress(done: int, total: int) -> None:
        total_hint['n'] = total
        pct = 3 + int(done * 77 / max(1, total))  # 营业额阶段占 3%~80%
        if on_stage:
            on_stage(f'营业额 {done}/{total} 门店×日', pct)
        if done == total or done % 20 == 0:
            log.info('抓取进度：%d/%d（%d%%）', done, total, pct)

    rows, failures = crawler.fetch_recent(
        use_days, on_progress=_progress, on_stage=on_stage,
        batch_days=batch_days, batch_pause=batch_pause)
    total = len(rows) + len(failures)
    if total > 0 and len(failures) > total / 2:
        raise RuntimeError(f'抓取失败率过高：{len(failures)}/{total}，如：{failures[0][:120]}')
    return rows, failures


def run_backfill(cfg: AppConfig, db: Database, days: int) -> dict:
    '''一次性历史回填：抓取全部门店最近 N 天，入库后做异常检测与告警。'''
    started = utc_now_str()
    rows, failures = _fetch_pzcatering(cfg, days=days, backfill=True)
    if not rows:
        message = f'回填 {days} 天结果为空'
        if failures:
            message += f'：{failures[0]}'
        db.insert_fetch_log(started, utc_now_str(), 'failed', cfg.site.mode, 0, message)
        raise RuntimeError(message)
    stats = db.upsert_revenue(rows)
    traffic = {'stores': 0, 'updated': 0, 'failures': []}
    try:
        traffic = _refresh_traffic(cfg, db, [r.biz_date for r in rows],
                                   on_stage=lambda stage, pct: None)
    except Exception as exc:
        log.warning('回填客流抓取失败（不影响营业额）：%s', exc)
    latest_date = max((r.biz_date for r in rows), default='')
    _save_snapshot(db, rows, latest_date)
    db.record_crawl_snapshot(rows, batch_ts=started, source='backfill')
    alerts = detect(db, cfg.alert)
    for item in alerts:
        emit_alert(db, item['level'], item['rule'], item['store_id'],
                   item['store_name'], item['message'], item['biz_date'],
                   item['value'], webhook_url=cfg.alert.webhook_url)
    message = (f'回填 {days} 天：新增 {stats["inserted"]} 条，更新 {stats["updated"]} 条，'
               f'触发告警 {len(alerts)} 条')
    if failures:
        message += f'，失败 {len(failures)} 条'
    db.insert_fetch_log(started, utc_now_str(), 'success', cfg.site.mode, len(rows), message)
    log.info('回填完成：%s', message)
    result = {
        'records': len(rows),
        'inserted': stats['inserted'],
        'updated': stats['updated'],
        'alerts': len(alerts),
        'failures': len(failures),
        'latest_date': latest_date,
    }
    _notify_hooks(result)
    return result


def run_recharge_backfill(cfg: AppConfig, db: Database, days: int) -> dict:
    '''只补会员充值：按日抓取充值报表并写回既有营业记录，不动营业额主数据。

    用于已入库历史区间的口径补齐（营业日报表不含充值信息）。
    '''
    from datetime import date, timedelta
    crawler = PzcateringCrawler(cfg.site, workers=cfg.schedule.workers)
    stores = crawler.fetch_stores()
    today = date.today()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    updated = 0
    total = 0
    failures = []
    for idx, day in enumerate(dates):
        try:
            got = crawler.fetch_recharge_day(day, stores)
            # 空结果防御：报表解析为空是异常而非「当日 0 充值」，跳过该日
            # 不回填，避免 apply_recharge 把已入库的真实储值覆盖成 0
            if not got:
                failures.append(f'{day}: 报表解析为空（未回填，保留旧值）')
                log.warning('充值补抓 %s 解析结果为空，跳过该日', day)
                continue
            mapping = {sid: (info['amount'], int(info['count']))
                       for sid, info in got.items()}
            updated += db.apply_recharge(day, mapping)
            day_total = sum(v[0] for v in mapping.values())
            total += day_total
            log.info('充值 %s：%d 家，%.2f 元', day, len(got), day_total)
        except Exception as exc:
            failures.append(f'{day}: {exc}')
            log.warning('充值补抓失败 %s：%s', day, exc)
        _batch_pause(idx, cfg.schedule, '充值补抓')
    message = (f'充值补抓 {len(dates)} 天：更新 {updated} 条，合计 {total:,.2f} 元'
               + (f'，失败 {len(failures)} 天' if failures else ''))
    log.info(message)
    result = {
        'days': len(dates),
        'updated': updated,
        'total': round(total, 2),
        'failures': failures,
    }
    if updated:
        _notify_hooks(result)
    return result


def _save_snapshot(db: Database, rows: list, biz_date: str) -> None:
    '''按业务日期保存原始抓取快照到 data/history，便于核对与回溯。'''
    if not biz_date:
        return
    try:
        history_dir = Path(db.db_path).parent / 'history'
        history_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            'biz_date': biz_date,
            'fetched_at': utc_now_str(),
            'records': [
                {
                    'store_id': r.store_id,
                    'store_name': r.store_name,
                    'biz_date': r.biz_date,
                    'revenue': r.revenue,
                    'revenue_gross': getattr(r, 'revenue_gross', 0),
                    'orders': r.orders,
                    'avg_ticket': r.avg_ticket,
                    'tables': getattr(r, 'tables', 0),
                    'guests': getattr(r, 'guests', 0),
                    'biz_type': getattr(r, 'biz_type', ''),
                    'recharge': getattr(r, 'recharge', None),
                    'recharge_count': getattr(r, 'recharge_count', None),
                    'categories': getattr(r, 'categories', {}),
                    'payments': getattr(r, 'payments', {}),
                }
                for r in rows
            ],
        }
        (history_dir / f'revenue_{biz_date}.json').write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
    except OSError as exc:
        log.warning('历史快照保存失败：%s', exc)
