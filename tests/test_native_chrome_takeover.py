"""原生 Chrome 接管：启动参数、Cookie 数据库读写与派发。"""
from __future__ import annotations

import os
import select
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from account_manager import chrome_cookies
from server import takeover_browser
from server.account_identity import PROFILE_DISCARD_MARKER
from server.takeover import xvfb_argv
from server.takeover_display import initialize_display

COOKIES_SCHEMA = """
CREATE TABLE cookies(
  creation_utc INTEGER NOT NULL, host_key TEXT NOT NULL, top_frame_site_key TEXT NOT NULL,
  name TEXT NOT NULL, value TEXT NOT NULL, encrypted_value BLOB NOT NULL, path TEXT NOT NULL,
  expires_utc INTEGER NOT NULL, is_secure INTEGER NOT NULL, is_httponly INTEGER NOT NULL,
  last_access_utc INTEGER NOT NULL, has_expires INTEGER NOT NULL, is_persistent INTEGER NOT NULL,
  priority INTEGER NOT NULL, samesite INTEGER NOT NULL, source_scheme INTEGER NOT NULL,
  source_port INTEGER NOT NULL, last_update_utc INTEGER NOT NULL, source_type INTEGER NOT NULL,
  has_cross_site_ancestor INTEGER NOT NULL
)
"""


def make_cookie_db(profile_dir: Path, directory: str = "Default") -> Path:
    path = profile_dir / directory / "Cookies"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(COOKIES_SCHEMA)
    conn.execute("CREATE TABLE meta(key TEXT NOT NULL PRIMARY KEY, value TEXT NOT NULL)")
    conn.executemany("INSERT INTO meta VALUES(?,?)", [("version", "24"), ("last_compatible_version", "24")])
    conn.commit()
    conn.close()
    return path


def insert_raw_cookie(path: Path, *, host_key: str, name: str, value: str, path_value: str = "/",
                      encrypted_at: bool = True, expires_utc: int = 0) -> None:
    now_us = int(time.time() * 1_000_000) + chrome_cookies.CHROME_EPOCH_OFFSET_US
    encrypted = chrome_cookies._encode(host_key, value) if encrypted_at else b""
    plain = "" if encrypted_at else value
    cols = ["creation_utc", "host_key", "top_frame_site_key", "name", "value", "encrypted_value",
            "path", "expires_utc", "is_secure", "is_httponly", "last_access_utc", "has_expires",
            "is_persistent", "priority", "samesite", "source_scheme", "source_port",
            "last_update_utc", "source_type", "has_cross_site_ancestor"]
    values = [now_us, host_key, "", name, plain, encrypted, path_value, expires_utc,
              1, 1, now_us, 1, 1, 1, -1, 2, 443, now_us, 2, 1]
    conn = sqlite3.connect(path)
    conn.execute(f"INSERT INTO cookies ({','.join(cols)}) VALUES ({','.join(['?'] * len(cols))})", values)
    conn.commit()
    conn.close()


