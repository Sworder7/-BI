"""设备权限白名单：默认拒绝，仅管理员在后台授权的设备可登录看板。

- 内置管理员设备（ADMIN_IPS）永远允许，且不可被禁用/删除，防止把自己锁在外面；
- 其他设备必须在 device_acl 表中启用后才允许访问 /api/*；
- device_seen 记录未授权设备的访问尝试，便于管理员在后台发现并一键授权。
"""
from __future__ import annotations

import ipaddress
import sqlite3
from datetime import datetime
from pathlib import Path

# 管理员设备：本机（用户指定）与本机回环
ADMIN_IPS = ('192.168.1.45', '127.0.0.1')

_SCHEMA = """
CREATE TABLE IF NOT EXISTS device_acl (
    ip         TEXT PRIMARY KEY,
    note       TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL DEFAULT 'viewer',
    enabled    INTEGER NOT NULL DEFAULT 1,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen  TEXT
);
CREATE TABLE IF NOT EXISTS device_seen (
    ip        TEXT PRIMARY KEY,
    hits      INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL
);
"""


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _conn(db_path):
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    return conn


class DeviceAcl:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    def ensure_schema(self):
        conn = _conn(self.db_path)
        try:
            conn.executescript(_SCHEMA)
            now = _now()
            for ip in ADMIN_IPS:
                conn.execute(
                    '''INSERT OR IGNORE INTO device_acl
                       (ip, note, role, enabled, is_builtin, created_at, updated_at)
                       VALUES (?, ?, 'admin', 1, 1, ?, ?)''',
                    (ip, '管理员设备（内置）', now, now))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def is_admin_ip(ip):
        return (ip or '').strip() in ADMIN_IPS

    def get(self, ip):
        conn = _conn(self.db_path)
        try:
            row = conn.execute('SELECT * FROM device_acl WHERE ip = ?',
                               ((ip or '').strip(),)).fetchone()
        finally:
            conn.close()
        return self._public(row) if row else None

    @staticmethod
    def _public(row):
        return {
            'ip': row['ip'],
            'note': row['note'],
            'role': row['role'],
            'enabled': bool(row['enabled']),
            'is_builtin': bool(row['is_builtin']),
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'last_seen': row['last_seen'],
        }

    def is_allowed(self, ip):
        ip = (ip or '').strip()
        if not ip or self.is_admin_ip(ip):
            return bool(ip)
        acl = self.get(ip)
        return bool(acl and acl['enabled'])

    def list_all(self):
        conn = _conn(self.db_path)
        try:
            rows = conn.execute(
                'SELECT * FROM device_acl ORDER BY is_builtin DESC, ip').fetchall()
        finally:
            conn.close()
        return [self._public(r) for r in rows]

    def list_unknown(self, limit=50):
        """近期尝试访问但尚未授权的设备。"""
        conn = _conn(self.db_path)
        try:
            rows = conn.execute(
                '''SELECT s.* FROM device_seen s
                   LEFT JOIN device_acl a ON a.ip = s.ip
                   WHERE a.ip IS NULL
                   ORDER BY s.last_seen DESC LIMIT ?''', (limit,)).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def touch(self, ip, allowed):
        ip = (ip or '').strip()
        if not ip:
            return
        now = _now()
        conn = _conn(self.db_path)
        try:
            if allowed:
                conn.execute('UPDATE device_acl SET last_seen = ? WHERE ip = ?',
                             (now, ip))
            else:
                conn.execute(
                    '''INSERT INTO device_seen (ip, hits, first_seen, last_seen)
                       VALUES (?, 1, ?, ?)
                       ON CONFLICT(ip) DO UPDATE SET
                         hits = hits + 1, last_seen = excluded.last_seen''',
                    (ip, now, now))
            conn.commit()
        finally:
            conn.close()

    def upsert(self, ip, note=None, role=None, enabled=True):
        ip = (ip or '').strip()
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            raise ValueError('请输入合法的 IPv4/IPv6 地址，不允许通配符')
        existing = self.get(ip)
        role = (role or (existing['role'] if existing else 'viewer')).strip()
        if note is None:
            note = existing['note'] if existing else ''
        if role not in ('viewer', 'admin'):
            raise ValueError('角色只能是 viewer（只读）或 admin（管理员）')
        builtin = self.is_admin_ip(ip)
        if builtin:
            role, enabled = 'admin', True
        now = _now()
        conn = _conn(self.db_path)
        try:
            conn.execute(
                '''INSERT INTO device_acl
                   (ip, note, role, enabled, is_builtin, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(ip) DO UPDATE SET
                     note = excluded.note, role = excluded.role,
                     enabled = excluded.enabled, updated_at = excluded.updated_at''',
                (ip, (note or '').strip(), role, 1 if enabled else 0,
                 1 if builtin else 0, now, now))
            conn.commit()
        finally:
            conn.close()
        return self.get(ip)

    def delete(self, ip):
        ip = (ip or '').strip()
        if self.is_admin_ip(ip):
            raise ValueError('内置管理员设备不可删除')
        conn = _conn(self.db_path)
        try:
            conn.execute('DELETE FROM device_acl WHERE ip = ?', (ip,))
            conn.commit()
        finally:
            conn.close()
        return True
