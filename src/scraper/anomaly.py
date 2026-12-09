"""异常检测：零营业额、周环比连续下跌。

规则（阈值在 config.ini → alert 中配置，wow_drop_warning 默认 0.20）：
- zero_revenue          最新已完结日营业额为 0 → 严重告警（每日检测）
- wow_3week_drop        连续 3 周下跌 → 预警
- wow_2week_drop20      连续 2 周下跌且两周累计跌幅 > 阈值 → 预警
- wow_lastweek_drop20   最新一周（上周 vs 上上周）跌幅 > 阈值 → 预警

周环比口径（每周只算一次，周一优先、漏抓则本周首次抓取补算）：
以「运行日所在周的周一」为基准，取四个完整自然周做滚动对比：
- 上周 W1 vs 上上周 W2
- 上上周 W2 vs 上上上周 W3
- 上上上周 W3 vs 上上上上周 W4
按门店对每周营业额求和后计算环比，告警消息写明各周日期区间与金额，
biz_date 用「上周日」作去重键，保证同一周只生成一组告警。

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

from datetime import date, timedelta

from scraper.config_loader import AlertConfig
from scraper.logging_setup import get_logger
from server.database import Database

log = get_logger('anomaly')

WOW_RULES = ('wow_3week_drop', 'wow_2week_drop20', 'wow_lastweek_drop20')


def detect(db: Database, rules: AlertConfig, force: bool = False) -> list[dict]:
    """扫描全部记录，返回待告警列表（去重由告警层负责）。

    零营业额按每日对最新已完结日检测；周环比每周只算一次。
    """
    alerts = _detect_zero_revenue(db, rules)
    alerts.extend(detect_weekly_wow(db, rules, force=force))
    return alerts


def _detect_zero_revenue(db: Database, rules: AlertConfig) -> list[dict]:
    """零营业额：仅检测已完结营业日的最新一天，避免盘中累计误报。"""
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
        prev = recs[-2] if len(recs) >= 2 else None
        if rules.zero_revenue and latest['revenue'] <= 0 and \
                (prev is None or prev['revenue'] > 0):
            alerts.append({'level': 'critical', 'rule': 'zero_revenue',
                           'store_id': store_id, 'store_name': name,
                           'biz_date': latest['biz_date'],
                           'message': f'{name} {latest["biz_date"]} 营业额为 0',
                           'value': latest['revenue']})
    return alerts


def _week_bounds(monday: date):
    """返回某个自然周（周一~周日）的起止 ISO 日期。"""
    return monday.isoformat(), (monday + timedelta(days=6)).isoformat()


def _fmt_money(v: float) -> str:
    """金额缩写：过万显示 x.x万，否则整数。"""
    if abs(v) >= 10000:
        return f'{v / 10000:.1f}万'
    return f'{v:.0f}'


def _wk(bounds, value: float) -> str:
    """单个周区间 + 金额，如 11-30~12-06 ¥3.0万（不带「上周/上上周」称呼）。"""
    ws, we = bounds
    return f'{ws[5:]}~{we[5:]} ¥{_fmt_money(value)}'


def _ratio(cur: float, base: float):
    """环比 =（本期 - 基期）/ 基期；基期 <= 0 返回 None。"""
    if base is None or base <= 0:
        return None
    return (cur - base) / base


def detect_weekly_wow(db: Database, rules: AlertConfig, run_monday=None,
                      force: bool = False) -> list[dict]:
    """周环比连续下跌检测；返回告警列表。

    run_monday 指定基准周一（回填历史用），默认今天所在周的周一。
    force=True 忽略「本周已生成」检查（回填时逐周重建）。
    """
    if run_monday is None:
        today = date.today()
        run_monday = today - timedelta(days=today.weekday())

    # 四个完整自然周：W1 上周、W2 上上周、W3 上上上周、W4 上上上上周
    weeks = []
    for back in (1, 2, 3, 4):
        mon = run_monday - timedelta(days=7 * back)
        weeks.append(_week_bounds(mon))
    (w1s, w1e), (w2s, w2e), (w3s, w3e), (w4s, w4e) = weeks

    # 每周只算一次：用上周日作 biz_date 去重键
    last_sunday = w1e
    if not force and db.has_alert_on('wow_%', last_sunday):
        return []

    start_all, end_all = w4s, w1e
    records = db.query_records(start=start_all, end=end_all)
    if not records:
        return []

    # 按门店汇总各周营业额
    sums = {}
    names = {}
    for rec in records:
        sid = rec['store_id']
        d = rec['biz_date']
        rev = rec.get('revenue') or 0.0
        if sid not in sums:
            sums[sid] = [0.0, 0.0, 0.0, 0.0]
            names[sid] = rec.get('store_name') or sid
        for i, (ws, we) in enumerate(weeks):
            if ws <= d <= we:
                sums[sid][i] += rev
                break

    threshold = rules.wow_drop_warning
    alerts = []
    for sid, (s1, s2, s3, s4) in sums.items():
        name = names[sid]
        r1 = _ratio(s1, s2)   # 上周 vs 上上周
        r2 = _ratio(s2, s3)   # 上上周 vs 上上上周
        r3 = _ratio(s3, s4)   # 上上上周 vs 上上上上周
        if r1 is None or r2 is None:
            continue

        critical_drop = rules.wow_drop_critical

        def mk(rule, title, detail, drop):
            # 跌幅达到「严重」阈值（默认 30%）即升级为 critical，
            # 该阈值由 config.ini → [alert] wow_drop_critical 配置。
            # drop 为负数（如 -0.35），按绝对值比较。
            level = ('critical' if drop is not None and abs(drop) >= critical_drop
                     else 'warning')
            return {'level': level, 'rule': rule, 'store_id': sid,
                    'store_name': name, 'biz_date': last_sunday,
                    'message': f'{name} {title}：{detail}',
                    'value': round(r1 * 100, 2)}

        # 文案统一用「日期区间 + 金额 + 跌幅」逐周对应，不再堆「上上周/上上上上周」：
        # 按时间从旧到新排列，箭头表示时间推进，每周跌幅就是相对箭头左边那周，
        # 读者顺着读即可，不必自己对齐两组数字。
        w1, w2, w3, w4 = weeks

        # 规则1：连续 3 周下跌
        if r3 is not None and r1 < 0 and r2 < 0 and r3 < 0:
            detail = (f'{_wk(w4, s4)}（基准）'
                      f' → {_wk(w3, s3)}（跌 {abs(r3)*100:.1f}%）'
                      f' → {_wk(w2, s2)}（跌 {abs(r2)*100:.1f}%）'
                      f' → {_wk(w1, s1)}（跌 {abs(r1)*100:.1f}%）')
            # 三周里任意一周跌幅达阈值即算严重，取跌幅最大的一周判定
            alerts.append(mk('wow_3week_drop', '连续3周下跌', detail,
                             min(r1, r2, r3)))

        # 规则2：连续 2 周下跌且两周累计跌幅超过阈值
        cum2 = _ratio(s1, s3)  # 上上周 → 上周 的累计跌幅
        if r1 < 0 and r2 < 0 and cum2 is not None and cum2 <= -threshold:
            detail = (f'{_wk(w3, s3)} → {_wk(w2, s2)} → {_wk(w1, s1)}，'
                      f'两周累计跌 {abs(cum2)*100:.1f}%')
            alerts.append(mk('wow_2week_drop20',
                             f'连续2周累计跌超{threshold*100:.0f}%', detail, cum2))

        # 规则3：最新一周跌幅超过阈值
        if r1 <= -threshold:
            detail = (f'{_wk(w2, s2)} → {_wk(w1, s1)}，'
                      f'一周跌 {abs(r1)*100:.1f}%')
            alerts.append(mk('wow_lastweek_drop20',
                             f'上周跌超{threshold*100:.0f}%', detail, r1))
    return alerts
