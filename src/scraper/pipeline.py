# Source Generated with Decompyle++
# File: scraper/pipeline.pyc (Python 3.12)

'''抓取流水线：抓取 → 存历史快照 → 入库 → 异常检测 → 告警 → 记录日志。

模式分流：
- mock        PosCrawler 生成演示数据；
- pzcatering  PzcateringCrawler 并行抓取全部门店最近 fetch_days 天。
'''
from __future__ import annotations
import json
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


def run_fetch_cycle(cfg: AppConfig, db: Database, weather=None, ratings=None) -> dict:
    '''执行一次完整抓取周期；抓取失败时记录日志并抛出异常。

    weather 传入 WeatherService 时，营业额入库成功后按同一周期刷新城市天气；
    ratings 传入 RatingsService 时，按同一周期刷新平台评分。
    '''
    mode = (cfg.site.mode or 'mock').lower()
    started = utc_now_str()
    if mode == 'mock':
        rows = _fetch_mock(cfg)
        failures = []
    else:
        rows, failures = _fetch_pzcatering(cfg)
    if not rows:
        message = '抓取结果为空'
        if failures:
            message += f'：{failures[0]}'
        db.insert_fetch_log(started, utc_now_str(), 'failed', mode, 0, message)
        emit_alert(db, 'critical', 'fetch_failed', SYSTEM_STORE_ID, '系统',
                   f'营业额抓取失败：{message}', today_str(),
                   webhook_url=cfg.alert.webhook_url)
        raise RuntimeError(message)
    stats = db.upsert_revenue(rows)
    latest_date = max((r.biz_date for r in rows), default='')
    _save_snapshot(db, rows, latest_date)
    db.record_crawl_snapshot(rows, batch_ts=started, source='crawl')
    if latest_date == today_str():
        db.record_intraday(latest_date, source='crawl')
    try:
        weather.refresh_async()
    except Exception as exc:
        log.warning('天气刷新触发失败：%s', exc)
    try:
        ratings.refresh_async()
    except Exception as exc:
        log.warning('评分刷新触发失败：%s', exc)
    alerts = detect(db, cfg.alert)
    for item in alerts:
        emit_alert(db, item['level'], item['rule'], item['store_id'],
                   item['store_name'], item['message'], item['biz_date'],
                   item['value'], webhook_url=cfg.alert.webhook_url)
    message = (f'新增 {stats["inserted"]} 条，更新 {stats["updated"]} 条，'
               f'触发告警 {len(alerts)} 条')
    if failures:
        message += f'，失败 {len(failures)} 条（如：{failures[0][:80]}）'
    db.insert_fetch_log(started, utc_now_str(), 'success', mode, len(rows), message)
    log.info('抓取完成：%d 条记录（%s 模式），%s', len(rows), mode, message)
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


def _fetch_mock(cfg: AppConfig) -> list:
    crawler = PosCrawler(cfg.site)
    return crawler.fetch_with_retry()


def _fetch_pzcatering(cfg: AppConfig, days: Optional[int] = None) -> tuple[list, list[str]]:
    crawler = PzcateringCrawler(cfg.site, workers=cfg.schedule.workers)
    use_days = days or cfg.schedule.fetch_days
    total_hint = {'n': 0}

    def _progress(done: int, total: int) -> None:
        total_hint['n'] = total
        if done == total or done % 20 == 0:
            log.info('抓取进度：%d/%d', done, total)

    rows, failures = crawler.fetch_recent(use_days, on_progress=_progress)
    total = len(rows) + len(failures)
    if total > 0 and len(failures) > total / 2:
        raise RuntimeError(f'抓取失败率过高：{len(failures)}/{total}，如：{failures[0][:120]}')
    return rows, failures


def run_backfill(cfg: AppConfig, db: Database, days: int) -> dict:
    '''一次性历史回填：抓取全部门店最近 N 天，入库后做异常检测与告警。'''
    started = utc_now_str()
    rows, failures = _fetch_pzcatering(cfg, days=days)
    if not rows:
        message = f'回填 {days} 天结果为空'
        if failures:
            message += f'：{failures[0]}'
        db.insert_fetch_log(started, utc_now_str(), 'failed', cfg.site.mode, 0, message)
        raise RuntimeError(message)
    stats = db.upsert_revenue(rows)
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
    for day in dates:
        try:
            got = crawler.fetch_recharge_day(day, stores)
            mapping = {sid: (info['amount'], int(info['count']))
                       for sid, info in got.items()}
            updated += db.apply_recharge(day, mapping)
            day_total = sum(v[0] for v in mapping.values())
            total += day_total
            log.info('充值 %s：%d 家，%.2f 元', day, len(got), day_total)
        except Exception as exc:
            failures.append(f'{day}: {exc}')
            log.warning('充值补抓失败 %s：%s', day, exc)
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
