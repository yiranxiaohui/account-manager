from __future__ import annotations

import base64
import json

import pytest

from server.v2ray_subscription import SubscriptionParseError, parse_subscription


def _vmess() -> str:
    value = {
        "ps": "东京",
        "add": "vmess.example",
        "port": 443,
        "id": "11111111-1111-1111-1111-111111111111",
        "aid": 0,
        "net": "ws",
        "host": "vmess.example",
        "path": "/edge",
        "tls": "tls",
    }
    return "vmess://" + base64.b64encode(json.dumps(value).encode()).decode()


def test_parses_uri_and_clash_nodes():
    text = "\n".join([
        _vmess(),
        "vless://11111111-1111-1111-1111-111111111111@vless.example:443?security=reality&type=grpc&sni=example.com&pbk=public&sid=01",
        "trojan://secret@trojan.example:443?sni=example.com#东京 Trojan",
    ])
    nodes = parse_subscription(text)

    assert [node.protocol for node in nodes] == ["vmess", "vless", "trojan"]
    assert nodes[0].name == "东京"
    assert nodes[1].outbound["streamSettings"]["security"] == "reality"
    assert nodes[2].outbound["settings"]["servers"][0]["password"] == "secret"


def test_parses_base64_shadowsocks_and_clash_yaml():
    uri = "ss://" + base64.urlsafe_b64encode(b"aes-128-gcm:pass@example:8388").decode().rstrip("=") + "#SS"
    assert parse_subscription(uri)[0].protocol == "shadowsocks"

    clash = """
proxies:
  - name: "VLESS WS"
    type: vless
    server: example.com
    port: 443
    uuid: 11111111-1111-1111-1111-111111111111
    tls: true
    network: ws
    ws-opts:
      path: /chat
"""
    node = parse_subscription(clash)[0]
    assert node.name == "VLESS WS"
    assert node.outbound["streamSettings"]["security"] == "tls"
    assert node.outbound["streamSettings"]["wsSettings"]["path"] == "/chat"


def test_unsupported_or_empty_subscription_is_rejected():
    with pytest.raises(SubscriptionParseError):
        parse_subscription("https://example.com/just-a-web-page")


def test_trojan_implicit_tls_keeps_transport_and_certificate_options():
    doc = """
proxies:
  - name: demo
    type: trojan
    server: host.example
    port: 443
    password: 'a/b@c'
    sni: tls.example
    skip-cert-verify: true
    alpn: [http/1.1]
    client-fingerprint: chrome
    network: ws
    ws-opts: {path: /demo}
"""
    node, = parse_subscription(doc)
    assert node.pin_tls and node.legacy_node_id
    assert node.outbound["settings"]["servers"][0]["password"] == "a/b@c"
    stream = node.outbound["streamSettings"]
    assert stream["security"] == "tls" and stream["wsSettings"]["path"] == "/demo"
    assert stream["tlsSettings"] == {
        "serverName": "tls.example", "alpn": ["http/1.1"], "fingerprint": "chrome",
    }


def test_strict_tls_and_different_server_names_remain_distinct():
    uri = "trojan://demo@host.example:443?sni="
    nodes = parse_subscription("\n".join([
        uri + "one.example", uri + "two.example", uri + "one.example&allowInsecure=1",
        uri + "one.example&allowInsecure=0",
    ]))
    assert [node.pin_tls for node in nodes] == [False, False, True]
    assert len({node.node_id for node in nodes}) == 3
    assert all("allowInsecure" not in json.dumps(node.outbound) for node in nodes)
    assert nodes[0].outbound["streamSettings"]["tlsSettings"] == {"serverName": "one.example"}
