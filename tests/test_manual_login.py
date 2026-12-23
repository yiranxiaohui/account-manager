"""手动登录与账号列表共用 Chrome 资料，凭据同步独立于账号保存。"""
import threading

import pytest
from fastapi.testclient import TestClient

from account_manager.session_check import SessionProbe
from server import db
from server.app import create_app
from server.config_store import save_config
from server.takeover import TakeoverError, TakeoverManager


class FakeProc:
    def __init__(self, argv):
        self.argv = argv

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class FakeLauncher:
    def spawn(self, argv, env=None):
        return FakeProc(argv)


class FakeFitter:
    def stop(self):
        pass


class FakeBrowser:
    """模拟接管浏览器：cookie 由测试直接改，读取须在创建线程上。"""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.cookie = kwargs.get("session_key") or ""
        self.owner = threading.get_ident()
        self.closed = False

    def session_key(self):
        assert threading.get_ident() == self.owner
        return self.cookie

    def close(self):
        self.closed = True


def _manager(browsers, profiles_dir=None):
    def browser_fn(**kwargs):
        if path := kwargs.get("profile_dir"):
            path.mkdir(exist_ok=True, mode=0o700)
        b = FakeBrowser(**kwargs)
        browsers.append(b)
        return b

    return TakeoverManager(
        now_fn=lambda: "2026-07-30T00:00:00Z",
        launcher=FakeLauncher(),
        profiles_dir=profiles_dir,
        browser_fn=browser_fn,
        wait_display_fn=lambda display: None,
        wait_web_fn=lambda host, port: None,
        clear_display_fn=lambda display: None,
        initialize_display_fn=lambda display, *args: None,
        window_fitter_fn=lambda display: FakeFitter(),
    )


# ---------- TakeoverManager ----------

def test_manager_manual_mode_reads_cookie_and_tracks_saved_key():
    browsers = []
    m = _manager(browsers)
    m.start(email="", session_key="", proxy="socks5://p:1", idle_timeout_s=999,
            mode="manual", login_email="u@x.com")
    try:
        assert m.status()["mode"] == "manual"
        assert m.status()["email"] is None
        assert browsers[0].kwargs["login_email"] == "u@x.com"
        assert browsers[0].kwargs["session_key"] == ""
        assert m.read_session_key() == ""

        browsers[0].cookie = "sk-ant-sid01-new"
        assert m.read_session_key() == "sk-ant-sid01-new"
        m.mark_saved(email="u@x.com", session_key="sk-ant-sid01-new")
        ctx = m.capture_context()
        assert ctx["email"] == "u@x.com"
        assert ctx["saved_key"] == "sk-ant-sid01-new"
        assert ctx["proxy"] == "socks5://p:1"
        # 前端可见的 status 不得带代理（可能含账号密码）
        assert "proxy" not in m.status()
    finally:
        m.stop()
    assert m.status() == {"running": False, "email": None, "started_at": None,
                          "mode": None, "external_auth": None}
    assert m.capture_context()["saved_key"] == ""


def test_manager_read_session_key_without_session_raises():
    m = _manager([])
    with pytest.raises(TakeoverError):
        m.read_session_key()


# ---------- API ----------

@pytest.fixture
def env(tmp_path, monkeypatch):
    save_config(tmp_path / "config.yaml", {
        "panel_password": "pw",
        "saved_proxies": [{"id": "p1", "name": "P1", "url": "socks5://u:p@1.2.3.4:1080"}],
    })
    browsers = []
    from server import deps
    monkeypatch.setattr(deps, "TakeoverManager",
                        lambda **kwargs: _manager(browsers, kwargs["profiles_dir"]))
    probes = []
    result = {"value": ("alive", "有效", "real@x.com")}

    def fake_probe(sk, proxy=None, *, want_email=False, **_):
        probes.append((sk, proxy, want_email))
        return SessionProbe(*result["value"])

    monkeypatch.setattr("server.app.inspect_session", fake_probe)
    app = create_app(data_dir=tmp_path, config_path=tmp_path / "config.yaml",
                     now_fn=lambda: "2026-07-30T00:00:00Z")
    c = TestClient(app)
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    yield {"c": c, "app": app, "browsers": browsers, "probes": probes, "result": result}
    app.state.cr.takeover.stop()


