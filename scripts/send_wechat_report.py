# -*- coding: utf-8 -*-
'''独立脚本：把日报图片自动发送到指定微信群。

用法（在本机微信已登录的前提下运行）：
    python scripts/send_wechat_report.py                       # 发送日报目录里最新一张
    python scripts/send_wechat_report.py --group 测试群        # 覆盖配置里的群名
    python scripts/send_wechat_report.py --file 某图片.png     # 发送指定图片

群名/保存目录优先读 config.ini 的 [report] 段（wechat_group / save_dir），
也可用命令行参数覆盖。结果通过退出码区分：0 成功，1 失败。
所有过程写入 logs/report_send.log。
'''
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))

from app_paths import app_root  # noqa: E402
from scraper.config_loader import load_config  # noqa: E402
from server.daily_report import generate_daily_report, report_dir  # noqa: E402
from server.wechat_sender import send_file_to_chat  # noqa: E402

BASE = app_root()
LOG_PATH = BASE / 'logs' / 'report_send.log'


def setup_log() -> logging.Logger:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('report_send')
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.FileHandler(LOG_PATH, encoding='utf-8')
        handler.setFormatter(logging.Formatter(
            '%(asctime)s | %(levelname)s | %(message)s'))
        logger.addHandler(handler)
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter('%(levelname)s %(message)s'))
        logger.addHandler(stream)
    # wechat_sender 用 get_logger('wechat') → store_monitor.wechat；独立子进程
    # 未初始化 store_monitor 的 handler，其详细 INFO 会全部丢弃（12:31 失败时
    # 日志里只剩两行，无法定位）。把同一个文件 handler 挂到该命名空间。
    root = logging.getLogger('store_monitor')
    root.setLevel(logging.INFO)
    if not any(getattr(h, '_bi_report_send', False) for h in root.handlers):
        fh = logging.FileHandler(LOG_PATH, encoding='utf-8')
        fh.setFormatter(logging.Formatter(
            '%(asctime)s | %(levelname)s | %(message)s'))
        fh._bi_report_send = True
        root.addHandler(fh)
    return logger


def latest_image(directory: Path) -> Path | None:
    pngs = sorted(directory.glob('门店快报_*.png'), reverse=True)
    return pngs[0] if pngs else None


def main() -> int:
    parser = argparse.ArgumentParser(description='日报图片微信发送')
    parser.add_argument('--group', help='微信群名称（默认读 [report] wechat_group）')
    parser.add_argument('--file', help='要发送的图片路径（默认取日报目录最新一张）')
    parser.add_argument('--generate', action='store_true',
                        help='发送前先重新生成一份日报')
    parser.add_argument('--config', default=str(BASE / 'config.ini'))
    args = parser.parse_args()

    log = setup_log()
    try:
        cfg = load_config(args.config)
    except Exception as exc:
        log.error('配置读取失败：%s', exc)
        print(f'配置读取失败：{exc}', file=sys.stderr)
        return 1

    group = (args.group or cfg.report.wechat_group or '').strip()
    if not group:
        log.error('未指定微信群：命令行 --group 或配置 [report] wechat_group 均为空')
        return 1

    save_dir = report_dir(cfg.report.save_dir)
    if args.generate:
        from server.database import Database
        log.info('重新生成日报…')
        generate_daily_report(Database(BASE / 'data' / 'monitor.db'),
                              cfg.report.save_dir,
                              period_days=cfg.display.period_days)
    image = Path(args.file) if args.file else latest_image(save_dir)
    if not image or not image.exists():
        log.error('日报目录 %s 中没有找到图片（门店快报_*.png），'
                  '可先用仪表板「生成日报」按钮或 --file 指定', save_dir)
        return 1

    log.info('开始发送：%s → 微信群「%s」', image.name, group)
    result = send_file_to_chat(group, str(image))
    if result['ok']:
        log.info('%s', result['message'])
        return 0
    log.error('发送失败：%s', result['message'])
    return 1


if __name__ == '__main__':
    sys.exit(main())
