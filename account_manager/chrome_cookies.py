"""读写 Linux 上 Google Chrome 资料里的 Claude sessionKey Cookie。

原生 Chrome 接管不打开任何调试端口，因此不能通过 CDP 读写 Cookie。Chrome 把
Cookie 存在 ``<profile>/<profile directory>/Cookies`` 这个 SQLite 数据库里；在
Linux 上用 ``--password-store=basic`` 启动时，值用 Chromium 固定的 key（由
``peanuts`` 派生）做 AES-128-CBC 加密，前缀为 ``v10``，明文前面带
``sha256(host_key)``。这里只处理这一种格式，不尝试系统 keyring。
"""
from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

CLAUDE_HOSTS = ("claude.ai", ".claude.ai")
# Chromium 的 Cookie 时间从 1601-01-01 起按微秒计数。
CHROME_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000
COOKIE_LIFETIME_S = 365 * 24 * 3600
_DERIVED_KEY = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16)
_IV = b" " * 16


class CookieStoreError(RuntimeError):
    """Cookie 数据库不存在、损坏，或当前平台不支持读取。"""


def cookie_db_path(profile_dir, profile_directory: str | None = "Default") -> Path:
    directory = profile_directory or "Default"
    return Path(profile_dir) / directory / "Cookies"


def _connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    encoded = quote(str(path))
    uri = f"file:{encoded}?mode=ro" if readonly else f"file:{encoded}"
    return sqlite3.connect(uri, uri=True, timeout=2.0)


