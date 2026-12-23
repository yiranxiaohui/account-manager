"""网页导航失败不能销毁可供手动刷新、继续操作的接管浏览器。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from server import takeover_browser
from server.takeover import TakeoverError, TakeoverManager


@pytest.fixture
def takeover(monkeypatch):
    # 这里测试的是 Playwright 接管（原生模式见 test_native_chrome_takeover.py）。
    monkeypatch.setenv("ACCOUNT_MANAGER_NATIVE_CHROME", "0")
    session = Mock()
    context = session.context
    context.pages = []
    context.cookies.return_value = []
    page = context.new_page.return_value
    page.context = context
    context.browser = session.browser
    page.is_closed.return_value = False
    session.browser.is_connected.return_value = True
    relay = Mock()
    monkeypatch.setattr(
        takeover_browser, "build_proxy_options",
        lambda *args, **kwargs: ({"server": "socks5://127.0.0.1:1"}, relay, None),
    )
    monkeypatch.setattr(takeover_browser, "launch_chromium", lambda **kwargs: session)
    prefill = Mock()
    monkeypatch.setattr(takeover_browser, "_prefill_login_email", prefill)
    log = Mock()
    monkeypatch.setattr(takeover_browser, "log", log)
    launcher = Mock()
    manager = TakeoverManager(
        now_fn=lambda: "2026-11-07T00:00:00Z",
        launcher=launcher,
        wait_display_fn=lambda display: None,
        wait_web_fn=lambda host, port: None,
        clear_display_fn=lambda display: None,
        initialize_display_fn=lambda display, *args: None,
        window_fitter_fn=lambda display: Mock(),
    )
    yield SimpleNamespace(
        session=session, context=context, page=page, relay=relay,
        prefill=prefill, log=log, launcher=launcher, manager=manager,
    )
    manager.stop()


@pytest.mark.parametrize("page_timeout", [False, True])
def test_account_start_reports_stages_in_execution_order(takeover, page_timeout):
    stages = []
    if page_timeout:
        takeover.page.goto.side_effect = PlaywrightTimeoutError("timeout")
    takeover.manager.start(email="a@example.com", session_key="sk-test", on_stage=stages.append)

    expected = ["display", "stream", "network", "browser", "session", "page"]
    if page_timeout:
        expected.append("page_unavailable")
    assert stages == expected + ["window"]


def test_launch_timeout_releases_resources_and_allows_retry(takeover, monkeypatch, tmp_path):
    takeover.manager.profiles_dir = tmp_path
    profile = takeover.manager.profile_path("a@example.com")
    profile.mkdir()
    marker = profile / "existing-data"
    marker.write_text("saved")
    launch = Mock(side_effect=[PlaywrightTimeoutError("private browser diagnostics"), takeover.session])
    monkeypatch.setattr(takeover_browser, "launch_chromium", launch)
    stages = []
    with pytest.raises(TakeoverError, match="Chrome 启动超时（30 秒）") as error:
        takeover.manager.start(email="a@example.com", session_key="sk-test", on_stage=stages.append)
    assert "private browser diagnostics" not in str(error.value)
    assert isinstance(error.value.__cause__, takeover_browser.BrowserLaunchTimeout)
    assert launch.call_args.kwargs["timeout_ms"] == 30_000
    assert stages[-1] == "browser"
    assert takeover.manager.status()["running"] is False
    takeover.relay.stop.assert_called_once()
    assert takeover.launcher.spawn.return_value.terminate.call_count == 2
    assert marker.read_text() == "saved"
    takeover.manager.start(email="a@example.com", session_key="sk-test")
    assert takeover.manager.status()["running"] is True
    assert takeover.page.goto.call_args.kwargs["timeout"] == 45_000


@pytest.mark.parametrize("mode", ["account", "manual"])
@pytest.mark.parametrize("error_type,message", [
    (PlaywrightTimeoutError, "Page.goto: Timeout 45000ms exceeded."),
    (PlaywrightError, "Page.goto: net::ERR_CONNECTION_CLOSED at https://claude.ai/"),
    (PlaywrightError, "Page.goto: net::ERR_PROXY_CONNECTION_FAILED"),
])
def test_navigation_failure_keeps_takeover_running(takeover, mode, error_type, message):
    takeover.page.goto.side_effect = error_type(message)
    takeover.manager.start(
        email="a@example.com", session_key="sk-test" if mode == "account" else "",
        mode=mode, login_email="a@example.com",
    )

    assert takeover.manager.status()["running"] is True
    takeover.session.close.assert_not_called()
    takeover.relay.stop.assert_not_called()
    takeover.launcher.spawn.return_value.terminate.assert_not_called()
    takeover.prefill.assert_not_called()
    assert any("可在接管画面中手动刷新" in call.args[0] for call in takeover.log.call_args_list)
    if mode == "account":
        assert takeover.context.add_cookies.call_args.args[0][0]["value"] == "sk-test"
    else:
        takeover.context.cookies.assert_not_called()
        takeover.context.add_cookies.assert_not_called()

    takeover.manager.stop()
    takeover.session.close.assert_called_once()
    takeover.relay.stop.assert_called_once()
    # Xvfb 与 Selkies 各结束一次（Mock 启动器两次返回同一个进程对象）。
    assert takeover.launcher.spawn.return_value.terminate.call_count == 2


@pytest.mark.parametrize("failure", ["read_cookies", "cookies", "page_closed", "browser_disconnected"])
def test_unusable_browser_still_fails_and_cleans_up(takeover, failure):
    error = PlaywrightError("browser setup failed")
    if failure == "read_cookies":
        takeover.context.cookies.side_effect = error
    elif failure == "cookies":
        takeover.context.add_cookies.side_effect = error
    else:
        takeover.page.goto.side_effect = error
        if failure == "page_closed":
            takeover.page.is_closed.return_value = True
        else:
            takeover.session.browser.is_connected.return_value = False

    with pytest.raises(TakeoverError, match="browser setup failed"):
        takeover.manager.start(email="a@example.com", session_key="sk-test")

    assert takeover.manager.status()["running"] is False
    takeover.session.close.assert_called_once()
    takeover.relay.stop.assert_called_once()
    # Xvfb 与 Selkies 各结束一次（Mock 启动器两次返回同一个进程对象）。
    assert takeover.launcher.spawn.return_value.terminate.call_count == 2


def test_manual_login_prefills_email_after_successful_navigation(takeover):
    takeover.manager.start(
        email="", session_key="", mode="manual", login_email="a@example.com",
    )
    assert takeover.manager.status()["running"] is True
    takeover.prefill.assert_called_once_with(takeover.page, "a@example.com")


@pytest.mark.parametrize("domain", [".claude.ai", "claude.ai"])
def test_matching_account_cookie_is_not_rewritten(takeover, domain):
    takeover.context.cookies.return_value = [{
        "name": "sessionKey", "value": "sk-test", "domain": domain, "path": "/",
        "expires": 2_000_000_000, "secure": True, "httpOnly": True, "sameSite": "Strict",
    }]

    takeover.manager.start(email="a@example.com", session_key="sk-test")

    takeover.context.clear_cookies.assert_not_called()
    takeover.context.add_cookies.assert_not_called()
    takeover.page.goto.assert_called_once()


@pytest.mark.parametrize("existing", [
    [],
    [{"name": "sessionKey", "value": "sk-old", "domain": ".claude.ai", "path": "/"}],
    [{"name": "sessionKey", "value": "sk-test", "domain": ".claude.ai", "path": "/api"}],
    [{"name": "sessionKey", "value": "sk-test", "domain": "other.test", "path": "/"}],
])
def test_missing_root_credential_is_injected_before_navigation(takeover, existing):
    takeover.context.cookies.return_value = existing

    def check_login_cookie(*args, **kwargs):
        cookie = takeover.context.add_cookies.call_args.args[0][0]
        assert cookie["value"] == "sk-test"
        assert cookie["domain"] == ".claude.ai" and cookie["path"] == "/"
        assert cookie["secure"] and cookie["httpOnly"]

    takeover.page.goto.side_effect = check_login_cookie
    takeover.manager.start(email="a@example.com", session_key="sk-test")
    takeover.context.add_cookies.assert_called_once()


def test_only_conflicting_claude_login_cookies_are_removed(takeover):
    takeover.context.cookies.return_value = [
        {"name": "sessionKey", "value": "sk-test", "domain": ".claude.ai", "path": "/"},
        {"name": "sessionKey", "value": "sk-old", "domain": "claude.ai", "path": "/"},
        {"name": "sessionKey", "value": "sk-old", "domain": ".claude.ai", "path": "/api"},
        {"name": "sessionKey", "value": "other", "domain": "other.test", "path": "/"},
        {"name": "sessionKey", "value": "other", "domain": "notclaude.ai", "path": "/"},
        {"name": "__cf_bm", "value": "keep", "domain": ".claude.ai", "path": "/"},
    ]
    takeover.manager.start(email="a@example.com", session_key="sk-test")

    assert [call.kwargs for call in takeover.context.clear_cookies.call_args_list] == [
        {"name": "sessionKey", "domain": "claude.ai", "path": "/"},
        {"name": "sessionKey", "domain": ".claude.ai", "path": "/api"},
    ]
    takeover.context.add_cookies.assert_not_called()


def test_chatgpt_uses_separate_persistent_profile(takeover, tmp_path, monkeypatch):
    manager = takeover.manager
    manager.profiles_dir = tmp_path
    launch = Mock(return_value=takeover.session)
    monkeypatch.setattr(takeover_browser, "launch_chromium", launch)
    paths = []
    for email in ("A@example.com", "b@example.com", "a@example.com"):
        manager.start(email="", login_email=email, mode="chatgpt", session_key="")
        paths.append(launch.call_args.kwargs["profile_dir"])
        assert paths[-1] != manager.profile_path(email)
        assert manager.status()["profile_email"] == email
        assert takeover.page.goto.call_args.args == ("https://chatgpt.com/",)
        with pytest.raises(TakeoverError, match="ChatGPT"):
            manager.read_session_key()
        manager.stop()
    assert paths[0] == paths[2] != paths[1]
    takeover.context.cookies.assert_not_called()
    takeover.context.add_cookies.assert_not_called()


def test_google_uses_separate_persistent_profile(takeover, tmp_path, monkeypatch):
    manager = takeover.manager
    manager.profiles_dir = tmp_path
    launch = Mock(return_value=takeover.session)
    monkeypatch.setattr(takeover_browser, "launch_chromium", launch)

    manager.start(email="", login_email="A@example.com", mode="google", session_key="")
    try:
        profile = launch.call_args.kwargs["profile_dir"]
        assert profile == manager.profile_path("a@example.com", provider="google")
        assert profile != manager.profile_path("a@example.com")
        assert manager.status()["profile_email"] == "A@example.com"
        assert takeover.page.goto.call_args.args == ("https://accounts.google.com/",)
        with pytest.raises(TakeoverError, match="Google"):
            manager.read_session_key()
    finally:
        manager.stop()
