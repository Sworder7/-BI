'''十尾鲜门店数据BI监控系统入口。

用法：
    python run.py                # 按 config.ini 的 mode 运行（抓取 + 定时 + 网页）
    python run.py --mock         # 强制演示模式（内置模拟数据）
    python run.py --once         # 仅执行一次抓取后退出
    python run.py --backfill 30  # 一次性回填最近 30 天历史数据后退出
    python run.py --recharge 30  # 只补最近 30 天的会员充值（不重抓营业额）
    python run.py --no-web       # 只跑定时抓取，不启动网页
    python run.py --port 5050    # 指定网页端口
'''
from __future__ import annotations
import argparse
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app_paths import app_root, ensure_runtime_dirs
from scraper.config_loader import load_config
from scraper.logging_setup import get_logger, setup_logging
from scraper.pipeline import run_backfill, run_fetch_cycle, run_recharge_backfill
from server.database import Database, utc_now_str
from server.ratings import RatingsService
from server.scheduler import MonitorScheduler
from server.weather import WeatherService
from server.webapp import create_app, write_demo_data

BASE = app_root()


def lan_addresses() -> list[str]:
    '''枚举本机可用于局域网访问的 IPv4 地址（跳过回环与虚拟网卡）。'''
    found = []
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(0.2)
        probe.connect(('8.8.8.8', 80))
        found.append(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip in found:
                continue
            if ip.startswith('127.'):
                continue
            if ip.startswith('169.254.'):
                continue
            found.append(ip)
    except OSError:
        pass
    return found


def main() -> None:
    ensure_runtime_dirs()
    parser = argparse.ArgumentParser(description='十尾鲜门店数据BI监控系统')
    parser.add_argument('--mock', action='store_true', help='强制使用内置演示数据')
    parser.add_argument('--once', action='store_true', help='只抓取一次后退出')
    parser.add_argument('--backfill', type=int, metavar='DAYS', help='回填最近 N 天历史数据后退出')
    parser.add_argument('--recharge', type=int, metavar='DAYS', help='只补抓最近 N 天会员充值后退出')
    parser.add_argument('--ratings-import', dest='ratings_import', metavar='FILE', help='从 xlsx/csv 导入评分后退出')
    parser.add_argument('--no-web', action='store_true', help='不启动网页服务，仅运行定时抓取')
    parser.add_argument('--host', help='网页监听地址（默认读 config.ini）')
    parser.add_argument('--port', type=int, help='网页端口（默认读 config.ini）')
    parser.add_argument('--config', default=str(BASE / 'config.ini'), help='配置文件路径')
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.mock:
        cfg.site.mode = 'mock'
    if args.host:
        cfg.web.host = args.host
    if args.port:
        cfg.web.port = args.port

    setup_logging(BASE / 'logs')
    log = get_logger('main')
    log.info('BI 监控系统启动，抓取模式：%s', cfg.site.mode)

    db = Database(BASE / 'data' / 'monitor.db')

    if args.backfill:
        if (cfg.site.mode or '').lower() != 'pzcatering':
            log.error('--backfill 仅支持 pzcatering 真实模式')
            sys.exit(2)
        try:
            result = run_backfill(cfg, db, args.backfill)
            log.info('回填结果：%s', result)
            sys.exit(0)
        except Exception as exc:
            log.error('回填失败：%s', exc)
            sys.exit(1)

    if args.ratings_import:
        from server.ratings import import_file
        try:
            result = import_file(db, args.ratings_import)
            log.info('评分导入结果：%s', result)
            extra = ''
            if result['unmatched']:
                extra = f'（如：{result["unmatched"][:5]}）'
            print(f'匹配 {result["matched"]} 家门店，写入 {result["updated"]} 条评分，未匹配 {result["unmatched_count"]} 个名称{extra}')
            sys.exit(0)
        except Exception as exc:
            log.error('评分导入失败：%s', exc)
            print(f'评分导入失败：{exc}')
            sys.exit(1)

    if args.recharge:
        if (cfg.site.mode or '').lower() != 'pzcatering':
            log.error('--recharge 仅支持 pzcatering 真实模式')
            sys.exit(2)
        log.info('开始补抓最近 %d 天会员充值', args.recharge)
        try:
            result = run_recharge_backfill(cfg, db, args.recharge)
            log.info('补抓结果：%s', result)
            sys.exit(0)
        except Exception as exc:
            log.error('补抓失败：%s', exc)
            sys.exit(1)

    mysql_sync = None
    if cfg.mysql.enabled:
        from server.mysql_sync import MysqlSyncService
        from scraper.pipeline import post_fetch_hooks
        mysql_sync = MysqlSyncService(cfg, db)

        def _sync_after_fetch(_result: dict) -> None:
            '''抓取入库后立即把新数据（含快照）同步到 MySQL；周期同步仅作兜底。'''
            mysql_sync.sync_once()

        post_fetch_hooks.append(_sync_after_fetch)

    weather = WeatherService(db, ttl_minutes=cfg.schedule.interval_minutes)
    ratings = RatingsService(db, cfg)

    def _scheduled_cycle() -> dict:
        '''定时抓取包装：同步维护 webapp 的抓取状态，让页面在定时抓取
        期间也能看到「抓取中…」（此前只有手动「立即抓取」按钮会置位，
        定时抓取时页面不知道服务在忙，倒计时只能退化为 20 秒兜底）。'''
        import server.webapp as _webapp
        _webapp._crawl_state.update(running=True, started_at=utc_now_str(),
                                    ok=None, message='定时抓取进行中')
        try:
            return run_fetch_cycle(cfg, db, weather, ratings)
        finally:
            _webapp._crawl_state.update(running=False, finished_at=utc_now_str())

    scheduler = MonitorScheduler(cfg, _scheduled_cycle)

    def _first_fetch() -> bool:
        '''执行启动时首轮抓取，返回是否成功。'''
        try:
            scheduler.run_once()
            if cfg.site.mode == 'mock':
                out = write_demo_data(db, cfg.display.period_days)
                log.info('演示数据快照已导出：%s', out)
            return True
        except Exception as exc:
            log.error('首次抓取失败：%s（定时任务仍会按间隔重试）', exc)
            return False

    if args.once:
        first_ok = _first_fetch()
        if mysql_sync:
            mysql_sync.sync_once()
        sys.exit(0 if first_ok else 1)

    # 首轮抓取放后台线程：网页服务立即就绪，避免启动后几分钟内页面无法访问
    threading.Thread(target=_first_fetch, daemon=True,
                     name='first-fetch').start()

    # 心跳线程：每分钟写一条运行状态，让实时日志窗口平时也有信息滚动
    def _heartbeat() -> None:
        started = time.time()
        while True:
            time.sleep(60)
            try:
                with db.connect() as conn:
                    stores = conn.execute(
                        'select count(*) c from stores').fetchone()['c']
                    records = conn.execute(
                        'select count(*) c from revenue_records').fetchone()['c']
                minutes = int((time.time() - started) // 60)
                log.info('心跳：服务运行 %d 分钟 | 门店 %s 家 | 营收记录 %s 条 | '
                         '下次抓取 %s', minutes, stores, records,
                         scheduler.status().get('next_run_at') or '待首抓')
            except Exception:
                pass  # 心跳失败不影响服务

    threading.Thread(target=_heartbeat, daemon=True,
                     name='heartbeat').start()

    scheduler.start()
    if mysql_sync:
        mysql_sync.start()

    if args.no_web:
        log.info('未启动网页服务（--no-web），仅运行定时抓取')
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            scheduler.stop()
            if mysql_sync:
                mysql_sync.stop()
            return

    app = create_app(cfg, db, scheduler, weather=weather, ratings=ratings)
    port = cfg.web.port
    if cfg.web.host in ('0.0.0.0', '::'):
        log.info('仪表板地址：http://127.0.0.1:%d（本机）', port)
        for ip in lan_addresses():
            log.info('局域网访问：http://%s:%d', ip, port)
    else:
        log.info('仪表板地址：http://%s:%d', cfg.web.host, port)

    try:
        app.run(host=cfg.web.host, port=port, debug=False, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        scheduler.stop()
        if mysql_sync:
            mysql_sync.stop()
        return
    finally:
        scheduler.stop()
        if mysql_sync:
            mysql_sync.stop()


if __name__ == '__main__':
    main()