def cookie_db_ready(profile_dir, profile_directory: str | None = "Default") -> bool:
    """Cookie 数据库已存在且带 cookies 表（Chrome 首次启动后才创建）。"""
    path = cookie_db_path(profile_dir, profile_directory)
    if not path.is_file():
        return False
    try:
        conn = _connect(path, readonly=True)
        try:
            conn.execute("SELECT 1 FROM cookies LIMIT 1").fetchall()
            return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _openssl(data: bytes, *, decrypt: bool) -> bytes:
    mode = "-d" if decrypt else "-e"
    try:
        proc = subprocess.run(
            ["openssl", "enc", mode, "-aes-128-cbc", "-K", _DERIVED_KEY.hex(),
             "-iv", _IV.hex(), "-nopad"],
            input=data, capture_output=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CookieStoreError(f"调用 openssl 失败：{exc}") from exc
    if proc.returncode != 0:
        raise CookieStoreError("Cookie 加解密失败")
    return proc.stdout


def _decode(host_key: str, plaintext_value: str, encrypted: bytes) -> str:
    if plaintext_value:
        return plaintext_value
    blob = bytes(encrypted or b"")
    if not blob:
        return ""
    if not blob.startswith(b"v10"):
        raise CookieStoreError("Cookie 不是 --password-store=basic 的 v10 格式")
    raw = _openssl(blob[3:], decrypt=True)
    if not raw:
        return ""
    padding = raw[-1]
    if padding < 1 or padding > 16 or raw[-padding:] != bytes([padding]) * padding:
        raise CookieStoreError("Cookie 密文 padding 无效")
    data = raw[:-padding]
    prefix = hashlib.sha256(host_key.encode("utf-8")).digest()
    if data.startswith(prefix):
        data = data[len(prefix):]
    return data.decode("utf-8", "replace")


def _encode(host_key: str, value: str) -> bytes:
    data = hashlib.sha256(host_key.encode("utf-8")).digest() + value.encode("utf-8")
    padding = 16 - (len(data) % 16)
    data += bytes([padding]) * padding
    return b"v10" + _openssl(data, decrypt=False)


def read_session_key(profile_dir, profile_directory: str | None = "Default") -> str:
    """读取会随 https://claude.ai/ 发送的 Claude sessionKey；没有时返回空串。"""
    path = cookie_db_path(profile_dir, profile_directory)
    if not path.is_file():
        return ""
    try:
        conn = _connect(path, readonly=True)
        try:
            rows = conn.execute(
                "SELECT host_key, name, path, value, encrypted_value, expires_utc "
                "FROM cookies WHERE lower(name) IN ('sessionkey', 'session_key') "
                "AND host_key IN ('claude.ai', '.claude.ai')",
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise CookieStoreError(f"读取 Cookie 数据库失败：{exc}") from exc
    now_us = int(time.time() * 1_000_000) + CHROME_EPOCH_OFFSET_US
    fallback = ""
    for host_key, name, cpath, plain, encrypted, expires_utc in rows:
        if cpath != "/":
            continue
        if expires_utc and expires_utc < now_us:
            continue
        try:
            value = _decode(host_key, plain or "", encrypted or b"").strip()
        except CookieStoreError:
            continue
        if not value:
            continue
        if name == "sessionKey":
            return value
        fallback = fallback or value
    return fallback


def _chrome_columns(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row[1]: row for row in conn.execute("PRAGMA table_info(cookies)").fetchall()}


def _insert_session_cookie(conn: sqlite3.Connection, session_key: str, now_us: int) -> None:
    columns = _chrome_columns(conn)
    expires = now_us + COOKIE_LIFETIME_S * 1_000_000
    values = {
        "creation_utc": now_us,
        "host_key": ".claude.ai",
        "top_frame_site_key": "",
        "name": "sessionKey",
        "value": "",
        "encrypted_value": _encode(".claude.ai", session_key),
        "path": "/",
        "expires_utc": expires,
        "is_secure": 1,
        "is_httponly": 1,
        "last_access_utc": now_us,
        "has_expires": 1,
        "is_persistent": 1,
        "priority": 1,
        "samesite": -1,
        "source_scheme": 2,
        "source_port": 443,
        "last_update_utc": now_us,
        "source_type": 2,
        "has_cross_site_ancestor": 1,
    }
    for name, info in columns.items():
        if name in values:
            continue
        # 兼容未来的新列：NOT NULL 且无默认值的列必须有值。
        if info[3] and info[4] is None:
            kind = (info[2] or "").lower()
            values[name] = "" if ("char" in kind or "text" in kind or "blob" in kind) else 0
    present = [name for name in values if name in columns]
    placeholders = ",".join("?" for _ in present)
    conn.execute(
        f"INSERT OR REPLACE INTO cookies ({','.join(present)}) VALUES ({placeholders})",
        [values[name] for name in present],
    )


def sync_session_key(profile_dir, profile_directory: str | None, session_key: str) -> None:
    """把磁盘 profile 里的 sessionKey 与账号保存的 sk 对齐。

    冲突的 Claude sessionKey 会删除；已有根路径一致的 Cookie 保持原样（保留其
    有效期等属性）；否则补入一条 ``.claude.ai`` 根路径 Cookie。
    """
    if not session_key:
        return
    path = cookie_db_path(profile_dir, profile_directory)
    if not cookie_db_ready(profile_dir, profile_directory):
        raise CookieStoreError("Chrome Cookie 数据库尚未创建")
    try:
        conn = _connect(path, readonly=False)
    except sqlite3.Error as exc:
        raise CookieStoreError(f"打开 Cookie 数据库失败：{exc}") from exc
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT rowid, host_key, path, value, encrypted_value FROM cookies "
            "WHERE name='sessionKey' AND host_key IN ('claude.ai', '.claude.ai')",
        ).fetchall()
        root_match = False
        for rowid, host_key, cpath, plain, encrypted in rows:
            try:
                value = _decode(host_key, plain or "", encrypted or b"").strip()
            except CookieStoreError:
                value = ""
            if value == session_key:
                if cpath == "/":
                    root_match = True
                continue
            conn.execute("DELETE FROM cookies WHERE rowid=?", (rowid,))
        if not root_match:
            now_us = int(time.time() * 1_000_000) + CHROME_EPOCH_OFFSET_US
            _insert_session_cookie(conn, session_key, now_us)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
