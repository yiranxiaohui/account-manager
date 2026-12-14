from __future__ import annotations

import json
import sys
import textwrap

import respx

from account_manager import __version__
from server import subscription_tls
from server.config_store import load_config, save_config
from server.proxy_subscriptions import ProxySubscriptionManager


def _fake_xray(tmp_path):
    path = tmp_path / "fake-xray"
    path.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import signal, time
        signal.signal(signal.SIGTERM, lambda *_: raise_system_exit())
        def raise_system_exit():
            raise SystemExit(0)
        while True:
            time.sleep(1)
    """), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@respx.mock
def test_fetch_advertises_clash_support_on_subscription_requests():
    url = "https://sub.example/list"
    route = respx.get(url).respond(200, text="proxies: []")

    assert ProxySubscriptionManager._fetch(url) == "proxies: []"
    assert route.calls.last.request.headers["User-Agent"] == f"AccountManager/{__version__} (Clash compatible)"


def test_refresh_keeps_local_proxy_id_and_port(tmp_path):
    config_path = tmp_path / "config.yaml"
    save_config(config_path, {})
    vmess = "vmess://eyJwcyI6ICJub2RlIiwgImFkZCI6ICJleGFtcGxlLmNvbSIsICJwb3J0IjogNDQzLCAiaWQiOiAiMTExMTExMTEtMTExMS0xMTExLTExMTEtMTExMTExMTExMTExIiwgImFpZCI6IDAsICJuZXQiOiAidGNwIiwgInRscyI6ICJ0bHMifQ=="
    manager = ProxySubscriptionManager(
        tmp_path,
        config_path,
        now_fn=lambda: "2026-12-11T00:00:00Z",
        xray_bin=_fake_xray(tmp_path),
        fetch_fn=lambda _: vmess,
    )
    try:
        first = manager.create("机场", "https://sub.example/list", interval=60)
        first_node = first["nodes"][0]
        assert first_node["proxy_id"]
        assert first_node["local_port"]
        assert load_config(config_path).saved_proxies[0]["source"] == "subscription"

        second = manager.refresh(first["id"])
        second_node = second["nodes"][0]
        assert second_node["proxy_id"] == first_node["proxy_id"]
        assert second_node["local_port"] == first_node["local_port"]
    finally:
        manager.stop()


def test_delete_rejects_nodes_in_use(tmp_path):
    config_path = tmp_path / "config.yaml"
    save_config(config_path, {})
    manager = ProxySubscriptionManager(
        tmp_path,
        config_path,
        now_fn=lambda: "2026-12-11T00:00:00Z",
        xray_bin=_fake_xray(tmp_path),
        fetch_fn=lambda _: "vless://11111111-1111-1111-1111-111111111111@example.com:443",
        usage_fn=lambda: {"used": ["a@example.com"]},
    )
    try:
        item = manager.create("机场", "https://sub.example/list")
        manager._subscriptions[0]["nodes"][0]["proxy_id"] = "used"
        manager._save()
        try:
            manager.delete(item["id"])
        except ValueError as exc:
            assert "账号使用" in str(exc)
        else:
            raise AssertionError("删除已绑定节点没有被拒绝")
    finally:
        manager.stop()


def test_upgrade_trojan_reuses_ids_and_ports_and_keeps_pins_on_restart(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    uri = "trojan://demo@host.example:443"
    xray = _fake_xray(tmp_path)
    options = dict(now_fn=lambda: "now", xray_bin=xray, fetch_fn=lambda _: uri)
    manager = ProxySubscriptionManager(tmp_path, cfg, **options)
    try:
        old, = manager.create("demo", "https://sub.example/list")["nodes"]
    finally:
        manager.stop()

    uri += "?sni=tls.example&allowInsecure=1"
    manager = ProxySubscriptionManager(tmp_path, cfg, **options)
    monkeypatch.setattr(subscription_tls, "_read_pin", lambda _: "ab" * 32)
    try:
        item = manager.refresh(manager.list()[0]["id"])
        node, = item["nodes"]
        assert old["proxy_id"] == node["proxy_id"] and old["local_port"] == node["local_port"]
        assert node["active"] and not item["last_error"]
        assert load_config(cfg).saved_proxies[0]["id"] == old["proxy_id"]
        assert "ab" * 32 not in json.dumps(item)
    finally:
        manager.stop()

    manager = ProxySubscriptionManager(tmp_path, cfg, **options)
    def unexpected_request(_):
        raise AssertionError("A cached pin must not be silently replaced")
    monkeypatch.setattr(subscription_tls, "_read_pin", unexpected_request)
    try:
        assert manager.refresh(item["id"])["nodes"] == [node]
        outbound = manager._xray_config()["outbounds"][0]
        assert outbound["streamSettings"]["tlsSettings"] == {
            "serverName": "tls.example", "pinnedPeerCertSha256": "ab" * 32,
        }
    finally:
        manager.stop()


def test_missing_pin_is_isolated_and_retried(tmp_path, monkeypatch):
    def fail(_):
        raise ValueError("unavailable")
    monkeypatch.setattr(subscription_tls, "_read_pin", fail)
    text = "trojan://demo@host.example:443?allowInsecure=1\ntrojan://demo@second.example:443"
    manager = ProxySubscriptionManager(
        tmp_path, tmp_path / "config.yaml", now_fn=lambda: "now",
        xray_bin=_fake_xray(tmp_path), fetch_fn=lambda _: text,
    )
    try:
        item = manager.create("demo", "https://sub.example/list")
        first, second = item["nodes"]
        assert not first["active"] and second["active"]
        assert "TLS" in item["last_error"]
        assert [i["port"] for i in manager._xray_config()["inbounds"]] == [second["local_port"]]
        monkeypatch.setattr(subscription_tls, "_read_pin", lambda _: "cd" * 32)
        updated = manager.refresh(item["id"])
        assert not updated["last_error"]
        assert updated["nodes"] == [{**first, "active": True}, second]
    finally:
        manager.stop()
