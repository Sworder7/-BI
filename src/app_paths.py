# Source Generated with Decompyle++
# File: app_paths.pyc (Python 3.12)

'''运行目录解析：源码运行与 PyInstaller 打包后的可执行文件共用同一套路径规则。

- app_root()      可写目录。源码运行时是项目根目录；打包后是 exe 所在目录，
                  配置文件、数据库、日志都落在这里，升级换包不会丢数据。
- resource_dir()  只读资源目录。打包后指向 PyInstaller 的解包目录，源码运行时同上。
- web_dir()       前端资源目录，优先取可写目录下的 web/（便于现场改页面），
                  没有则回退到打包内置的那份。
'''
from __future__ import annotations
import sys
from pathlib import Path


def app_root() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resource_dir() -> Path:
    base = getattr(sys, '_MEIPASS', None)
    if base:
        return Path(base)
    return app_root()


def web_dir() -> Path:
    local = app_root() / 'web'
    if local.is_dir():
        return local
    return resource_dir() / 'web'


def ensure_runtime_dirs() -> None:
    '''首次启动时补齐可写目录，并把内置配置模板复制到 exe 同级。'''
    root = app_root()
    for name in ('data', 'logs'):
        (root / name).mkdir(parents=True, exist_ok=True)
    cfg = root / 'config.ini'
    if not cfg.exists():
        template = resource_dir() / 'config.ini'
        if template.exists():
            if template.resolve() != cfg.resolve():
                cfg.write_bytes(template.read_bytes())