@pytest.fixture
def desktop():
    if not shutil.which("Xvfb"):
        pytest.skip("需要 Xvfb")
    argv = xvfb_argv(":0")
    proc = subprocess.Popen([argv[0], "-displayfd", "1", *argv[2:]],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert select.select([proc.stdout], [], [], 10)[0], "Xvfb 未启动"
        number = proc.stdout.readline().decode().strip()
        assert number.isdigit()
        display = f":{number}"
        initialize_display(display)
        yield display
    finally:
        proc.terminate()
        proc.wait(timeout=5)


class FakeNativeSession:
    def __init__(self):
        self.closed = False
        self.running = True

    def close(self):
        self.closed = True
        self.running = False


def test_native_chrome_enabled_platform_and_env(monkeypatch):
    monkeypatch.delenv(takeover_browser.NATIVE_CHROME_ENV, raising=False)
    assert takeover_browser.native_chrome_enabled("claude") is True
    assert takeover_browser.native_chrome_enabled("chatgpt") is False
    for value in ("0", "false", "NO", "off"):
        monkeypatch.setenv(takeover_browser.NATIVE_CHROME_ENV, value)
        assert takeover_browser.native_chrome_enabled("claude") is False
    monkeypatch.setenv(takeover_browser.NATIVE_CHROME_ENV, "1")
    monkeypatch.setattr(takeover_browser.sys, "platform", "darwin")
    assert takeover_browser.native_chrome_enabled("claude") is False


def test_native_chrome_args_have_no_automation_or_debug_transport(tmp_path):
    args = takeover_browser.native_chrome_args(
        profile_dir=tmp_path, profile_directory="Default",
        proxy_server="socks5://127.0.0.1:7890", url="https://claude.ai/login",
    )
    joined = " ".join(args)
    for forbidden in ("--enable-automation", "--disable-blink-features", "AutomationControlled",
                      "--remote-debugging", "--accept-lang", "--lang=", "--headless"):
        assert forbidden not in joined
    assert args[0] == f"--user-data-dir={tmp_path}"
    for wanted in ("--password-store=basic", "--no-first-run", "--no-default-browser-check",
                   "--ozone-platform=x11", "--use-angle=gl", "--ignore-gpu-blocklist",
                   "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                   "--profile-directory=Default", "--proxy-server=socks5://127.0.0.1:7890",
                   "--proxy-bypass-list=<-loopback>", "https://claude.ai/login"):
        assert wanted in args
    headless = takeover_browser.native_chrome_args(
        profile_dir=tmp_path, url="about:blank", headless=True,
    )
    assert "--headless=new" in headless
    assert "--ozone-platform=x11" not in headless and "--use-angle=gl" not in headless


def test_cookie_store_sync_read_and_conflict_cleanup(tmp_path):
    make_cookie_db(tmp_path)
    path = chrome_cookies.cookie_db_path(tmp_path)
    insert_raw_cookie(path, host_key=".claude.ai", name="sessionKey", value="sk-old")
    insert_raw_cookie(path, host_key="claude.ai", name="sessionKey", value="sk-old", path_value="/api")
    insert_raw_cookie(path, host_key=".claude.ai", name="__cf_bm", value="keep")

    assert chrome_cookies.read_session_key(tmp_path, "Default") == "sk-old"
    chrome_cookies.sync_session_key(tmp_path, "Default", "sk-new")

    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT rowid, host_key, name, path, encrypted_value FROM cookies ORDER BY rowid"
    ).fetchall()
    conn.close()
    assert sum(1 for row in rows if row[2] == "sessionKey") == 1
    assert any(row[2] == "__cf_bm" and row[1] == ".claude.ai" for row in rows)
    assert chrome_cookies.read_session_key(tmp_path, "Default") == "sk-new"

    # 已有一致 Cookie 时保留它原本的有效期/属性。
    conn = sqlite3.connect(path)
    old_expiry = int(time.time() * 1_000_000) + chrome_cookies.CHROME_EPOCH_OFFSET_US + 10**12
    conn.execute("UPDATE cookies SET expires_utc=?, samesite=1 WHERE name='sessionKey'", (old_expiry,))
    conn.commit()
    conn.close()
    chrome_cookies.sync_session_key(tmp_path, "Default", "sk-new")
    conn = sqlite3.connect(path)
    kept = conn.execute("SELECT expires_utc, samesite FROM cookies WHERE name='sessionKey'").fetchone()
    conn.close()
    assert kept == (old_expiry, 1)


def test_cookie_store_prefers_exact_name_and_skips_expired_and_alias(tmp_path):
    path = make_cookie_db(tmp_path)
    expired = int(time.time() * 1_000_000) + chrome_cookies.CHROME_EPOCH_OFFSET_US - 10**9
    insert_raw_cookie(path, host_key=".claude.ai", name="sessionKey", value="sk-expired",
                      expires_utc=expired)
    insert_raw_cookie(path, host_key=".claude.ai", name="session_key", value="sk-alias")
    assert chrome_cookies.read_session_key(tmp_path, "Default") == "sk-alias"
    insert_raw_cookie(path, host_key=".claude.ai", name="sessionKey", value="sk-exact")
    assert chrome_cookies.read_session_key(tmp_path, "Default") == "sk-exact"


