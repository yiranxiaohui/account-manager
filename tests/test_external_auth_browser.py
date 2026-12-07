"""真实 Chrome：外部验证页（Duo / SSO）的识别、放行判断与 passcode 代填。

不起 Xvfb、不联网：用 Playwright 的 route 拦截，把真实域名（duosecurity.com /
workos.com / claude.ai）映射到本地假响应，这样域名判定与页面文案解析都走真代码。
"""
from __future__ import annotations

from playwright.sync_api import sync_playwright

from account_manager import external_auth

DUO_PUSH = "<title>Duo Security</title><h1>Check for a Duo Push</h1><p>Pushing to your device…</p>"
DUO_PASS = (
    "<title>Duo Security</title><h1>Enter a passcode</h1>"
    "<input name='passcode' autocomplete='one-time-code'>"
    "<button type='submit'>Verify</button>"
)
WORKOS = "<title>Sign in</title><h1>Continue with your organization</h1>"
CLAUDE = "<title>Claude</title><h1>Chat</h1>"

PAGES = {
    "api-1a2b.duosecurity.com": DUO_PUSH,
    "login.microsoftonline.com": WORKOS,
    "claude.ai": CLAUDE,
}


def _launch(playwright):
    return playwright.chromium.launch(channel="chrome", headless=True)


def _serve(context, pages=None):
    """按主机名返回假响应；pages 可覆盖单条。"""
    mapping = dict(PAGES)
    mapping.update(pages or {})

    def handler(route, request):
        host = request.url.split("/")[2].split(":")[0]
        body = mapping.get(host, "<title>other</title>")
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

    context.route("**/*", handler)


def test_real_browser_detects_duo_push_and_passcode(installed_chrome):
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            context = browser.new_context()
            _serve(context)
            page = context.new_page()

            page.goto("https://api-1a2b.duosecurity.com/frame/v4/auth/prompt")
            push = external_auth.detect(page)
            assert push.provider == "duo"
            assert push.kind == "push"
            assert "推送" in push.describe()

            page.goto("https://login.microsoftonline.com/common/oauth2/authorize")
            other = external_auth.detect(page)
            assert other.provider == "microsoft"
            assert other.kind == "unknown"
        finally:
            browser.close()


def test_real_browser_passcode_fill_and_release(installed_chrome):
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            context = browser.new_context()
            _serve(context, {"api-1a2b.duosecurity.com": DUO_PASS})
            page = context.new_page()

            page.goto("https://api-1a2b.duosecurity.com/frame/v4/auth/prompt")
            state = external_auth.detect(page)
            assert state.kind == "passcode"
            assert external_auth.cleared(page) is False

            # 面板递进来的码只是被填进去，系统不生成、不缓存。
            assert external_auth.fill_code(page, "123456") is True
            assert page.eval_on_selector("input[name='passcode']", "e => e.value") == "123456"

            page.goto("https://claude.ai/chat")
            assert external_auth.cleared(page) is True
            assert external_auth.detect(page).provider == ""
        finally:
            browser.close()


def test_real_browser_wait_handoff_returns_after_navigation(installed_chrome):
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            context = browser.new_context()
            _serve(context)
            page = context.new_page()
            page.goto("https://api-1a2b.duosecurity.com/frame/v4/auth/prompt")

            ticks = []

            def tick(waited_s, current):
                ticks.append(waited_s)
                if len(ticks) >= 2:
                    # 模拟用户在手机上点了 Approve 后页面自行跳走。
                    page.goto("https://claude.ai/chat")

            waited = external_auth.wait_handoff(
                page, timeout_s=30, poll_s=0.05, on_tick=tick,
            )
            assert waited is None
            assert ticks
            assert external_auth.cleared(page) is True
        finally:
            browser.close()
