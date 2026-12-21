"""真实 Chromium：资料重开后连续、账号隔离、首次网页读取的屏幕尺寸正常。"""
from __future__ import annotations

import json
import select
import shutil
import subprocess
import time
from unittest.mock import Mock

import pytest

from account_manager import browser
from server import takeover_browser
from server.takeover import xvfb_argv
from server.takeover_display import initialize_display
from server.window_fit import WindowFitter, XVFB_MAX


def test_pool_preferences_preserve_existing_browser_state(tmp_path):
    path = tmp_path / "Local State"
    path.write_text(json.dumps({"os_crypt": {"encrypted_key": "test-only"},
                                "net": {"unrelated": True}, "profile": {"last_used": "Default"}}))
    browser._prepare_chrome_profile(tmp_path, (12, 6))
    result = json.loads(path.read_text())
    assert result["os_crypt"] == {"encrypted_key": "test-only"}
    assert result["profile"] == {"last_used": "Default"}
    assert result["net"]["unrelated"] is True
    assert result["net"]["max_connections_per_proxy"] == 12
    assert path.stat().st_mode & 0o777 == 0o600


def test_launch_failure_preserves_existing_profile(tmp_path, monkeypatch):
    state = tmp_path / "Local State"
    state.write_text('{"profile":{"last_used":"Default"}}')
    marker = tmp_path / "existing-storage"
    marker.write_text("keep")
    driver = Mock()
    driver.chromium.launch_persistent_context.side_effect = RuntimeError("launch failed")
    monkeypatch.setattr(browser, "sync_playwright", lambda: Mock(start=lambda: driver))
    with pytest.raises(RuntimeError, match="launch failed"):
        browser.launch_chromium(headless=False, profile_dir=tmp_path, proxy_pool_limits=(12, 6))
    assert marker.read_text() == "keep"
    assert json.loads(state.read_text())["profile"] == {"last_used": "Default"}
    driver.stop.assert_called_once()


def test_invalid_browser_state_is_not_overwritten(tmp_path):
    path = tmp_path / "Local State"
    path.write_text('{"unfinished":')
    with pytest.raises(json.JSONDecodeError):
        browser._prepare_chrome_profile(tmp_path, (12, 6))
    assert path.read_text() == '{"unfinished":'


@pytest.mark.parametrize("cache,expected", [
    ({"Default": {}}, "Default"),
    ({"Profile 1": {}, "Guest Profile": {}, "System Profile": {}}, "Profile 1"),
    ({"Default": {}, "Profile 1": {}}, None),
    ({"Guest Profile": {}, "System Profile": {}}, None),
    ({"Profile 2": {}}, None),  # 目录不存在
    ({"Profile 1": {"force_signin_profile_locked": True}}, None),
    ({"Profile 1": {"is_ephemeral": True}}, None),
    ({"Default": {"is_omitted": True}}, None),
    ({"Default": None}, None),
    ({"../Default": {}}, None),
    ({"Profile 1/../Default": {}}, None),
    ([], None),
])
def test_single_profile_directory(tmp_path, cache, expected):
    for directory in ("Default", "Profile 1", "Guest Profile", "System Profile"):
        (tmp_path / directory).mkdir()
    state = {"profile": {"info_cache": cache, "last_used": "Guest Profile"}}
    assert browser._single_profile_directory(tmp_path, state) == expected


def test_profile_directory_must_not_link_to_another_account(tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "Default").symlink_to(tmp_path / "other", target_is_directory=True)
    state = {"profile": {"info_cache": {"Default": {}}}}
    assert browser._single_profile_directory(tmp_path, state) is None


@pytest.mark.parametrize("limits", [(12, 6), None])
def test_persistent_launch_passes_directory_and_timeout(tmp_path, monkeypatch, limits):
    (tmp_path / "Profile 1").mkdir()
    profile = {"last_used": "Guest Profile", "info_cache": {"Profile 1": {}}}
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": profile}))
    driver = Mock()
    monkeypatch.setattr(browser, "sync_playwright", lambda: Mock(start=lambda: driver))
    session = browser.launch_chromium(
        headless=False, profile_dir=tmp_path, proxy_pool_limits=limits, timeout_ms=30_000,
    )
    try:
        options = driver.chromium.launch_persistent_context.call_args.kwargs
        assert options["timeout"] == 30_000
        assert "--profile-directory=Profile 1" in options["args"]
        assert json.loads(state.read_text())["profile"] == profile
    finally:
        session.close()


@pytest.fixture
def desktop(installed_chrome):
    if not shutil.which("Xvfb"):
        pytest.skip("需要 Xvfb")
    argv = xvfb_argv(":0")
    # 由 X server 分配空闲显示号，不干扰用户已有会话或其它并行测试。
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


