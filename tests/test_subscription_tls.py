"""Loopback integration test for the current Xray core and Trojan TLS."""
from __future__ import annotations

import hashlib
import os
import shutil
import socketserver
import ssl
import subprocess
import threading

import httpx
import pytest

from server import subscription_tls
from server.proxy_subscriptions import ProxySubscriptionManager


@pytest.mark.parametrize("address", ["127.0.0.1", "::1", "10.0.0.1", "169.254.169.254", "::ffff:10.0.0.1"])
def test_certificate_probe_rejects_internal_addresses(address):
    assert not subscription_tls._public_address(address)


def test_real_xray_trojan_tls(tmp_path, monkeypatch):
    xray = shutil.which(os.getenv("ACCOUNT_MANAGER_XRAY_BIN", "xray"))
    if not xray or not shutil.which("openssl"):
        pytest.skip("Xray and openssl are required for the loopback TLS test")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=other.invalid", "-keyout", str(key), "-out", str(cert),
    ], capture_output=True, check=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    names = []
    context.set_servername_callback(lambda sock, name, ctx: names.append(name))
    received = []

    class Trojan(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            try:
                with context.wrap_socket(self.request, server_side=True) as sock:
                    with sock.makefile("rb") as file:
                        auth = file.readline(60)
                        if not auth:
                            return  # Certificate discovery or a rejected handshake.
                        received.append(auth)
                        file.readline(512)  # Trojan CONNECT destination
                        if file.readline(1024).startswith(b"GET "):
                            while file.readline(4096) not in (b"", b"\r\n"):
                                pass
                            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            except OSError:
                pass

    monkeypatch.setattr(subscription_tls, "_public_address", lambda ip: ip == "127.0.0.1")
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Trojan) as server:
        port = server.server_address[1]
        uri = f"trojan://demo@127.0.0.1:{port}?sni=tls.example&allowInsecure=1"
        manager = ProxySubscriptionManager(
            tmp_path, tmp_path / "config.yaml", now_fn=lambda: "now",
            fetch_fn=lambda _: uri, xray_bin=xray,
        )
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            result = manager.create("test", "https://sub.example/list")
            assert not result["last_error"]
            proxy = f"socks5://127.0.0.1:{result['nodes'][0]['local_port']}"
            with httpx.Client(proxy=proxy, timeout=5, trust_env=False) as client:
                assert client.get("http://destination.invalid/").text == "ok"
            assert names == ["tls.example", "tls.example"]
            assert received == [hashlib.sha224(b"demo").hexdigest().encode() + b"\r\n"]
            settings = manager._subscriptions[0]["nodes"][0]["outbound"]["streamSettings"]["tlsSettings"]
            settings["pinnedPeerCertSha256"] = "ff" * 32
            manager._restart_xray()
            with httpx.Client(proxy=proxy, timeout=5, trust_env=False) as client:
                with pytest.raises(httpx.HTTPError):
                    client.get("http://destination.invalid/")
            assert len(names) > 2 and len(received) == 1
        finally:
            manager.stop()
            server.shutdown()
            thread.join(timeout=2)
