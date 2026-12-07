"""外部验证等待时发一条提醒（可选）。

浏览器在等人工点确认时，人往往不在面板前面——把他叫回来比什么都重要。这里只做
「发一个 HTTP 请求」，不绑定具体服务：JSON webhook 覆盖 ntfy / Gotify / Bark /
企业微信机器人（部分需要自建转发）等，也可以用 ``method=get`` 走 ``?title=&message=``
的简单接口。

发送永远在后台线程里做，失败只写日志：提醒发不出去不能影响登录本身。
"""
from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request

from account_manager.console import log

DEFAULT_TIMEOUT_S = 10.0


def _payload(title: str, message: str, link: str) -> dict:
    # 多个键名是刻意的：不同服务认不同字段，多余的键通常被忽略。
    return {
        "title": title,
        "message": message,
        "body": message,
        "text": f"{title}\n{message}",
        "url": link,
    }


def post_json(url: str, title: str, message: str, link: str = "",
              timeout: float = DEFAULT_TIMEOUT_S) -> None:
    body = json.dumps(_payload(title, message, link), ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 — 用户配置的地址
        resp.read(1)


def post_form(url: str, title: str, message: str, link: str = "",
              timeout: float = DEFAULT_TIMEOUT_S) -> None:
    """走查询参数的简单接口（如 ``https://api.day.app/<key>/?title=&body=`` 风格的转发）。"""
    params = {"title": title, "message": message, "body": message, "url": link}
    separator = "&" if urllib.parse.urlsplit(url).query else "?"
    full = url + separator + urllib.parse.urlencode(params)
    request = urllib.request.Request(full, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 — 用户配置的地址
        resp.read(1)


def send(url: str, title: str, message: str, link: str = "", *, method: str = "POST",
         timeout: float = DEFAULT_TIMEOUT_S) -> None:
    if method.upper() == "GET":
        post_form(url, title, message, link, timeout=timeout)
    else:
        post_json(url, title, message, link, timeout=timeout)


def send_async(url: str, title: str, message: str, link: str = "", *,
               method: str = "POST", sender=None) -> None:
    """后台发一条提醒；没有配置地址时直接返回。"""
    if not url:
        return
    send_fn = sender or send

    def _run():
        try:
            send_fn(url, title, message, link, method=method)
            log(f"已发送提醒：{title}")
        except Exception as exc:  # noqa: BLE001 — 提醒失败只记日志
            log(f"发送提醒失败（{type(exc).__name__}）：{exc}")

    threading.Thread(target=_run, name="account-manager-notify", daemon=True).start()