def open_local_page(profile, desktop):
    session = browser.launch_chromium(
        headless=False, display=desktop, profile_dir=profile, proxy_pool_limits=(12, 6),
        # 页面请求全部本地拦截，后台请求也只能到关闭的本地代理。
        proxy={"server": "socks5://127.0.0.1:9"},
    )
    try:
        session.context.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body="<!doctype html><title>Offline profile test</title>",
        ))
        page = session.context.pages[0]
        page.goto("https://profile.test/")
        return session, page
    except Exception:
        session.close()
        raise


def test_guest_last_used_reopens_only_regular_profile(tmp_path, desktop):
    first, page = open_local_page(tmp_path, desktop)
    try:
        page.evaluate("localStorage.setItem('marker', 'regular-profile')")
        page.evaluate("document.cookie = 'remember=offline; Max-Age=3600; path=/; Secure'")
    finally:
        first.close()

    # 复现删除初始 Default 后又进过访客模式的 Chrome 资料布局。
    (tmp_path / "Default").rename(tmp_path / "Profile 1")
    state_path = tmp_path / "Local State"
    state = json.loads(state_path.read_text())
    profile = state["profile"]
    profile["info_cache"] = {"Profile 1": profile["info_cache"]["Default"]}
    profile.update(last_used="Guest Profile", last_active_profiles=[], picker_shown=True,
                   profiles_order=["Profile 1"])
    state_path.write_text(json.dumps(state))
    second, page = open_local_page(tmp_path, desktop)
    try:
        assert page.evaluate("localStorage.getItem('marker')") == "regular-profile"
        assert "remember=offline" in page.evaluate("document.cookie")
    finally:
        second.close()
    assert json.loads(state_path.read_text())["profile"]["last_used"] == "Profile 1"
    assert not (tmp_path / "Default").exists()


def test_browser_storage_survives_restart_without_crossing_profiles(tmp_path, desktop):
    first, page = open_local_page(tmp_path / "a", desktop)
    try:
        first.context.add_cookies([{
            "name": "remember", "value": "account-a", "domain": "profile.test",
            "path": "/", "secure": True, "httpOnly": True, "expires": time.time() + 86400,
        }])
        page.evaluate("localStorage.setItem('device-id', 'stable-a')")
        page.evaluate("""() => new Promise((resolve, reject) => {
          const r = indexedDB.open('account-state', 1);
          r.onupgradeneeded = () => r.result.createObjectStore('state');
          r.onerror = () => reject(r.error);
          r.onsuccess = () => {
            const t = r.result.transaction('state', 'readwrite');
            t.objectStore('state').put('persisted-a', 'value');
            t.oncomplete = () => { r.result.close(); resolve(); };
            t.onerror = () => reject(t.error);
          };
        })""")
    finally:
        first.close()

    second, page = open_local_page(tmp_path / "a", desktop)
    try:
        assert page.evaluate("localStorage.getItem('device-id')") == "stable-a"
        assert any(c["name"] == "remember" and c["value"] == "account-a"
                   for c in second.context.cookies())
        assert page.evaluate("""() => new Promise((resolve, reject) => {
          const r = indexedDB.open('account-state', 1);
          r.onsuccess = () => {
            const q = r.result.transaction('state').objectStore('state').get('value');
            q.onsuccess = () => { r.result.close(); resolve(q.result); };
            q.onerror = () => reject(q.error);
          };
          r.onerror = () => reject(r.error);
        })""") == "persisted-a"
    finally:
        second.close()
    third, page = open_local_page(tmp_path / "b", desktop)
    try:
        assert page.evaluate("localStorage.getItem('device-id')") is None
        assert not third.context.cookies()
    finally:
        third.close()
    assert (tmp_path / "a").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("domain", [".claude.ai", "claude.ai"])
