"""接管会话的真实副作用实现：等 X socket 就绪、启动 Chrome 并同步登录 Cookie。

与 server/takeover.py 分开，好让 TakeoverManager 单测完全不碰浏览器 / 文件系统。
"""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from account_manager import chrome_cookies
from account_manager.anymail import AnyMailClient
from account_manager.browser import (
    BROWSER_INSTALL_HINT,
    CHROMIUM_WINDOW,
    TAKEOVER_DENY_HOSTS,
    URL as LOGIN_URL,
    _prepare_chrome_profile,
    browser_proxy_pool_limits,
    build_proxy_options,
    cpu_affinity_list,
    device_env_updates,
    extract_session_key,
    fill_code,
    fill_email,
    find_chrome_binary,
    hcaptcha_visible,
    launch_chromium,
    lookup_timezone,
    open_login,
    open_magic_link,
    running_as_root,
    wait_code_screen,
    wait_for_session_key,
    wait_login_form,
)
from account_manager.fingerprint import DeviceProfile
from account_manager.console import log
from account_manager.external_auth import (
    REMINDER_INTERVAL_S,
    ExternalAuth,
    detect as detect_external_auth,
    fill_code as fill_external_auth_code,
    wait_handoff,
)
from account_manager.flow import _split_login_timeout
from account_manager.mailbox import utc_now_iso
from server.account_identity import PROFILE_DISCARD_MARKER
from server.codex_browser import DASHBOARD, read_dashboard
from account_manager.notify import send_async


# 接管中继的并发上限可独立配置；实际容量需按上游节点验证。
# 交互式浏览中，claude.ai 的 HTTP/2 复用连接、SSE 事件流是几分钟不关的
# 长命连接，槽位按隧道生命周期持有，3 个槽会被前三条长命连接钉死，其余请求
# 全在本地排队 30s 然后超时（表现为满屏「等待上游并发槽位超时」）。
# 浏览器自己的每代理连接池上限会压到这个值以下（见 browser_proxy_pool_limits）。
DEFAULT_TAKEOVER_MAX_UPSTREAM = 16
# 浏览器连接池最少 6 条，槽位再少就留不出余量。
MIN_SAFE_TAKEOVER_MAX_UPSTREAM = 8
PERSISTENT_BROWSER_URLS = {
    "chatgpt": "https://chatgpt.com/",
    "google": "https://accounts.google.com/",
}
CLAUDE_HOME = "https://claude.ai"

# 原生 Chrome 接管默认在 Linux 上启用；设置为 0/false/no/off 回退到 Playwright。
NATIVE_CHROME_ENV = "ACCOUNT_MANAGER_NATIVE_CHROME"
NATIVE_CHROME_LAUNCH_WAIT_S = 0.8
NATIVE_CHROME_COOKIE_WAIT_S = 5.0


# 只限制 Chrome 创建上下文的等待时间，页面导航和人工操作单独计时。
TAKEOVER_LAUNCH_TIMEOUT_MS = 30_000


class BrowserLaunchTimeout(TimeoutError):
    """Chrome 未能创建可供接管的窗口。"""


# 接管页导航只等到 commit（收到首个响应），不等 DOMContentLoaded。
# 页面访问是尽力而为，不作为启动接管的验证条件：即使首个响应超时或
# 代理断开，也保留浏览器和接管画面，让用户在接管画面里手动刷新、继续操作。
TAKEOVER_NAV_WAIT_UNTIL = "commit"
TAKEOVER_NAV_TIMEOUT_MS = 45_000


def _fit_browser_window(display: str) -> None:
    """浏览器窗口刚出现时同步铺满虚拟屏，避免首屏尺寸比屏幕少 1px。"""
    try:
        from server.window_fit import fit_display
        fit_display(display, timeout=0.4)
    except Exception:  # noqa: BLE001 — 缺少 X 连接或单测假显示都不影响启动
        pass


