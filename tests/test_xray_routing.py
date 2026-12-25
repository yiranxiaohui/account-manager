"""离线验证接管路由。真实核心测试只连接两个回环 SOCKS5 测试服务。"""
import os
import shutil
import socketserver
import threading
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Error as PlaywrightError

from account_manager.browser import launch_chromium
from account_manager.socks_relay import _recv_exactly
from server import db
from server.app import create_app
from server.config_store import load_config, save_config
from server.xray_router import RoutingError, XrayRouter, outbound, routing_table, validate_routes

POOL = [
    {"id": "a", "name": "A", "url": "socks5h://alice:pw@proxy-a.test:1080"},
    {"id": "b", "name": "B", "url": "http://proxy-b.test:8080"},
]
RULES = [
    {"type": "full", "value": "private.example.org", "action": "block"},
    {"type": "domain", "value": "example.org", "action": "proxy", "proxy_id": "b"},
    {"type": "ip", "value": "192.0.2.0/24", "action": "account"},
]


@pytest.mark.parametrize("bad", [
    {}, [{"type": "domain", "value": "https://test.example", "action": "block"}],
    [{"type": "domain", "value": "regexp:.*", "action": "block"}],
    [{"type": "full", "value": "*.example.org", "action": "block"}],
    [{"type": "ip", "value": "127.0.0.1/900", "action": "account"}],
    [{**RULES[1], "action": "direct"}], [{**RULES[1], "proxy_id": "missing"}],
    [{**RULES[0], "proxy": "socks5://bad:1"}], [{"action": "proxy"}],
])
def test_bad_routing_rules_rejected(bad):
    with pytest.raises(ValueError):
        validate_routes(bad, POOL)


def test_config_and_disabled_route(tmp_path):
    path = tmp_path / "config.yaml"
    save_config(path, {"saved_proxies": POOL, "takeover_routes": RULES})
    save_config(path, {"panel_port": 8791})
    with pytest.raises(ValueError, match="引用"):
        save_config(path, {"saved_proxies": [POOL[0]]})
    cfg = load_config(path)
    assert cfg.takeover_routes == tuple(RULES)
    rules = routing_table(cfg.takeover_routes, {"b": {"active": False}}, "bound", str)["rules"]
    assert [r["outboundTag"] for r in rules] == ["block", "block", "block", "bound", "block", "block", "bound"]
    assert rules[1]["domain"] == ["full:private.example.org"]
    assert rules[2]["domain"] == ["domain:example.org"]
    assert rules[3]["ip"] == ["192.0.2.0/24"]


def test_protocols():
    node = outbound("socks5h://u%40:p%3A@[::1]:1080", "abc")
    assert node["protocol"] == "socks"
    assert node["settings"]["servers"] == [{"address": "::1", "port": 1080,
                                             "users": [{"user": "u@", "pass": "p:"}]}]
    node = outbound("https://example.org:8443", "def")
    assert node["protocol"] == "http"
    assert node["streamSettings"] == {"security": "tls", "tlsSettings": {"serverName": "example.org"}}
    assert outbound("", "abc")["protocol"] == "freedom"
    for url in ("socks4://host:80", "unknown://sensitive@host:80", " "):
        with pytest.raises(RoutingError) as err:
            outbound(url, "abc")
        assert "sensitive" not in str(err.value)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    save_config(path, {"panel_password": "pw", "saved_proxies": POOL})
    app = create_app(data_dir=tmp_path, config_path=path)
    state = app.state.cr
    client = TestClient(app)
    assert client.put("/api/config", json={"takeover_routes": RULES}).status_code == 401
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200
    for kind in ("google", "chatgpt"):
        db.save_browser_account(state.conn, "user@example.org", kind, created_at="t",
                                proxy_id="a", proxy=POOL[0]["url"])
    router = Mock(running=True, local_url="socks5://127.0.0.1:1")
    monkeypatch.setattr("server.browser_network.XrayRouter", lambda: router)
    probe = Mock(return_value={"ok": True})
    monkeypatch.setattr("server.browser_network.proxy_probe.probe_proxy", probe)
    manager = state.takeover
    manager.launcher = Mock()
    for method in ("_clear_display", "_initialize_display", "_wait_display", "_wait_web", "_window_fitter_fn"):
        monkeypatch.setattr(manager, method, Mock())
    launch = Mock()
    monkeypatch.setattr(manager, "_browser_fn", launch)
    result = client.post("/api/takeover/start", json={"email": "user@example.org", "account_type": "google"})
    assert result.status_code == 200
    assert launch.call_args.kwargs["router_url"] == router.local_url
    assert "alice" not in result.text
    try:
        yield client, state, router, probe
    finally:
        manager.stop()
        router.stop.assert_called_once()