def test_takeover_reopen_preserves_login_cookie_attributes(tmp_path, desktop, monkeypatch, domain):
    monkeypatch.setenv("ACCOUNT_MANAGER_NATIVE_CHROME", "0")
    profile = tmp_path / "profile"
    first, page = open_local_page(profile, desktop)
    try:
        first.context.add_cookies([
            {"name": "sessionKey", "value": "other-site", "domain": "profile.test", "path": "/",
             "secure": True, "expires": time.time() + 86400},
        ])
        assert browser.extract_session_key(page) is None
        first.context.add_cookies([
            {"name": "sessionKey", "value": "sk-account", "domain": domain, "path": "/",
             "secure": True, "httpOnly": True, "sameSite": "Strict", "expires": time.time() + 86400},
            {"name": "sessionKey", "value": "sk-stale", "domain": ".claude.ai", "path": "/api",
             "secure": True, "httpOnly": True, "expires": time.time() + 86400},
            {"name": "__cf_bm", "value": "keep", "domain": ".claude.ai", "path": "/",
             "secure": True, "expires": time.time() + 86400},
        ])
        expected = {
            (c["name"], c["domain"], c["path"]): c for c in first.context.cookies()
            if c["value"] != "sk-stale"
        }
        page.goto("https://claude.ai/")
        page.evaluate("localStorage.setItem('device-id', 'existing-device')")
    finally:
        first.close()

    sessions = []
    requests = []

    def intercept(route):
        requests.append(route.request.all_headers())
        route.fulfill(content_type="text/html", body="<!doctype html><title>Offline takeover</title>")

    def launch(**kwargs):
        session = browser.launch_chromium(**kwargs)
        session.context.route("**/*", intercept)
        sessions.append(session)
        return session

    monkeypatch.setattr(takeover_browser, "launch_chromium", launch)
    monkeypatch.setattr(takeover_browser, "build_proxy_options", lambda *args, **kwargs: (
        {"server": "socks5://127.0.0.1:9"}, None, None,
    ))
    handle = takeover_browser.open_takeover_browser(
        session_key="sk-account", display=desktop, profile_dir=profile,
    )
    try:
        context = sessions[0].context
        assert handle.session_key() == "sk-account"
        assert {(c["name"], c["domain"], c["path"]): c for c in context.cookies()} == expected
        page = context.pages[0]
        assert page.evaluate("localStorage.getItem('device-id')") == "existing-device"
        page.goto("https://claude.ai/api/profile")
        assert len(requests) >= 2
        for headers in requests:
            assert "sessionKey=sk-account" in headers["cookie"]
            assert "sk-stale" not in headers["cookie"]
            assert "other-site" not in headers["cookie"]
    finally:
        handle.close()


@pytest.mark.parametrize("provider, home", [
    ("claude", "https://claude.ai/"),
    ("google", "https://accounts.google.com/"),
    ("chatgpt", "https://chatgpt.com/"),
])
def test_manual_profile_reopens_without_a_database_key(tmp_path, desktop, monkeypatch, provider, home):
    monkeypatch.setenv("ACCOUNT_MANAGER_NATIVE_CHROME", "0")

    def offline_launch(**kwargs):
        session = browser.launch_chromium(**kwargs)
        session.context.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body='<input placeholder="Enter your email">',
        ))
        return session

    monkeypatch.setattr(takeover_browser, "launch_chromium", offline_launch)
    monkeypatch.setattr(takeover_browser, "build_proxy_options", lambda *args, **kwargs: (
        {"server": "socks5://127.0.0.1:9"}, None, None,
    ))
    options = dict(provider=provider, session_key="", display=desktop,
                   profile_dir=tmp_path / provider, login_email="a@example.com")
    first = takeover_browser.open_takeover_browser(**options)
    try:
        page = first._page
        page.wait_for_load_state()
        page.evaluate("localStorage.setItem('test', 'saved')")
        page.evaluate("document.cookie = 'remember=local; Max-Age=3600; path=/; Secure'")
        if provider == "claude":
            page.evaluate("document.cookie = 'sessionKey=offline; Max-Age=3600; path=/; Secure'")
    finally:
        first.close()

    again = takeover_browser.open_takeover_browser(**options)
    try:
        page = again._page
        page.wait_for_load_state()
        assert page.url == home
        assert page.evaluate("localStorage.getItem('test')") == "saved"
        assert "remember=local" in page.evaluate("document.cookie")
    finally:
        again.close()


def test_first_page_has_normal_screen_and_can_resize_later(tmp_path, desktop):
    from Xlib import display
    from Xlib.ext import randr

    session, page = open_local_page(tmp_path / "profile", desktop)
    fitter = WindowFitter(desktop, interval=0.05).start()
    try:
        assert page.evaluate("[screen.width, screen.height]") == [1280, 900]
        # Chrome 映射窗口时可能短暂少 1px，等异步 WindowFitter 完成首次调整。
        page.wait_for_function("outerWidth === 1280 && outerHeight === 900", timeout=5000)
        conn = display.Display(desktop)
        try:
            limits = randr.get_screen_size_range(conn.screen().root)
            assert (limits.max_width, limits.max_height) == XVFB_MAX
        finally:
            conn.close()
        initialize_display(desktop, (1920, 1080))
        page.wait_for_function("screen.width === 1920 && screen.height === 1080 && "
                               "outerWidth === 1920 && outerHeight === 1080", timeout=5000)
    finally:
        fitter.stop()
        session.close()
