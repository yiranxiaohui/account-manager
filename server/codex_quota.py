"""用独立的官方 Codex CLI 登录查询本人额度。面板只接收设备授权提示和用量摘要。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from server.account_identity import profile_path
from server.xray_router import RoutingError, XrayRouter

WINDOWS = {300: "session", 10080: "weekly_all"}
DEVICE_PAGE = "https://auth.openai.com/codex/device"


class CodexError(Exception):
    """仅使用固定的、可以返回给面板的消息。"""


def summary(account: dict, limits: dict) -> tuple[str, dict]:
    """只认 Codex 通用额度。不能根据 primary/secondary 的位置猜测时长。"""
    buckets = limits.get("rateLimitsByLimitId")
    bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    if bucket is None:
        bucket = limits.get("rateLimits")
    if (not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex")
            or not ("primary" in bucket or "secondary" in bucket)):
        raise CodexError("未收到 Codex 通用额度，已保留上次结果")
    plan = bucket.get("planType")
    if not plan or plan == "unknown":
        plan = account.get("planType")
    if not isinstance(plan, str) or not re.fullmatch(r"[a-z0-9_]{1,48}", plan):
        plan = "unknown"
    windows = {}
    for name in ("primary", "secondary"):
        item = bucket.get(name)
        if item is None:
            continue
        if not isinstance(item, dict):
            raise CodexError("Codex 额度格式异常，已保留上次结果")
        minutes = item.get("windowDurationMins")
        if not isinstance(minutes, int) or minutes not in WINDOWS:
            continue
        used = item.get("usedPercent")
        if type(used) not in (int, float) or not 0 <= used <= 100 or minutes in windows:
            raise CodexError("Codex 额度百分比或窗口异常，已保留上次结果")
        reset = item.get("resetsAt")
        if reset is not None and (type(reset) is not int or not 0 < reset < 253402300800):
            raise CodexError("Codex 重置时间异常，已保留上次结果")
        windows[minutes] = {
            "kind": WINDOWS[minutes], "percent": used,
            "resets_at": datetime.fromtimestamp(reset, timezone.utc).isoformat() if reset else "",
        }
    return plan, {"source": "codex", "windows": [windows[k] for k in sorted(windows)]}


class _Client:
    """单次 stdio 会话，串行请求。仅调用登录、账号、额度相关的 RPC。"""

    def __init__(self, proc):
        self.proc = proc
        self.serial = 0

    async def send(self, message):
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        await self.proc.stdin.drain()

    async def read(self):
        line = await self.proc.stdout.readline()
        if not line:
            raise CodexError("Codex 客户端意外退出，请检查安装版本")
        message = json.loads(line)
        if not isinstance(message, dict):
            raise CodexError("Codex 客户端响应异常")
        return message

    async def request(self, method, params=None):
        self.serial += 1
        await self.send({"method": method, "params": params or {}, "id": self.serial})
        while True:
            event = await self.read()
            if event.get("id") != self.serial or "method" in event:
                continue
            if not isinstance(event.get("result"), dict):
                # 原始错误可能带有代理、请求或授权信息。
                if method == "account/login/start":
                    raise CodexError("无法发起设备授权，请检查网络和 ChatGPT 的设备代码登录设置")
                raise CodexError("Codex 查询失败，请检查账号代理和授权状态，或稍后再试")
            return event["result"]

    async def login(self, notify):
        async with asyncio.timeout(35):
            prompt = await self.request("account/login/start", {"type": "chatgptDeviceCode"})
        code = prompt.get("userCode")
        login_id = prompt.get("loginId")
        if (prompt.get("type") != "chatgptDeviceCode" or not login_id
                or prompt.get("verificationUrl") != DEVICE_PAGE
                or not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9-]{4,32}", code)):
            raise CodexError("Codex 设备授权提示无效，请确认客户端版本")
        notify({"verification_url": DEVICE_PAGE, "user_code": code})
        async with asyncio.timeout(900):
            while True:
                event = await self.read()
                if event.get("method") != "account/login/completed":
                    continue
                params = event.get("params") or {}
                if params.get("loginId") != login_id:
                    continue
                if params.get("success") is not True:
                    raise CodexError("设备授权未完成或已过期，请重新发起")
                return

    async def quota(self, email):
        async with asyncio.timeout(35):
            response = await self.request("account/read", {"refreshToken": False})
            account = response.get("account")
            if not isinstance(account, dict) or account.get("type") != "chatgpt":
                raise CodexError("Codex 尚未登录或授权已失效，请重新连接")
            if str(account.get("email") or "").strip().lower() != email.strip().lower():
                raise CodexError("Codex 返回的邮箱与所选账号不符，未保存结果")
            limits = await self.request("account/rateLimits/read", {"excludeResetCreditDetails": True})
            return summary(account, limits)


@asynccontextmanager
async def _client(home: Path, proxy: str):
    # 不继承宿主机的 API key、CODEX_HOME、配置和代理。仅向 CLI 传本地 HTTP 代理地址。
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "CODEX_HOME": str(home)}
    router = XrayRouter() if proxy else None
    proc = None
    setup = None

    def start_proxy():
        router.start(http=True)
        router.apply(proxy, (), {})

    try:
        if router:
            # 关闭授权弹窗可能正遇到启动流程。清理前必须等工作线程退出。
            setup = asyncio.create_task(asyncio.to_thread(start_proxy))
            await asyncio.shield(setup)
            env.update(HTTPS_PROXY=router.local_url, HTTP_PROXY=router.local_url)
        binary = os.environ.get("ACCOUNT_MANAGER_CODEX_BIN") or "codex"
        proc = await asyncio.create_subprocess_exec(
            binary, "app-server", "--stdio", "-c", 'cli_auth_credentials_store="file"',
            "-c", "check_for_update_on_startup=false", cwd=home, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=1024 * 1024,
        )
        client = _Client(proc)
        async with asyncio.timeout(15):
            await client.request("initialize", {
                "clientInfo": {"name": "account_manager", "title": "Account Manager", "version": "1.0"},
                "capabilities": None,
            })
            await client.send({"method": "initialized"})
        yield client
    except FileNotFoundError:
        raise CodexError("服务端未安装 Codex CLI，请检查 ACCOUNT_MANAGER_CODEX_BIN") from None
    except TimeoutError:
        raise CodexError("Codex 请求或设备授权超时，请重试") from None
    except RoutingError:
        raise CodexError("无法启用账号代理，请检查代理和 Xray 配置") from None
    except (ValueError, OSError):
        raise CodexError("Codex 客户端通信失败，请稍后重试") from None
    finally:
        if proc is not None:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        if router:
            await asyncio.gather(setup, return_exceptions=True)
            await asyncio.to_thread(router.stop)


class CodexQuota:
    def __init__(self, data_dir):
        self.root = (data_dir / "codex").resolve()
        self._lock = threading.Lock()
        self._busy = set()

    def home(self, email):
        return profile_path(self.root, email, "chatgpt")

    @contextmanager
    def reserve(self, refs):
        """查询、授权、删除、改名共享同一个账号锁，包括批量删除。"""
        emails = {email.strip().lower() for email, kind in refs if kind == "chatgpt"}
        with self._lock:
            if self._busy & emails:
                raise CodexError("该账号正在查询或授权 Codex，请完成或取消后再试")
            self._busy.update(emails)
        try:
            yield
        finally:
            with self._lock:
                self._busy.difference_update(emails)

    def forget(self, email):
        home = self.home(email)
        if home.exists():
            try:
                shutil.rmtree(home)
            except OSError:
                raise CodexError("无法清理本地 Codex 登录，请检查目录权限") from None

    async def query(self, email, proxy, login, notify):
        home = self.home(email)
        if not login:
            if not home.is_dir():
                raise CodexError("请先连接 Codex")
            async with _client(home, proxy) as client:
                return await client.quota(email)
        if home.exists():
            raise CodexError("已连接 Codex，请先断开再授权")
        self.root.mkdir(mode=0o700, exist_ok=True)
        home.parent.mkdir(mode=0o700, exist_ok=True)
        # 取消、超时、邮箱不符都丢弃临时目录。只有成功验证并取得结果才持久化。
        with tempfile.TemporaryDirectory(dir=home.parent) as tmp:
            async with _client(Path(tmp), proxy) as client:
                await client.login(notify)
                result = await client.quota(email)
            Path(tmp).rename(home)
            return result


async def login_events(query):
    """只向本次请求推送设备授权指引。心跳保持反代连接，关闭弹窗会取消查询。"""
    events = asyncio.Queue()

    async def run():
        try:
            result = await query(lambda prompt: events.put_nowait({"stage": prompt}))
            events.put_nowait({"ready": result})
        except CodexError as exc:
            events.put_nowait({"error": 409, "detail": str(exc)})
        except Exception:
            events.put_nowait({"error": 500, "detail": "Codex 授权失败，请检查客户端和存储目录"})

    task = asyncio.create_task(run())
    try:
        while True:
            try:
                event = await asyncio.wait_for(events.get(), 15)
            except TimeoutError:
                yield "\n"
                continue
            yield json.dumps(event) + "\n"
            if "stage" not in event:
                break
    finally:
        if not task.done():
            task.cancel()
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