def _conn(env):
    return env["app"].state.cr.conn


def test_manual_requires_auth(tmp_path):
    save_config(tmp_path / "config.yaml", {"panel_password": "pw"})
    app = create_app(data_dir=tmp_path, config_path=tmp_path / "config.yaml")
    c = TestClient(app)
    assert c.post("/api/takeover/manual", json={}).status_code == 401
    assert c.post("/api/takeover/capture").status_code == 401


def test_manual_rejects_bad_email_and_unknown_proxy(env):
    c = env["c"]
    assert c.post("/api/takeover/manual", json={"email": "not-an-email"}).status_code == 400
    assert c.post("/api/takeover/manual", json={"proxy_id": "nope"}).status_code == 400
    assert c.get("/api/takeover").json()["running"] is False


def test_manual_disabled_403(env, tmp_path):
    save_config(tmp_path / "config.yaml", {"takeover_enabled": False})
    assert env["c"].post("/api/takeover/manual", json={}).status_code == 403


def test_manual_login_creates_account_from_probed_email(env):
    c = env["c"]
    r = c.post("/api/takeover/manual", json={"email": " Typed@X.com ", "proxy_id": "p1"})
    assert r.status_code == 200
    assert r.json()["login_email"] == "typed@x.com"
    browser = env["browsers"][0]
    assert browser.kwargs["login_email"] == "typed@x.com"
    assert browser.kwargs["proxy"] == "socks5://u:p@1.2.3.4:1080"
    st = c.get("/api/takeover").json()
    assert st["running"] is True and st["mode"] == "manual" and st["email"] == "typed@x.com"

    # 账号已保存，没登录时不检测。
    r = c.post("/api/takeover/capture").json()
    assert r == {"found": False, "saved": False, "email": "typed@x.com"}
    assert env["probes"] == []

    browser.cookie = "sk-ant-sid01-manual"
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is True and r["created"] is True
    assert r["email"] == "real@x.com"
    assert "real@x.com" in r["note"] and "typed@x.com" in r["note"]
    assert env["probes"] == [("sk-ant-sid01-manual", "socks5://u:p@1.2.3.4:1080", True)]
    row = db.get_account(_conn(env), "real@x.com")
    assert row["session_key"] == "sk-ant-sid01-manual"
    assert row["proxy"] == "socks5://u:p@1.2.3.4:1080"
    assert row["proxy_id"] == "p1"  # 绑定所选代理池条目
    assert row["status"] == "success"
    assert row["check_status"] == "alive"
    # 会话归属切到新账号，之后可以「重新自动登录」
    assert c.get("/api/takeover").json()["email"] == "real@x.com"

    # 再轮询：sk 没变，不重复检测
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is True and r["unchanged"] is True
    assert len(env["probes"]) == 1


def test_manual_login_falls_back_to_typed_email_then_updates_existing(env):
    c = env["c"]
    conn = _conn(env)
    db.upsert_account(conn, "typed@x.com", "x.com", "", "", None, "success",
                      session_key="sk-old", created_at="t")
    env["result"]["value"] = ("error", "请求失败：Timeout", "")
    assert c.post("/api/takeover/manual", json={"email": "typed@x.com"}).status_code == 200
    env["browsers"][0].cookie = "sk-ant-sid01-fresh"
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is True and r["created"] is False
    assert r["email"] == "typed@x.com"
    assert r["check_status"] == "error"
    row = db.get_account(conn, "typed@x.com")
    assert row["session_key"] == "sk-ant-sid01-fresh"
    assert row["proxy"] == ""  # 直连时不覆盖原代理字段


def test_manual_login_without_email_uses_placeholder(env):
    c = env["c"]
    env["result"]["value"] = ("blocked", "Cloudflare 盾拦截，无法判定", "")
    assert c.post("/api/takeover/manual", json={}).status_code == 200
    env["browsers"][0].cookie = "sk-ant-sid01-anon"
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is True
    assert r["email"].endswith("@sk-import.local")
    assert "占位" in r["note"]


