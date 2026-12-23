"""pytest 共享 fixture。"""

from __future__ import annotations

import pytest

from account_manager import anymail

BASE_URL = "https://mail.test"


@pytest.fixture(scope="session")
def installed_chrome():
    """真实浏览器测试使用生产同款 Chrome；CI 缺失浏览器或启动失败必须报错。"""
    import os
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as driver:
        try:
            chrome = driver.chromium.launch(
                channel="chrome", headless=True,
                proxy={"server": "socks5://127.0.0.1:9"},
            )
        except Error as exc:
            if not os.environ.get("CI") and "distribution 'chrome' is not found" in str(exc):
                pytest.skip("需要 Google Chrome Stable：uv run playwright install chrome")
            raise
        chrome.close()


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch):
    """禁止测试读取真实 .env。"""
    monkeypatch.setattr(anymail, "load_dotenv", lambda *a, **k: None)


@pytest.fixture
def client():
    return anymail.AnyMailClient(
        base_url=BASE_URL,
        api_key="ak_test",
        domain="mail.test",
    )


@pytest.fixture(autouse=True)
def _no_timezone_lookup(monkeypatch):
    """出口时区查询会真的联网（经代理），测试里一律视为查不到。"""
    from account_manager import browser

    monkeypatch.setattr(browser, "lookup_timezone", lambda *a, **k: None)


class FakeChromiumSession:
    def __init__(self, browser="BROWSER"):
        self.browser = browser
        self.closed = False

    def close(self):
        self.closed = True


class FakeVirtualDisplay:
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.name = None
        self.stopped = False
        FakeVirtualDisplay.instances.append(self)

    def start(self):
        self.name = ":150"
        return self

    def stop(self):
        self.stopped = True


@pytest.fixture
def fake_chromium(monkeypatch):
    """替换 launch_chromium / VirtualDisplay，记录启动参数；不拉起真实浏览器。"""
    from account_manager import browser

    seen: dict = {}

    def _launch(**kwargs):
        seen.update(kwargs)
        seen["session"] = FakeChromiumSession()
        return seen["session"]

    FakeVirtualDisplay.instances = []
    seen["displays"] = FakeVirtualDisplay.instances
    monkeypatch.setattr(browser, "launch_chromium", _launch)
    monkeypatch.setattr(browser, "VirtualDisplay", FakeVirtualDisplay)
    return seen
