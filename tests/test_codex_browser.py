"""The dashboard must use the selected Chrome login and update only its own row."""
import json
import threading
from unittest.mock import Mock

import pytest

from account_manager import browser
from server import codex_browser, db
from server.codex_browser import DASHBOARD, USAGE_PATH, dashboard_summary
from server.codex_quota import CodexError
from server.takeover import TakeoverBusy
from test_codex_quota import EMAIL, panel
from test_takeover import _mgr

PAYLOAD = {
    "email": EMAIL, "plan_type": "plus",
    "rate_limit": {"primary_window": {"limit_window_seconds": 604800, "used_percent": 25, "reset_at": 1893456000},
                   "secondary_window": {"limit_window_seconds": 18000, "used_percent": 100, "reset_at": None}},
    "additional_rate_limits": [{"limit_name": "other"}],
}


def test_windows_and_owner(monkeypatch):
    monkeypatch.setattr(codex_browser, "time", lambda: 1893455940)
    plan, usage = dashboard_summary(PAYLOAD, EMAIL.upper())
    assert plan == "plus" and usage["via"] == "browser"
    relative = {"secondary_window": {"limit_window_seconds": 604800, "used_percent": 20,
                                     "reset_after_seconds": 60}}
    _, weekly = dashboard_summary({**PAYLOAD, "rate_limit": relative}, EMAIL)
    assert weekly["windows"] == [{"kind": "weekly_all", "percent": 20, "resets_at": "2030-01-01T00:00:00+00:00"}]
    assert [(w["kind"], w["percent"]) for w in usage["windows"]] == [("session", 100), ("weekly_all", 25)]
    for owner, me in [("other@example.org", EMAIL), (EMAIL, "other@example.org"), (None, None)]:
        with pytest.raises(CodexError, match="邮箱"):
            dashboard_summary({**PAYLOAD, "email": owner}, EMAIL, {"email": me})
    assert dashboard_summary({**PAYLOAD, "email": None, "rate_limit": None}, EMAIL, {"email": EMAIL})[1]["windows"] == []
    with pytest.raises(CodexError, match="身份"):
        dashboard_summary({**PAYLOAD, "email": None, "user_id": "A"}, EMAIL, {"email": EMAIL, "id": "B"})
    with pytest.raises(CodexError):
        dashboard_summary({**PAYLOAD, "rate_limit": {}}, EMAIL)


def test_active_browser_is_reused_on_its_thread(tmp_path):
    calls = []

    class Browser:
        def __init__(self, **kwargs):
            self.owner = threading.get_ident()

        def codex_usage(self, email):
            assert threading.get_ident() == self.owner
            calls.append(email)
            return "active"

        def close(self):
            pass

    manager = _mgr(profiles_dir=tmp_path, browser_fn=Browser)
    manager.start(email=EMAIL.upper(), mode="chatgpt", session_key="")
    try:
        assert manager.codex_usage(EMAIL, lambda path: pytest.fail("second Chrome")) == "active"
        other = "other@example.org"
        assert manager.codex_usage(other, lambda path: path) == manager.profile_path(other, provider="chatgpt")
        assert calls == [EMAIL]
        assert manager.status()["running"]
    finally:
        manager.stop()


def test_saved_profile_reserved_during_query_and_released_on_error(tmp_path):
    manager = _mgr(profiles_dir=tmp_path)
    def in_query(path):
        assert path == manager.profile_path(EMAIL, provider="chatgpt")
        with pytest.raises(TakeoverBusy):
            manager.start(email=EMAIL, mode="chatgpt", session_key="")
        with pytest.raises(TakeoverBusy):
            manager.delete_profile(EMAIL, "chatgpt")
        raise CodexError("模拟读取失败")
    with pytest.raises(CodexError, match="读取失败"):
        manager.codex_usage(EMAIL, in_query)
    manager.check_profiles_idle([EMAIL], "chatgpt")


