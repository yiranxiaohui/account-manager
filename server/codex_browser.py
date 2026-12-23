"""Read the quota loaded by the official dashboard in the account's Chrome context."""
from contextlib import ExitStack, suppress
from time import time
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

from account_manager.browser import launch_chromium
from account_manager.fingerprint import profile_for
from server.browser_network import BrowserNetwork
from server.codex_quota import CodexError, summary

DASHBOARD = "https://chatgpt.com/codex/settings/usage"
USAGE_PATH = "/backend-api/wham/usage"
LOGIN_REQUIRED = "请在该 ChatGPT 账号的接管浏览器中登录，然后重新查询额度"


def _matches(request, path):
    url = urlsplit(request.url)
    return (url.scheme == "https" and url.netloc == "chatgpt.com" and url.path == path
            and request.method == "GET")


def dashboard_summary(payload, email, profile=None):
    if not isinstance(payload, dict) or "rate_limit" not in payload:
        raise CodexError("官方用量页尚未返回可识别的 Codex 额度")
    profile = profile or {}
    if (not payload.get("email") and payload.get("user_id") and profile.get("id")
            and payload["user_id"] != profile["id"]):
        raise CodexError("用量与浏览器登录身份不一致，请在接管画面核对账号")
    identities = [item for item in (payload.get("email"), profile.get("email")) if item]
    if not identities or any(not isinstance(item, str) or item.strip().casefold() != email.casefold()
                             for item in identities):
        raise CodexError("无法确认用量属于该邮箱，请在接管浏览器中核对当前 ChatGPT 账号")

    limit = payload["rate_limit"]
    if limit is not None and (not isinstance(limit, dict)
                              or not {"primary_window", "secondary_window"}.intersection(limit)):
        raise CodexError("官方用量页返回的额度格式异常")
    bucket = {"planType": payload.get("plan_type"), "primary": None, "secondary": None}
    for name in ("primary", "secondary"):
        window = (limit or {}).get(name + "_window")
        if window is None:
            continue
        if not isinstance(window, dict):
            raise CodexError("官方用量页返回的额度窗口格式异常")
        seconds = window.get("limit_window_seconds")
        if type(seconds) is not int or seconds <= 0:
            raise CodexError("官方用量页返回的窗口时长异常")
        if seconds % 60 == 0:
            reset = window.get("reset_at")
            delay = window.get("reset_after_seconds")
            if reset is None and type(delay) is int and delay >= 0:
                reset = int(time()) + delay
            bucket[name] = {
                "windowDurationMins": seconds // 60,
                "usedPercent": window.get("used_percent"),
                "resetsAt": reset,
            }
    plan, usage = summary({}, {"rateLimits": bucket})
    return plan, {**usage, "via": "browser"}


def read_dashboard(context, email):
    try:
        page = context.new_page()
    except PlaywrightError:
        raise CodexError("浏览器已关闭，请重新打开该账号后查询") from None
    # 等整条请求结束，确保读取响应体也受查询超时限制。
    profile_requests = []

    def remember_profile(request):
        if _matches(request, "/backend-api/me"):
            profile_requests.append(request)

    try:
        page.on("requestfinished", remember_profile)
        with page.expect_event("requestfinished", predicate=lambda r: _matches(r, USAGE_PATH),
                               timeout=23000) as result:
            nav = page.goto(DASHBOARD, wait_until="commit", timeout=18000)
            if nav and nav.status in (401, 403):
                raise CodexError(LOGIN_REQUIRED if nav.status == 401 else "用量页要求验证，请在接管浏览器中打开官方用量页")
            if urlsplit(page.url).hostname == "auth.openai.com":
                raise CodexError(LOGIN_REQUIRED)
        response = result.value.response()
        if response is None:
            raise CodexError("无法读取官方用量页的响应")
        if response.status == 401:
            raise CodexError(LOGIN_REQUIRED)
        if response.status != 200:
            raise CodexError(f"官方用量页返回 HTTP {response.status}，请稍后重试")
        payload = response.json()
        if isinstance(payload, dict) and not payload.get("email") and not profile_requests:
            with suppress(PlaywrightTimeout):
                page.wait_for_event("requestfinished", predicate=lambda r: _matches(r, "/backend-api/me"), timeout=2500)
        profile = None
        if profile_requests:
            with suppress(ValueError, PlaywrightError):
                response = profile_requests[-1].response()
                if response and response.ok:
                    data = response.json()
                    if isinstance(data, dict):
                        profile = {"email": data.get("email"), "id": data.get("id")}
        return dashboard_summary(payload, email, profile)
    except PlaywrightTimeout:
        raise CodexError("未能在用量页读取额度，请在该账号的接管浏览器中检查登录和用量页") from None
    except (PlaywrightError, ValueError):
        raise CodexError("无法读取官方用量页，请检查该账号的浏览器和代理") from None
    finally:
        with suppress(PlaywrightError):
            page.close()


def read_saved_dashboard(profile_dir, row, config):
    if not profile_dir or not (profile_dir / "Local State").is_file():
        raise CodexError(LOGIN_REQUIRED)
    # Private router, with the same binding and routing rules as interactive Chrome.
    with ExitStack() as stack:
        network = BrowserNetwork(config)
        proxy = network.start(row["email"], "chatgpt", row.get("proxy_id") or "", row.get("proxy") or "")
        stack.callback(network.stop)
        if network.status()["blocked"]:
            raise CodexError("账号绑定的代理已停用或不存在")
        try:
            session = launch_chromium(
                headless=True, profile_dir=profile_dir, proxy={"server": proxy},
                device=profile_for(row["email"]),
            )
        except (PlaywrightError, OSError, ValueError):
            raise CodexError("无法打开此账号的 Chrome 资料，请确认浏览器可用后重试") from None
        stack.callback(session.close)
        return read_dashboard(session.context, row["email"])
