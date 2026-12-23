"""账号体系：注册、登录、口令哈希与会话校验。

口令用 PBKDF2-HMAC-SHA256 加盐存储，数据库里不出现明文；
会话由 Flask 的签名 Cookie 承载，密钥持久化在 data/session.key，
重启服务不会把已登录用户踢下线。

角色：
- admin   首个注册的账号，可触发/关闭抓取、关闭服务、查看账号列表
- viewer  普通查看账号，只能看数据

> 本文件由 PyInstaller exe 反编译恢复，并对照运行中服务校准。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

PBKDF2_ROUNDS = 120000
MIN_PASSWORD = 6
MAX_PASSWORD = 128
MIN_USERNAME = 2
MAX_USERNAME = 32

_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT NOT NULL DEFAULT '',
    pwd_salt      TEXT NOT NULL,
    pwd_hash      TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'viewer',
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login_at TEXT
);
"""


class AuthError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _hash(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'),
                               bytes.fromhex(salt), PBKDF2_ROUNDS).hex()


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _conn(db_path):
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    return conn


def _public(row):
    return {
        'id': row['id'],
        'username': row['username'],
        'display_name': row['display_name'],
        'role': row['role'],
        'active': bool(row['active']),
        'created_at': row['created_at'],
        'last_login_at': row['last_login_at'],
    }


class UserStore:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    def ensure_schema(self):
        conn = _conn(self.db_path)
        try:
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    def count(self):
        conn = _conn(self.db_path)
        try:
            return int(conn.execute('SELECT COUNT(*) FROM app_users').fetchone()[0])
        finally:
            conn.close()

    def get(self, user_id):
        conn = _conn(self.db_path)
        try:
            row = conn.execute('SELECT * FROM app_users WHERE id = ?', (user_id,)).fetchone()
        finally:
            conn.close()
        return _public(row) if row else None

    def list_users(self):
        conn = _conn(self.db_path)
        try:
            rows = conn.execute('SELECT * FROM app_users ORDER BY id').fetchall()
        finally:
            conn.close()
        return [_public(r) for r in rows]

    def create(self, username, password, display_name='', role=None):
        username = (username or '').strip()
        display_name = (display_name or '').strip() or username
        if not (MIN_USERNAME <= len(username) <= MAX_USERNAME):
            raise AuthError('BAD_USERNAME',
                            f'账号长度需在 {MIN_USERNAME}-{MAX_USERNAME} 位之间')
        if any(c.isspace() for c in username):
            raise AuthError('BAD_USERNAME', '账号不能包含空格')
        if not (MIN_PASSWORD <= len(password or '') <= MAX_PASSWORD):
            raise AuthError('BAD_PASSWORD',
                            f'密码长度需在 {MIN_PASSWORD}-{MAX_PASSWORD} 位之间')
        salt = secrets.token_hex(16)
        if role is None:
            role = 'admin' if self.count() == 0 else 'viewer'
        conn = _conn(self.db_path)
        try:
            cur = conn.execute(
                'INSERT INTO app_users (username, display_name, pwd_salt, pwd_hash,'
                ' role, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                (username, display_name, salt, _hash(password, salt), role, _now()))
            uid = int(cur.lastrowid)
            conn.commit()
        except sqlite3.IntegrityError:
            raise AuthError('USERNAME_TAKEN', '该账号已被注册')
        finally:
            conn.close()
        return self.get(uid) or {}

    def get_by_username(self, username):
        conn = _conn(self.db_path)
        try:
            row = conn.execute('SELECT * FROM app_users WHERE username = ?',
                               ((username or '').strip(),)).fetchone()
        finally:
            conn.close()
        return _public(row) if row else None

    def verify(self, username, password):
        username = (username or '').strip()
        conn = _conn(self.db_path)
        try:
            row = conn.execute('SELECT * FROM app_users WHERE username = ?',
                               (username,)).fetchone()
        finally:
            conn.close()
        if row:
            salt = row['pwd_salt']
        else:
            salt = secrets.token_hex(16)
        digest = _hash(password or '', salt)
        if not row or not hmac.compare_digest(digest, row['pwd_hash']):
            raise AuthError('BAD_CREDENTIAL', '账号或密码不正确')
        if not row['active']:
            raise AuthError('DISABLED', '该账号已被停用，请联系管理员')
        conn = _conn(self.db_path)
        try:
            conn.execute('UPDATE app_users SET last_login_at = ? WHERE id = ?',
                         (_now(), row['id']))
            conn.commit()
        finally:
            conn.close()
        return _public(row)

    def set_password(self, user_id, password):
        if not (MIN_PASSWORD <= len(password or '') <= MAX_PASSWORD):
            raise AuthError('BAD_PASSWORD',
                            f'密码长度需在 {MIN_PASSWORD}-{MAX_PASSWORD} 位之间')
        salt = secrets.token_hex(16)
        conn = _conn(self.db_path)
        try:
            conn.execute('UPDATE app_users SET pwd_salt = ?, pwd_hash = ? WHERE id = ?',
                         (salt, _hash(password, salt), user_id))
            conn.commit()
        finally:
            conn.close()

    def set_active(self, user_id, active):
        conn = _conn(self.db_path)
        try:
            conn.execute('UPDATE app_users SET active = ? WHERE id = ?',
                         (1 if active else 0, user_id))
            conn.commit()
        finally:
            conn.close()

    def set_role(self, user_id, role):
        if role not in ('viewer', 'admin'):
            raise AuthError('BAD_ROLE', '角色只能是 viewer 或 admin')
        conn = _conn(self.db_path)
        try:
            conn.execute('UPDATE app_users SET role = ? WHERE id = ?',
                         (role, user_id))
            conn.commit()
        finally:
            conn.close()


def load_or_create_secret(path):
    """会话签名密钥：首次生成后落盘，重启后旧 Cookie 依然有效。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        data = path.read_text(encoding='utf-8').strip()
        if data:
            return data
    value = os.urandom(32).hex()
    path.write_text(value, encoding='utf-8')
    return value
