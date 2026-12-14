"""离线 Codex 额度、账号生命周期和设备授权。CLI 协议桩不请求外部服务。"""
import asyncio
import json
from pathlib import Path
import stat
import sys

import pytest
from fastapi.testclient import TestClient

from server import db
from server.app import create_app
from server.codex_quota import CodexError, DEVICE_PAGE, login_events, summary
from server.config_store import save_config

EMAIL = "user@example.org"
ROOT = f"/api/accounts/{EMAIL}"
READ = ROOT + "/codex/usage?account_type=chatgpt"
LOGIN = READ + "&login=true"
DISCONNECT = ROOT + "/codex?account_type=chatgpt"
WEEK = {"windowDurationMins": 10080, "usedPercent": 70, "resetsAt": 1893456000}
FIVE = {"windowDurationMins": 300, "usedPercent": 18, "resetsAt": None}


def test_select_codex_by_bucket_and_duration():
    plan, usage = summary({"planType": "free"}, {
        "rateLimitsByLimitId": {
            "other": {"primary": FIVE},
            "codex": {"planType": "plus", "primary": WEEK, "secondary": FIVE},
        },
        "rateLimits": {"limitId": "other", "primary": FIVE},
    })
    assert plan == "plus"
    assert usage == {"source": "codex", "windows": [
        {"kind": "session", "percent": 18, "resets_at": ""},
        {"kind": "weekly_all", "percent": 70, "resets_at": "2030-01-01T00:00:00+00:00"},
    ]}


def test_no_fabricated_windows_or_plan():
    plan, usage = summary({"planType": "edu"}, {"rateLimits": {
        "primary": WEEK, "secondary": {"windowDurationMins": 60, "usedPercent": 60},
    }})
    assert plan == "edu"
    assert [w["kind"] for w in usage["windows"]] == ["weekly_all"]
    assert summary({}, {"rateLimits": {"primary": None, "secondary": None}}) == (
        "unknown", {"source": "codex", "windows": []})


@pytest.mark.parametrize("bad", [
    None, {}, {"limitId": "other", "primary": FIVE}, {"primary": FIVE, "secondary": FIVE},
    {"primary": {**FIVE, "usedPercent": True}}, {"primary": {**WEEK, "usedPercent": 101}},
    {"primary": {**WEEK, "resetsAt": 10**20}}, {"secondary": {**FIVE, "usedPercent": -1}},
])
def test_invalid_results_rejected(bad):
    with pytest.raises(CodexError):
        summary({}, {"rateLimits": bad})


def fake_cli(path: Path, *, email=EMAIL, fail=False, waiting=False):
    path.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
assert os.environ["HOME"] == os.environ["CODEX_HOME"] == os.getcwd()
assert not os.environ.get("OPENAI_API_KEY")
assert "app-server" in sys.argv and "--stdio" in sys.argv
def emit(message):
    print(json.dumps(message), flush=True)

for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    with Path("calls").open("a") as f:
        print(method, file=f)
    if method == "initialized":
        continue
    elif method == "initialize":
        result = {{}}
    elif method == "account/login/start":
        assert req["params"] == {{"type": "chatgptDeviceCode"}}
        result = {{"type": "chatgptDeviceCode", "verificationUrl": "{DEVICE_PAGE}",
                   "userCode": "TEST-ONLY", "loginId": "test-id"}}
    elif method == "account/read":
        result = {{"account": {{"type":"chatgpt", "email": {email!r}, "planType": "plus"}}}}
    elif method == "account/rateLimits/read":
        if {fail}:
            emit({{"id":req["id"], "error":{{"message":"private-error"}}}})
            continue
        result = {{"rateLimits":{{"primary":{FIVE!r}, "secondary":{WEEK!r}}}}}
    else:
        sys.exit(1)
    emit({{"method": "account/updated", "params": {{}}}})
    emit({{"id":req["id"], "result":result}})
    if method == "account/login/start":
        emit({{"method":"account/login/completed", "params":{{"loginId":"other", "success":False}}}})
        if not {waiting}:
            emit({{"method":"account/login/completed", "params":{{"loginId":"test-id", "success":True}}}})
