"""用构建后的面板和模拟接口复现快速切换编辑账号时的遮罩问题。"""
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


@pytest.mark.skipif(not (DIST / "index.html").is_file(), reason="先在 web 下执行 bun run build")
@pytest.mark.parametrize("mobile", [False, True])
def test_reopened_sheet_stays_above_its_remounted_overlay(installed_chrome, mobile):
    accounts = [
        {"email": f"editor{i}@example.test", "account_type": "claude", "status": "success"}
        for i in range(2)
    ]

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(path=DIST / "index.html")
        elif path.startswith("/assets/"):
            route.fulfill(path=DIST / "assets" / Path(path).name)
        elif path == "/api/config":
            route.fulfill(json={"panel_password": True})
        elif path == "/api/accounts":
            route.fulfill(json=accounts)
        else:
            route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(
                viewport={"width": 390 if mobile else 1280, "height": 844},
                is_mobile=mobile, has_touch=mobile,
            )
            page.set_default_timeout(5000)
            page.route("**/*", serve)
            page.goto("https://panel.test/#/accounts")
            sheet = page.locator('[data-slot="sheet-content"]')
            overlay = page.locator('[data-slot="sheet-overlay"]')
            # 只暂停抽屉的退出动画，使遮罩先卸载，无需用固定延时碰运气。
            page.add_style_tag(
                content='[data-slot="sheet-content"][data-state="closed"] {animation-play-state: paused}'
            )
            actions = page.get_by_role("columnheader", name="操作")
            expect(actions).to_have_css("position", "static" if mobile else "sticky")
            first = page.get_by_text(accounts[0]["email"], exact=True)
            if mobile:
                first.tap()
            else:
                first.click()
            expect(overlay).to_be_visible()
            sheet.evaluate("el => Promise.all(el.getAnimations().map(a => a.finished))")
            page.keyboard.press("Escape")
            expect(overlay).not_to_be_attached()
            expect(sheet).to_have_attribute("data-state", "closed")
            page.get_by_text(accounts[1]["email"], exact=True).press("Enter")
            expect(overlay).to_be_visible()
            email = page.locator("#edit-email")
            expect(email).to_have_value(accounts[1]["email"])
            email.click()
            expect(email).to_be_focused()

            # 确认弹窗仍需覆盖抽屉，取消后能继续编辑。
            sheet.get_by_role("button", name="删除", exact=True).click()
            page.get_by_role("alertdialog").get_by_role("button", name="取消").click()
            email.click()
        finally:
            browser.close()
