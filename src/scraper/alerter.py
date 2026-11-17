"""告警通道：落库去重、日志记录、可选 Webhook 推送。

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

import requests

from scraper.logging_setup import get_logger
from server.database import Database

log = get_logger('alert')


def emit_alert(db: Database, level: str, rule: str, store_id: str | None,
               store_name: str, message: str, biz_date: str | None = None,
               value: float | None = None, webhook_url: str = '') -> bool:
    """写入一条告警；同店同规则同日自动去重，返回是否为新告警。"""
    if not db.insert_alert(level, rule, store_id, store_name, message,
                           biz_date, value):
        return False
    text = f'[{level}] {message}'
    if level == 'critical':
        log.critical(text)
    else:
        log.warning(text)
    if webhook_url:
        _push_webhook(webhook_url, level, message)
    return True


def _push_webhook(url: str, level: str, message: str) -> None:
    """推送到企业微信/钉钉群机器人（markdown 格式）。"""
    label = '严重告警' if level == 'critical' else '预警'
    content = f'**门店营业额监控 · {label}**\n> {message}'
    try:
        requests.post(url, json={'msgtype': 'markdown',
                                 'markdown': {'content': content}},
                      timeout=10)
    except Exception as exc:
        log.error('Webhook 推送失败：%s', exc)
