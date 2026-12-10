#!/usr/bin/env python3
"""云服务器抓取链路验证：确认新出口 IP 能否登录餐行健并取到报表。

设计原则（吸取 2026-12-09 回填压垮餐行健的教训）：
- 只做「登录 + 门店清单 + 单店单日报表」，总请求量极小（正常 < 20 次）；
- 进程级请求硬预算：超过 --max-requests 立即抛错停止，绝不多发一个请求；
- 强制保守限速（默认 0.5 秒/请求，远高于日常 0.15），失败熔断照常生效；
- 不写数据库、不回填、不并发、不启动调度器、不触发任何日报/微信发送。

用法：
    python scripts/verify_cloud_server.py --config config.ini
    python scripts/verify_cloud_server.py --probe-only          # 只测网络连通
    python scripts/verify_cloud_server.py --date 2026-12-09 --store-index 2
    POS_USERNAME=xxx POS_PASSWORD=yyy python scripts/verify_cloud_server.py

凭证优先从环境变量 POS_USERNAME / POS_PASSWORD 读取（不把真实 config.ini
上传到服务器）；也可用 --config 指向一份填好凭证的 ini。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


class BudgetExceeded(RuntimeError):
    """请求预算耗尽：立即中止，保护餐行健服务器。"""


def _install_request_budget(limit: int) -> dict:
    """给全局限速闸门装请求计数器，超过上限立即抛错。

    PzcateringCrawler 的主站会话和所有 AR 会话共用一个 RateLimiter，
    补丁打在 acquire() 上即可覆盖全部 HTTP 请求（含登录、渲染轮询、释放）。
    """
    from scraper import ratelimit as rl

    original = rl.RateLimiter.acquire
    state = {'count': 0, 'limit': limit}

    def counted(self):
        state['count'] += 1
        if state['count'] > limit:
            raise BudgetExceeded(
                f'请求预算已用完（{state["count"]} > {limit}），立即停止以保护餐行健服务器')
        return original(self)

    rl.RateLimiter.acquire = counted
    return state


def _probe_tcp(url: str, timeout: int = 8) -> str:
    """DNS 解析 + TCP 三次握手，不发任何应用层请求。"""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise RuntimeError(f'URL 无主机名：{url}')
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    started = time.monotonic()
    with socket.create_connection((host, port), timeout=timeout):
        pass
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return f'{host}:{port} TCP 可达（{elapsed_ms} ms）'


def _step(label: str, fn, results: list) -> bool:
    """执行一步并打印 PASS/FAIL，结果写入 results 供 JSON 输出。"""
    started = time.monotonic()
    print(f'[{label}] ', end='', flush=True)
    try:
        detail = fn()
        elapsed = time.monotonic() - started
        print(f'PASS  ({elapsed:.1f}s)')
        if detail:
            print(f'         {detail}')
        results.append({'step': label, 'ok': True, 'seconds': round(elapsed, 2),
                        'detail': str(detail) if detail else ''})
        return True
    except Exception as exc:
        elapsed = time.monotonic() - started
        print(f'FAIL  ({elapsed:.1f}s)')
        print(f'         {type(exc).__name__}: {exc}')
        results.append({'step': label, 'ok': False, 'seconds': round(elapsed, 2),
                        'error': f'{type(exc).__name__}: {exc}'})
        return False


def main() -> int:
    default_date = (date.today() - timedelta(days=1)).isoformat()
    parser = argparse.ArgumentParser(description='餐行健抓取链路云服务器验证')
    parser.add_argument('--config', default=str(ROOT / 'config.ini'),
                        help='配置文件路径（默认仓库根目录 config.ini）')
    parser.add_argument('--date', default=default_date,
                        help=f'验证抓取的营业日，默认昨天 {default_date}')
    parser.add_argument('--store-index', type=int, default=0,
                        help='验证第几家门店（0 起），默认 0')
    parser.add_argument('--request-interval', type=float, default=0.5,
                        help='强制最小请求间隔秒数（仅调高不调低），默认 0.5')
    parser.add_argument('--max-requests', type=int, default=40,
                        help='全程请求硬上限，超过立即停止，默认 40')
    parser.add_argument('--probe-only', action='store_true',
                        help='只测 DNS/TCP 连通性，不登录不抓报表')
    parser.add_argument('--json-out', default='',
                        help='把验证结果写入 JSON 文件（便于回传排查）')
    args = parser.parse_args()

    print('=' * 68)
    print('十尾鲜 BI · 云服务器抓取链路验证')
    print(f'时间：{date.today().isoformat()}  请求硬上限：{args.max_requests}  '
          f'最小间隔：{args.request_interval}s')
    print('=' * 68)

    results: list[dict] = []
    cfg = None

    # 1. 环境检查
    def check_env():
        # 相关模块均有 from __future__ import annotations，3.9 可正常解析 str | Path
        if sys.version_info < (3, 9):
            raise RuntimeError(f'Python 需 >= 3.9，当前 {sys.version.split()[0]}')
        import requests
        return f'Python {sys.version.split()[0]}，requests {requests.__version__}'

    if not _step('1/6 运行环境', check_env, results):
        return _finish(results, args)

    # 2. 配置检查
    def load_cfg():
        nonlocal cfg
        from scraper.config_loader import load_config
        cfg = load_config(args.config)
        if cfg.site.mode != 'pzcatering':
            raise RuntimeError(f'抓取模式为 {cfg.site.mode}，需设为 pzcatering')
        user = os.environ.get('POS_USERNAME') or cfg.site.login.username
        pwd = os.environ.get('POS_PASSWORD') or cfg.site.login.password
        if not user or not pwd or '你的' in user or '你的' in pwd:
            raise RuntimeError('账号密码未配置：请用环境变量 POS_USERNAME/POS_PASSWORD，'
                               '或在 config.ini 的 [login] 中填写')
        masked = user[:2] + '***' if len(user) > 2 else '***'
        return f'模式 {cfg.site.mode}，账号 {masked}，主站 {urlparse(cfg.site.base_url).netloc}'

    if not _step('2/6 配置读取', load_cfg, results):
        return _finish(results, args)

    # 3. 网络连通（DNS + TCP，不发应用层请求）
    def probe_network():
        a = _probe_tcp(cfg.site.base_url)
        b = _probe_tcp(cfg.site.ar_url)
        return f'主站 {a}；AR {b}'

    if not _step('3/6 网络连通', probe_network, results):
        return _finish(results, args)

    if args.probe_only:
        print('\n--probe-only：已完成网络探测，未登录、未抓报表。')
        return _finish(results, args)

    # 装请求预算 + 强制保守限速
    budget = _install_request_budget(args.max_requests)
    cfg.site.request_interval = max(cfg.site.request_interval, args.request_interval)
    cfg.site.retry = min(cfg.site.retry, 2)  # 验证脚本不重试过多

    from scraper.crawler import PzcateringCrawler
    crawler = PzcateringCrawler(cfg.site, workers=1)  # 传 SiteConfig；单线程杜绝并发压力

    state: dict = {}

    # 4. 登录
    def do_login():
        crawler.login()
        return f'登录成功，账号 {cfg.site.login.username}'

    if not _step('4/6 餐行健登录', do_login, results):
        return _finish(results, args, budget)

    # 5. 门店清单
    def do_stores():
        stores = crawler.fetch_stores(force=True)
        if not stores:
            raise RuntimeError('门店清单为空（可能品牌前缀过滤把所有门店剔除）')
        state['stores'] = stores
        sample = '、'.join(s.store_name for s in stores[:3])
        return f'共 {len(stores)} 家；示例：{sample}'

    if not _step('5/6 门店清单', do_stores, results):
        return _finish(results, args, budget)

    # 6. 单店单日报表（全程唯一的报表渲染，请求量可控）
    def do_one_store():
        stores = state['stores']
        if args.store_index >= len(stores):
            raise RuntimeError(f'--store-index {args.store_index} 越界，共 {len(stores)} 家')
        store = stores[args.store_index]
        row = crawler.fetch_store_day(store, args.date)
        if row is None:
            return (f'{store.store_name} {args.date} 无营业数据（报表链路可达，'
                    '当日确实无数据或报表无数据源）')
        return (f'{store.store_name} {args.date} 实收 ¥{row.revenue:,.2f}，'
                f'订单 {row.orders}，客流 {row.guests}')

    if not _step('6/6 单店单日报表', do_one_store, results):
        return _finish(results, args, budget)

    return _finish(results, args, budget)


def _finish(results: list, args, budget: dict | None = None) -> int:
    ok = all(r['ok'] for r in results)
    print('\n' + '-' * 68)
    if ok:
        print('结论：PASS —— 该云服务器出口 IP 可正常登录并抓取餐行健报表。')
    else:
        failed = [r['step'] for r in results if not r['ok']]
        print(f'结论：FAIL —— 失败步骤：{"、".join(failed)}')
        print('提示：网络连通 FAIL 多为云服务器安全组/餐行健 IP 白名单限制；'
              '登录 FAIL 检查账号密码；报表 FAIL 检查 --date 是否为有效营业日。')
    if budget is not None:
        print(f'请求用量：{budget["count"]} / {budget["limit"]}（硬上限保护已生效）')
    print('-' * 68)

    if args.json_out:
        payload = {
            'all_ok': ok,
            'date': args.date,
            'results': results,
            'requests': budget['count'] if budget else 0,
            'request_limit': args.max_requests,
        }
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'结果已写入：{args.json_out}')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
