"""Flask 服务：仪表板页面 + 数据接口，对接 web/index.html。

接口：
- GET  /                仪表板页面
- GET  /vendor/<file>   离线图表库
- GET  /demo-data.js    演示数据快照（接口不可达时前端降级用）
- GET  /api/overview    KPI 汇总（start, end 或 days）
- GET  /api/series      趋势序列（start, end, store_id）
- GET  /api/week-compare 近N天全门店每日营业额 vs 前N天（store_id, days）
- GET  /api/recharge-detail 会员储值弹窗整体数据（start, end, store_id）
- GET  /api/table       门店明细（start, end, store_id）
- GET  /api/channels    渠道构成：美团/抖音/会员储值等占比（start, end, store_id）
- GET  /api/alerts      告警列表（limit）
- GET  /api/status      抓取状态与调度信息
- GET  /api/stores      门店列表
- GET  /api/weather     门店城市实时天气（缓存，与抓取周期同频）
- GET  /api/ratings     平台评分（美团/大众点评/抖音，来自导入或商家后台）
- GET  /api/rating-trend 门店近 N 天三平台评分走势（评分日报历史）
- GET  /api/channel-trend 门店近 N 天美团/抖音实收与环比走势
- POST /api/crawl       手动触发一次抓取
- POST /api/report/daily 立即抓取→生成门店快报日报图（保存到桌面「日报」）→可自动发微信群
- POST /api/shutdown    关闭服务（停调度并退出进程，供页面「关闭服务」按钮调用）

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

import csv
import fnmatch
import io
import json
import os
import secrets
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import (Flask, Response, jsonify, request, send_file,
                   send_from_directory,
                   session)

from app_paths import app_root, web_dir
from scraper.config_loader import AppConfig
from scraper.logging_setup import get_logger
from scraper.pipeline import run_fetch_cycle
from server.auth import AuthError, UserStore, load_or_create_secret
from server.database import Database, utc_now_str
from server.device_acl import ADMIN_IPS, DeviceAcl

log = get_logger('webapp')
ROOT = app_root()
DASHBOARD_DIR = web_dir()

# geo 资源附加候选目录：定时评分脚本（评分日报.py/抖音评分日报.py）把渲染 JSON
# 写到 exe 产线目录 _internal/web/geo。源码运行时按部署布局自动发现同盘兄弟
# 目录（D:/十尾鲜BI/<*>/_internal/web/geo），打包运行时用 exe 同级的内置目录。
_GEO_EXTRA_DIRS = []
if not getattr(sys, 'frozen', False):
    _deploy_base = Path(__file__).resolve().parents[3]
    if _deploy_base.is_dir():
        _GEO_EXTRA_DIRS.extend(
            p for p in _deploy_base.glob('*/_internal/web/geo') if p.is_dir())
else:
    _exe_geo = ROOT / '_internal' / 'web' / 'geo'
    if _exe_geo.is_dir():
        _GEO_EXTRA_DIRS.append(_exe_geo)


def _geo_candidates(filename: str):
    """返回 filename 在静态目录与附加产线目录中存在且未越界的路径列表。"""
    out = []
    for directory in [DASHBOARD_DIR / 'geo', *_GEO_EXTRA_DIRS]:
        directory = directory.resolve()
        path = (directory / filename).resolve()
        try:
            path.relative_to(directory)
        except ValueError:
            continue  # 防路径穿越（../）
        if path.is_file():
            out.append(path)
    return out

_crawl_lock = threading.Lock()
_crawl_state = {
    'running': False,
    'started_at': None,
    'finished_at': None,
    'ok': None,
    'message': '',
}

_report_lock = threading.Lock()
_report_state = {'running': False, 'ok': None, 'message': '',
                 'guard_blocked': False, 'guard_reason': '',
                 'last_image': '', 'finished_at': None}


def _report_sender_script() -> Path:
    """定位微信发送脚本（源码仓库 scripts/ 下；找不到时报错并给出路径）。"""
    candidates = [ROOT / 'scripts' / 'send_wechat_report.py',
                  ROOT.parent / 'scripts' / 'send_wechat_report.py']
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(f'未找到 send_wechat_report.py：{candidates}')


def create_app(cfg: AppConfig, db: Database, scheduler=None, weather=None,
               ratings=None) -> Flask:
    app = Flask('store_monitor')
    app.secret_key = load_or_create_secret(ROOT / 'data' / 'session.key')
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    )
    users = UserStore(ROOT / 'data' / 'monitor.db')
    device_acl = DeviceAcl(users.db_path)
    _login_fails = {}
    _login_lock = threading.Lock()

    def _client_key() -> str:
        return (request.headers.get('X-Forwarded-For', request.remote_addr or '-')
                .split(',')[0].strip())

    def _too_many_fails() -> bool:
        now = time.time()
        with _login_lock:
            hits = [t for t in _login_fails.get(_client_key(), []) if now - t < 300]
            _login_fails[_client_key()] = hits
            return len(hits) >= 8

    def _note_fail():
        with _login_lock:
            _login_fails.setdefault(_client_key(), []).append(time.time())

    def _trusted_user():
        """设备白名单免登录：仅 device_acl 中已启用的设备自动登录。

        仅按 request.remote_addr 判断（TCP 层真实来源，不信任可伪造的
        X-Forwarded-For 头）。角色与设备 ACL 中分配的角色保持同步。
        """
        ip = (request.remote_addr or '').strip()
        acl = device_acl.get(ip)
        if not acl or not acl['enabled']:
            return None
        username = f'trust-{ip}'
        user = users.get_by_username(username)
        try:
            if user is None:
                user = users.create(username, secrets.token_hex(24),
                                    acl['note'] or f'授权设备 {ip}',
                                    role=acl['role'])
                log.info('授权设备免登录：为 %s 创建自动账号 %s（角色 %s）',
                         ip, username, acl['role'])
            else:
                if user['role'] != acl['role']:
                    users.set_role(user['id'], acl['role'])
                    log.info('授权设备角色同步：%s → %s', ip, acl['role'])
                if not user['active']:
                    users.set_active(user['id'], True)
                user = users.get_by_username(username)
        except AuthError as exc:
            log.warning('授权设备自动账号创建失败 %s：%s', username, exc.message)
            return None
        if not user or not user['active']:
            return None
        session.permanent = True
        session['uid'] = user['id']
        return user

    def _current_user():
        uid = session.get('uid')
        if uid:
            user = users.get(int(uid))
            if not user or not user['active']:
                session.clear()
                return _trusted_user()
            return user
        return _trusted_user()

    def _require_admin():
        user = _current_user()
        if not user or user['role'] != 'admin':
            return jsonify(error='该操作需要管理员权限', code='FORBIDDEN'), 403
        return None

    @app.before_request
    def _auth_guard():
        """设备级门禁 + 登录态校验：未授权设备一律拒绝，连登录接口都不放行。"""
        path = request.path
        if not path.startswith('/api/'):
            return None
        ip = (request.remote_addr or '').strip()
        if not device_acl.is_allowed(ip):
            device_acl.touch(ip, False)
            return jsonify(
                error='设备未授权：本设备（%s）尚未分配访问权限，'
                      '请联系管理员在「设备权限」后台开通' % ip,
                code='DEVICE_NOT_ALLOWED', ip=ip), 403
        device_acl.touch(ip, True)
        if path in ('/api/auth/login', '/api/auth/register', '/api/auth/me'):
            return None
        if _current_user() is None:
            return jsonify(error='请先登录', code='AUTH_REQUIRED'), 401
        return None

    @app.get('/api/auth/me')
    def auth_me():
        ip = (request.remote_addr or '').strip()
        return jsonify(user=_current_user(),
                       allow_register=bool(cfg.auth.allow_register),
                       needs_first_account=users.count() == 0,
                       device_admin=device_acl.is_admin_ip(ip),
                       self_ip=ip)

    @app.post('/api/auth/register')
    def auth_register():
        if not cfg.auth.allow_register and users.count() > 0:
            return jsonify(error='本系统已关闭自助注册，请联系管理员开通账号',
                           code='REGISTER_CLOSED'), 403
        payload = request.get_json(silent=True) or {}
        user = users.create(payload.get('username', ''),
                            payload.get('password', ''),
                            payload.get('display_name', ''))
        session.permanent = True
        session['uid'] = user['id']
        log.info('新账号注册：%s（角色 %s）', user['username'], user['role'])
        return jsonify({'user': user})

    @app.post('/api/auth/login')
    def auth_login():
        if _too_many_fails():
            return jsonify(error='密码错误次数过多，请 5 分钟后再试',
                           code='TOO_MANY'), 429
        payload = request.get_json(silent=True) or {}
        try:
            user = users.verify(payload.get('username', ''),
                                payload.get('password', ''))
            _login_fails.pop(_client_key(), None)
            session.permanent = True
            session['uid'] = user['id']
            log.info('账号登录：%s（来自 %s）', user['username'], _client_key())
            return jsonify({'user': user})
        except AuthError:
            _note_fail()
            raise

    @app.post('/api/auth/logout')
    def auth_logout():
        session.clear()
        return jsonify({'ok': True})

    @app.post('/api/auth/password')
    def auth_password():
        user = _current_user()
        payload = request.get_json(silent=True) or {}
        try:
            users.verify(user['username'], payload.get('old_password', ''))
            users.set_password(user['id'], payload.get('new_password', ''))
            return jsonify({'ok': True})
        except AuthError as exc:
            return jsonify(error=exc.message, code=exc.code), 400

    @app.get('/api/auth/users')
    def auth_users():
        denied = _require_admin()
        if denied:
            return denied
        return jsonify({'users': users.list_users()})

    # ---------------- 设备权限后台：仅管理员设备可访问 ----------------
    def _require_device_admin():
        ip = (request.remote_addr or '').strip()
        if not device_acl.is_admin_ip(ip):
            return jsonify(error='只有管理员设备可管理设备权限',
                           code='DEVICE_ADMIN_ONLY'), 403
        return _require_admin()

    @app.get('/api/auth/devices')
    def auth_devices_list():
        denied = _require_device_admin()
        if denied:
            return denied
        return jsonify(devices=device_acl.list_all(),
                       unknown=device_acl.list_unknown(),
                       admin_ips=list(ADMIN_IPS),
                       self_ip=(request.remote_addr or '').strip())

    @app.post('/api/auth/devices')
    def auth_devices_upsert():
        denied = _require_device_admin()
        if denied:
            return denied
        payload = request.get_json(silent=True) or {}
        try:
            dev = device_acl.upsert(payload.get('ip', ''),
                                    payload.get('note'),
                                    payload.get('role'),
                                    payload.get('enabled', True))
        except ValueError as exc:
            return jsonify(error=str(exc), code='BAD_DEVICE'), 400
        log.info('管理员设备授权：%s（角色 %s，启用 %s）',
                 dev['ip'], dev['role'], dev['enabled'])
        return jsonify(ok=True, device=dev)

    @app.delete('/api/auth/devices/<path:target_ip>')
    def auth_devices_delete(target_ip):
        denied = _require_device_admin()
        if denied:
            return denied
        try:
            device_acl.delete(target_ip)
        except ValueError as exc:
            return jsonify(error=str(exc), code='BAD_DEVICE'), 400
        u = users.get_by_username(f'trust-{target_ip}')
        if u:
            users.set_active(u['id'], False)
        log.info('管理员设备撤销授权：%s', target_ip)
        return jsonify(ok=True)

    @app.get('/')
    def index():
        return send_from_directory(DASHBOARD_DIR, 'index.html')

    @app.get('/vendor/<path:filename>')
    def vendor(filename):
        return send_from_directory(DASHBOARD_DIR / 'vendor', filename)

    @app.get('/geo/<path:filename>')
    def geo_assets(filename):
        '''前端静态 geo 资源：多候选目录取修改时间最新的一份。

        评分日报等自动生成 JSON 由 Windows 计划任务脚本写入 exe 产线目录
        （十尾鲜BI工作台/_internal/web/geo），本服务的静态目录（web/geo）
        只保留人工备份；不做「最新者胜」会让卡片一直读到旧数据。'''
        candidates = _geo_candidates(filename)
        if candidates:
            newest = max(candidates, key=lambda p: p.stat().st_mtime)
            return send_file(newest)
        return send_from_directory(DASHBOARD_DIR / 'geo', filename)

    @app.get('/demo-data.js')
    def demo_data():
        return send_from_directory(DASHBOARD_DIR, 'demo-data.js')

    @app.get('/api/overview')
    def api_overview():
        try:
            start, end = _parse_window(request.args, cfg.display.period_days)
            return jsonify(db.overview(start, end,
                                       request.args.get('store_id', 'all')))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.get('/api/series')
    def api_series():
        try:
            start, end = _parse_window(request.args, cfg.display.period_days)
            return jsonify(db.series(start, end,
                                     request.args.get('store_id', 'all')))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.get('/api/recharge-detail')
    def api_recharge_detail():
        '''会员储值弹窗整体数据（窗口期/当日储值、档位笔数、当月完成率）。

        days=1 为当日；days=7/30/90 按库内最新业务日回算窗口，忽略 start/end。
        '''
        try:
            start, end = _parse_window(request.args, cfg.display.period_days)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        try:
            days = int(request.args.get('days') or 0) or None
        except (TypeError, ValueError):
            days = None
        return jsonify(db.recharge_detail(start, end,
                                          request.args.get('store_id', 'all'),
                                          days=days))

    @app.get('/api/week-compare')
    def api_week_compare():
        try:
            days = int(request.args.get('days', 7))
        except (TypeError, ValueError):
            days = 7
        days = max(1, min(days, 56))
        return jsonify(db.week_compare(request.args.get('store_id', 'all'), days))

    @app.get('/api/table')
    def api_table():
        try:
            start, end = _parse_window(request.args, cfg.display.period_days)
            rows = db.table(start, end, request.args.get('store_id', 'all'))
            _attach_target_completions(rows)
            return jsonify(rows)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    def _attach_target_completions(rows):
        """为明细行附加储值/营收完成率快照。

        快照由每次抓取/同步入库后 db.refresh_target_completions 重算
        （本月1日至今累计 ÷ 当月目标）并持久化到 *_targets.completion，
        此处只读快照。仅计划月份等于当前月份的目标生效：当月计划未导入、
        目标缺失或为 0 时完成率为 None（前端统一显示「--」）。"""
        if not rows:
            return
        current_month = date.today().strftime('%Y-%m')

        def current_plan(plan):
            '''旧月份计划不算当月完成率，避免用上月计划显示本月进度。'''
            return plan if plan and (plan.get('plan_month') or '') == current_month else None

        chg = db.recharge_targets()
        rev = db.revenue_targets()
        for row in rows:
            sid = row.get('store_id')
            t = current_plan(chg.get(sid))
            row['chg_target'] = (float(t['target'])
                                 if t and t.get('target') else None)
            row['chg_target_pct'] = t.get('completion') if t else None
            t = current_plan(rev.get(sid))
            row['rev_target'] = (float(t['target'])
                                 if t and t.get('target') else None)
            row['rev_target_pct'] = t.get('completion') if t else None
            # 当日完成率：各店最新营业日累计营收 ÷ 该日计划值（快照由
            # 抓取后 refresh_target_completions 重算持久化，此处只读）
            row['rev_day_pct'] = (t.get('day_completion') if t else None)
            row['rev_day_target'] = None
            row['rev_day_date'] = row.get('latest_date')
            if t and row.get('latest_date'):
                try:
                    day_map = json.loads(t.get('day_targets') or '{}')
                except (TypeError, ValueError):
                    day_map = {}
                day = date.fromisoformat(row['latest_date']).day
                val = day_map.get(str(day))
                if val and float(val) > 0:
                    row['rev_day_target'] = float(val)
            # 应完成占比：1日至今日累计日目标 ÷ 月目标（随当天日期实时计算，
            # 日期变化自动更新），供「营收完成率」颜色判断使用
            row['rev_expected_pct'] = None
            row['rev_expected_amount'] = None
            if t and t.get('target') and t.get('day_targets'):
                try:
                    day_map = json.loads(t['day_targets'] or '{}')
                except (TypeError, ValueError):
                    day_map = {}
                expected = 0.0
                for d in range(1, date.today().day + 1):
                    v = day_map.get(str(d))
                    if v:
                        try:
                            expected += float(v)
                        except (TypeError, ValueError):
                            pass
                target_v = float(t['target'])
                if expected > 0 and target_v > 0:
                    row['rev_expected_amount'] = round(expected, 2)
                    row['rev_expected_pct'] = round(expected / target_v, 4)

    @app.get('/api/channels')
    def api_channels():
        try:
            start, end = _parse_window(request.args, cfg.display.period_days)
            return jsonify(db.channels(start, end,
                                       request.args.get('store_id', 'all')))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.get('/api/alerts')
    def api_alerts():
        limit = min(200, max(1, int(request.args.get('limit', 50) or 50)))
        last_week = request.args.get('last_week', '').lower() in ('1', 'true', 'yes')
        return jsonify(db.alerts(limit, request.args.get('store_id', 'all'),
                                 last_week=last_week))

    @app.get('/api/mapconfig')
    def api_mapconfig():
        """区域地图配置：仅暴露合规服务商与本地配置的密钥，供前端按需加载。"""
        return jsonify(provider=cfg.map.provider, key=cfg.map.key,
                       center=[cfg.map.center_lat, cfg.map.center_lng],
                       zoom=cfg.map.zoom)

    @app.get('/api/logs')
    def api_logs():
        """抓取实时日志尾部（供页面侧边日志窗滚动展示）。"""
        limit = min(200, max(1, int(request.args.get('limit', 40) or 40)))
        return jsonify(lines=_tail_log(limit))

    @app.get('/api/intraday')
    def api_intraday():
        """分时数据：当日累计快照序列 + 昨日同时段基准。

        参数 date 缺省为今天；store_id 缺省为全门店（all）。
        仅当日期为今天时才落一条新快照，使访问页面本身就能推进分时曲线。
        逐店快照自本版本起累积；某店尚无逐店快照时，用最近一次快照时间点
        加该店当前累计补一个起始点，避免单店视图整块空白。
        """
        from datetime import date as _date
        day = request.args.get('date') or _date.today().isoformat()
        sid = request.args.get('store_id') or 'all'
        prev_day = (_date.fromisoformat(day) - timedelta(days=1)).isoformat()
        if day == _date.today().isoformat():
            # 页面访问补拍分时快照：Windows 上 WAL 库偶发 attempt to write
            # a readonly database（文件被外部进程短暂锁定），失败只记日志
            # 不让页面接口 500——快照由抓取周期兜底，缺失仅影响曲线插值点
            try:
                db.record_intraday(day, source='page')
            except Exception as exc:
                app.logger.warning('分时快照补拍失败（页面口径，抓取周期会补齐）：%s', exc)
        today = db.intraday(day, sid)
        synthetic = False
        if sid != 'all' and not today:
            all_points = db.intraday(day, 'all')
            current = db.day_total(day, sid)
            if all_points and current['revenue'] > 0:
                today = [{'ts': all_points[-1]['ts'],
                          'revenue': current['revenue'],
                          'orders': current['orders'],
                          'store_count': 1}]
                synthetic = True
        return jsonify(date=day, store_id=sid, today=today,
                       synthetic=synthetic, prev_date=prev_day,
                       prev=db.intraday(prev_day, sid),
                       prev_total=db.day_total(prev_day, sid))

    @app.get('/api/snapshots/batches')
    def api_snapshot_batches():
        """抓取批次列表：每批行数、覆盖门店与日期范围。"""
        return jsonify({'batches': db.crawl_snapshot_batches()})

    @app.get('/api/snapshots')
    def api_snapshots():
        """抓取快照明细：按营业日区间 / 门店 / 批次时间查询。"""
        start = (request.args.get('start') or '').strip() or None
        end = (request.args.get('end') or '').strip() or None
        store_id = request.args.get('store_id') or None
        batch_ts = (request.args.get('batch_ts') or '').strip() or None
        limit = min(20000, max(1, int(request.args.get('limit', 2000) or 2000)))
        rows = db.crawl_snapshots(start, end, store_id, batch_ts, limit)
        return jsonify(rows=rows, count=len(rows))

    @app.get('/api/snapshots/export')
    def api_snapshots_export():
        """导出抓取快照明细为 CSV（UTF-8 带 BOM，Excel 可直接打开）。"""
        start = (request.args.get('start') or '').strip() or None
        end = (request.args.get('end') or '').strip() or None
        store_id = request.args.get('store_id') or None
        batch_ts = (request.args.get('batch_ts') or '').strip() or None
        rows = db.crawl_snapshots(start, end, store_id, batch_ts, 20000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(['批次时间', '营业日期', '门店ID', '门店名称', '营业类型',
                         '实收', '应收', '折扣', '订单数', '客流', '桌数', '客单价',
                         '充值额', '充值笔数', '来源', '抓取时间'])
        for r in rows:
            writer.writerow([r['batch_ts'], r['biz_date'], r['store_id'],
                             r['store_name'], r['biz_type'], r['revenue'],
                             r['revenue_gross'], r['discount_amount'],
                             r['orders'], r['guests'], r['tables'],
                             r['avg_ticket'], r['recharge'],
                             r['recharge_count'], r['source'], r['fetched_at']])
        data = '﻿' + buf.getvalue()
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        return Response(data, mimetype='text/csv',
                        headers={'Content-Disposition':
                                 f'attachment; filename=snapshots_{stamp}.csv'})

    @app.get('/api/ticker')
    def api_ticker():
        """跑马灯数据：各门店昨日营业额 + 上周同一星期几的对比百分比。

        date 缺省为昨天；整库昨日无数据时自动回退到最近有数据的一天。
        """
        return jsonify(db.ticker(request.args.get('date') or None))

    @app.get('/api/weather')
    def api_weather():
        """各门店城市实时天气（只读缓存；过期时后台补刷新，不阻塞请求）。"""
        if weather is None:
            return jsonify(available=False, cities={})
        data = weather.snapshot()
        return jsonify(available=True, cities=data)

    @app.get('/api/ratings')
    def api_ratings():
        """各门店平台评分（meituan/dianping/douyin）；未接入平台为空。

        带 date=YYYY-MM-DD 时按该业务日的评分日报口径返回（含评分/新中差评数
        及相对上一统计日的涨跌），使明细表与所选窗口日期对齐：
        - 该日有日报数据 → mode=daily，取当日快照
        - 该日早于今天但无日报（归档前/报表缺失）→ mode=daily，返回空集（前端显示 --），
          避免拿最新一天的评分冒充历史日期
        - 当日或未来日期 → 回退实时缓存（当天报告 08:00 才生成），mode=live

        近 7 天窗口口径：再带 start=YYYY-MM-DD（窗口首日）时改为 ratings_range——
        评分涨跌按窗口首日 vs 结束日（如 18 日 vs 24 日）对比，
        新中差评数改为窗口期累计值。
        """
        from server.ratings import backend_status
        status = (ratings.backend_status() if ratings is not None
                  else backend_status())
        day = (request.args.get('date') or '').strip()
        if day:
            try:
                date.fromisoformat(day)
            except ValueError:
                day = ''
        start = (request.args.get('start') or '').strip()
        if start:
            try:
                date.fromisoformat(start)
            except ValueError:
                start = ''
        if day:
            snap = db.ratings_on(day)
            if snap:
                if start and start < day:
                    snap = db.ratings_range(day, start)
                return jsonify(available=True, backends=status, mode='daily',
                               date=snap['date'], prev_date=snap['prev_date'],
                               stores=snap['stores'], chg=snap['chg'])
            if day < date.today().isoformat():
                empty = {'rating': {}, 'mid_bad': {}, 'reply': {}}
                return jsonify(available=True, backends=status, mode='daily',
                               date=day, prev_date=None, stores={}, chg=empty)
        return jsonify(available=True, backends=status, mode='live',
                       stores=db.ratings_all())

    @app.get('/api/reviews')
    def api_reviews():
        """某门店近 N 天的差评内容（点击明细表差评数字时弹窗展示）。

        参数：store_id（必填）、platform（douyin/meituan/dianping/mt，可选）、days（默认7）。
        mt = 美团列口径，同时返回 meituan + dianping 两个平台。
        数据源 review_details，由评价内容日报每日定时刷新。
        """
        sid = (request.args.get('store_id') or '').strip()
        if not sid:
            return jsonify(ok=False, message='缺少 store_id'), 400
        platform = (request.args.get('platform') or '').strip() or None
        if platform == 'mt':
            platform = ['meituan', 'dianping']
        try:
            days = max(1, min(90, int(request.args.get('days') or 7)))
        except ValueError:
            days = 7
        rows = db.recent_reviews(sid, platform=platform, days=days)
        return jsonify(ok=True, store_id=sid, platform=platform,
                       days=days, count=len(rows), reviews=rows)

    @app.get('/api/review-week')
    def api_review_week():
        """近7天/前7天中差评条数（按当前门店筛选），供 KPI 卡片与弹窗展示。"""
        return jsonify(ok=True, **db.review_week_stats(request.args.get('store_id', 'all')))

    @app.get('/api/channel-trend')
    def api_channel_trend():
        """某门店近 N 天实收/客单价与环比走势（点击明细表环比/客单价数字时弹窗展示）。

        参数：store_id（必填）、platform（meituan / douyin / total / spend / recharge）、
        days（默认14，范围 1~90）、end（可选，截止业务日，前端传表格昨日基准日
        以避免当天未抓取的 0 值混入）。total 取 revenue_records.revenue 实收，
        spend 取当日实收÷客流（客单价），recharge 取 revenue_records.recharge（会员储值）；
        环比口径与明细表一致（vs 7 天前）。
        """
        sid = (request.args.get('store_id') or '').strip()
        if not sid:
            return jsonify(ok=False, message='缺少 store_id'), 400
        platform = (request.args.get('platform') or '').strip()
        if platform not in ('meituan', 'douyin', 'total', 'spend', 'recharge'):
            return jsonify(ok=False,
                           message='platform 仅支持 meituan / douyin / total / spend / recharge'), 400
        try:
            days = max(1, min(90, int(request.args.get('days') or 14)))
        except ValueError:
            days = 14
        trend = db.channel_trend(sid, platform, days=days,
                                 end=request.args.get('end'))
        return jsonify(ok=True, days=days, **trend)

    @app.get('/api/rating-trend')
    def api_rating_trend():
        """某门店近 N 天三平台评分走势（点击评分数字时弹窗展示）。

        参数：store_id（必填）、days（默认15，范围 1~90）。
        数据源 rating_daily_scores，由评分日报每日回填。
        """
        sid = (request.args.get('store_id') or '').strip()
        if not sid:
            return jsonify(ok=False, message='缺少 store_id'), 400
        try:
            days = max(1, min(90, int(request.args.get('days') or 15)))
        except ValueError:
            days = 15
        trend = db.rating_trend(sid, days=days)
        return jsonify(ok=True, days=days, **trend)

    @app.get('/api/store-report')
    def api_store_report():
        """门店综合数据报告（点击明细表店名时一次拉取全部数据）。

        返回 summary（窗口期核心指标与完成率快照）、revenue/spend/recharge
        三条近 N 天趋势、rating 近15天评分走势、reviews 近7天差评、alerts
        告警列表。end 为表格昨日基准日，避免当天未抓取的 0 值混入趋势。
        """
        sid = (request.args.get('store_id') or '').strip()
        if not sid:
            return jsonify(ok=False, message='缺少 store_id'), 400
        try:
            days = max(1, min(90, int(request.args.get('days') or 14)))
        except ValueError:
            days = 14
        end_date = date.today()
        if request.args.get('end'):
            try:
                end_date = date.fromisoformat(str(request.args.get('end'))[:10])
            except (TypeError, ValueError):
                pass
        end_str = end_date.isoformat()
        start = (end_date - timedelta(days=days - 1)).isoformat()
        rows = db.table(start, end_str, sid)
        _attach_target_completions(rows)
        summary = rows[0] if rows else {}
        return jsonify(
            ok=True, store_id=sid,
            store_name=summary.get('store_name', ''),
            window={'start': start, 'end': end_str, 'days': days},
            summary=summary,
            revenue=db.channel_trend(sid, 'total', days=days, end=end_str),
            spend=db.channel_trend(sid, 'spend', days=days, end=end_str),
            recharge=db.channel_trend(sid, 'recharge', days=days, end=end_str),
            rating=db.rating_trend(sid, days=15),
            reviews={
                'mt': db.recent_reviews(sid, platform=['meituan', 'dianping'], days=7),
                'douyin': db.recent_reviews(sid, platform='douyin', days=7),
            },
            alerts=db.alerts(limit=20, store_id=sid),
        )

    @app.get('/api/stores')
    def api_stores():
        return jsonify(db.stores())

    @app.get('/api/store-profiles')
    def api_store_profiles():
        return jsonify(db.store_profiles())

    @app.post('/api/store-profiles')
    def api_save_store_profile():
        denied = _require_admin()
        if denied:
            return denied
        payload = request.get_json(silent=True) or {}
        sid = str(payload.get('store_id') or '').strip()
        if not sid:
            return jsonify(error='缺少门店 ID', code='BAD_REQUEST'), 400
        fields = {'manager': str(payload.get('manager') or '').strip()}
        for key in ('seats', 'staff'):
            raw = payload.get(key)
            try:
                fields[key] = int(float(raw)) if raw not in (None, '') else 0
            except (TypeError, ValueError):
                return jsonify(error=f'{key} 必须为整数', code='BAD_REQUEST'), 400
        for key in ('area', 'turnover_rate', 'qsc'):
            raw = payload.get(key)
            try:
                fields[key] = float(raw) if raw not in (None, '') else 0
            except (TypeError, ValueError):
                return jsonify(error=f'{key} 必须为数字', code='BAD_REQUEST'), 400
        if fields['seats'] < 0 or fields['staff'] < 0 or fields['area'] < 0:
            return jsonify(error='餐位数/人力/面积不能为负数', code='BAD_REQUEST'), 400
        db.save_store_profile(sid, fields)
        return jsonify(ok=True, store_id=sid)

    @app.get('/api/status')
    def api_status():
        return jsonify(_status(cfg, db, scheduler))

    @app.post('/api/crawl')
    def api_crawl():
        denied = _require_admin()
        if denied:
            return denied
        with _crawl_lock:
            if _crawl_state['running']:
                return jsonify(ok=True, message='抓取正在进行中，请稍候查看状态')
            _crawl_state.update(running=True, started_at=utc_now_str(),
                                finished_at=None, ok=None, message='')

            def _job():
                try:
                    result = run_fetch_cycle(cfg, db, weather, ratings,
                                             trigger='手动')
                    message = (f"抓取完成，共 {result['records']} 条记录，"
                               f"触发告警 {result['alerts']} 条")
                    with _crawl_lock:
                        _crawl_state.update(running=False,
                                            finished_at=utc_now_str(),
                                            ok=True, message=message)
                    if (cfg.site.mode or '').lower() == 'mock':
                        write_demo_data(db, cfg.display.period_days)
                except Exception as exc:
                    with _crawl_lock:
                        _crawl_state.update(running=False,
                                            finished_at=utc_now_str(),
                                            ok=False, message=str(exc))

            threading.Thread(target=_job, daemon=True,
                             name='manual-crawl').start()
        return jsonify(ok=True, message='抓取已触发，完成后自动更新（约 1 分钟）',
                       **{'async': True})

    # ---------------- 日报快报：生成门店营收/储值 TOP10 图片并发微信群 ----------------
    # 状态对象为模块级 _report_lock/_report_state（_status 与 /api/status 共享）

    @app.post('/api/report/daily')
    def api_report_daily():
        # 任意已登录设备均可触发（/api/* 守卫保证已登录；设备 ACL 已限制来源）：
        # 生成与微信发送始终在 BI 服务所在的本机执行，远端设备只负责点按钮
        from server.daily_report import generate_daily_report
        payload = request.get_json(silent=True) or {}
        force_send = bool(payload.get('force_send'))
        reuse_image = bool(payload.get('force_send') and payload.get('reuse_image'))
        with _report_lock:
            if _report_state['running']:
                return jsonify(ok=False,
                               message='上一份日报还在处理中，请稍候再试')
            _report_state.update(running=True, ok=None, message='',
                                 guard_blocked=False, guard_reason='',
                                 finished_at=None)

        def _run_crawl_now():
            """生成日报前立即重新抓取，保证用最新数据渲染。
            与手动抓取共用 _crawl_lock/_crawl_state；已有抓取在跑则等它结束后补一次。"""
            deadline = time.time() + 300
            while True:
                with _crawl_lock:
                    if not _crawl_state['running']:
                        _crawl_state.update(running=True,
                                            started_at=utc_now_str(),
                                            finished_at=None, ok=None,
                                            message='')
                        break
                if time.time() > deadline:
                    return '已有抓取运行超时未结束，日报改用现有数据'
                time.sleep(2)
            try:
                result = run_fetch_cycle(cfg, db, weather, ratings,
                                         trigger='日报')
                message = (f"抓取完成，共 {result['records']} 条记录，"
                           f"触发告警 {result['alerts']} 条")
                with _crawl_lock:
                    _crawl_state.update(running=False,
                                        finished_at=utc_now_str(),
                                        ok=True, message=message)
                if (cfg.site.mode or '').lower() == 'mock':
                    write_demo_data(db, cfg.display.period_days)
                return message
            except Exception as exc:
                with _crawl_lock:
                    _crawl_state.update(running=False,
                                        finished_at=utc_now_str(),
                                        ok=False, message=str(exc))
                return f'抓取失败：{exc}（日报改用现有数据）'

        def _report_job(force_send=False, reuse_image=False):
            """全流程后台执行：立即抓取 → 渲染日报 → 微信发送。
            force_send=True 时在弹窗确认后跳过拦截直接发群；
            reuse_image=True 时复用刚生成的图片，不重复抓取。"""
            last_image = _report_state.get('last_image')
            if reuse_image and last_image:
                from pathlib import Path as _Path
                if _Path(last_image).is_file():
                    out = _Path(last_image)
                    crawl_msg = '复用已生成的日报图片（用户确认仍要发送）'
                    log.info('日报用户确认仍要发送，复用图片：%s', out)
                else:
                    reuse_image = False
            if not reuse_image:
                crawl_msg = _run_crawl_now()
                try:
                    out = generate_daily_report(
                        db, cfg.report.save_dir,
                        period_days=cfg.display.period_days)
                except Exception as exc:
                    log.error('日报生成失败：%s', exc)
                    with _report_lock:
                        _report_state.update(running=False, ok=False,
                                             message=f'日报生成失败：{exc}',
                                             finished_at=utc_now_str())
                    return
            with _report_lock:
                _report_state['last_image'] = str(out)
            # 【2026-12-23 防瞎发闸门】平台未出数时 TOP10 几乎全 0（如 09:08 仅
            # 1/61 门店有营收、合计 54.90 元），此时先拦下并把原因回传页面弹窗，
            # 由管理员确认「仍要发送」后（force_send=True）再放行。
            guard_msg = None
            try:
                import sqlite3 as _sqlite3
                _conn = _sqlite3.connect(db.db_path)
                try:
                    _latest = _conn.execute(
                        'SELECT MAX(biz_date) FROM revenue_records').fetchone()[0]
                    _rows = _conn.execute(
                        'SELECT revenue FROM revenue_records WHERE biz_date=?',
                        (_latest,)).fetchall()
                    _total = sum((r[0] or 0) for r in _rows)
                    _valid = sum(1 for r in _rows if (r[0] or 0) > 0)
                    _ratio = (_valid / len(_rows)) if _rows else 0
                    _hour = datetime.now().hour
                    if _hour < 12:
                        guard_msg = (
                            f'当前 {_hour} 点平台可能尚未出数（有效门店 '
                            f'{_valid}/{len(_rows)}，当日营收合计 '
                            f'{_total:,.2f} 元）。建议 12:00 后再发送；'
                            f'如确认数据无误，可点「仍要发送」。')
                    elif _ratio < 0.30 and _total < 10000:
                        guard_msg = (
                            f'当日数据严重残缺（有效门店 {_valid}/{len(_rows)}，'
                            f'营收合计 {_total:,.2f} 元）。建议先核实平台数据；'
                            f'如确认无误，可点「仍要发送」。')
                finally:
                    _conn.close()
            except Exception as _exc:
                guard_msg = f'日报数据校验失败：{_exc}；如确认无误，可点「仍要发送」。'

            group = (cfg.report.wechat_group or '').strip()
            send_result = None
            if guard_msg and not force_send:
                log.warning('日报自动发群已拦截待确认：%s（图片 %s）', guard_msg, out)
                send_result = {'ok': False, 'message': guard_msg}
            elif group and cfg.report.auto_send:
                if guard_msg and force_send:
                    log.warning('用户已确认「仍要发送」，放行日报发群：%s', guard_msg)
                import os as _os
                import subprocess
                import sys as _sys
                script = _report_sender_script()
                try:
                    # Windows 子进程控制台默认 GBK，强制 UTF-8 输出，避免中文日志乱码
                    proc = subprocess.run(
                        [_sys.executable, str(script), '--group', group,
                         '--file', str(out)],
                        capture_output=True, text=True, timeout=180,
                        cwd=str(script.parent),
                        env={**_os.environ, 'PYTHONIOENCODING': 'utf-8'},
                        encoding='utf-8', errors='replace')
                    ok = proc.returncode == 0
                    msg = (proc.stdout or proc.stderr or '').strip()[-200:] \
                        or ('发送成功' if ok else '发送脚本无输出')
                    send_result = {'ok': ok, 'message': msg}
                except Exception as exc:
                    send_result = {'ok': False, 'message': f'发送子进程异常：{exc}'}
                if send_result['ok']:
                    log.info('日报微信发送成功：%s → 群「%s」', out, group)
                else:
                    log.error('日报微信发送失败：%s（群「%s」，图片 %s）',
                              send_result['message'], group, out)
            elif not group:
                send_result = {'ok': False,
                               'message': '未配置 [report] wechat_group，跳过微信发送'
                                          '（可手动转发图片）'}
            with _report_lock:
                _report_state.update(running=False,
                                     ok=send_result['ok'] if send_result else None,
                                     guard_blocked=bool(guard_msg and not force_send),
                                     guard_reason=guard_msg if (guard_msg and not force_send) else '',
                                     message=f'{crawl_msg}；'
                                             f'{send_result["message"] if send_result else ""}'
                                             f'（图片：{out.name}）',
                                     finished_at=utc_now_str())

        threading.Thread(target=_report_job, args=(force_send, reuse_image),
                         daemon=True, name='report-daily').start()
        return jsonify(ok=True, path='',
                       message=('已确认仍要发送，正在发送日报'
                                if force_send else
                                '已触发：立即抓取最新数据 → 生成日报 → 微信发送'
                                '（全程约 1~3 分钟，结果见后续提示）'),
                       **{'async': True})

    @app.post('/api/shutdown')
    def api_shutdown():
        """关闭服务：先返回响应，再由后台线程停调度并退出进程。"""
        denied = _require_admin()
        if denied:
            return denied
        shutdown_func = request.environ.get('werkzeug.server.shutdown')

        def _job():
            time.sleep(0.6)
            log.info('收到关闭服务请求，正在停止调度并退出')
            if scheduler:
                try:
                    scheduler.stop()
                except Exception as exc:
                    log.warning('调度停止异常：%s', exc)
            if shutdown_func:
                try:
                    shutdown_func()
                except Exception as exc:
                    log.warning('服务器停止异常：%s', exc)
            time.sleep(0.5)
            os._exit(0)

        threading.Thread(target=_job, daemon=True, name='shutdown').start()
        return jsonify(ok=True, message='服务正在关闭，本页面将在片刻后停止刷新')

    return app


def _tail_log(limit: int = 40) -> list[dict]:
    """读取 logs/app.log 尾部若干行，解析为 {time, level, module, msg}。

    文件不存在或读取失败时返回空列表，前端保持「等待抓取事件」状态。
    """
    path = ROOT / 'logs' / 'app.log'
    if not path.exists():
        return []
    try:
        with path.open('rb') as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            chunk = fh.read().decode('utf-8', errors='replace')
    except OSError:
        return []
    lines = []
    for raw in chunk.splitlines():
        parts = raw.split(' | ')
        if len(parts) < 4:
            continue
        stamp, level, module, msg = (parts[0], parts[1].strip(), parts[2],
                                     ' | '.join(parts[3:]))
        if not stamp[:4].isdigit():
            continue
        lines.append({'time': stamp[-8:], 'level': level,
                      'module': module.split('.')[-1], 'msg': msg.strip()})
    return lines[-limit:]


def _status(cfg: AppConfig, db: Database, scheduler) -> dict:
    db_status = db.status()
    with _crawl_lock:
        crawl = dict(_crawl_state)
    with _report_lock:
        report = dict(_report_state)
    payload = {
        'mode': cfg.site.mode,
        'interval_minutes': cfg.schedule.interval_minutes,
        'last_fetch_at': db_status['last_fetch_at'],
        'last_status': db_status['last_status'],
        'last_message': db_status['last_message'],
        'last_error': (db_status['last_status'] == 'failed'
                       and db_status['last_message'] or None),
        'last_run_at': None,
        'next_run_at': None,
        'running': False,
        'quiet_hours': None,
        'crawling': crawl['running'],
        'crawl_message': crawl['message'],
        'report': {'running': report['running'], 'ok': report['ok'],
                   'message': report['message'],
                   'guard_blocked': bool(report.get('guard_blocked')),
                   'guard_reason': report.get('guard_reason', '')},
    }
    # 抓取实时进度（阶段 / 百分比 / 触发来源），由 pipeline.crawl_progress 维护
    from scraper.pipeline import crawl_progress
    payload['crawl_progress'] = {
        'running': crawl_progress.get('running', False),
        'stage': crawl_progress.get('stage', ''),
        'progress': int(crawl_progress.get('progress', 0) or 0),
        'detail': crawl_progress.get('detail', ''),
        'trigger': crawl_progress.get('trigger', ''),
        'started_at': crawl_progress.get('started_at'),
        'finished_at': crawl_progress.get('finished_at'),
    }
    if scheduler is not None:
        snap = scheduler.status()
        payload['last_run_at'] = snap.get('last_run_at')
        payload['next_run_at'] = snap.get('next_run_at')
        payload['running'] = bool(snap.get('running'))
        payload['quiet_hours'] = snap.get('quiet_hours')
    return payload


def _days(value, default: int) -> int:
    try:
        return min(365, max(1, int(value)))
    except (TypeError, ValueError):
        return default


WINDOW_CAP_DAYS = 90


def _parse_window(args, default_days: int):
    """从请求参数解析 (start, end) 日期字符串（YYYY-MM-DD）。

    优先使用 start/end；两者均缺失时退化为 days 窗口（截至今天）。
    约束：end 不晚于今天，start 不早于今天 - WINDOW_CAP_DAYS；
    越界自动收敛，start > end 时自动交换；格式错误抛 ValueError。
    """
    today = date.today()
    floor = today - timedelta(days=WINDOW_CAP_DAYS)
    s = (args.get('start') or '').strip()
    e = (args.get('end') or '').strip()
    if s or e:
        try:
            start = date.fromisoformat(s) if s else floor
        except ValueError:
            raise ValueError('start 应为 YYYY-MM-DD 格式')
        try:
            end = date.fromisoformat(e) if e else today
        except ValueError:
            raise ValueError('end 应为 YYYY-MM-DD 格式')
        if start > end:
            start, end = end, start
        if end > today:
            end = today
        if start < floor:
            start = floor
        return (start.isoformat(), end.isoformat())
    days = _days(args.get('days'), default_days)
    start = (today - timedelta(days=days - 1)).isoformat()
    return (start, today.isoformat())


def write_demo_data(db: Database, days: int = 30,
                    out: Path | None = None) -> Path:
    """把当前数据库导出为前端演示数据快照 web/demo-data.js。"""
    out = out or DASHBOARD_DIR / 'demo-data.js'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('window.DEMO_DATA = ' +
                   json.dumps(db.demo_data(days), ensure_ascii=False) + ';\n',
                   encoding='utf-8')
    return out
