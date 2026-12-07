"""外部验证提醒：只验证「发什么、什么时候不发」，不真发网络请求。"""
from __future__ import annotations

import json
import threading

from account_manager import notify


class _FakeResponse:
    def __init__(self):
        self.read_bytes = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n):
        self.read_bytes += 1
        return b""


def test_send_posts_json_with_all_field_names(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResponse()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    notify.send("https://ntfy.sh/topic", "标题", "正文", "https://panel/takeover.html")

    assert captured["method"] == "POST"
    assert captured["body"]["title"] == "标题"
    assert captured["body"]["message"] == "正文"
    assert captured["body"]["url"] == "https://panel/takeover.html"
    # 不同服务认不同键名，多余键被忽略即可。
    assert {"body", "text"} <= set(captured["body"])


def test_send_get_puts_fields_in_query(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        return _FakeResponse()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    notify.send("https://example.com/push?token=abc", "标题", "正文",
                "https://panel", method="GET")
    assert captured["method"] == "GET"
    assert captured["url"].startswith("https://example.com/push?token=abc&")
    assert "message=" in captured["url"]


def test_send_async_without_url_does_nothing(monkeypatch):
    called = []
    notify.send_async("", "t", "m", sender=lambda *a, **k: called.append(a))
    assert called == []


def test_send_async_runs_sender_in_background():
    done = threading.Event()
    called = {}

    def sender(url, title, message, link, *, method="POST"):
        called.update(url=url, title=title, message=message, link=link, method=method)
        done.set()

    notify.send_async("https://ntfy.sh/t", "标题", "正文", "https://panel",
                      method="GET", sender=sender)
    assert done.wait(timeout=5)
    assert called["url"] == "https://ntfy.sh/t"
    assert called["method"] == "GET"
    assert called["link"] == "https://panel"


def test_send_async_failure_does_not_raise(capsys):
    done = threading.Event()

    def sender(*a, **k):
        done.set()
        raise OSError("network down")

    notify.send_async("https://ntfy.sh/t", "标题", "正文", sender=sender)
    assert done.wait(timeout=5)
