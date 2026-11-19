# Source Generated with Decompyle++
# File: scraper/logging_setup.pyc (Python 3.12)

'''日志配置：控制台 + 滚动文件双通道。'''
from __future__ import annotations
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
_ROOT = 'store_monitor'
_FORMAT = '%(asctime)s | %(levelname)-7s | %(name)s | %(message)s'
_DATEFMT = '%Y-%m-%d %H:%M:%S'

def setup_logging(log_dir = None):
    '''初始化根日志器，返回 store_monitor 日志器。'''
    log_dir = Path(log_dir)
    log_dir.mkdir(parents = True, exist_ok = True)
    logger = logging.getLogger(_ROOT)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter(_FORMAT, _DATEFMT)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)
    file_handler = RotatingFileHandler(log_dir / 'app.log', maxBytes = 5242880, backupCount = 3, encoding = 'utf-8')
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # 页面访问日志（werkzeug）也写入 app.log：让实时日志窗口平时也能
    # 看到连接信息滚动（谁在访问、哪些接口被调用、响应码）
    werkzeug = logging.getLogger('werkzeug')
    werkzeug.setLevel(logging.INFO)
    werkzeug.addHandler(file_handler)

    return logger


def get_logger(name = None):
    '''获取子日志器，未显式初始化时由根日志器兜底。'''
    return logging.getLogger(f'''{_ROOT}.{name}''')