""")
    path.chmod(0o700)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    script = tmp_path / "codex-stub"
    fake_cli(script, email=EMAIL.upper())
    monkeypatch.setenv("ACCOUNT_MANAGER_CODEX_BIN", str(script))
    monkeypatch.setenv("OPENAI_API_KEY", "not-inherited")
    save_config(tmp_path / "config.yaml", {"panel_password": "pw"})
    app = create_app(data_dir=tmp_path, config_path=tmp_path / "config.yaml")
    state = app.state.cr
    for kind in ("chatgpt", "claude", "google"):
        db.create_account(state.conn, EMAIL, {}, account_type=kind, created_at="t")
    client = TestClient(app)
    assert client.post(LOGIN).status_code == 401
    assert client.delete(DISCONNECT).status_code == 401
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200
    return client, state, script


def test_login_refresh_cache_and_disconnect(panel):
    client, state, script = panel
    response = client.post(LOGIN)
    assert response.headers["cache-control"] == "no-store"
    prompt, result = [json.loads(line) for line in response.text.splitlines()]
    assert prompt == {"stage": {"user_code": "TEST-ONLY", "verification_url": DEVICE_PAGE}}
    assert result["ready"]["plan"] == "plus" and result["ready"]["codex_connected"]
    assert "test-id" not in response.text
    home = state.codex.home(EMAIL)
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert (home / "calls").read_text().splitlines() == [
        "initialize", "initialized", "account/login/start", "account/read", "account/rateLimits/read",
    ]
    rows = client.get("/api/accounts").json()
    for row in rows:
        if row["account_type"] == "chatgpt":
            assert row["codex_connected"] and row["usage"] == result["ready"]["usage"]
            assert not row["access_token"] and not row["session_key"]
        else:
            assert "codex_connected" not in row and not row["usage"] and not row["plan"]
    assert "TEST-ONLY" not in json.dumps(rows)
    fresh = client.post(READ).json()
    assert fresh["usage"] == result["ready"]["usage"]
    assert (home / "calls").read_text().count("account/login/start") == 1
    fake_cli(script, fail=True)
    failed = client.post(READ)
    assert failed.status_code == 409 and "private-error" not in failed.text
    cached = db.get_account(state.conn, EMAIL, "chatgpt")
    assert cached["usage"] == fresh["usage"]
    assert cached["usage_checked_at"] == fresh["usage_checked_at"]
    assert client.delete(DISCONNECT).json()["codex_connected"] is False
    assert not home.exists()
    assert not db.get_account(state.conn, EMAIL, "chatgpt")["usage"]


@pytest.mark.parametrize("email", ["other@example.org", None])
def test_reject_missing_or_different_email(panel, email):
    client, state, script = panel
    fake_cli(script, email=email)
    assert "邮箱" in json.loads(client.post(LOGIN).text.splitlines()[-1])["detail"]
    assert not db.get_account(state.conn, EMAIL, "chatgpt")["plan"]
    assert not list(state.codex.home(EMAIL).parent.iterdir())


def test_wrong_type_or_missing_account_cannot_launch_cli(panel):
    client, state, script = panel
    script.unlink()
    assert client.post(READ.replace("chatgpt", "google")).status_code == 400
    assert client.delete(DISCONNECT.replace("chatgpt", "claude")).status_code == 400
    assert client.post(READ.replace(EMAIL, "absent@example.org")).status_code == 404
    assert client.post(READ).status_code == 409
    assert not state.codex.root.exists()


def test_login_cancel_releases_busy_account_and_deletes_temporary_files(panel):
    _, state, script = panel
    fake_cli(script, waiting=True)

    async def cancel():
        stream = login_events(lambda notify: state.codex.query(EMAIL, "", True, notify))
        assert "stage" in json.loads(await anext(stream))
        await stream.aclose()

    uvloop = pytest.importorskip("uvloop")
    uvloop.run(cancel())
    assert not list(state.codex.home(EMAIL).parent.iterdir())


@pytest.mark.parametrize("change", ["rename", "delete", "batch-delete"])
def test_change_or_remove_only_the_selected_account(panel, change):
    client, state, _ = panel
    home = state.codex.home(EMAIL)
    assert "ready" in client.post(LOGIN).text
    with state.codex.reserve([(EMAIL.upper(), "chatgpt")]):
        assert client.delete(DISCONNECT).status_code == 409
        assert client.delete(ROOT + "?account_type=chatgpt").status_code == 409
        assert client.post(READ).status_code == 409
        assert client.delete(ROOT + "?account_type=google").status_code == 200
        assert home.is_dir()
    if change == "rename":
        response = client.patch(ROOT + "?account_type=chatgpt", json={"email": "new@example.org"})
        assert not response.json()["codex_connected"] and not response.json()["plan"]
    elif change == "batch-delete":
        response = client.post("/api/accounts/batch-delete", json={
            "accounts": [{"email": EMAIL, "account_type": "chatgpt"}]})
    else:
        response = client.delete(ROOT + "?account_type=chatgpt")
    assert response.status_code == 200
    assert not home.exists()
    assert db.get_account(state.conn, EMAIL, "claude")


def test_bound_proxy_is_resolved_from_current_pool(panel, monkeypatch):
    client, state, _ = panel
    db.update_account_fields(state.conn, EMAIL, {"proxy_id": "p", "proxy": "old"}, "chatgpt")
    assert client.post(READ).status_code == 409
    save_config(state.config_path, {"saved_proxies": [
        {"id": "p", "name": "A", "url": "socks5h://proxy.test:1080"}]})

    async def query(email, proxy, login, notify):
        assert proxy == "socks5h://proxy.test:1080" and email == EMAIL and not login
        return summary({"planType": "pro"}, {"rateLimits": {"primary": FIVE}})

    monkeypatch.setattr(state.codex, "query", query)
    assert client.post(READ).json()["plan"] == "pro"
