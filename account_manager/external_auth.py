"""识别「登录被第三方身份/多因素验证接管」的等待状态，并把后续收尾交给人工一次点击。

学校/企业邮箱在华丽的 SSO 后面：claude.ai 把登录页交给 WorkOS → 学校 IdP（Shibboleth /
Entra / Okta）→ Cisco Duo 之类的二次验证。这些页面不归我们控制，也不该被脚本代答，
所以这里只做两件事：

1. 如实判断「当前停在外部验证，需要人操作」（``detect``），供注册流程和接管浏览器
   提前结束自动步骤、把浏览器留在接管画面里，而不是白等到 90 秒超时再报错；
2. 判断「人已经放行、可以继续了」（``cleared``），让上层接着跑 onboarding / 取 sk。

这里刻意不包含任何代答、自动批准、验证码生成或设备激活的代码：第二个因素由账号
主人自己的设备完成。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlsplit

# 判定为「外部验证页面」的域名片段（主机名后缀级匹配，避免 "duo" 这类短词误伤）。
_PROVIDER_HOSTS: tuple[tuple[str, str], ...] = (
    ("duo", "duosecurity.com"),
    ("duo", "duo.com"),
    ("workos", "workos.com"),
    ("microsoft", "login.microsoftonline.com"),
    ("microsoft", "login.live.com"),
    ("okta", "okta.com"),
    ("okta", "oktapreview.com"),
    ("ping", "pingidentity.com"),
    ("ping", "pingone.com"),
    ("onelogin", "onelogin.com"),
    ("shibboleth", "shibboleth.net"),
    ("shibboleth", "shibboleth"),
    ("auth0", "auth0.com"),
)

# 作为主机名标签出现的 IdP 关键字（学校自建 Shibboleth / CAS / SSO 候常见）。
# 按「整个标签相等」匹配：idp.example.com 命中，notduo.example.com 不命中。
_PROVIDER_LABEL_KEYWORDS: dict[str, str] = {
    "shibboleth": "shibboleth",
    "idp": "sso",
    "sso": "sso",
    "cas": "sso",
    "saml": "sso",
    "duo": "duo",
    "duoauth": "duo",
}

# 页面上与「等你在手机上确认」直接相关的文案。只用来给出人话提示，不作为放行依据。
_PUSH_HINTS = (
    "check for a duo push",
    "duo push",
    "approve with duo mobile",
    "checking for a response from your device",
    "waiting for your approval",
    "pushing to your device",
    "sent a push notification",
)

# 明显还需要人输入的状态：不自动做任何事，只提示。
_INPUT_HINTS = (
    "enter a passcode",
    "passcode",
    "other options",
    "device not working",
    "use another device",
    "choose an authentication method",
    "send me a push",
    "call me",
    "enter a code",
)

REMINDER_INTERVAL_S = 120.0


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def provider_of(url: str) -> str:
    """把 URL 归类到具体的外部验证服务；不是外部验证页时返回空串。"""
    host = _host(url)
    if not host:
        return ""
    for label, suffix in _PROVIDER_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return label
    for word in host.split("."):
        if word in _PROVIDER_LABEL_KEYWORDS:
            return _PROVIDER_LABEL_KEYWORDS[word]
    return ""


def _page_text(page, limit: int = 4000) -> str:
    try:
        return " ".join((page.inner_text("body", timeout=2_000) or "").split()).lower()[:limit]
    except Exception:  # noqa: BLE001 — 页面正在跳转时读不到正文是常态
        return ""


@dataclass(frozen=True)
class ExternalAuth:
    """一次外部验证等待的快照，用来在日志和面板里说清楚「卡在哪、等什么」。"""

    provider: str = ""
    url: str = ""
    title: str = ""
    kind: str = "unknown"  # push / passcode / unknown
    detail: str = ""

    def __bool__(self) -> bool:
        return bool(self.provider)

    @property
    def label(self) -> str:
        return {
            "duo": "Duo",
            "workos": "WorkOS",
            "microsoft": "Microsoft",
            "okta": "Okta",
            "ping": "Ping",
            "onelogin": "OneLogin",
            "shibboleth": "Shibboleth",
            "auth0": "Auth0",
        }.get(self.provider, "外部 SSO")

    def describe(self) -> str:
        what = {
            "push": "等待手机上的推送确认",
            "passcode": "需要输入或选择验证方式",
        }.get(self.kind, "需要人工完成验证")
        return f"{self.label}：{what}"

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "label": self.label,
            "kind": self.kind,
            "detail": self.detail,
            "url": self.url,
            "title": self.title,
            "waiting": True,
            # 最近一次代填的结果，由调用方填写。
            "passcode_result": "",
        }


def _state(page, *, include_claude_redirect: bool) -> ExternalAuth:
    try:
        url = page.url
    except Exception:  # noqa: BLE001
        return ExternalAuth()
    provider = provider_of(url)
    if not provider and include_claude_redirect:
        # claude.ai 自己会停在 /login?sso=… 等 IdP 回跳，这一步同样需要人操作。
        lowered = (url or "").lower()
        if "claude.ai" in lowered and ("sso" in lowered or "saml" in lowered):
            provider = "workos"
    if not provider:
        return ExternalAuth()

    try:
        title = (page.title() or "").strip()
    except Exception:  # noqa: BLE001
        title = ""
    text = _page_text(page)
    if any(hint in text for hint in _INPUT_HINTS):
        kind, detail = "passcode", "页面要求输入验证码或选择验证方式"
    elif any(hint in text for hint in _PUSH_HINTS):
        kind, detail = "push", "已向设备推送确认请求"
    else:
        kind, detail = "unknown", ""
    return ExternalAuth(provider=provider, url=url, title=title, kind=kind, detail=detail)


def detect(page) -> ExternalAuth:
    """当前是否停在外部身份/多因素验证页（含 claude.ai 的 SSO 中转页）。"""
    return _state(page, include_claude_redirect=True)


def detect_page_only(page) -> ExternalAuth:
    """只看当前页面本身（不含 claude.ai 的 SSO 中转页），用于判断「已放行」。"""
    return _state(page, include_claude_redirect=False)


def cleared(page) -> bool:
    """人已经点了放行、页面离开外部验证站，可以继续后面的自动流程。"""
    return not detect_page_only(page).provider


def wait_handoff(
    page,
    *,
    timeout_s: float,
    poll_s: float = 2.0,
    on_waiting=None,
    on_cleared=None,
    on_tick=None,
) -> ExternalAuth | None:
    """在接管浏览器里等人工完成外部验证。

    返回 None 表示已放行（页面离开了 IdP）；返回 ExternalAuth 表示等超时了仍停在验证页。
    ``on_waiting`` 在第一次检测到验证页时调用一次，``on_tick`` 每次轮询都会收到
    (已等待秒数, 当前快照)，用来做面板计时和周期性提醒。
    """
    deadline = time.monotonic() + max(0.0, timeout_s)
    started = time.monotonic()
    announced = False
    while True:
        current = detect_page_only(page)
        if not current.provider:
            if announced and on_cleared is not None:
                on_cleared(int(time.monotonic() - started))
            return None
        if not announced:
            announced = True
            if on_waiting is not None:
                on_waiting(current)
        if on_tick is not None:
            on_tick(int(time.monotonic() - started), current)
        if time.monotonic() >= deadline:
            return current
        try:
            page.wait_for_timeout(max(200.0, poll_s * 1000))
        except Exception:  # noqa: BLE001 — 页面/浏览器已关闭
            return current


# Passcode 输入框的候选选择器：Duo Universal Prompt 与常见 IdP 的命名各不相同，
# 按「越像密码/验证码输入框越靠前」排序。找不到时返回 None，由 UI 让用户手填。
_PASSCODE_SELECTORS = (
    "input[name='passcode']",
    "input#passcode",
    "input[autocomplete='one-time-code']",
    "input[autocomplete='off'][type='text']",
    "input[inputmode='numeric']",
    "input[type='tel']",
    "input[type='text']",
)

_PASSCODE_SUBMIT = (
    "button[type='submit']",
    "button:has-text('Verify')",
    "button:has-text('Submit')",
    "button:has-text('Continue')",
    "button:has-text('Log in')",
)


def _first_visible(page, selectors):
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if locator.count() >= 1 and locator.first.is_visible():
                return locator.first
        except Exception:  # noqa: BLE001 — 页面跳转中定位失败属正常
            continue
    return None


def fill_code(page, code: str) -> bool:
    """把外部验证页的 passcode 填进去并尽量提交。

    纯「代填」：码由账号主人自己的设备产生，这里不生成、不推导、不缓存。返回 False
    表示页面上没有可用的输入框（例如停在「用手机点确认」的推送页）。
    """
    code = (code or "").strip()
    if not code:
        return False
    box = _first_visible(page, _PASSCODE_SELECTORS)
    if box is None:
        return False
    try:
        box.click()
        box.fill("")
        box.press_sequentially(code, delay=40)
    except Exception:  # noqa: BLE001
        return False
    submit = _first_visible(page, _PASSCODE_SUBMIT)
    if submit is not None:
        try:
            submit.click()
        except Exception:  # noqa: BLE001 — 填进去了也算成功，用户仍可手动回车
            pass
    return True