def _open_takeover_page(page, url: str) -> bool:
    try:
        page.goto(url, wait_until=TAKEOVER_NAV_WAIT_UNTIL, timeout=TAKEOVER_NAV_TIMEOUT_MS)
    except PlaywrightError as exc:
        browser = page.context.browser
        if page.is_closed() or (browser is not None and not browser.is_connected()):
            raise
        log(f"打开 {url} 超时或失败（{exc}），浏览器已保留，可在接管画面中手动刷新。")
        return False
    return True


def takeover_max_upstream() -> int:
    raw = os.environ.get("TAKEOVER_MAX_UPSTREAM", "")
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TAKEOVER_MAX_UPSTREAM
    return value if value > 0 else DEFAULT_TAKEOVER_MAX_UPSTREAM


def wait_x_socket(display: str, timeout: float = 10.0, poll: float = 0.1,
                  sock_dir: str = "/tmp/.X11-unix") -> None:
    """轮询等待虚拟 X 服务器的 UNIX socket 出现（display ":100" → 文件 X100）。"""
    num = display.lstrip(":").split(".")[0]
    path = os.path.join(sock_dir, f"X{num}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return
        time.sleep(poll)
    raise TimeoutError(f"等待 X 显示 {display} 就绪超时（{path} 未出现）")


def clear_stale_x_display(display: str, sock_dir: str = "/tmp/.X11-unix",
                          lock_dir: str = "/tmp") -> None:
    """删掉已无进程持有的 X 显示残留（锁文件与 socket）。

    容器重启后 /tmp 里可能还留着上一个 Xvfb 的 socket 文件；它若还在，
    ``wait_x_socket`` 会在新 Xvfb 真正监听前就返回。锁文件里的 PID 仍存活时
    （确有 X server 在用这个显示号）一律不动。
    """
    num = display.lstrip(":").split(".")[0]
    lock = os.path.join(lock_dir, f".X{num}-lock")
    try:
        with open(lock, encoding="ascii") as fh:
            pid = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        pid = 0
    if pid > 0:
        try:
            os.kill(pid, 0)
            return  # 持有者仍在运行
        except ProcessLookupError:
            pass
        except PermissionError:
            return  # 进程存在，只是不属于我们
    for path in (lock, os.path.join(sock_dir, f"X{num}")):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log(f"清理残留的 X 显示文件 {path} 失败：{exc}")


def wait_tcp_port(host: str, port: int, timeout: float = 10.0,
                  poll: float = 0.1, connect_fn=None, what: str = "接管画面") -> None:
    """等待接管画面服务（Selkies）的 Web 端口就绪，避免返回一个尚不可用的接管页。"""
    connect = connect_fn or socket.create_connection
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            conn = connect((host, port), timeout=min(poll, 1.0))
        except OSError:
            time.sleep(poll)
            continue
        conn.close()
        return
    raise TimeoutError(f"等待 {what} Web 端口 {host}:{port} 就绪超时")


class _BrowserHandle:
    def __init__(self, session, relay, page, *, notify=None):
        self._session = session
        self._relay = relay
        self._page = page
        # 外部验证等待时的提醒配置（地址 + 方法，外加面板链接），None 表示不发。
        self._notify = notify or {}
        # 下面两项只存普通值，不读页面，因此可以从别的线程访问：
        # - 快照：最近一次看到的等待状态，面板轮询直接读它，不会阻塞在浏览器线程后面；
        # - 待填验证码：等待循环在浏览器线程上轮询时取走并填入。
        self._state_lock = threading.Lock()
        self._snapshot = None
        self._pending_code = None

    # --- 外部 SSO / 多因素验证（Duo 等）------------------------------

    def external_auth_state(self) -> ExternalAuth:
        """探测当前页面状态并把快照记下来。**只能在浏览器线程上调用**。"""
        current = detect_external_auth(self._page)
        with self._state_lock:
            self._snapshot = current.to_dict() if current else None
        return current

    def external_auth_snapshot(self) -> dict | None:
        """读取最近一次快照（无页面访问，任意线程可调）。"""
        with self._state_lock:
            return dict(self._snapshot) if self._snapshot else None

    def submit_passcode(self, code: str) -> None:
        """排队一个待填入的验证码；由等待中的浏览器线程下一轮取走填入。

        这样即使浏览器线程正阻塞在「等人工确认」的循环里，从 HTTP 线程也能把码递进去，
        而不会因为等着同一个单线程执行器而互锁。
        """
        with self._state_lock:
            self._pending_code = code

    def _take_pending_code(self) -> str | None:
        with self._state_lock:
            code, self._pending_code = self._pending_code, None
        return code

    def _mark_passcode(self, detail: str) -> None:
        """把上一次代填的结果写进快照，让面板如实告知用户。"""
        with self._state_lock:
            if self._snapshot:
                self._snapshot = {**self._snapshot, "passcode_result": detail}

    def fill_passcode(self, code: str) -> bool:
        """把用户自己提供的验证码填进外部验证页（Passcode 模式）。

        只做「代填」，不生成码：Duo 的 passcode 由账号主人自己的设备产生。
        必须在浏览器线程上调用。
        """
        return fill_external_auth_code(self._page, code)

    def _notify_waiting(self, current: ExternalAuth) -> None:
        """人不在面板前面时把他叫回来。只发一条，失败不影响登录。"""
        if not self._notify.get("url"):
            return
        link = self._notify.get("link") or ""
        message = f"{current.describe()}，请在接管画面完成确认。"
        send_async(
            self._notify["url"],
            title="账号登录正在等待人工验证",
            message=message,
            link=link,
            method=self._notify.get("method") or "POST",
        )

    def _wait_external_auth(self) -> None:
        """停在外部验证页时等人工完成，超时抛错。"""
        page = self._page
        if not detect_external_auth(page).provider:
            return
        # 0 / 未配置要区分：0 表示「不等待」，不能隐式变成 900 秒。
        raw_timeout = self._notify.get("timeout_s")
        timeout_s = 900.0 if raw_timeout is None else max(0.0, float(raw_timeout))
        announced = {"at": 0}
        log(f"登录被外部身份验证接管，等待人工完成（最多 {int(timeout_s)}s）。")

        def on_waiting(current: ExternalAuth) -> None:
            log(f"{current.describe()}。浏览器保持打开，页面地址：{current.url}")
            self._notify_waiting(current)

        def on_tick(waited_s: int, current: ExternalAuth) -> None:
            # 待填的验证码由用户从面板递进来，在这里（浏览器线程）取走并填入。
            code = self._take_pending_code()
            if code:
                if fill_external_auth_code(page, code):
                    log("已填入面板提交的验证码，等待页面响应。")
                    self._mark_passcode("已填入验证码，等待页面响应")
                else:
                    log("当前页面没有可填的验证码输入框，请直接在接管画面里操作。")
                    self._mark_passcode("当前页面没有验证码输入框，请在接管画面里操作")
            # 超时可能很长：每隔一段时间写一次日志，不打断等待。
            if (current.kind != "passcode" and waited_s
                    and waited_s % int(REMINDER_INTERVAL_S) == 0):
                if announced["at"] != waited_s:
                    announced["at"] = waited_s
                    log(f"仍在等待 {current.label} 确认… {waited_s}s")

        def on_cleared(waited_s: int) -> None:
            log(f"外部验证已放行（等待 {waited_s}s），继续自动完成登录。")

        pending = wait_handoff(
            page,
            timeout_s=timeout_s,
            on_waiting=on_waiting,
            on_tick=on_tick,
            on_cleared=on_cleared,
        )
        # 等待结束（无论放行还是超时）都不该再显示「正在等确认」。
        with self._state_lock:
            self._snapshot = None
            self._pending_code = None
        if pending is not None:
            raise RuntimeError(
                f"等待{pending.label}确认超时（{int(timeout_s)}s）；"
                "请在接管画面完成验证后重试。"
            )

    def relogin(
        self,
        *,
        email: str,
        mail_base_url: str,
        mail_api_key: str,
        login_timeout: float,
    ) -> str:
        """在当前接管页请求新登录邮件并返回新的 sessionKey。

        该方法由 TakeoverManager 固定派发到创建浏览器的专用线程，不能从
        FastAPI 请求线程直接调用，否则会破坏 Playwright Sync API 的线程绑定。
        """
        page = self._page
        client = AnyMailClient(base_url=mail_base_url, api_key=mail_api_key)
        since = utc_now_iso()

        # 旧 cookie 正是本次重新登录的原因。先删掉，避免后续读取时把它误认成
        # 魔术链接刚换回来的新 sessionKey。
        try:
            page.context.clear_cookies(name="sessionKey")
        except TypeError:
            # 兼容不支持按 name 清理的旧 Playwright 版本。
            page.context.clear_cookies()

        log(f"接管浏览器开始为 {email} 重新自动登录。")
        open_login(page)
        wait_login_form(page)
        fill_email(page, email)

        link_timeout, fallback_timeout = _split_login_timeout(login_timeout)
        link = client.poll_magic_link(
            to=email,
            since=since,
            timeout=link_timeout,
        )
        code = None
        if link is None:
            log(f"未收到登录链接，改试 6 位验证码（最多 {fallback_timeout:.0f}s）。")
            screen_ok = wait_code_screen(page)
            code = client.poll_code(
                to=email,
                since=since,
                timeout=fallback_timeout,
            )

        if link:
            if not open_magic_link(page, link):
                raise RuntimeError("已收到登录链接，但在接管浏览器中打开失败")
        elif code:
            if not screen_ok:
                raise RuntimeError("已收到验证码，但接管浏览器未进入验证码页面")
            if not fill_code(page, code):
                raise RuntimeError("已收到验证码，但自动填写或提交失败")
            page.wait_for_timeout(3_000)
            if hcaptcha_visible(page):
                raise RuntimeError("验证码登录触发 hCaptcha，请在接管画面中手动完成")
        else:
            raise RuntimeError("等待登录邮件超时")

        # 学校/企业邮箱常把登录交给 WorkOS → IdP → Duo：拿到登录链接之后仍需人工
        # 确认一次。这里不再干等到 sessionKey 超时，而是明确等人工放行後再继续。
        self._wait_external_auth()

        # 自动重新登录以取得新的登录 Cookie 为准。
        session_key = wait_for_session_key(page, timeout_ms=30_000)
        if not session_key:
            raise RuntimeError("未取得新的 sessionKey；账号可能已被封或登录未完成")
        log(f"接管浏览器已为 {email} 重新登录并取得新 sessionKey。")
        return session_key

    def codex_usage(self, email):
        return read_dashboard(self._session.context, email)

    def open_codex_dashboard(self):
        context = self._session.context
        tab = next((page for page in context.pages if page.url == DASHBOARD), None)
        if tab is None:
            tab = context.new_page()
            _open_takeover_page(tab, DASHBOARD)
        tab.bring_to_front()

    def session_key(self) -> str:
        """读取接管浏览器当前的 sessionKey Cookie（手动登录后取 sk 用）。"""
        return extract_session_key(self._page) or ""

    def close(self):
        try:
            self._session.close()
        finally:
            if self._relay is not None:
                self._relay.stop()


def _prefill_login_email(page, email: str) -> None:
    """尽力把邮箱预填进登录框（不点继续），失败只记日志，由用户自己输入。"""
    try:
        box = page.get_by_placeholder("Enter your email")
        box.wait_for(state="visible", timeout=20_000)
        box.fill(email)
        log(f"已在登录页预填邮箱：{email}，请在接管画面继续登录。")
    except Exception as exc:  # noqa: BLE001
        log(f"预填登录邮箱失败（{exc}），请在接管画面手动输入。")


def _sync_session_key(context, session_key: str) -> None:
    """复用一致的登录 Cookie；只清理 Claude 的冲突值，并在缺少根路径凭据时补入。"""
    cookies = [
        cookie for cookie in context.cookies()
        if cookie["name"] == "sessionKey" and cookie["domain"].lstrip(".") == "claude.ai"
    ]
    for cookie in cookies:
        if cookie["value"] != session_key:
            context.clear_cookies(
                name="sessionKey", domain=cookie["domain"], path=cookie["path"],
            )
    # 不重写已有的一致值，保留网站设置的有效期、SameSite 等属性。
    # 只有 /api 等路径的 Cookie 无法用于首页登录，仍需补入根路径凭据。
    if not any(cookie["path"] == "/" and cookie["value"] == session_key for cookie in cookies):
        context.add_cookies([{
            "name": "sessionKey",
            "value": session_key,
            "domain": ".claude.ai",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        }])


def native_chrome_enabled(provider: str = "claude") -> bool:
    """Claude 的接管在 Linux 上用原生 Chrome；其它站点保留原 Playwright 路径。"""
    if provider != "claude" or not sys.platform.startswith("linux"):
        return False
    return os.environ.get(NATIVE_CHROME_ENV, "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def native_chrome_args(*, profile_dir, profile_directory: str | None = None,
                       proxy_server: str | None = None, url: str = "about:blank",
                       headless: bool = False, window: tuple[int, int] | None = None) -> list[str]:
    """原生 Google Chrome 的最小启动参数：不包含 Playwright/CDP 自动化开关。"""
    width, height = window or CHROMIUM_WINDOW
    args = [
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-search-engine-choice-screen",
        "--no-service-autorun",
        # 让 Linux Cookie 数据库使用固定密钥的 v10 格式，原生模式才能在外部读写。
        "--password-store=basic",
        f"--window-size={width},{height}",
        "--disable-dev-shm-usage",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    ]
    if not headless:
        args += [
            "--ozone-platform=x11",
            "--force-device-scale-factor=1",
            "--window-position=0,0",
            # 无 GPU 的容器改用 Mesa llvmpipe，与普通 Linux 桌面一致（见 browser.py）。
            "--use-angle=gl",
            "--ignore-gpu-blocklist",
        ]
    if running_as_root():
        args.append("--no-sandbox")
        # 关闭 Chrome 在 root/--no-sandbox 下插入的“不受支持的命令行标志”警告条，
        # 该警告条会挤占 56px 视口高度，也是容器自动化的明显标志。
        args.append("--test-type")
    if profile_directory:
        args.append(f"--profile-directory={profile_directory}")
    if proxy_server:
        args.append(f"--proxy-server={proxy_server}")
        args.append("--proxy-bypass-list=<-loopback>")
    if headless:
        args.append("--headless=new")
    args.append(url)
    return args


class NativeChromeSession:
    """直接通过 subprocess 启动的 Google Chrome，不带任何远程调试端口。"""

    def __init__(self, process: subprocess.Popen, *, binary: str, args: list[str],
                 profile_dir: Path, profile_directory: str | None,
                 cleanup_dir: str | None = None):
        self.process = process
        self.binary = binary
        self.args = args
        self.profile_dir = profile_dir
        self.profile_directory = profile_directory
        self._cleanup_dir = cleanup_dir
        self._closed = False

    @property
    def running(self) -> bool:
        return not self._closed and self.process.poll() is None

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self.process
        pgid = proc.pid
        # 只给主进程发 SIGTERM：Chromium 会正常收尾、退出并刷新 Cookie 数据库；
        # 直接给整个进程组发 SIGTERM 反而会让主进程卡住约 5 秒。
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        # 主进程退出后等待子进程收尾；仍占着资料/临时目录的残留进程再强杀。
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self._group_alive(pgid):
            time.sleep(0.05)
        if self._group_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if self._cleanup_dir:
            shutil.rmtree(self._cleanup_dir, ignore_errors=True)


def launch_native_chromium(*, display: str, profile_dir, profile_directory: str | None = None,
                           proxy_server: str | None = None, timezone: str | None = None,
                           url: str = "about:blank", headless: bool = False,
                           device: DeviceProfile | None = None) -> NativeChromeSession:
    binary = find_chrome_binary()
    profile_dir = Path(profile_dir)
    args = native_chrome_args(
        profile_dir=profile_dir, profile_directory=profile_directory,
        proxy_server=proxy_server, url=url, headless=headless,
        window=device.window_size if device else None,
    )
    env = dict(os.environ)
    env.update(LANG="en_US.UTF-8", LANGUAGE="en_US:en")
    if display and not headless:
        env["DISPLAY"] = display
        env.pop("WAYLAND_DISPLAY", None)
    if timezone:
        env["TZ"] = timezone
    device_updates, cleanup_dir = device_env_updates(device)
    env.update(device_updates)
    command = [binary, *args]
    cpu_list = cpu_affinity_list(device)
    if cpu_list and sys.platform.startswith("linux"):
        taskset = shutil.which("taskset")
        if taskset:
            command = [taskset, "-c", cpu_list, binary, *args]
    try:
        proc = subprocess.Popen(
            command, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        if cleanup_dir:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        raise RuntimeError(
            f"启动原生 Google Chrome 失败（{exc}）。{BROWSER_INSTALL_HINT}"
        ) from exc
    deadline = time.monotonic() + NATIVE_CHROME_LAUNCH_WAIT_S
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            if cleanup_dir:
                shutil.rmtree(cleanup_dir, ignore_errors=True)
            raise RuntimeError(
                f"启动原生 Google Chrome 失败（进程已退出，代码 {code}）。"
                "请检查该账号的浏览器资料是否被占用或需要选择用户。"
            )
        time.sleep(0.05)
    log(f"已启动原生 Google Chrome（headless={headless}）")
    return NativeChromeSession(proc, binary=binary, args=args,
                               profile_dir=profile_dir, profile_directory=profile_directory,
                               cleanup_dir=cleanup_dir)


class NativeChromeHandle:
    """原生 Chrome 接管会话句柄；Cookie/sessionKey 通过资料数据库读写。"""

    def __init__(self, session: NativeChromeSession, *, profile_dir, profile_directory: str | None,
                 relay=None, notify: dict | None = None, temporary_profile: str | None = None,
                 expected_session_key: str = ""):
        self._session = session
        self._relay = relay
        self._profile_dir = Path(profile_dir)
        self._profile_directory = profile_directory or "Default"
        self._notify = notify or {}
        self._temporary_profile = temporary_profile
        self._expected_session_key = expected_session_key
        self._closed = False
        self._cookie_error_logged = False

    def session_key(self) -> str:
        """读取当前 Chrome 资料里的 Claude sessionKey Cookie（无则空串）。"""
        if self._closed:
            return ""
        try:
            return chrome_cookies.read_session_key(self._profile_dir, self._profile_directory) or ""
        except chrome_cookies.CookieStoreError as exc:
            if not self._cookie_error_logged:
                self._cookie_error_logged = True
                log(f"读取原生 Chrome Cookie 失败：{exc}")
            return ""

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._session.close()
            # Chrome 退出时才必定把 Cookie 刷新到磁盘；此时再核对一次账号是否被切换，
            # 避免关窗后才发现资料里混入了另一个账号的 sessionKey。
            if self._expected_session_key and not self._temporary_profile:
                try:
                    final_key = chrome_cookies.read_session_key(
                        self._profile_dir, self._profile_directory,
                    )
                except chrome_cookies.CookieStoreError:
                    final_key = ""
                if final_key and final_key != self._expected_session_key:
                    (self._profile_dir / PROFILE_DISCARD_MARKER).touch(mode=0o600)
        finally:
            if self._relay is not None:
                self._relay.stop()
            if self._temporary_profile:
                shutil.rmtree(self._temporary_profile, ignore_errors=True)


def _open_native_takeover_browser(*, session_key: str, proxy: str = "", display: str = ":100",
                                  router_url: str = "", login_email: str = "",
                                  profile_dir=None, on_stage=None, notify: dict | None = None,
                                  provider: str = "claude", codex_dashboard=False,
                                  device: DeviceProfile | None = None):
    report = on_stage or (lambda stage: None)
    max_upstream = takeover_max_upstream()
    if router_url:
        proxy_options, relay = {"server": router_url}, None
        timezone = lookup_timezone(router_url) if proxy else None
    else:
        report("network")
        proxy_options, relay, timezone = build_proxy_options(
            proxy or None, max_upstream=max_upstream,
            deny_hosts=TAKEOVER_DENY_HOSTS,
        )
    if proxy_options and (proxy_options.get("username") or proxy_options.get("password")):
        if relay is not None:
            relay.stop()
        raise RuntimeError("原生 Chrome 接管不支持在启动参数中携带代理认证；请使用接管路由或免认证代理。")
    proxy_server = proxy_options.get("server") if proxy_options else None
    pool_limits = browser_proxy_pool_limits(max_upstream)
    if relay is not None and max_upstream < MIN_SAFE_TAKEOVER_MAX_UPSTREAM:
        log(
            f"TAKEOVER_MAX_UPSTREAM={max_upstream} 低于 {MIN_SAFE_TAKEOVER_MAX_UPSTREAM}："
            f"浏览器连接池至少 {pool_limits[0]} 条，空闲长连接仍可能占满中继槽位。"
        )
    temporary_profile = None
    if profile_dir is None:
        temporary_profile = tempfile.mkdtemp(prefix="account-manager-native-")
        profile_path = Path(temporary_profile)
    else:
        profile_path = Path(profile_dir)
    try:
        profile_path.mkdir(parents=True, mode=0o700, exist_ok=True)
        profile_path.chmod(0o700)
        report("browser")
        directory = _prepare_chrome_profile(profile_path, pool_limits)
        if session_key and not chrome_cookies.cookie_db_ready(profile_path, directory):
            init = launch_native_chromium(
                display=display, profile_dir=profile_path, profile_directory=directory,
                proxy_server=proxy_server, timezone=timezone, url="about:blank",
                headless=True, device=device,
            )
            try:
                deadline = time.monotonic() + NATIVE_CHROME_COOKIE_WAIT_S
                while (time.monotonic() < deadline
                       and not chrome_cookies.cookie_db_ready(profile_path, directory)):
                    if not init.running:
                        break
                    time.sleep(0.05)
            finally:
                init.close()
            directory = _prepare_chrome_profile(profile_path, pool_limits)
            if not chrome_cookies.cookie_db_ready(profile_path, directory):
                raise chrome_cookies.CookieStoreError("Chrome 未能创建 Cookie 数据库")
        if session_key:
            chrome_cookies.sync_session_key(profile_path, directory, session_key)
        existing_key = ""
        if chrome_cookies.cookie_db_ready(profile_path, directory):
            existing_key = chrome_cookies.read_session_key(profile_path, directory)
        logged_in = bool(session_key or existing_key)
        url = CLAUDE_HOME if logged_in else LOGIN_URL
        session = launch_native_chromium(
            display=display, profile_dir=profile_path, profile_directory=directory,
            proxy_server=proxy_server, timezone=timezone, url=url, headless=False,
            device=device,
        )
        _fit_browser_window(display)
    except Exception as exc:
        if relay is not None:
            relay.stop()
        if temporary_profile:
            shutil.rmtree(temporary_profile, ignore_errors=True)
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(f"打开原生 Chrome 接管失败（{exc}）。") from exc
    report("session")
    report("page")
    if url == LOGIN_URL and login_email:
        log(f"原生 Chrome 已打开登录页，请在接管画面输入邮箱：{login_email}")
    return NativeChromeHandle(
        session, profile_dir=profile_path, profile_directory=directory,
        relay=relay, notify=notify, temporary_profile=temporary_profile,
        expected_session_key=session_key,
    )


def _open_playwright_takeover_browser(*, session_key: str, proxy: str = "", display: str = ":100",
                                      router_url: str = "",
                                      login_email: str = "", profile_dir=None, on_stage=None,
                                      notify: dict | None = None, provider: str = "claude",
                                      codex_dashboard=False, device: DeviceProfile | None = None):
    """在指定 X display 上打开账号的 Chrome 资料，返回带 .close() 的句柄。

    有 Claude 凭据时按需同步，已有持久登录状态时直接打开首页。

    浏览器对代理的连接池上限低于中继槽位：用户逐个打开新站点时，由浏览器关掉
    已访问站点的空闲长连接，而不是让新连接在中继里排队到超时。
    """
    report = on_stage or (lambda stage: None)
    max_upstream = takeover_max_upstream()
    if router_url:
        proxy_options, relay = {"server": router_url}, None
        timezone = lookup_timezone(router_url) if proxy else None
    else:
        report("network")
        proxy_options, relay, timezone = build_proxy_options(
            proxy or None, max_upstream=max_upstream,
            deny_hosts=TAKEOVER_DENY_HOSTS,
        )
    pool_limits = browser_proxy_pool_limits(max_upstream)
    if relay is not None and max_upstream < MIN_SAFE_TAKEOVER_MAX_UPSTREAM:
        log(
            f"TAKEOVER_MAX_UPSTREAM={max_upstream} 低于 {MIN_SAFE_TAKEOVER_MAX_UPSTREAM}："
            f"浏览器连接池至少 {pool_limits[0]} 条，空闲长连接仍可能占满中继槽位。"
        )
    try:
        report("browser")
        session = launch_chromium(
            headless=False,
            proxy=proxy_options,
            display=display,  # 挂到接管专用的 :100 虚拟屏（Selkies 推流）
            timezone=timezone,
            proxy_pool_limits=pool_limits,
            profile_dir=profile_dir,
            timeout_ms=TAKEOVER_LAUNCH_TIMEOUT_MS,
            device=device,
        )
    except Exception as exc:
        if relay is not None:
            relay.stop()
        if isinstance(exc, PlaywrightTimeoutError):
            raise BrowserLaunchTimeout(
                f"Google Chrome 启动超时（{TAKEOVER_LAUNCH_TIMEOUT_MS // 1000} 秒）。"
                "请检查该账号的浏览器资料是否被占用或需要选择用户。"
            ) from None
        raise RuntimeError(
            f"启动接管浏览器失败（{exc}）。{BROWSER_INSTALL_HINT}，并确认 Xvfb 可用。"
        ) from exc
    _fit_browser_window(display)
    try:
        # 持久化上下文启动时自带一个空白标签页，直接复用，接管画面里不留多余空页。
        context = session.context
        page = context.pages[0] if context.pages else context.new_page()
        report("session")
        url = DASHBOARD if provider == "chatgpt" and codex_dashboard else PERSISTENT_BROWSER_URLS.get(provider)
        if not url:
            if session_key:
                _sync_session_key(context, session_key)
            logged_in = session_key or (profile_dir and extract_session_key(page))
            url = CLAUDE_HOME if logged_in else LOGIN_URL
        report("page")
        if not _open_takeover_page(page, url):
            report("page_unavailable")
        elif url == LOGIN_URL and login_email:
            _prefill_login_email(page, login_email)
    except Exception as exc:
        session.close()
        if relay is not None:
            relay.stop()
        raise RuntimeError(f"打开接管页面失败（{exc}）。") from exc
    return _BrowserHandle(session, relay, page, notify=notify)


def open_takeover_browser(*, session_key: str, proxy: str = "", display: str = ":100",
                          router_url: str = "",
                          login_email: str = "", profile_dir=None, on_stage=None,
                          notify: dict | None = None, provider: str = "claude", codex_dashboard=False,
                          device: DeviceProfile | None = None):
    if native_chrome_enabled(provider):
        return _open_native_takeover_browser(
            session_key=session_key, proxy=proxy, display=display, router_url=router_url,
            login_email=login_email, profile_dir=profile_dir, on_stage=on_stage,
            notify=notify, provider=provider, codex_dashboard=codex_dashboard,
            device=device,
        )
    return _open_playwright_takeover_browser(
        session_key=session_key, proxy=proxy, display=display, router_url=router_url,
        login_email=login_email, profile_dir=profile_dir, on_stage=on_stage,
        notify=notify, provider=provider, codex_dashboard=codex_dashboard,
        device=device,
    )