def test_live_binding_matches_both_email_and_type(panel):
    c, state, router, probe = panel
    path = "/api/accounts/user@example.org"
    assert c.patch(path + "?account_type=chatgpt", json={"proxy_id": "b"}).status_code == 200
    probe.assert_not_called()
    assert router.apply.call_count == 1
    response = c.patch(path + "?account_type=google", json={"proxy_id": "b"})
    assert response.status_code == 200
    assert router.apply.call_args.args[0] == POOL[1]["url"]
    assert state.takeover.status()["routing"]["proxy_id"] == "b"
    assert state.takeover.capture_context()["proxy"] == POOL[1]["url"]
    assert "proxy-b.test" not in c.get("/api/takeover").text
    body = {"accounts": [{"email": "USER@example.org", "account_type": "google"}], "proxy_id": ""}
    assert c.post("/api/accounts/batch-proxy", json=body).status_code == 200
    assert state.takeover.status()["routing"]["direct"]
    assert router.apply.call_args.args[0] == ""
    assert probe.call_count == 1


def test_bad_proxy_does_not_change_any_binding(panel):
    c, state, router, probe = panel
    probe.return_value = {"ok": False, "error": "sensitive"}
    body = {"accounts": [{"email": "user@example.org", "account_type": t} for t in ("chatgpt", "google")],
            "proxy_id": "b"}
    response = c.post("/api/accounts/batch-proxy", json=body)
    assert response.status_code == 409 and "sensitive" not in response.text
    assert db.proxy_usage(state.conn) == {"a": 2}
    probe.return_value = {"ok": True}
    router.apply.side_effect = [RoutingError("操作失败"), None]
    assert c.post("/api/accounts/batch-proxy", json=body).status_code == 409
    assert db.proxy_usage(state.conn) == {"a": 2}
    assert state.takeover.status()["routing"]["proxy_id"] == "a"
    assert router.apply.call_args.args[0] == POOL[0]["url"]


def test_config_refresh_and_rollback(panel):
    c, state, router, _ = panel
    assert c.put("/api/config", json={"takeover_routes": RULES}).status_code == 200
    assert router.apply.call_args.args[1] == tuple(RULES)
    updated = [{**POOL[0], "url": "socks5://changed.test:2345"}, POOL[1]]
    assert c.put("/api/config", json={"saved_proxies": updated}).status_code == 200
    assert router.apply.call_args.args[0] == updated[0]["url"]
    router.apply.side_effect = RoutingError("操作失败")
    assert c.put("/api/config", json={"takeover_routes": []}).status_code == 409
    assert state.config().takeover_routes == tuple(RULES)


def test_core_launch_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNT_MANAGER_XRAY_BIN", str(tmp_path / "missing"))
    router = XrayRouter()
    with pytest.raises(RoutingError):
        router.start()
    assert not router.running and not router._socket.parent.exists()


class LocalProxy(socketserver.BaseRequestHandler):
    """用不同的静态应答标记 A/B，绝不向外建连。"""
    def handle(self):
        sock = self.request
        sock.settimeout(5)
        try:
            _recv_exactly(sock, _recv_exactly(sock, 2)[1])
            sock.sendall(b"\x05\x00")
            kind = _recv_exactly(sock, 4)[3]
            size = _recv_exactly(sock, 1)[0] if kind == 3 else {1: 4, 4: 16}[kind]
            _recv_exactly(sock, size + 2)
            sock.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)
            with sock.makefile("rb") as stream:
                while stream.readline(4096).startswith(b"GET "):
                    while stream.readline(4096) not in (b"", b"\r\n"):
                        pass
                    sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                                 b"Content-Length: 1\r\n\r\n" + self.server.label)
        except (EOFError, OSError, ValueError):
            pass


@contextmanager
def local_proxy(label):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), LocalProxy) as server:
        server.daemon_threads = True
        server.label = label
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield f"socks5://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture
def real_router():
    if not shutil.which(os.getenv("ACCOUNT_MANAGER_XRAY_BIN", "xray")):
        pytest.skip("设置 ACCOUNT_MANAGER_XRAY_BIN 以运行真实 Xray 测试")
    with ExitStack() as stack:
        a, b = (stack.enter_context(local_proxy(label)) for label in (b"A", b"B"))
        router = XrayRouter()
        stack.callback(router.stop)
        router.start()
        yield router, a, b
    assert not router.running
    assert not router._socket.parent.exists()


def test_real_route_updates_and_held_connection(real_router):
    router, a, b = real_router
    router.apply(a, [], {})
    with httpx.Client(proxy=router.local_url, timeout=2, trust_env=False) as client:
        assert client.get("http://one.test/").text == "A"
        router.apply(b, [], {})
        assert client.get("http://two.test/").text == "B"
        assert client.get("http://one.test/").text == "A"
        router.apply(a, RULES, {"b": {"url": b}})
        assert client.get("http://sub.example.org/").text == "B"
        assert client.get("http://192.0.2.3/").text == "A"
        with pytest.raises(httpx.HTTPError):
            client.get("http://private.example.org/")
        router.apply(None, [], {})
        with pytest.raises(httpx.HTTPError):
            client.get("http://blocked.test/")


