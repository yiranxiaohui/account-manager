"""FastAPI：路由 + SSE + 静态托管。薄，活派给 config_store/db/runner/auth。"""
from __future__ import annotations

from dataclasses import replace

import asyncio
import json
import secrets
import httpx
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from account_manager import flow, proxy_probe
from account_manager import plan as plan_mod
from account_manager.accounts import AccountRecord
from account_manager.anymail import AnyMailAccessError, AnyMailClient
from account_manager.console import log
from account_manager.oauth import OAuthError
from account_manager.proxy_pool import ProxyPool, XuiNode
from account_manager.session_check import inspect_session, query_org_usage
from account_manager.xui import XuiClient
from server import (
    account_plan, account_proxy, account_usage, auth, db, export, oauth_acquire, open_api,
    sk_import, sub2api,
    sub2api_proxies,
)
from server.codex_browser import read_saved_dashboard
from server.codex_quota import CodexError, login_events
from server.config_store import CONFIG_LOCK, save_config, to_dict
from server.deps import AppState, default_now
from server.runner import RunnerBusy
from server.takeover import PROFILE_ONLY_PROVIDERS, TakeoverBusy, TakeoverError
from server.takeover_browser import BrowserLaunchTimeout
from server.android import AndroidBusy, AndroidError
from server.android_sdk import InstallError as AndroidInstallError
from server.proxy_subscriptions import ProxySubscriptionError
from server.xray_router import RoutingError

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"

def _external_auth_notify(cfg, email: str) -> dict:
    """外部验证等待时的提醒配置。没配地址就只返回超时时间（不发任何请求）。"""
    return {
        "url": str(getattr(cfg, "external_auth_notify_url", "") or ""),
        "method": str(getattr(cfg, "external_auth_notify_method", "POST") or "POST"),
        "timeout_s": float(getattr(cfg, "external_auth_timeout_s", 900) or 0),
        "link": "/takeover.html",
        "email": email,
    }


async def _takeover_start_events(start):
    # 每次请求独立收取事件，读取进度不需要等待接管管理器的启动锁。
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()

    def send(event):
        loop.call_soon_threadsafe(events.put_nowait, event)

    def launch():
        try:
            info = start(on_stage=lambda stage: send({"stage": stage}))
        except HTTPException as exc:
            event = {"error": exc.status_code}
            if exc.status_code in (409, 422, 504):
                event["detail"] = exc.detail
            send(event)
        else:
            send({"ready": info})

    task = asyncio.create_task(asyncio.to_thread(launch))
    try:
        while True:
            event = await events.get()
            yield json.dumps(event) + "\n"
            if "stage" not in event:
                break
    finally:
        await asyncio.shield(task)


