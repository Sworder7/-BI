# -*- coding: utf-8 -*-
'''人工补抓最近 N 天会员充值并写回营业记录（独立命令行工具）。

2026-11-20 起主抓取流程不再通过子进程调用本脚本：充值抓取已收回
pipeline 主流程，与营业额同批抓取、同批入库、同批快照（此前子进程
方案存在时序缺陷——apply_recharge 只能更新已存在记录、且会被随后的
upsert_revenue 用默认 0 覆盖，导致充值反复丢失）。

本脚本保留用于人工补齐历史区间的充值口径：
    python scripts/fetch_recharge.py --days 30
也可通过主入口：python src/run.py --recharge 30
'''
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from app_paths import app_root  # noqa: E402
from scraper.config_loader import load_config  # noqa: E402
from scraper.logging_setup import setup_logging  # noqa: E402
from scraper.pipeline import run_recharge_backfill  # noqa: E402
from server.database import Database  # noqa: E402

BASE = app_root()
LOCK_FILE = BASE / 'logs' / 'fetch_recharge.lock'


def _acquire_lock() -> int | None:
    '''单实例锁：返回 0=获得锁；返回已运行实例的 PID=拿锁失败。

    背景：主服务每个抓取周期都会拉起本脚本，若上一实例仍在慢渲染，
    多个实例会同时争抢 AR 服务，互相拖慢并加剧排队超时。'''
    import msvcrt
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_FILE, 'a+')
    try:
        fh.seek(0)
        old = fh.read().strip()
        if old.isdigit():
            # 检查持锁进程是否还活着（Windows：tasklist 无该 PID 说明已消亡）
            try:
                out = os.popen(f'tasklist /FI "PID eq {old}" /NH').read()
                if old in out:
                    fh.close()
                    return int(old)
            except Exception:
                pass
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        # 持有句柄直到进程退出，锁随进程释放
        globals()['_LOCK_FH'] = fh
        return 0
    except (OSError, PermissionError):
        fh.close()
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description='会员充值独立抓取')
    parser.add_argument('--days', type=int, default=2, help='补抓最近 N 天')
    parser.add_argument('--config', default=str(BASE / 'config.ini'))
    parser.add_argument('--force', action='store_true',
                        help='跳过单实例锁（人工排查时使用）')
    args = parser.parse_args()

    setup_logging(BASE / 'logs')
    log = logging.getLogger('store_monitor.recharge_sub')

    if not args.force:
        holder = _acquire_lock()
        if holder:
            log.info('已有充值子进程在运行（PID %s），本轮跳过', holder)
            return 0
        if holder is None:
            log.warning('单实例锁被占用但持锁进程异常，强制继续')

    try:
        cfg = load_config(args.config)
    except Exception as exc:
        log.error('充值子进程配置读取失败：%s', exc)
        return 1

    db = Database(BASE / 'data' / 'monitor.db')
    try:
        result = run_recharge_backfill(cfg, db, max(1, args.days))
    except Exception as exc:
        log.error('充值子进程异常：%s', exc)
        return 1

    failures = result.get('failures') or []
    log.info('充值子进程完成：%s', result.get('message'))
    return 0 if not failures else 1


if __name__ == '__main__':
    sys.exit(main())
