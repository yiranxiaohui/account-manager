"""外部验证（Duo / SSO）识别的单元测试：只看 URL / 页面文案，不碰真浏览器。"""
from __future__ import annotations

import pytest

from account_manager import external_auth
from account_manager.external_auth import ExternalAuth


class _FakePage:
    """最小页面替身：只实现被识别逻辑用到的三个成员。"""

    def __init__(self, url="", title="", text="", fail_text=False):
        self.url = url
        self._title = title
        self._text = text
        self._fail_text = fail_text
        self.waits = []

    def title(self):
        return self._title

    def inner_text(self, selector, timeout=None):
        assert selector == "body"
        if self._fail_text:
            raise RuntimeError("页面正在跳转")
        return self._text

    def wait_for_timeout(self, ms):
        self.waits.append(ms)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://api-1a2b3c.duosecurity.com/frame/v4/auth/prompt", "duo"),
        ("https://duo.com/", "duo"),
        ("https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "microsoft"),
        ("https://neu.okta.com/app/sso/saml", "okta"),
        ("https://shibboleth.northeastern.edu/idp/profile/SAML2/Redirect/SSO", "shibboleth"),
        ("https://api.workos.com/sso/authorize", "workos"),
        ("https://claude.ai/login?sso=abc", ""),
        ("https://claude.ai/chat", ""),
        ("https://notduo.example.com/", ""),
        ("", ""),
        ("not a url", ""),
    ],
)
def test_provider_of_matches_expected_hosts(url, expected):
    assert external_auth.provider_of(url) == expected


def test_detect_reports_push_waiting():
    page = _FakePage(
        url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt",
        title="Duo Security",
        text="Check for a Duo Push. Pushing to your device…",
    )
    current = external_auth.detect(page)
    assert current
    assert current.provider == "duo"
    assert current.kind == "push"
    assert "推送" in current.describe()


def test_detect_reports_passcode_prompt():
    page = _FakePage(
        url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt",
        title="Duo Security",
        text="Enter a passcode  Other options",
    )
    current = external_auth.detect(page)
    assert current.kind == "passcode"
    assert "验证码" in current.describe() or "验证方式" in current.describe()


def test_detect_survives_unreadable_body():
    page = _FakePage(url="https://idp.example.edu/", fail_text=True)
    current = external_auth.detect(page)
    assert current.provider == "sso"
    assert current.kind == "unknown"


def test_detect_ignores_claude_redirect_when_asked():
    page = _FakePage(url="https://claude.ai/login?sso=abc")
    assert external_auth.detect(page).provider == "workos"
    assert external_auth.detect_page_only(page).provider == ""
    assert external_auth.cleared(page) is True


def test_wait_handoff_returns_when_page_leaves_provider():
    page = _FakePage(url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt")
    waiting, cleared = [], []

    def tick(waited_s, current):
        # 第三次轮询时模拟用户点了 Approve：页面离开 IdP。
        if len(page.waits) >= 2:
            page.url = "https://claude.ai/chat"

    result = external_auth.wait_handoff(
        page,
        timeout_s=30,
        poll_s=0.2,
        on_waiting=waiting.append,
        on_tick=tick,
        on_cleared=cleared.append,
    )
    assert result is None
    assert len(waiting) == 1
    assert len(cleared) == 1


def test_wait_handoff_times_out_still_on_provider():
    page = _FakePage(url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt")

    class _Clock:
        """把 time.monotonic 换成可控时钟，否则这条测试要真等超时。"""

        def __init__(self):
            self.now = 0.0

        def __call__(self):
            self.now += 1.0
            return self.now

    clock = _Clock()
    original = external_auth.time.monotonic
    external_auth.time.monotonic = clock
    try:
        result = external_auth.wait_handoff(page, timeout_s=3, poll_s=0.1)
    finally:
        external_auth.time.monotonic = original
    assert isinstance(result, ExternalAuth)
    assert result.provider == "duo"
    assert page.waits  # 确实轮询过，而不是立刻返回


def test_fill_code_requires_input(monkeypatch):
    page = _FakePage(url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt")
    filled = []

    class _Box:
        def click(self):
            filled.append("click")

        def fill(self, _):
            filled.append("fill")

        def press_sequentially(self, code, delay=None):
            filled.append(("type", code, delay))

    monkeypatch.setattr(external_auth, "_first_visible", lambda p, sels: _Box())
    assert external_auth.fill_code(page, " 123456 ") is True
    assert ("type", "123456", 40) in filled
    assert external_auth.fill_code(page, "   ") is False


def test_fill_code_returns_false_without_input(monkeypatch):
    monkeypatch.setattr(external_auth, "_first_visible", lambda p, sels: None)
    assert external_auth.fill_code(_FakePage(), "123456") is False


def test_external_auth_to_dict_is_json_ready():
    current = ExternalAuth(provider="duo", url="https://x", title="Duo", kind="push")
    payload = current.to_dict()
    assert payload["provider"] == "duo"
    assert payload["waiting"] is True
    assert payload["label"] == "Duo"
