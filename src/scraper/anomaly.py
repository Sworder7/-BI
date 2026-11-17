"""异常检测：零营业额、周同比大幅下滑。

规则（阈值在 config.ini → alert 中配置）：
- zero_revenue      当日营业额为 0 → 严重告警
- wow_drop_critical 周同比跌幅超过 wow_drop_critical → 严重告警
- wow_drop_warning  周同比跌幅超过 wow_drop_warning → 预警

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

from datetime import date, timedelta

from scraper.config_loader import AlertConfig
from scraper.logging_setup import get_logger
from server.database import Database

log = get_logger('anomaly')


def detect(db: Database, rules: AlertConfig) -> list[dict]:
    """扫描全部记录，返回待告警列表（去重由告警层负责）。

    仅检测已完结营业日（biz_date 早于今天）：当天数据在盘中持续累计，
    零营业额与环比跌幅在盘中没有意义。
    """
    records = db.query_records()
    if not records:
        return []
    today = date.today().isoformat()
    records = [r for r in records if r['biz_date'] < today]
    if not records:
        return []
    grouped = {}
    for rec in records:
        grouped.setdefault(rec['store_id'], []).append(rec)
    alerts = []
    for store_id, recs in grouped.items():
        recs.sort(key=lambda r: r['biz_date'])
        latest = recs[-1]
        name = latest['store_name'] or store_id
        biz_date = latest['biz_date']
        prev = recs[-2] if len(recs) >= 2 else None
        if rules.zero_revenue and latest['revenue'] <= 0 and \
                (prev is None or prev['revenue'] > 0):
            alerts.append({'level': 'critical', 'rule': 'zero_revenue',
                           'store_id': store_id, 'store_name': name,
                           'biz_date': biz_date,
                           'message': f'{name} {biz_date} 营业额为 0',
                           'value': latest['revenue']})
        wow = _week_over_week(recs, latest)
        if wow is None:
            continue
        pct = abs(wow) * 100
        if wow <= -rules.wow_drop_critical:
            alerts.append({'level': 'critical', 'rule': 'wow_drop_critical',
                           'store_id': store_id, 'store_name': name,
                           'biz_date': biz_date,
                           'message': f'{name} 周同比下跌 {pct:.1f}%',
                           'value': wow})
        elif wow <= -rules.wow_drop_warning:
            alerts.append({'level': 'warning', 'rule': 'wow_drop_warning',
                           'store_id': store_id, 'store_name': name,
                           'biz_date': biz_date,
                           'message': f'{name} 周同比下跌 {pct:.1f}%',
                           'value': wow})
    return alerts


def _week_over_week(recs: list[dict], latest: dict) -> float | None:
    """与上周同一天对比的跌幅；分母缺失或为 0 时返回 None。"""
    try:
        target = (date.fromisoformat(latest['biz_date'])
                  - timedelta(days=7)).isoformat()
        same = next((r for r in recs if r['biz_date'] == target), None)
        if same is None or same['revenue'] <= 0:
            return None
        return (latest['revenue'] - same['revenue']) / same['revenue']
    except ValueError:
        return None