def test_dead_session_key_is_not_saved_or_reprobed(env):
    c = env["c"]
    env["result"]["value"] = ("dead", "已失效（HTTP 401）", "")
    assert c.post("/api/takeover/manual", json={"email": "u@x.com"}).status_code == 200
    env["browsers"][0].cookie = "sk-ant-sid01-dead"
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is False and r["check_status"] == "dead" and "repeat" not in r
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is False and r["repeat"] is True
    assert len(env["probes"]) == 1
    assert not db.get_account(_conn(env), "u@x.com")["session_key"]


def test_capture_in_account_mode_updates_only_on_new_key(env):
    c = env["c"]
    conn = _conn(env)
    db.upsert_account(conn, "real@x.com", "x.com", "", "", None, "success",
                      session_key="sk-ant-sid01-old", created_at="t")
    assert c.post("/api/takeover/start", json={"email": "real@x.com"}).status_code == 200
    assert c.get("/api/takeover").json()["mode"] == "account"
    r = c.post("/api/takeover/capture").json()
    assert r["unchanged"] is True and env["probes"] == []

    env["browsers"][0].cookie = "sk-ant-sid01-relogged"
    r = c.post("/api/takeover/capture").json()
    assert r["saved"] is True and r["created"] is False and r["email"] == "real@x.com"
    assert db.get_account(conn, "real@x.com")["session_key"] == "sk-ant-sid01-relogged"


def test_capture_without_session_409(env):
    assert env["c"].post("/api/takeover/capture").status_code == 409


def test_manual_busy_409(env):
    c = env["c"]
    assert c.post("/api/takeover/manual", json={}).status_code == 200
    assert c.post("/api/takeover/manual", json={}).status_code == 409


def test_relogin_before_capture_in_manual_mode_409(env):
    c = env["c"]
    assert c.post("/api/takeover/manual", json={}).status_code == 200
    r = c.post("/api/takeover/relogin")
    assert r.status_code == 409
    assert "手动登录" in r.json()["detail"]


@pytest.mark.parametrize("provider", ["claude", "chatgpt", "google"])
def test_saved_browser_survives_restart_before_any_capture(env, tmp_path, provider):
    c = env["c"]
    email = "user@example.com"
    response = c.post("/api/takeover/manual", json={
        "provider": provider, "email": " User@Example.com ", "proxy_id": "p1",
    })
    assert response.status_code == 200
    assert response.json()["email"] == email
    assert c.get("/api/takeover").json()["email"] == email
    first = env["browsers"][-1].kwargs
    path = first["profile_dir"]
    (path / "state").write_text(provider)
    assert first.get("provider", "claude") == provider
    assert first["proxy"]
    assert c.get("/api/takeover").json()["account_type"] == provider
    ref = {"email": email, "account_type": provider}
    url = f"/api/accounts/{email}?account_type={provider}"
    assert c.delete(url).status_code == 409
    assert c.patch(url, json={"email": "new@x.com"}).status_code == 409
    assert c.post("/api/accounts/batch-delete", json={"accounts": [ref]}).status_code == 409
    if provider != "claude":
        assert c.post("/api/takeover/capture").status_code == 409
        assert c.post("/api/takeover/relogin").status_code == 409
    assert c.post("/api/takeover/stop").status_code == 200

    app = create_app(data_dir=tmp_path, config_path=tmp_path / "config.yaml")
    with TestClient(app) as client:
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        row, = client.get("/api/accounts").json()
        assert row["email"] == email and not row["session_key"]
        assert row["browser_providers"] == [provider]
        assert row["proxy_id"] == "p1"
        response = client.post("/api/takeover/start", json=ref)
        assert response.status_code == 200
        assert response.json()["provider"] == provider
        assert response.json()["mode"] == ("account" if provider == "claude" else provider)
        last = env["browsers"][-1].kwargs
        assert last["profile_dir"] == path
        assert (path / "state").read_text() == provider
        assert last["proxy"] == first["proxy"] and not last["session_key"]
    assert env["probes"] == []