def create_app(*, data_dir, config_path, now_fn=None) -> FastAPI:
    state = AppState(Path(data_dir), Path(config_path), now_fn or default_now)
    # 关掉 FastAPI 全局 /docs、/openapi.json：它们列的是需要面板 Cookie 的内部接口，
    # 会误导调用方。开放 API 的文档单独提供在 /api/v1/docs(.md) 与 /llms.txt。
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cr = state

    def _has_valid_cookie(request: Request, cfg) -> bool:
        token = request.cookies.get(auth.COOKIE_NAME, "")
        return bool(auth.verify_token(token, cfg.panel_password, state.secret))

    def require_auth(request: Request):
        """严格鉴权：数据/动作/工件路由用。

        空密码（未配置）时一律 401——引导态下不暴露任何可触发/泄露的东西，
        直到设好密码；不再 allow-all。
        """
        cfg = state.config()
        if not cfg.panel_password or not _has_valid_cookie(request, cfg):
            raise HTTPException(status_code=401, detail="未登录")

    def require_auth_or_bootstrap(request: Request):
        """宽松鉴权：仅配置读写路由用。

        空密码时放行（好让首次配置能设密码）；一旦设了密码则要求有效 cookie。
        """
        cfg = state.config()
        if not cfg.panel_password:
            return  # 引导态：允许无鉴权读写配置以完成初始设置
        if not _has_valid_cookie(request, cfg):
            raise HTTPException(status_code=401, detail="未登录")

    @app.post("/api/login")
    async def login(request: Request, response: Response):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 — 缺体/非 JSON 属于客户端错误，不能 500
            body = {}
        if not isinstance(body, dict):
            body = {}
        cfg = state.config()
        # 常量时间比较（兼容非 ASCII 密码与非字符串输入）。未设密码时一律拒绝：
        # 引导态不签发任何会话，避免发出立刻失效的「假登录成功」。
        if not auth.passwords_match(body.get("password"), cfg.panel_password):
            detail = "面板尚未设置密码，请先在设置页设定" if not cfg.panel_password else "密码错误"
            raise HTTPException(status_code=401, detail=detail)
        token = auth.make_token(cfg.panel_password, state.secret)
        response.set_cookie(
            auth.COOKIE_NAME,
            token,
            httponly=True,
            samesite="lax",
            max_age=auth.SESSION_MAX_AGE,
            # 反代终结 HTTPS 时跟着置 Secure，纯 HTTP 部署不置（否则 cookie 存不下）。
            # 多级代理时该头可能是 "https, http"，以最外层（第一个）为准。
            secure=request.headers.get("x-forwarded-proto", request.url.scheme)
            .split(",")[0].strip().lower() == "https",
            path="/",
        )
        return {"ok": True}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(auth.COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/config")
    def get_config(_=Depends(require_auth_or_bootstrap)):
        return to_dict(state.config())

    @app.put("/api/config")
    async def put_config(request: Request, _=Depends(require_auth_or_bootstrap)):
        body = await _json_object(request)
        return await asyncio.to_thread(_put_config, body)

    def _put_config(body):
        with CONFIG_LOCK:
            if isinstance(body.get("saved_proxies"), list):
                _guard_proxy_removal(body["saved_proxies"])
            update_network = "saved_proxies" in body or "takeover_routes" in body
            try:
                cfg = save_config(
                    state.config_path, body,
                    before_write=state.browser_network.refresh if update_network else None,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            except RoutingError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            if "saved_proxies" in body:
                # 代理池里改了地址时，已绑定的账号跟着用新地址
                if state.reconcile_account_proxies().get("created"):
                    cfg = state.config()
        return to_dict(cfg)

    def _guard_proxy_removal(incoming: list) -> None:
        """仍被账号使用的代理池条目不能删除（否则账号会用上代理池之外的代理）。"""
        keep = {e.get("id") for e in incoming if isinstance(e, dict)}
        usage = db.proxy_usage(state.conn)
        blocked = [(p["name"], usage[p["id"]]) for p in state.config().saved_proxies
                   if p["id"] not in keep and usage.get(p["id"])]
        if blocked:
            names = "、".join(f"「{name}」（{n} 个账号）" for name, n in blocked[:5])
            more = f" 等 {len(blocked)} 个代理" if len(blocked) > 5 else ""
            raise HTTPException(
                status_code=409,
                detail=f"{names}{more}仍被账号使用，请先在账号管理中为这些账号更换代理再删除",
            )

    @app.get("/api/proxies/usage")
    def proxies_usage(_=Depends(require_auth)):
        """每个代理池条目绑定的账号数与账号列表：{usage: {proxy_id: n}, accounts: {proxy_id: [...]}}。"""
        accounts = db.proxy_accounts(state.conn)
        return {
            "usage": {pid: len(items) for pid, items in accounts.items()},
            "accounts": accounts,
        }

    @app.get("/api/proxy-subscriptions")
    def proxy_subscriptions(_=Depends(require_auth)):
        return {"subscriptions": state.subscriptions.list()}

    @app.post("/api/proxy-subscriptions", status_code=201)
    async def proxy_subscription_create(request: Request, _=Depends(require_auth)):
        body = await _json_object(request)
        try:
            result = await asyncio.to_thread(
                state.subscriptions.create,
                body.get("name"),
                body.get("url"),
                interval=body.get("refresh_interval_min", 360),
                enabled=body.get("enabled", True),
            )
        except ProxySubscriptionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return result

    @app.patch("/api/proxy-subscriptions/{subscription_id}")
    async def proxy_subscription_update(subscription_id: str, request: Request, _=Depends(require_auth)):
        body = await _json_object(request)
        try:
            return await asyncio.to_thread(state.subscriptions.update, subscription_id, body)
        except ProxySubscriptionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/proxy-subscriptions/{subscription_id}/refresh")
    async def proxy_subscription_refresh(subscription_id: str, _=Depends(require_auth)):
        try:
            return await asyncio.to_thread(state.subscriptions.refresh, subscription_id)
        except ProxySubscriptionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.delete("/api/proxy-subscriptions/{subscription_id}")
    async def proxy_subscription_delete(subscription_id: str, _=Depends(require_auth)):
        try:
            await asyncio.to_thread(state.subscriptions.delete, subscription_id)
        except ProxySubscriptionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True}

    @app.post("/api/xui/test")
    async def xui_test(request: Request, _=Depends(require_auth)):
        body = await request.json()
        base_url = str(body.get("base_url", "") or "")
        username = str(body.get("username", "") or "")
        password = str(body.get("password", "") or "")
        if password in ("", "••••"):
            # 脱敏回传：按 base_url 找已存节点取真实密码
            for n in state.config().xui_nodes:
                if n.get("base_url") == base_url:
                    password = n.get("password", "")
                    break
        try:
            count = len(XuiClient(base_url, username, password).list_inbounds())
        except Exception as exc:  # noqa: BLE001 — 面板测试连接需回报任何失败
            raise HTTPException(status_code=400, detail=f"连接失败：{exc}")
        return {"ok": True, "inbound_count": count}

    @app.post("/api/xui/cleanup")
    def xui_cleanup(_=Depends(require_auth)):
        cfg = state.config()
        nodes = [XuiNode(**n) for n in cfg.xui_nodes]
        if not nodes:
            return {"results": {}, "total": 0}
        pool = ProxyPool(
            nodes,
            expiry_days=cfg.xui_expiry_days,
            port_range=(cfg.xui_port_min, cfg.xui_port_max),
        )
        results = pool.cleanup_expired()
        return {"results": results, "total": sum(results.values())}

    @app.post("/api/runs")
    async def start_run(request: Request, _=Depends(require_auth)):
        body = await request.json() if await request.body() else {}
        try:
            rid = start_registration(body)
        except RunnerBusy:
            raise HTTPException(status_code=409, detail="已有任务在运行")
        return {"run_id": rid}

    def resolve_saved_proxy(cfg, proxy_id) -> str:
        """按 id 取代理池里的代理地址；不存在/无效抛 400。"""
        selected = next((p for p in cfg.saved_proxies if p["id"] == proxy_id), None)
        if selected is None:
            raise HTTPException(status_code=400, detail="所选代理不存在，请刷新代理列表")
        from account_manager.browser import validate_proxy
        try:
            validate_proxy(selected["url"])
        except ValueError:
            raise HTTPException(status_code=400, detail="所选代理地址无效，请编辑后重试") from None
        return selected["url"]

    @app.post("/api/proxies/test")
    async def proxy_test(request: Request, _=Depends(require_auth)):
        """经代理探测出口 IP、地区与延迟。body: {id}（代理池条目）或 {url}（未保存的地址）。"""
        body = await _json_object(request)
        proxy_id, url = body.get("id"), body.get("url")
        if isinstance(proxy_id, str) and proxy_id:
            url = resolve_saved_proxy(state.config(), proxy_id)
        elif isinstance(url, str) and url.strip():
            from account_manager.browser import validate_proxy
            url = url.strip()
            try:
                validate_proxy(url)
            except ValueError:
                raise HTTPException(status_code=400, detail="代理地址无效，请使用带端口的 HTTP(S) 或 SOCKS 代理地址") from None
        else:
            raise HTTPException(status_code=400, detail="请提供代理 id 或地址")
        result = await asyncio.to_thread(proxy_probe.probe_proxy, url)
        return {**result, "tested_at": state.now_fn()}

    def start_registration(body: dict) -> int:
        """面板与开放 API 共用的注册入口：解析所选代理并启动 Runner。

        代理不存在/无效抛 400；已有任务在跑抛 RunnerBusy，由调用方决定怎么回。
        """
        cfg = state.config()
        proxy_id = body.get("proxy_id")
        if proxy_id is not None:
            url = resolve_saved_proxy(cfg, proxy_id)
            cfg = replace(cfg, register_proxy=url, xui_enabled=False)
        return state.runner.start(
            cfg,
            email=body.get("email"),
            domain=body.get("domain"),
            flow_fn=flow.run,
        )

    @app.get("/api/runs")
    def get_runs(limit: int = 50, offset: int = 0, _=Depends(require_auth)):
        return db.list_runs(state.conn, limit, offset)

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: int, _=Depends(require_auth)):
        row = db.get_run(state.conn, run_id)
        if not row:
            raise HTTPException(status_code=404)
        out = Path(row["output_dir"]) if row["output_dir"] else None
        log_txt = ""
        shots: list[str] = []
        if out and out.exists():
            lp = out / "log.txt"
            if lp.exists():
                log_txt = lp.read_text(encoding="utf-8")
            shots = sorted(p.name for p in out.glob("*.png"))
        return {**row, "log": log_txt, "screenshots": shots}

    @app.get("/api/runs/{run_id}/stream")
    async def stream(run_id: int, request: Request, _=Depends(require_auth)):
        row = db.get_run(state.conn, run_id)
        if not row:
            raise HTTPException(status_code=404)

        async def gen():
            # 注意：Runner.subscribe 对同一 active run 返回同一个 queue.Queue，
            # 多个并发 SSE 观察者会各自 get() 到不同的行（行被瓜分）。这是单管理员
            # 工具可接受的已知限制——GET /api/runs/{id} 详情始终返回完整 log.txt，
            # 不丢数据，仅重连后的实时 tail 可能不完整。不做 pub/sub 重构。
            q = state.runner.subscribe(run_id)
            if q is None:
                # 已结束的 run：从文件补发完整历史，再发 done（用最新 DB 状态）。
                out = Path(row["output_dir"]) if row["output_dir"] else None
                lp = out / "log.txt" if out else None
                if lp and lp.exists():
                    for line in lp.read_text(encoding="utf-8").splitlines():
                        yield {"event": "log", "data": line}
                fresh = db.get_run(state.conn, run_id)
                yield {"event": "done", "data": fresh["status"] if fresh else row["status"]}
                return

            # 活动 run：队列自 run 启动起累积了全部历史行，直接读队列即可，
            # 不能再补发 log.txt，否则每行重复。
            loop = asyncio.get_event_loop()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await loop.run_in_executor(None, lambda: q.get(timeout=0.5))
                except Exception:
                    continue
                if msg["type"] == "log":
                    yield {"event": "log", "data": msg["line"]}
                elif msg["type"] == "done":
                    yield {"event": "done", "data": msg["status"]}
                    break

        return EventSourceResponse(gen())

    def _account_text(row: dict) -> str:
        """与落盘 account.txt 同源的带标签导出块。"""
        if row.get("account_type", "claude") != "claude":
            return export.render([row], ("email", "account_type", "proxy"), "text")[0].rstrip()
        return AccountRecord(
            email=row.get("email") or "",
            sessionKey=row.get("session_key") or "",
            proxy=row.get("proxy") or "",
            mail_key=row.get("mail_key") or "",
            mail_base_url=row.get("mail_base_url") or "",
        ).text_export()

    def _account_type(value="claude") -> str:
        kind = value.strip().lower() if isinstance(value, str) else ""
        if kind not in db.ACCOUNT_TYPES:
            raise HTTPException(status_code=400, detail="不支持的账号类型")
        return kind

    def _request_type(body, query=None) -> str:
        kind = _account_type(body.get("account_type", query if query is not None else "claude"))
        if query is not None and kind != _account_type(query):
            raise HTTPException(status_code=400, detail="账号类型不一致")
        return kind

    def _claude_type(value) -> str:
        if _account_type(value) != "claude":
            raise HTTPException(status_code=400, detail="此操作仅支持 Claude 账号")
        return "claude"

    def _account_rows() -> list[dict]:
        rows = db.list_accounts(state.conn)
        if rows:
            return rows
        seen: dict[str, dict] = {}
        for r in db.list_runs(state.conn, 500, 0):
            e = r["email"]
            if e and e not in seen and r["status"] == "success":
                seen[e] = {
                    "email": e,
                    "account_type": "claude",
                    "browser_provider": "claude",
                    "domain": r["domain"],
                    "last_run_id": r["id"],
                    "status": r["status"],
                }
        return list(seen.values())

    @app.exception_handler(CodexError)
    async def codex_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    def _account_response(row):
        kind = row["account_type"]
        if kind == "chatgpt":
            row = {**row, "codex_connected": state.codex.home(row["email"]).is_dir()}
        return {**row, "browser_provider": kind, "browser_providers": [kind],
                "text": _account_text(row)}

    @app.get("/api/accounts")
    def accounts(account_type: str | None = None, _=Depends(require_auth)):
        kind = _account_type(account_type) if account_type is not None else None
        return [_account_response(row) for row in _account_rows()
                if kind is None or row["account_type"] == kind]

    @app.get("/api/accounts/export")
    def accounts_export(
        fields: str | None = None,
        format: str = "text",
        sep: str | None = None,
        emails: str | None = None,
        status: str | None = None,
        check_status: str | None = None,
        claimed: str | None = None,
        account_type: str | None = None,
        _=Depends(require_auth),
    ):
        # 不带参数时与旧版「导出全部」完全一致：默认五项字段 + text 格式。
        return open_api.export_response(
            _account_rows(), fields=fields, fmt=format, sep=sep, emails=emails,
            status=status, check_status=check_status, download=True, claimed=claimed,
            account_type=account_type,
        )

    @app.get("/api/export/fields")
    def export_fields(_=Depends(require_auth)):
        return export.describe()

    @app.post("/api/api-key")
    def rotate_api_key(_=Depends(require_auth)):
        """生成新的开放 API Key 并立即生效（旧 Key 失效）。"""
        key = "cr_" + secrets.token_urlsafe(32)
        save_config(state.config_path, {"api_key": key})
        return {"api_key": key}

    @app.post("/api/accounts/import")
    async def accounts_import(request: Request, _=Depends(require_auth)):
        """批量导入 sessionKey。body: {text, proxy_id?, check?=true, skip_dead?=true}。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="请求体必须是 JSON") from None
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise HTTPException(status_code=400, detail="text 必须是字符串")
        proxy_id = body.get("proxy_id") or None
        if proxy_id is not None and not isinstance(proxy_id, str):
            raise HTTPException(status_code=400, detail="proxy_id 必须是字符串")
        proxy = resolve_saved_proxy(state.config(), proxy_id) if proxy_id else ""
        check = body.get("check", True) is not False
        skip_dead = body.get("skip_dead", True) is not False

        def probe(sk, px, want_email):
            res = inspect_session(sk, px or None, want_email=want_email)
            return res.status, res.detail, res.email, res.orgs

        try:
            return await asyncio.to_thread(
                sk_import.run_import, state.conn, body["text"], proxy=proxy,
                proxy_id=proxy_id or "",
                check=check, skip_dead=skip_dead, now=state.now_fn(), probe=probe,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    async def _json_object(request: Request) -> dict:
        try:
            body = await request.json() if await request.body() else {}
        except Exception:  # noqa: BLE001 — 非 JSON 属于客户端错误
            raise HTTPException(status_code=400, detail="请求体必须是 JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="请求体必须是对象")
        return body

    def _account_refs(body: dict) -> list[tuple[str, str]]:
        """批量操作用邮箱和类型定位，兼容旧版 emails 参数。"""
        raw_refs = body.get("accounts")
        if "accounts" in body:
            if not isinstance(raw_refs, list) or "emails" in body:
                raise HTTPException(status_code=400, detail="accounts 必须是对象数组")
            refs = []
            for item in raw_refs:
                if (not isinstance(item, dict) or not isinstance(item.get("email"), str)
                        or not item["email"].strip() or "account_type" not in item):
                    raise HTTPException(status_code=400, detail="accounts 必须包含 email 和 account_type")
                refs.append((item["email"].strip().lower(), _request_type(item, body.get("account_type"))))
            if not refs:
                raise HTTPException(status_code=400, detail="未选择任何账号")
            return list(dict.fromkeys(refs))
        emails = body.get("emails")
        if not isinstance(emails, list) or not all(isinstance(e, str) for e in emails):
            raise HTTPException(status_code=400, detail="emails 必须是字符串数组")
        if not emails:
            raise HTTPException(status_code=400, detail="未选择任何账号")
        kind = _request_type(body)
        return list(dict.fromkeys((email.strip().lower(), kind) for email in emails))

    def _editable_fields(body: dict, kind: str) -> dict:
        if kind != "claude" and body.get("session_key"):
            raise HTTPException(status_code=400, detail="只有 Claude 账号支持 sessionKey")
        fields = {}
        for k in db.ACCOUNT_EDITABLE_FIELDS:
            if k in ("proxy", "proxy_id") or k not in body:
                continue  # 代理由 _proxy_fields 单独处理
            v = body[k]
            if v is not None and not isinstance(v, str):
                raise HTTPException(status_code=400, detail=f"{k} 必须是字符串")
            fields[k] = (v or "") if k == "password" else (v or "").strip()
        return fields

    def _resolve_account_proxy(proxy_id) -> tuple[str, str]:
        """面板传来的 proxy_id → （id，地址）；空值表示不使用代理。"""
        if proxy_id is None or proxy_id == "":
            return "", ""
        if not isinstance(proxy_id, str):
            raise HTTPException(status_code=400, detail="proxy_id 必须是字符串")
        proxy_id = proxy_id.strip()
        return proxy_id, resolve_saved_proxy(state.config(), proxy_id)

    def _proxy_fields(body: dict, current: dict | None = None) -> dict:
        """账号代理只能从代理池选择：只接受 proxy_id，不接受手填的 proxy 地址。

        proxy_id 为空表示不使用代理；为兼容旧客户端，proxy 传空串也表示清除。
        """
        raw_proxy = body.get("proxy")
        if raw_proxy not in (None, ""):
            raise HTTPException(
                status_code=400,
                detail="账号代理只能从代理池选择（请传 proxy_id），不支持手动填写代理地址",
            )
        if "proxy_id" not in body:
            return {"proxy_id": "", "proxy": ""} if "proxy" in body else {}
        if current is not None and body["proxy_id"] and \
                body["proxy_id"] == (current.get("proxy_id") or ""):
            return {}  # 未改动：不重新校验，避免连带阻塞其它字段的保存
        proxy_id, url = _resolve_account_proxy(body["proxy_id"])
        return {"proxy_id": proxy_id, "proxy": url}

    def _valid_email(value) -> str:
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=400, detail="邮箱不能为空")
        email = value.strip().lower()
        if not sk_import.EMAIL_RE.fullmatch(email):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")
        return email

    @app.post("/api/accounts", status_code=201)
    async def account_create(request: Request, _=Depends(require_auth)):
        """手动新增账号。body: {email, account_type?, password?, session_key?, proxy_id?, display_name?,
        mail_key?, mail_base_url?}。proxy_id 取自代理池；邮箱已存在返回 409。"""
        body = await _json_object(request)
        email = _valid_email(body.get("email"))
        account_type = _request_type(body)
        fields = {**_editable_fields(body, account_type), **_proxy_fields(body)}
        try:
            row = db.create_account(
                state.conn, email, fields, created_at=state.now_fn(), account_type=account_type,
            )
        except db.AccountExists:
            raise HTTPException(status_code=409, detail="该邮箱已有同类型账号") from None
        log(f"已手动新增账号：{email}")
        return _account_response(row)

    @app.post("/api/accounts/batch-delete")
    async def accounts_batch_delete(request: Request, _=Depends(require_auth)):
        """批量删除。body: {accounts: [{email, account_type}]}。"""
        body = await _json_object(request)
        refs = _account_refs(body)
        _guard_android_running(refs)
        _guard_takeover_running(refs)
        refs = [(email, account_type) for email, account_type in refs
                if db.get_account(state.conn, email, account_type) is not None]
        with state.codex.reserve(refs):
            for email, account_type in refs:
                if account_type == "chatgpt":
                    state.codex.forget(email)
                state.takeover.delete_profile(email, account_type)
            deleted = db.delete_account_refs(state.conn, refs)
        for email, kind in refs:
            _drop_android_env(_android_key(email, kind))
        return {"ok": True, "deleted": deleted}

    async def _save_binding(refs, proxy_id, url, write):
        try:
            return await asyncio.to_thread(state.browser_network.update_binding, refs, proxy_id, url, write)
        except RoutingError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/accounts/batch-proxy")
    async def accounts_batch_proxy(request: Request, _=Depends(require_auth)):
        """批量更换代理。body: {accounts: [{email, account_type}], proxy_id: "代理池条目 id" | ""}。"""
        body = await _json_object(request)
        refs = _account_refs(body)
        if "proxy_id" not in body:
            raise HTTPException(status_code=400, detail="请选择代理池中的代理")
        proxy_id, url = _resolve_account_proxy(body["proxy_id"])
        updated = await _save_binding(
            refs, proxy_id, url,
            lambda: db.set_account_refs_proxy(state.conn, refs, proxy_id, url),
        )
        return {"ok": True, "updated": updated}

    @app.patch("/api/accounts/{email}")
    async def account_update(email: str, request: Request, account_type: str | None = None,
                             _=Depends(require_auth)):
        body = await _json_object(request)
        account_type = _request_type(body, account_type)
        current = db.get_account(state.conn, email, account_type)
        if current is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        email = current["email"]
        fields = _editable_fields(body, account_type)
        proxy_fields = _proxy_fields(body, current)
        new_email = _valid_email(body["email"]) if "email" in body else email
        if not fields and not proxy_fields and new_email == email and not (
            "proxy_id" in body or "proxy" in body
        ):
            raise HTTPException(status_code=400, detail="没有可更新的字段")
        fields.update(proxy_fields)
        if new_email.lower() != email.lower():
            _guard_takeover_running([(email, account_type), (new_email, account_type)])
            _guard_android_running([(email, account_type), (new_email, account_type)])
            with state.codex.reserve([(email, account_type), (new_email, account_type)]):
                try:
                    db.rename_account(state.conn, email, new_email, account_type)
                except db.AccountExists:
                    raise HTTPException(status_code=409, detail="该邮箱已有同类型账号") from None
                try:
                    state.takeover.rename_profile(email, new_email, account_type)
                except (TakeoverBusy, OSError):
                    db.rename_account(state.conn, new_email, email, account_type)
                    raise HTTPException(status_code=409, detail="浏览器资料暂时无法迁移，邮箱未修改") from None
                if account_type == "chatgpt":
                    db.set_codex_quota(state.conn, new_email)
                    state.codex.forget(email)
            try:
                state.android.rename_env(_android_key(email, account_type),
                                         _android_key(new_email, account_type))
            except (AndroidBusy, AndroidInstallError, OSError) as exc:
                log(f"迁移 {email} 的 Android 环境失败：{exc}")
        if fields:
            def write():
                return db.update_account_fields(state.conn, new_email, fields, account_type)

            if proxy_fields:
                await _save_binding([(email.lower(), account_type)], proxy_fields["proxy_id"],
                                    proxy_fields["proxy"], write)
            else:
                write()
        row = db.get_account(state.conn, new_email, account_type)
        return _account_response(row)

    @app.put("/api/accounts/{email}/claimed")
    async def account_set_claimed(email: str, request: Request, account_type: str | None = None,
                                  _=Depends(require_auth)):
        """面板手动标记 / 取消「已获取」。body: {"claimed": true|false}。"""
        body = await request.json() if await request.body() else {}
        claimed = body.get("claimed") if isinstance(body, dict) else None
        if not isinstance(claimed, bool):
            raise HTTPException(status_code=400, detail="claimed 必须是布尔值")
        account_type = _request_type(body, account_type)
        if not db.set_account_claimed(state.conn, email, state.now_fn() if claimed else "", account_type):
            raise HTTPException(status_code=404, detail="账号不存在")
        row = db.get_account(state.conn, email, account_type)
        return _account_response(row)

    @app.delete("/api/accounts/{email}")
    def account_delete(email: str, account_type: str = "claude", _=Depends(require_auth)):
        account_type = _account_type(account_type)
        _guard_android_running([(email, account_type)])
        _guard_takeover_running([(email, account_type)])
        if db.get_account(state.conn, email, account_type) is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        with state.codex.reserve([(email, account_type)]):
            if account_type == "chatgpt":
                state.codex.forget(email)
            state.takeover.delete_profile(email, account_type)
            if not db.delete_account(state.conn, email, account_type):
                raise HTTPException(status_code=404, detail="账号不存在")
        _drop_android_env(_android_key(email, account_type))
        return {"ok": True}

    def _guard_takeover_running(refs) -> None:
        try:
            for email, account_type in refs:
                state.takeover.check_profiles_idle([email], account_type)
        except TakeoverBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    def _android_key(email, kind):
        # 旧版 AVD 按邮箱计算目录名，保留 Claude 的原路径。
        return email if kind == "claude" else f"{kind}:{email}"

    def _android_ref(key):
        prefix, sep, email = key.partition(":")
        if sep and prefix in PROFILE_ONLY_PROVIDERS:
            return {"account_type": prefix, "email": email}
        return {"account_type": "claude", "email": key}

    def _android_status(status):
        envs = [_android_ref(key) for key in status.get("envs", [])]
        return {**status, "envs": [r["email"] for r in envs if r["account_type"] == "claude"],
                "accounts": envs, **(_android_ref(status["email"]) if status.get("email") else {})}

    def _guard_android_running(refs) -> None:
        running = state.android.running_email()
        if running and running.lower() in {_android_key(*ref).lower() for ref in refs}:
            raise HTTPException(
                status_code=409,
                detail=f"「{running}」的 Android 模拟器正在运行，请先停止",
            )

    def _drop_android_env(email: str) -> None:
        """账号删除后顺手删掉它的虚拟设备，释放数据盘。"""
        try:
            if state.android.delete_env(email):
                log(f"已删除 {email} 的 Android 环境。")
        except (AndroidBusy, OSError) as exc:
            log(f"删除 {email} 的 Android 环境失败：{exc}")

    @app.post("/api/accounts/{email}/rerun")
    def rerun(email: str, account_type: str = "claude", _=Depends(require_auth)):
        account_type = _account_type(account_type)
        if account_type != "claude":
            raise HTTPException(status_code=400, detail="只有 Claude 账号支持重跑注册")
        try:
            rid = state.runner.start(state.config(), email=email, flow_fn=flow.run)
        except RunnerBusy:
            raise HTTPException(status_code=409, detail="已有任务在运行")
        return {"run_id": rid}

    def _codex_account(email, account_type):
        if _account_type(account_type) != "chatgpt":
            raise HTTPException(status_code=400, detail="Codex 额度仅支持 ChatGPT 账号")
        row = db.get_account(state.conn, email, "chatgpt")
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        return row

    @app.post("/api/accounts/{email}/codex/usage")
    async def codex_usage(email: str, account_type: str, login: bool = False,
                          _=Depends(require_auth)):
        row = _codex_account(email, account_type)
        proxy = row.get("proxy") or ""
        if pid := row.get("proxy_id"):
            cfg = state.config()
            if not any(p["id"] == pid and p.get("active", True) and p.get("url")
                       for p in cfg.saved_proxies):
                raise CodexError("账号绑定的代理已停用或不存在")
            proxy = resolve_saved_proxy(cfg, pid)

        async def query(notify):
            with state.codex.reserve([(email, "chatgpt")]):
                if not db.get_account(state.conn, email, "chatgpt"):
                    raise CodexError("账号已被删除或改名")
                plan, usage = await state.codex.query(email, proxy, login, notify)
                fields = db.set_codex_quota(state.conn, email, plan, json.dumps(usage), state.now_fn())
                return {**fields, "codex_connected": True}

        if login:
            return StreamingResponse(login_events(query), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        return await query(None)

    @app.post("/api/accounts/{email}/codex/browser-usage")
    def codex_browser_usage(email: str, account_type: str, _=Depends(require_auth)):
        with state.codex.reserve([(email, "chatgpt")]):
            row = _codex_account(email, account_type)
            try:
                plan, usage = state.takeover.codex_usage(
                    row["email"], lambda path: read_saved_dashboard(path, row, state.config),
                )
            except (TakeoverBusy, TakeoverError, RoutingError) as exc:
                raise CodexError(str(exc)) from None
            return db.set_codex_quota(state.conn, row["email"], plan, json.dumps(usage), state.now_fn())

    @app.delete("/api/accounts/{email}/codex")
    async def disconnect_codex(email: str, account_type: str, _=Depends(require_auth)):
        with state.codex.reserve([(email, "chatgpt")]):
            _codex_account(email, account_type)
            state.codex.forget(email)
            return {**db.set_codex_quota(state.conn, email), "codex_connected": False}

    @app.post("/api/accounts/{email}/check")
    async def account_check(email: str, account_type: str = "claude",
                            _=Depends(require_auth)):
        account_type = _claude_type(account_type)
        row = db.get_account(state.conn, email, account_type)
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        checked_at = state.now_fn()
        res = await asyncio.to_thread(
            inspect_session, row.get("session_key") or "", row.get("proxy") or "",
            want_usage=True, org_uuid=row.get("org_uuid") or None,
            usage_org_uuid=row.get("usage_org_uuid") or None,
        )
        db.update_account_check(state.conn, email, res.status, checked_at, account_type)
        plan_fields = account_plan.record(state.conn, email, res.orgs, checked_at, account_type)
        usage_fields = account_usage.record(state.conn, email, res.usage_orgs, checked_at, account_type)
        if res.status == "alive":
            for org_uuid, reason in res.usage_errors.items():
                log(f"获取用量额度失败：{email}：组织 {org_uuid[:8]}：{reason}")
            if not res.usage_errors and res.usage is None and res.usage_error:
                log(f"获取用量额度失败：{email}：{res.usage_error}")
        return {"status": res.status, "detail": res.detail, "checked_at": checked_at,
                **plan_fields, **usage_fields,
                **({"usage_error": res.usage_error} if res.usage_error else {})}

    @app.post("/api/accounts/{email}/usage")
    async def account_usage_switch(email: str, request: Request, account_type: str = "claude",
                                   _=Depends(require_auth)):
        """切换账号显示用量额度的组织（工作空间）并立即查询该组织的用量。

        body {"org_uuid": "..."}：必须是账号已识别的组织（检测 sessionKey 时记录），且不是
        Console API 组织。查不到时仍切换并沿用该组织上次的结果，原因放在 usage_error。
        """
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        org_uuid = body.get("org_uuid") if isinstance(body, dict) else None
        org_uuid = org_uuid.strip()[:128] if isinstance(org_uuid, str) else ""
        if not org_uuid:
            raise HTTPException(status_code=400, detail="请指定组织")
        account_type = _claude_type(account_type)
        row = db.get_account(state.conn, email, account_type)
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        org = next((item for item in plan_mod.usage_capable(account_usage.org_items(row))
                    if item["uuid"] == org_uuid), None)
        if org is None:
            raise HTTPException(status_code=400,
                                detail="该组织不在账号的组织列表里，或没有用量额度；请先检测账号")
        now = state.now_fn()
        summary, error = await asyncio.to_thread(
            query_org_usage, row.get("session_key") or "", row.get("proxy") or "", org,
        )
        if error:
            log(f"获取用量额度失败：{email}：组织 {org_uuid[:8]}：{error}")
        fields = account_usage.select(state.conn, email, org_uuid, summary, now, account_type)
        if not fields:
            raise HTTPException(status_code=404, detail="账号不存在")
        return {**fields, **({"usage_error": error} if error else {})}

    @app.get("/api/accounts/{email}/oauth/organizations")
    async def account_oauth_orgs(email: str, preferred: str | None = None,
                                 account_type: str = "claude",
                                 _=Depends(require_auth)):
        """列出账号可授权的组织（工作空间），供授权前选择。

        preferred：偏好的组织 uuid（影响返回的 default），不填时用账号上次授权的组织。
        """
        account_type = _claude_type(account_type)
        row = db.get_account(state.conn, email, account_type)
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        if not row.get("session_key"):
            raise HTTPException(status_code=400, detail="该账号无 sessionKey")
        try:
            return await asyncio.to_thread(
                oauth_acquire.list_orgs, state.conn, email, now=state.now_fn(),
                preferred=(preferred or "").strip()[:128] or None,
                account_type=account_type,
            )
        except oauth_acquire.AccountNotFound:
            raise HTTPException(status_code=404, detail="账号不存在") from None
        except OAuthError as exc:
            log(f"获取组织列表失败：{email}：{exc}")
            raise HTTPException(status_code=422, detail=f"获取组织列表失败：{exc}") from None

    @app.post("/api/accounts/{email}/oauth")
    async def account_oauth(email: str, request: Request, account_type: str = "claude",
                            _=Depends(require_auth)):
        """用账号的 sessionKey 自动完成 Claude OAuth 授权，令牌写库并返回账号行。

        body 可选 {"org_uuid": "..."} 指定授权的组织（工作空间）。
        """
        org_uuid = await oauth_acquire.read_org_uuid(request)
        account_type = _claude_type(account_type)
        row = db.get_account(state.conn, email, account_type)
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        if not row.get("session_key"):
            raise HTTPException(status_code=400, detail="该账号无 sessionKey")
        try:
            row = await asyncio.to_thread(
                oauth_acquire.acquire, state.conn, email, now=state.now_fn(),
                org_uuid=org_uuid, account_type=account_type,
            )
        except oauth_acquire.AccountNotFound:
            raise HTTPException(status_code=404, detail="账号不存在") from None
        except OAuthError as exc:
            log(f"OAuth 授权失败：{email}：{exc}")
            raise HTTPException(status_code=422, detail=f"OAuth 授权失败：{exc}") from None
        log(f"已获取 OAuth 令牌：{email}（过期 {row.get('oauth_expires_at') or '未知'}）")
        return _account_response(row)

    @app.post("/api/takeover/start")
    async def takeover_start(request: Request, _=Depends(require_auth)):
        return await _launch_browser(request, manual=False)

    @app.post("/api/takeover/manual")
    async def takeover_manual(request: Request, _=Depends(require_auth)):
        return await _launch_browser(request, manual=True)

    async def _launch_browser(request: Request, *, manual: bool):
        cfg = state.config()
        if not cfg.takeover_enabled:
            raise HTTPException(status_code=403, detail="接管功能已禁用")
        body = await _json_object(request)
        raw_email = body.get("email", "")
        if not isinstance(raw_email, str):
            raise HTTPException(status_code=400, detail="email 必须是字符串")
        raw_email = raw_email.strip()
        provider = _request_type(body, body.get("provider"))
        if "provider" in body and _account_type(body["provider"]) != provider:
            raise HTTPException(status_code=400, detail="账号类型不一致")
        dashboard = body.get("codex_dashboard", False)
        if not isinstance(dashboard, bool) or (dashboard and (provider != "chatgpt" or manual)):
            raise HTTPException(status_code=400, detail="只有已有 ChatGPT 账号可以打开 Codex 用量页")
        row = db.get_account(state.conn, raw_email, provider) if raw_email else None
        if not manual and row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        email = row["email"] if row else (_valid_email(raw_email) if raw_email else "")
        if not email and provider in PROFILE_ONLY_PROVIDERS:
            raise HTTPException(status_code=400, detail="请输入账号邮箱")
        proxy_id = ""
        proxy = (row or {}).get("proxy") or ""
        if manual and body.get("proxy_id") not in ("", None):
            proxy_id, proxy = _resolve_account_proxy(body["proxy_id"])
        mode = provider if provider in PROFILE_ONLY_PROVIDERS else ("manual" if manual else "account")
        session_key = (row.get("session_key") or "") if mode == "account" else ""

        def start(**kwargs):
            try:
                info = state.takeover.show_codex_dashboard(email) if dashboard else None
                if info is None:
                    info = state.takeover.start(
                        email=email, mode=mode, login_email=email if not session_key else "",
                        session_key=session_key, proxy=proxy,
                        proxy_id=proxy_id or (row or {}).get("proxy_id") or "",
                        idle_timeout_s=cfg.takeover_idle_timeout_min * 60,
                        notify=_external_auth_notify(cfg, email),
                        **({"codex_dashboard": True} if dashboard else {}), **kwargs,
                    )
                if email and manual:
                    try:
                        db.save_browser_account(state.conn, email, provider, created_at=state.now_fn(),
                                                proxy_id=proxy_id, proxy=proxy if proxy_id else "")
                    except Exception:
                        state.takeover.stop()
                        raise
                return {
                    **info, "mode": mode, "login_email": email,
                    "provider": provider, "account_type": provider,
                }
            except TakeoverBusy as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc.__cause__, RoutingError):
                    raise HTTPException(status_code=422, detail=str(exc.__cause__)) from None
                if isinstance(exc.__cause__, BrowserLaunchTimeout):
                    raise HTTPException(status_code=504, detail=str(exc.__cause__)) from None
                raise HTTPException(status_code=500, detail=f"启动接管失败：{exc}")

        if "application/x-ndjson" in request.headers.get("accept", ""):
            return StreamingResponse(_takeover_start_events(start), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        return await asyncio.to_thread(start)

    capture_lock = asyncio.Lock()

    @app.post("/api/takeover/capture")
    async def takeover_capture(_=Depends(require_auth)):
        """读取接管浏览器当前的 sessionKey；是新值且未失效就新建/更新账号。

        面板在接管期间定时调用；sk 未变化、无 Cookie 或已判失效时只返回状态，
        不重复检测。新值优先用 claude.ai 返回的账号邮箱入库，其次用会话已
        关联的账号 / 手动登录时填写的邮箱，都没有时用占位标识。
        """
        async with capture_lock:
            ctx = state.takeover.capture_context()
            if not ctx["running"]:
                raise HTTPException(status_code=409, detail="当前没有活动的接管会话")
            try:
                session_key = await asyncio.to_thread(state.takeover.read_session_key)
            except TakeoverError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            base = {"found": bool(session_key), "saved": False, "email": ctx["email"]}
            if not session_key:
                return base
            if session_key == ctx["saved_key"]:
                return {**base, "saved": True, "unchanged": True}
            if session_key in ctx["rejected_keys"]:
                return {**base, "check_status": "dead", "repeat": True,
                        "check_detail": "该 sessionKey 已检测为失效"}

            proxy = ctx["proxy"]
            probed = await asyncio.to_thread(
                inspect_session, session_key, proxy or None, want_email=True,
            )
            check_status, check_detail, found_email = probed.status, probed.detail, probed.email
            if check_status == "dead":
                state.takeover.mark_rejected(session_key)
                return {**base, "check_status": check_status, "check_detail": check_detail}

            email = (
                (found_email or "").strip().lower()
                or ctx["email"]
                or ctx["login_email"]
                or sk_import.placeholder_email(session_key)
            )
            now = state.now_fn()
            account_type = _claude_type(ctx["account_type"])
            existing = db.get_account(state.conn, email, account_type)
            created = existing is None
            if created:
                # 仅新建时需要绑定。已有账号的代理可能在检测期间发生变更。
                proxy_id = ""
                if proxy:
                    try:
                        proxy_id, proxy = await asyncio.to_thread(
                            state.bind_proxy_url, proxy, label=account_proxy.LABEL_TAKEOVER,
                        )
                    except ValueError:
                        pass  # 旧数据地址无效时保留原值
                db.upsert_account(
                    state.conn, email, email.split("@", 1)[1], "", "", None, "success",
                    session_key=session_key, proxy=proxy, proxy_id=proxy_id, created_at=now,
                    account_type=account_type,
                )
            else:
                email = existing["email"]
                # 已有账号由编辑/手动启动明确绑定，异步结果不能回写过期的代理。
                db.update_account_fields(state.conn, email, {"session_key": session_key}, account_type)
            db.update_account_check(state.conn, email, check_status, now, account_type)
            account_plan.record(state.conn, email, probed.orgs, now, account_type)
            state.takeover.mark_saved(email=email, session_key=session_key)
            log(f"已从接管浏览器取得 sessionKey 并{'新建' if created else '更新'}账号：{email}")
            notes = []
            login_email = ctx["login_email"]
            if found_email and login_email and found_email.lower() != login_email.lower():
                notes.append(f"实际登录的是 {found_email}，与填写的 {login_email} 不同")
            if not found_email and not ctx["email"] and not login_email:
                notes.append("未取得邮箱，使用占位标识")
            return {
                "found": True,
                "saved": True,
                "created": created,
                "email": email,
                "account_type": account_type,
                "check_status": check_status,
                "check_detail": check_detail,
                "note": "；".join(notes),
            }

    @app.post("/api/takeover/stop")
    def takeover_stop(_=Depends(require_auth)):
        state.takeover.stop()
        return {"ok": True}

    @app.post("/api/takeover/relogin")
    async def takeover_relogin(_=Depends(require_auth)):
        info = state.takeover.status()
        if not info.get("running"):
            raise HTTPException(status_code=409, detail="当前没有活动的接管会话")
        if info.get("mode") in PROFILE_ONLY_PROVIDERS:
            raise HTTPException(status_code=409, detail="请在接管画面中登录该网站")
        if not info.get("email"):
            raise HTTPException(
                status_code=409, detail="手动登录会话尚未取得 sessionKey，无法自动重新登录",
            )

        email = str(info["email"])
        account_type = _claude_type(info.get("account_type", "claude"))
        row = db.get_account(state.conn, email, account_type)
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")

        cfg = state.config()
        using_saved_mail_key = bool(row.get("mail_key") and row.get("mail_base_url"))
        if using_saved_mail_key:
            mail_api_key = str(row["mail_key"])
            mail_base_url = str(row["mail_base_url"])
        else:
            mail_api_key = cfg.anymail_api_key
            mail_base_url = cfg.anymail_base_url
        if not mail_api_key or not mail_base_url:
            raise HTTPException(
                status_code=400,
                detail="该账号没有可用的收件凭据，且未配置 AnyMail 主凭据",
            )

        # 账号记录优先保存一把仅能读取本邮箱的永久子 Key。AnyMail 数据库重置、
        # 父 Key 被删除（会级联删除子 Key）等情况会让这把旧 Key 返回 401；先做
        # 一次只读探测，确认失效后用当前主 Key 重新派生并写回，让旧账号自愈。
        if using_saved_mail_key:
            try:
                saved_client = AnyMailClient(
                    base_url=mail_base_url,
                    api_key=mail_api_key,
                )
                await asyncio.to_thread(saved_client.check_email_access, to=email)
            except httpx.HTTPError as exc:
                # 临时网络/服务端故障交给真正的接码轮询按原逻辑退避，不误判 Key 失效。
                log(f"AnyMail 子 Key 探测暂时失败（{exc}），继续使用原凭据。")
            except (AnyMailAccessError, ValueError) as saved_exc:
                if not cfg.anymail_api_key or not cfg.anymail_base_url:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            "账号保存的 AnyMail 子 Key 已不可用，"
                            "且设置中没有可用于修复的主凭据"
                        ),
                    ) from saved_exc

                try:
                    main_client = AnyMailClient(
                        base_url=cfg.anymail_base_url,
                        api_key=cfg.anymail_api_key,
                    )
                    await asyncio.to_thread(main_client.check_email_access, to=email)
                except httpx.HTTPError as exc:
                    # 网络瞬断时仍可进入浏览器轮询；create_child_key 也会安全降级。
                    log(f"AnyMail 主 Key 探测暂时失败（{exc}），仍尝试自动修复。")
                except (AnyMailAccessError, RuntimeError, ValueError) as main_exc:
                    raise HTTPException(
                        status_code=422,
                        detail=f"账号子 Key 已不可用，当前 AnyMail 主凭据也无法读取邮箱：{main_exc}",
                    ) from main_exc

                child = await asyncio.to_thread(
                    main_client.create_child_key,
                    email=email,
                    expires_at=None,
                    name_prefix="account-manager-relogin",
                )
                if child is not None:
                    mail_api_key = child.plaintext
                    mail_base_url = main_client.base_url
                    repaired_fields = {
                        "mail_key": child.plaintext,
                        "mail_base_url": main_client.base_url,
                    }
                    log(f"已为 {email} 重新派生永久 AnyMail 子 Key。")
                else:
                    # 主 Key 没有 keys:create 时也能读信；清掉失效子 Key，今后直接
                    # 回退设置里的主凭据，不再让每次重新登录都先撞同一个 401。
                    mail_api_key = cfg.anymail_api_key
                    mail_base_url = cfg.anymail_base_url
                    repaired_fields = {"mail_key": "", "mail_base_url": ""}
                    log(f"未能为 {email} 派生新子 Key，已改用 AnyMail 主 Key。")
                db.update_account_fields(state.conn, email, repaired_fields, account_type)

        try:
            session_key = await asyncio.to_thread(
                state.takeover.relogin,
                email=email,
                mail_base_url=mail_base_url,
                mail_api_key=mail_api_key,
                login_timeout=cfg.register_login_timeout,
            )
        except TakeoverError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        probed = await asyncio.to_thread(
            inspect_session,
            session_key,
            row.get("proxy") or "",
        )
        check_status, check_detail = probed.status, probed.detail
        checked_at = state.now_fn()
        if check_status == "dead":
            db.update_account_check(state.conn, email, check_status, checked_at, account_type)
            raise HTTPException(
                status_code=422,
                detail=f"重新登录取得的 sessionKey 仍不可用：{check_detail}",
            )

        db.update_account_fields(state.conn, email, {"session_key": session_key}, account_type)
        db.update_account_check(state.conn, email, check_status, checked_at, account_type)
        account_plan.record(state.conn, email, probed.orgs, checked_at, account_type)
        # 让自动取 sk 的轮询认得这把新 Key，不再重复检测/入库。
        state.takeover.mark_saved(email=email, session_key=session_key)
        return {
            "ok": True,
            "email": email,
            "check_status": check_status,
            "check_detail": check_detail,
        }

    @app.get("/api/takeover")
    def takeover_status(_=Depends(require_auth)):
        """接管会话状态。额外带回外部验证（Duo/SSO）等待状态，供面板显示提示条。"""
        info = state.takeover.status()
        if info.get("running"):
            pending = state.takeover.external_auth_state()
            info = {**info, "external_auth": pending}
        return info

    @app.post("/api/takeover/passcode")
    async def takeover_passcode(request: Request, _=Depends(require_auth)):
        """把用户自己手机上的验证码填进外部验证页。

        这里只做「代填」：码由账号主人自己的设备产生，系统不生成、不推导、不缓存。
        body: {"code": "123456"}
        """
        info = state.takeover.status()
        if not info.get("running"):
            raise HTTPException(status_code=409, detail="当前没有活动的接管会话")
        body = await request.json() if await request.body() else {}
        code = str((body or {}).get("code", "") or "").strip()
        if not code:
            raise HTTPException(status_code=400, detail="验证码不能为空")
        if len(code) > 32:
            raise HTTPException(status_code=400, detail="验证码过长")
        try:
            ok = await asyncio.to_thread(state.takeover.fill_passcode, code=code)
        except TakeoverError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=422, detail="当前没有活动的接管会话")
        # 码已经交给浏览器线程排队，真正填入与结果会在下一次状态轮询里回显。
        return {"ok": True, "queued": True}

    @app.get("/api/vnc-auth", status_code=204)
    def vnc_auth(_=Depends(require_auth)):
        """Nginx auth_request 子请求：复用面板 Cookie 保护 Selkies 接管画面。"""
        return Response(status_code=204)

    @app.post("/api/takeover/heartbeat")
    def takeover_heartbeat(_=Depends(require_auth)):
        """接管页存活心跳；只要页面在线就续期回收计时器。"""
        try:
            state.takeover.touch()
        except TakeoverError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    @app.get("/api/android")
    def android_status(_=Depends(require_auth)):
        """Android 模拟器状态：运行环境是否安装、KVM 是否可用、当前会话与已建环境的账号。"""
        return _android_status(state.android.status())

    @app.post("/api/android/install")
    def android_install(_=Depends(require_auth)):
        """后台下载安装模拟器与系统镜像；进度见 GET /api/android。"""
        return state.android.install()

    @app.post("/api/android/start")
    async def android_start(request: Request, _=Depends(require_auth)):
        """为账号启动 Android 模拟器。body: {email}。只走账号绑定的代理；立即返回，
        开机进度看 GET /api/android 的 phase。"""
        body = await _json_object(request)
        email = body.get("email")
        if not isinstance(email, str) or not email.strip():
            raise HTTPException(status_code=400, detail="email 不能为空")
        kind = _request_type(body)
        row = db.get_account(state.conn, email.strip(), kind)
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        proxy = row.get("proxy") or ""
        if not proxy:
            raise HTTPException(
                status_code=400,
                detail="该账号没有绑定代理：模拟器只走账号代理，请先在账号里选择代理池中的代理",
            )
        cfg = state.config()
        try:
            status = await asyncio.to_thread(
                state.android.start,
                email=_android_key(row["email"], kind),
                proxy=proxy,
                idle_timeout_s=cfg.android_idle_timeout_min * 60,
            )
            return _android_status(status)
        except AndroidBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except AndroidError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/android/stop")
    async def android_stop(_=Depends(require_auth)):
        stopped = await asyncio.to_thread(state.android.stop)
        return {"ok": True, "stopped": stopped}

    @app.post("/api/android/heartbeat")
    def android_heartbeat(_=Depends(require_auth)):
        """模拟器画面页存活心跳；续期空闲自动停止的计时器。"""
        try:
            state.android.touch()
        except AndroidError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    # 截图/日志工件：必须鉴权 + 防路径穿越（不能用裸 StaticFiles，mount 不继承 Depends）
    runs_dir = state.data_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    @app.get("/runs/{run_id}/{filename}")
    def run_artifact(run_id: int, filename: str, _=Depends(require_auth)):
        base = (state.data_dir / "runs" / str(run_id)).resolve()
        target = (base / filename).resolve()
        if base not in target.parents and target != base:
            raise HTTPException(status_code=404)
        if not target.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(target)

    @app.on_event("shutdown")
    def _cleanup_takeover():
        # server 关闭/重启时兜底清理接管会话，避免 Xvfb/Selkies/浏览器变孤儿进程。
        # stop() 幂等，没在跑也安全。
        state.takeover.stop()
        state.android.stop()
        state.subscriptions.stop()

    @app.on_event("startup")
    def _start_proxy_subscriptions():
        state.subscriptions.start()

    open_api.register_open_api(
        app, state, start_registration=start_registration, account_rows=_account_rows,
    )
    sub2api.register_sub2api_routes(app, state, require_auth=require_auth)
    sub2api_proxies.register_sub2api_proxy_routes(app, state, require_auth=require_auth)

    # 前端（dist 存在才挂，测试环境无 dist 不报错）
    if WEB_DIST.exists():
        app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")

    return app