def test_native_cookie_roundtrip_with_real_chrome(tmp_path, installed_chrome):
    """真实 Chrome（--password-store=basic）创建并解密它自己的 Cookie 数据库。"""
    if not shutil.which("Xvfb") and not os.environ.get("DISPLAY"):
        pytest.skip("需要可用显示")
    session = takeover_browser.launch_native_chromium(
        display=":99", profile_dir=tmp_path, url="about:blank", headless=True,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not chrome_cookies.cookie_db_ready(tmp_path, None):
            time.sleep(0.05)
    finally:
        session.close()
    assert chrome_cookies.cookie_db_ready(tmp_path, None)
    chrome_cookies.sync_session_key(tmp_path, None, "sk-ant-native-roundtrip")
    assert chrome_cookies.read_session_key(tmp_path, None) == "sk-ant-native-roundtrip"


def test_real_native_chrome_has_no_webdriver_and_normal_languages(tmp_path, desktop):
    """真实原生 Chrome 页面看不到 webdriver，语言列表与普通 Chrome 一致。"""
    import http.server
    import socketserver
    import urllib.parse
    from queue import Queue

    results = Queue()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/report":
                results.put(urllib.parse.parse_qs(parsed.query))
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""<!doctype html><script>
              fetch('/report?' + new URLSearchParams({
                wd: String(navigator.webdriver), langs: navigator.languages.join(','),
                lang: navigator.language,
              }));
            </script>""")

        def log_message(self, *args):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    session = takeover_browser.launch_native_chromium(display=desktop, profile_dir=tmp_path, url=url)
    try:
        data = results.get(timeout=15)
        assert data["wd"] == ["false"]
        assert data["langs"] == ["en-US,en"]
        assert data["lang"] == ["en-US"]
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def test_open_native_browser_syncs_cookie_and_reads_it(tmp_path, monkeypatch):
    make_cookie_db(tmp_path)
    launches = []
    sessions = []

    def fake_launch(**kwargs):
        launches.append(kwargs)
        session = FakeNativeSession()
        sessions.append(session)
        return session

    monkeypatch.setattr(takeover_browser, "launch_native_chromium", fake_launch)
    handle = takeover_browser.open_takeover_browser(
        session_key="sk-native", display=":100", profile_dir=tmp_path,
        router_url="socks5://127.0.0.1:1080", proxy="",
    )
    try:
        assert chrome_cookies.read_session_key(tmp_path, "Default") == "sk-native"
        assert len(launches) == 1
        launch = launches[0]
        assert launch["url"] == takeover_browser.CLAUDE_HOME
        assert launch["proxy_server"] == "socks5://127.0.0.1:1080"
        assert launch["profile_dir"] == tmp_path
        assert launch["headless"] is False
        assert handle.session_key() == "sk-native"
        assert not hasattr(handle, "relogin")
        assert not handle._notify
    finally:
        handle.close()
    assert sessions[0].closed is True


def test_native_manual_login_opens_login_page_without_prefill(tmp_path, monkeypatch):
    launches = []
    sessions = []

    def fake_launch(**kwargs):
        launches.append(kwargs)
        session = FakeNativeSession()
        sessions.append(session)
        return session

    relay = Mock()
    monkeypatch.setattr(takeover_browser, "launch_native_chromium", fake_launch)
    monkeypatch.setattr(takeover_browser, "build_proxy_options", lambda *a, **k: (
        {"server": "socks5://127.0.0.1:1"}, relay, "Asia/Tokyo",
    ))
    handle = takeover_browser.open_takeover_browser(
        session_key="", proxy="socks5://u:p@host:1080", display=":100",
        login_email="a@example.com", profile_dir=tmp_path,
    )
    try:
        assert launches[0]["url"] == takeover_browser.LOGIN_URL
        assert launches[0]["proxy_server"] == "socks5://127.0.0.1:1"
        assert launches[0]["timezone"] == "Asia/Tokyo"
        assert handle.session_key() == ""
    finally:
        handle.close()
    assert sessions[0].closed is True
    relay.stop.assert_called_once()
    assert len(launches) == 1


def test_native_open_creates_cookie_db_before_syncing_existing_key(tmp_path, monkeypatch):
    launches = []

    def fake_launch(**kwargs):
        launches.append(kwargs)
        if kwargs["headless"]:
            make_cookie_db(tmp_path)
        return FakeNativeSession()

    monkeypatch.setattr(takeover_browser, "launch_native_chromium", fake_launch)
    handle = takeover_browser.open_takeover_browser(
        session_key="sk-imported", display=":100", profile_dir=tmp_path,
    )
    try:
        assert [call["headless"] for call in launches] == [True, False]
        assert launches[1]["url"] == takeover_browser.CLAUDE_HOME
        assert handle.session_key() == "sk-imported"
    finally:
        handle.close()


def test_native_close_marks_profile_when_final_cookie_switched_account(tmp_path):
    make_cookie_db(tmp_path)
    chrome_cookies.sync_session_key(tmp_path, "Default", "sk-account-a")

    class SwitchingSession(FakeNativeSession):
        def close(self):
            super().close()
            chrome_cookies.sync_session_key(tmp_path, "Default", "sk-account-b")

    handle = takeover_browser.NativeChromeHandle(
        SwitchingSession(), profile_dir=tmp_path, profile_directory="Default",
        expected_session_key="sk-account-a",
    )
    handle.close()
    assert (tmp_path / PROFILE_DISCARD_MARKER).exists()


def test_open_native_takeover_launches_real_chrome_and_closes(tmp_path, desktop, monkeypatch):
    """完整原生打开流程：同步 Cookie、真实启动并关闭 Chrome。"""
    import http.server
    import socketserver

    hit = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hit.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>Native takeover</title>")

        def log_message(self, *args):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    make_cookie_db(tmp_path)
    monkeypatch.setattr(takeover_browser, "CLAUDE_HOME",
                        f"http://127.0.0.1:{server.server_address[1]}/")
    handle = takeover_browser.open_takeover_browser(
        session_key="sk-ant-native-e2e", display=desktop, profile_dir=tmp_path,
    )
    try:
        assert hit.wait(timeout=15), "原生 Chrome 没有打开目标页"
        assert handle.session_key() == "sk-ant-native-e2e"
        process = handle._session.process
        assert process.poll() is None
    finally:
        handle.close()
        server.shutdown()
        server.server_close()
    assert process.poll() is not None