def test_same_email_keeps_profiles_and_account_fields(env):
    c = env["c"]
    email = "user@example.com"
    db.create_account(_conn(env), email, {
        "display_name": "original", "session_key": "sk-original", "mail_key": "mail",
    }, created_at="original")
    profiles = {}
    for provider in ["google", "chatgpt", "google"]:
        r = c.post("/api/takeover/manual", json={"email": email, "provider": provider})
        assert r.status_code == 200
        browser = env["browsers"][-1].kwargs
        assert not browser["session_key"]
        path = browser["profile_dir"]
        assert profiles.setdefault(provider, path) == path
        (path / "state").write_text(provider)
        c.post("/api/takeover/stop")
    assert profiles["google"] != profiles["chatgpt"]
    rows = c.get("/api/accounts").json()
    assert len(rows) == 3
    by_type = {r["account_type"]: r for r in rows}
    assert set(by_type) == {"claude", "chatgpt", "google"}
    for kind, row in by_type.items():
        assert row["browser_providers"] == [kind]
        if kind != "claude":
            assert not row["session_key"] and not row["mail_key"]
    row = by_type["claude"]
    assert row["created_at"] == row["display_name"] == "original"
    assert row["session_key"] == "sk-original" and row["mail_key"] == "mail"
    assert c.post("/api/takeover/start", json={"email": email, "provider": "claude"}).is_success
    assert env["browsers"][-1].kwargs["session_key"] == "sk-original"
    c.post("/api/takeover/stop")
    for kind, path in profiles.items():
        assert c.post("/api/takeover/start", json={"email": email, "account_type": kind}).is_success
        assert env["browsers"][-1].kwargs["profile_dir"] == path
        assert not env["browsers"][-1].kwargs["session_key"]
        c.post("/api/takeover/stop")
    new = "changed@example.com"
    assert c.patch(f"/api/accounts/{email}?account_type=google", json={"email": new}).is_success
    manager = env["app"].state.cr.takeover
    assert not profiles["google"].exists()
    assert (manager.profile_path(new, provider="google") / "state").read_text() == "google"
    assert c.delete(f"/api/accounts/{new}?account_type=google").is_success
    assert not manager.available_profiles(new)
    assert (profiles["chatgpt"] / "state").read_text() == "chatgpt"
    assert db.get_account(_conn(env), email)["session_key"] == "sk-original"


def test_manual_failure_does_not_save_or_change_accounts(env, monkeypatch):
    c = env["c"]
    email = "old@example.com"
    row = db.create_account(_conn(env), email, {"display_name": "old"}, created_at="t")
    assert c.post("/api/takeover/manual", json={"provider": "unknown", "email": email}).status_code == 400

    def fail(**kwargs):
        raise RuntimeError("launch failed")

    monkeypatch.setattr(env["app"].state.cr.takeover, "_browser_fn", fail)
    for address in ["new@example.com", email]:
        r = c.post("/api/takeover/manual", json={
            "provider": "google", "email": address, "proxy_id": "p1",
        })
        assert r.status_code == 500
    assert db.list_accounts(_conn(env)) == [row]


def test_legacy_case_and_profile_are_reused(env):
    c = env["c"]
    email = "User@Example.com"
    db.create_account(_conn(env), email, {"display_name": "old"}, created_at="t")
    manager = env["app"].state.cr.takeover
    path = manager.profile_path(email, provider="google")
    path.mkdir(parents=True)
    (path / "state").write_text("old")
    assert c.get("/api/accounts").json()[0]["browser_provider"] == "claude"
    assert c.post("/api/takeover/start", json={"email": email, "provider": "google"}).status_code == 404
    assert c.post("/api/takeover/manual", json={"email": email, "provider": "google"}).is_success
    assert env["browsers"][-1].kwargs["profile_dir"] == path
    c.post("/api/takeover/stop")
    assert c.post("/api/takeover/manual", json={"email": email.lower()}).is_success
    env["browsers"][-1].cookie = "sk-test"
    env["result"]["value"] = ("alive", "ok", email.lower())
    result = c.post("/api/takeover/capture").json()
    assert not result["created"] and result["email"] == email
    assert len(db.list_accounts(_conn(env))) == 2
    row = db.get_account(_conn(env), email)
    assert row["email"] == email and row["display_name"] == "old"
    assert (path / "state").read_text() == "old"
