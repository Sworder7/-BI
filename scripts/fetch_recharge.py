# -*- coding: utf-8 -*-
'''独立子进程：抓取最近 N 天会员充值并写回营业记录。

为什么独立进程：实测同一进程内先批量抓取营业额报表后，再调充值大表
渲染会长时间排队超时（AR 服务端对进程/会话有状态耦合）；而全新进程
调用充值报表始终秒级完成。因此主抓取流程通过 subprocess 调用本脚本。

用法：
    python scripts/fetch_recharge.py --days 2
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