def test_loopback_fails_fast_unless_overridden(real_router):
    router, a, b = real_router
    router.apply(a, [], {})
    urls = ("http://localhost:1455/", "http://app.localhost/", "http://127.0.0.1:1455/", "http://[::1]:1455/")
    with httpx.Client(proxy=router.local_url, timeout=2, trust_env=False) as client:
        for url in urls:
            with pytest.raises(httpx.HTTPError) as err:
                client.get(url)
            assert not isinstance(err.value, httpx.TimeoutException)
        assert client.get("http://notlocalhost.test/").text == "A"
        router.apply(a, [{"type": "full", "value": "localhost", "action": "proxy", "proxy_id": "b"}], {"b": {"url": b}})
        assert client.get("http://localhost:1455/").text == "B"


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_real_chrome_shows_oauth_callback_url(real_router, installed_chrome, tmp_path, host):
    router, a, _ = real_router
    router.apply(a, [], {})
    browser = launch_chromium(headless=True, proxy={"server": router.local_url}, profile_dir=tmp_path)
    try:
        page = browser.context.pages[0]
        page.goto("http://auth.test/", timeout=5000)
        callback = f"http://{host}:1455/auth/callback?code=fake&state=fake"
        with pytest.raises(PlaywrightError) as err:
            page.goto(callback, timeout=5000)
        assert "net::ERR_" in str(err.value)
        page.wait_for_url("chrome-error://**", wait_until="commit", timeout=5000)
        cdp = browser.context.new_cdp_session(page)
        history = cdp.send("Page.getNavigationHistory")
        assert history["entries"][history["currentIndex"]]["url"] == callback
    finally:
        browser.close()


def test_real_chrome_keeps_page_and_uses_new_route(real_router, installed_chrome, tmp_path):
    router, a, b = real_router
    router.apply(a, [], {})
    browser = launch_chromium(headless=True, proxy={"server": router.local_url}, profile_dir=tmp_path)
    try:
        page = browser.context.pages[0]
        page.goto("http://first.test/", timeout=5000)
        assert page.locator("body").inner_text() == "A"
        router.apply(b, [], {})
        page.goto("http://second.test/", timeout=5000)
        assert page.locator("body").inner_text() == "B"
    finally:
        browser.close()


def test_probe_result_cannot_change_a_replaced_binding(panel):
    c, state, router, probe = panel

    def edit_pool(*args, **kwargs):
        # 短暂释放配置锁探测新代理时，另一次池编辑改变了当前出口。
        save_config(state.config_path, {"saved_proxies": [
            {**POOL[0], "url": "socks5://changed.test:1234"}, POOL[1],
        ]})
        state.reconcile_account_proxies()
        return {"ok": True}

    probe.side_effect = edit_pool
    result = c.patch("/api/accounts/user@example.org?account_type=google", json={"proxy_id": "b"})
    assert result.status_code == 409
    assert db.proxy_usage(state.conn) == {"a": 2}
    assert router.apply.call_args.args[0] == "socks5://changed.test:1234"


def test_write_failure_restores_browser(panel):
    _, state, router, _ = panel

    def fail():
        raise OSError("write error")

    with pytest.raises(OSError):
        state.browser_network.update_binding([("user@example.org", "google")], "b", POOL[1]["url"], fail)
    assert state.browser_network.bound_url() == POOL[0]["url"]
    assert router.apply.call_args.args[0] == POOL[0]["url"]


def test_explicit_proxy_failure_does_not_fall_back(real_router):
    router, a, _ = real_router
    router.apply(a, [], {})
    with local_proxy(b"B") as closed:
        pass
    router.apply(a, RULES, {"b": {"url": closed}})
    with httpx.Client(proxy=router.local_url, trust_env=False, timeout=3) as client:
        with pytest.raises(httpx.HTTPError):
            client.get("http://sub.example.org/")
        assert client.get("http://other.test/").text == "A"


def test_codex_http_inbound_routes_to_bound_socks_proxy():
    if not shutil.which(os.getenv("ACCOUNT_MANAGER_XRAY_BIN", "xray")):
        pytest.skip("设置 ACCOUNT_MANAGER_XRAY_BIN 以运行真实 Xray 测试")
    with local_proxy(b"C") as proxy:
        router = XrayRouter()
        try:
            router.start(http=True)
            router.apply(proxy, [], {})
            assert router.local_url.startswith("http://127.0.0.1:")
            with httpx.Client(proxy=router.local_url, timeout=2, trust_env=False) as client:
                assert client.get("http://offline.test/").text == "C"
        finally:
            router.stop()