def test_browser_route_reads_existing_chrome_profile_without_cli(panel, monkeypatch, installed_chrome):
    client, state, cli = panel
    cli.unlink()
    endpoint = f"/api/accounts/{EMAIL}/codex/browser-usage?account_type=chatgpt"
    assert client.post(endpoint.replace("chatgpt", "google")).status_code == 400
    assert client.post(endpoint.replace(EMAIL, "missing@example.org")).status_code == 404
    assert client.post(endpoint).status_code == 409
    profile = state.takeover.profile_path(EMAIL, provider="chatgpt")
    assert not profile.exists()

    real_launch = browser.launch_chromium
    offline_proxy = {"server": "socks5://127.0.0.1:9"}
    # A local test page persists a harmless login marker in the account's actual profile.
    first = real_launch(headless=True, profile_dir=profile, proxy=offline_proxy)
    try:
        first.context.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<title>Fixture</title>"))
        page = first.context.pages[0]
        page.goto("https://chatgpt.com/")
        page.evaluate("(email) => localStorage.setItem('fixture-email', email)", EMAIL)
    finally:
        first.close()

    reply = {"profile_email": EMAIL}
    requested = []
    def route(r):
        requested.append(r.request.url)
        if r.request.url == DASHBOARD:
            r.fulfill(content_type="text/html", body="""<script>
              if (localStorage.getItem('fixture-email')) {
                fetch('/backend-api/wham/usage');
                setTimeout(() => fetch('/backend-api/me'), 90);
              }
              </script>""")
        elif r.request.url.endswith(USAGE_PATH):
            r.fulfill(json={**PAYLOAD, "email": None}, status=reply.get("status", 200))
        elif r.request.url.endswith("/backend-api/me"):
            r.fulfill(json={"email": reply["profile_email"]})
        else:
            r.abort()

    def launch(**kwargs):
        assert kwargs["profile_dir"] == profile and kwargs["proxy"] == offline_proxy
        session = real_launch(**kwargs)
        session.context.route("**/*", route)
        return session

    router = Mock()
    router.start.return_value = offline_proxy["server"]
    router.status.return_value = {"blocked": False}
    monkeypatch.setattr(codex_browser, "BrowserNetwork", lambda config: router)
    monkeypatch.setattr(codex_browser, "launch_chromium", launch)
    result = client.post(endpoint)
    assert result.status_code == 200, result.text
    assert json.loads(result.json()["usage"])["windows"][0]["percent"] == 100
    cached = db.get_account(state.conn, EMAIL, "chatgpt")
    assert cached["plan"] == "plus" and not state.codex.home(EMAIL).exists()
    assert not db.get_account(state.conn, EMAIL, "claude")["plan"]
    assert set(requested) >= {DASHBOARD, "https://chatgpt.com" + USAGE_PATH}

    reply["profile_email"] = "wrong@example.org"
    assert "邮箱" in client.post(endpoint).json()["detail"]
    reply["status"] = 401
    assert "登录" in client.post(endpoint).json()["detail"]
    assert db.get_account(state.conn, EMAIL, "chatgpt") == cached
    assert router.stop.call_count == 3
    client.post("/api/logout")
    assert client.post(endpoint).status_code == 401


def test_official_viewer_starts_selected_profile_and_reuses_active_browser(panel, tmp_path):
    client, state, _ = panel
    handle = Mock()
    launch = Mock(return_value=handle)
    manager = _mgr(profiles_dir=tmp_path, browser_fn=launch)
    state.takeover = manager
    body = {"email": EMAIL, "account_type": "chatgpt", "codex_dashboard": True}
    endpoint = "/api/takeover/start"
    for kind in ("google", "claude"):
        assert client.post(endpoint, json={**body, "account_type": kind}).status_code == 400
    assert client.post("/api/takeover/manual", json=body).status_code == 400
    db.create_account(state.conn, "other@example.org", {}, account_type="chatgpt", created_at="t")
    try:
        assert client.post(endpoint, json=body).status_code == 200
        assert launch.call_args.kwargs["codex_dashboard"] is True
        assert launch.call_args.kwargs["profile_dir"] == manager.profile_path(EMAIL, provider="chatgpt")
        assert client.post(endpoint, json=body).status_code == 200
        launch.assert_called_once()
        handle.open_codex_dashboard.assert_called_once()
        assert client.post(endpoint, json={**body, "email": "other@example.org"}).status_code == 409
        handle.close.assert_not_called()
    finally:
        manager.stop()
