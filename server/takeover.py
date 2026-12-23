"""接管会话：按账号复用 Chrome 资料，通过 Selkies 将浏览器画面推给网页。

与注册流程（server/runner.py）平级、各用各的屏：注册自管 :110 起的 Xvfb
（account_manager/display.py），接管自管 :100 的 Xvfb，再由 Selkies 把这块屏以
H.264 视频流经 WebSocket 推给网页客户端。Selkies 按网页窗口实时调整屏幕分辨率，
支持双向剪贴板，客户端断线自动重连。单例：同一时刻只允许一个接管会话。

手动登录与列表接管共用资料目录。只有 Claude 支持额外的 sessionKey 同步。
Selkies 只绑 localhost，不对外暴露端口，
由同容器 Nginx 反代，并通过 FastAPI auth_request 复用面板鉴权。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from account_manager import console
from account_manager.fingerprint import profile_for
from server.account_identity import (
    ACCOUNT_TYPES as BROWSER_PROVIDERS, PROFILE_DISCARD_MARKER, available_profiles, profile_path,
)

# Selkies 装在镜像的独立 venv 里（见 Dockerfile），可用该变量指定可执行文件。
SELKIES_BIN_ENV = "ACCOUNT_MANAGER_SELKIES_BIN"
# 与 server/window_fit.py 的 XVFB_MAX 保持一致：这是屏幕可调整的上限，
# 启动后先经 RandR 缩到正常桌面，再启动浏览器；客户端仍可扩大到此上限。
XVFB_SCREEN = "8192x4096x24"
PROFILE_ONLY_PROVIDERS = BROWSER_PROVIDERS[1:]
# Selkies 启动要加载 Python 依赖和编码器，慢机器上需要多等一会儿。
SELKIES_READY_TIMEOUT_S = 30.0

# 面板轮询外部验证状态时，单个页面探测最多等这么久；超时就先用上一次的快照。
EXTERNAL_AUTH_PROBE_TIMEOUT_S = 5.0


def xvfb_argv(display: str) -> list[str]:
    """接管虚拟屏：只开本地 UNIX socket；浏览器由本进程创建，因此关闭 Xauthority 校验。"""
    return [
        "Xvfb", display,
        "-screen", "0", XVFB_SCREEN,
        "-nolisten", "tcp", "-noreset", "-ac", "-dpi", "96",
        "+extension", "GLX", "+extension", "Composite",
    ]


def selkies_bin() -> str:
    return os.environ.get(SELKIES_BIN_ENV) or "selkies"


def selkies_argv(port: int, *, subfolder: str = "/vnc",
                 title: str = "Account Manager 接管",
                 manual_resolution: tuple[int, int] | None = None) -> list[str]:
    """Selkies 只做「把这块屏推给网页」：

    - 只绑 127.0.0.1，路径前缀 /vnc，外层 Nginx + 面板 Cookie 负责鉴权，自身不再要密码；
    - 只走 WebSocket（与面板同一个端口），不开 WebRTC/UDP；
    - 音频、麦克风、摄像头、手柄、打印、文件传输、分享链接、副屏、命令执行等接管用不到的
      功能全部关闭，侧边栏只留画质、分辨率、剪贴板、全屏和手机输入相关的按钮；
    - 帧率默认 30（可在侧边栏调到 60），登录类页面足够流畅，又能省一半 CPU 编码开销。

    其余参数仍可用容器环境变量 ``SELKIES_*`` 调整（命令行参数优先）。
    """
    off = "false"
    argv = [
        selkies_bin(),
        "--addr", "127.0.0.1",
        "--port", str(port),
        "--subfolder", subfolder,
        "--mode", "websockets",
        f"--enable-basic-auth={off}",
        f"--audio-enabled={off}",
        f"--microphone-enabled={off}",
        f"--webcam-enabled={off}",
        f"--gamepad-enabled={off}",
        f"--printing-enabled={off}",
        "--file-transfers=none",
        f"--command-enabled={off}",
        f"--enable-sharing={off}",
        f"--enable-collab={off}",
        f"--enable-shared={off}",
        f"--enable-player2={off}",
        f"--enable-player3={off}",
        f"--enable-player4={off}",
        f"--second-screen={off}",
        "--enable-clipboard=true",
        "--clipboard-seamless=true",
        "--enable-resize=false" if manual_resolution else "--enable-resize=true",
        "--framerate=30,8-60",
        f"--ui-title={title}",
        f"--ui-show-logo={off}",
        f"--ui-sidebar-show-apps={off}",
        f"--ui-sidebar-show-files={off}",
        f"--ui-sidebar-show-gamepads={off}",
        f"--ui-sidebar-show-webcam={off}",
        f"--ui-sidebar-show-sharing={off}",
        f"--ui-sidebar-show-audio-settings={off}",
        f"--ui-sidebar-show-gaming-mode={off}",
    ]
    if manual_resolution:
        width, height = manual_resolution
        # 固定虚拟屏分辨率，避免浏览器 screen.* 变成面板画布的任意尺寸；
        # 客户端画面由 Selkies 缩放显示，输入坐标仍按流分辨率换算。
        argv += [
            "--manual-resolution=true",
            "--manual-width", str(width),
            "--manual-height", str(height),
        ]
    return argv


class TakeoverBusy(Exception):
    pass


class TakeoverError(Exception):
    pass


class ProcessLauncher:
    """subprocess.Popen 的薄封装，便于测试注入假实现。

    子进程留在面板进程的进程组里：面板被 supervisord 整组停止时一并退出，不会留下
    占着 :100 和 Web 端口的孤儿进程。
    """

    def spawn(self, argv: list[str], env: dict | None = None, stdout=None):
        """stdout 给一个已打开的文件时，子进程的标准输出和错误都写进去。"""
        if stdout is None:
            return subprocess.Popen(argv, env=env)
        return subprocess.Popen(argv, env=env, stdout=stdout, stderr=subprocess.STDOUT)


def _terminate(proc) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class TakeoverManager:
    def __init__(self, *, now_fn, launcher=None, browser_fn=None,
                 wait_display_fn=None, wait_web_fn=None, window_fitter_fn=None,
                 clear_display_fn=None, initialize_display_fn=None,
                 profiles_dir=None, display=":100", web_port=14500, network=None):
        self._network = network
        self.now_fn = now_fn
        self.launcher = launcher or ProcessLauncher()
        self._browser_fn = browser_fn
        if window_fitter_fn is not None:
            self._window_fitter_fn = window_fitter_fn
        else:
            from server.window_fit import WindowFitter
            self._window_fitter_fn = lambda display: WindowFitter(display).start()
        if wait_display_fn is not None:
            self._wait_display = wait_display_fn
        else:
            from server.takeover_browser import wait_x_socket
            self._wait_display = lambda display: wait_x_socket(display)
        if wait_web_fn is not None:
            self._wait_web = wait_web_fn
        else:
            from server.takeover_browser import wait_tcp_port
            self._wait_web = lambda host, port: wait_tcp_port(
                host, port, timeout=SELKIES_READY_TIMEOUT_S, what="Selkies",
            )
        if clear_display_fn is not None:
            self._clear_display = clear_display_fn
        else:
            from server.takeover_browser import clear_stale_x_display
            self._clear_display = clear_stale_x_display
        if initialize_display_fn is None:
            from server.takeover_display import initialize_display
            initialize_display_fn = initialize_display
        self._initialize_display = initialize_display_fn
        self.profiles_dir = Path(profiles_dir) if profiles_dir is not None else None
        self._profile_email = None
        self._profile_dir = None
        self._staged_profile = False
        self.display = display
        self.web_port = web_port
        self._lock = threading.RLock()
        self._quota_profiles: set[str] = set()
        self._active = False
        self._email = None
        self._started_at = None
        self._mode = None
        self._account_type = "claude"
        self._proxy = ""
        self._login_email = ""
        self._saved_key = ""
        self._rejected_keys: set[str] = set()
        self._xvfb = None
        self._selkies = None
        self._runtime_dir = None
        self._browser = None
        self._browser_executor = None
        self._window_fitter = None
        self._timer = None
        self._timer_generation = 0
        self._idle_timeout_s = 0.0
        # 外部 SSO / 多因素验证（Duo 等）：提醒配置 + 最近一次读到的等待状态。
        self._notify = {}
        self._external_auth = None
        # 浏览器线程上正在跑长操作时，不要给它再排探测任务。
        self._browser_inflight = 0
        self._external_auth_probe = None

    def status(self) -> dict:
        with self._lock:
            result = {
                "running": self._active,
                "email": self._email,
                "started_at": self._started_at,
                "mode": self._mode,
                **({"profile_email": self._login_email}
                   if self._mode in PROFILE_ONLY_PROVIDERS else {}),
                "external_auth": self._external_auth,
            }
            if self._active:
                result["account_type"] = self._account_type
                result["relogin_supported"] = callable(getattr(self._browser, "relogin", None))
                if self._network:
                    result["routing"] = self._network.status()
            return result

    def external_auth_state(self, *, refresh: bool = True) -> dict | None:
        """当前是否停在 Duo / IdP 的验证页。面板轮询它来显示等待提示条。

        浏览器线程正在跑一个长操作（如重新登录里等人工确认）时**不**提交探测任务：
        那个单线程执行器只会在长操作结束后才跑它，既拿不到及时状态，又会让排队
        任务越积越多。这种情况下直接返回等待循环自己写下的快照。
        """
        with self._lock:
            if not self._active or self._browser is None or self._browser_executor is None:
                self._external_auth = None
                return None
            if self._mode in PROFILE_ONLY_PROVIDERS:
                return None
            snapshot = getattr(self._browser, "external_auth_snapshot", None)
            cached = snapshot() if callable(snapshot) else None
            if cached is not None:
                self._external_auth = cached
                return cached
            probe = getattr(self._browser, "external_auth_state", None)
            if not refresh or not callable(probe) or self._browser_inflight > 0:
                return self._external_auth
            # 浏览器线程正忙时探测任务只会在忙完后才跑。同一个探测不重复排队，
            # 拿不到及时结果就先返回上一次的快照，不堆任务也不堵请求线程。
            pending = self._external_auth_probe
            if pending is not None and not pending.done():
                return self._external_auth
            try:
                pending = self._browser_executor.submit(probe)
            except Exception as exc:  # noqa: BLE001 — 执行器已关
                console.log(f"读取外部验证状态失败：{type(exc).__name__}")
                return self._external_auth
            self._external_auth_probe = pending
            try:
                current = pending.result(timeout=EXTERNAL_AUTH_PROBE_TIMEOUT_S)
            except TimeoutError:
                # 页面正在加载等：这一轮不更新，下一轮再读。
                return self._external_auth
            except Exception as exc:  # noqa: BLE001 — 页面已关等情况只降级，不报错
                console.log(f"读取外部验证状态失败：{type(exc).__name__}")
                return self._external_auth
            self._external_auth = current.to_dict() if current else None
            return self._external_auth

    def fill_passcode(self, *, code: str) -> bool:
        """把用户自己手机上的验证码递给等待中的浏览器（只代填，不生成）。

        不提交到浏览器线程：那个线程此刻正阻塞在「等人工确认」的循环里，提交只会互锁。
        这里只把码放到队列里，由循环下一轮取走填入。
        """
        with self._lock:
            if not self._active or self._browser is None:
                raise TakeoverError("当前没有活动的接管会话")
            submit = getattr(self._browser, "submit_passcode", None)
            if not callable(submit):
                raise TakeoverError("当前接管浏览器不支持代填验证码")
            try:
                submit(code)
            except Exception as exc:  # noqa: BLE001
                console.log(f"代填验证码失败：{exc}")
                raise TakeoverError(f"代填验证码失败：{exc}") from exc
            return True

    def capture_context(self) -> dict:
        """供面板取 sk 时使用的内部上下文（含代理，切勿原样返回给前端）。"""
        with self._lock:
            return {
                "running": self._active,
                "mode": self._mode,
                "email": self._email,
                "login_email": self._login_email,
                "proxy": self._network.bound_url() if self._network else self._proxy,
                "saved_key": self._saved_key,
                "rejected_keys": set(self._rejected_keys),
                "account_type": self._account_type,
            }

    def start(self, *, email, session_key, proxy="", proxy_id="", idle_timeout_s=900,
              mode="account", login_email="",
              on_stage=None, notify=None, codex_dashboard=False) -> dict:
        report = on_stage or (lambda stage: None)
        with self._lock:
            if self._active:
                raise TakeoverBusy("已有接管会话，请先结束")
            if mode == "chatgpt" and (email or login_email or "").strip().lower() in self._quota_profiles:
                raise TakeoverBusy("该账号正在查询浏览器额度，请稍后再接管")
            if self._browser_fn is None:
                from server.takeover_browser import open_takeover_browser
                self._browser_fn = open_takeover_browser
            try:
                # 先起虚拟屏，再让 Selkies 挂上去推流。上次异常退出（如容器重启）
                # 可能留下 :100 的 socket 文件，先清掉，免得「等屏就绪」被旧文件骗过。
                report("display")
                device = profile_for(email or login_email or "")
                self._clear_display(self.display)
                self._xvfb = self.launcher.spawn(xvfb_argv(self.display))
                self._wait_display(self.display)
                self._initialize_display(self.display, device.screen)
                # Selkies 的运行时 socket（输入、剪贴板等）放在会话私有的临时目录，
                # 结束时整个删掉。
                report("stream")
                self._runtime_dir = tempfile.mkdtemp(prefix="account-manager-selkies-")
                env = dict(os.environ)
                env.update(DISPLAY=self.display, XDG_RUNTIME_DIR=self._runtime_dir)
                env.pop("WAYLAND_DISPLAY", None)
                self._selkies = self.launcher.spawn(
                    selkies_argv(self.web_port, manual_resolution=device.screen), env=env,
                )
                self._wait_web("127.0.0.1", self.web_port)
                # Playwright 的 Sync API 通过线程绑定的 greenlet 驱动事件循环。
                # FastAPI 的启动、停止请求可能落到不同工作线程，因此浏览器的
                # 创建和关闭都必须显式派发到同一条专用线程。
                self._browser_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="takeover-browser",
                )
                provider = mode if mode in PROFILE_ONLY_PROVIDERS else "claude"
                self._profile_email = email or login_email or None
                if mode in PROFILE_ONLY_PROVIDERS and (not self._profile_email or not self.profiles_dir):
                    raise TakeoverError("接管需要邮箱和浏览器资料目录")
                if self.profiles_dir is not None:
                    self.profiles_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                    self.profiles_dir.chmod(0o700)
                    if self._profile_email:
                        self._profile_dir = self.profile_path(self._profile_email, provider=provider)
                    elif mode == "manual":
                        # 兼容未提供邮箱的旧客户端，关窗后才可迁移 Chrome 正在写入的目录。
                        self._profile_dir = Path(tempfile.mkdtemp(prefix=".manual-", dir=self.profiles_dir))
                        self._staged_profile = True
                if self._profile_dir is not None:
                    self._profile_dir.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                    self._profile_dir.parent.chmod(0o700)
                    if (self._profile_dir / PROFILE_DISCARD_MARKER).exists():
                        shutil.rmtree(self._profile_dir)
                network_options = {}
                if self._network:
                    report("network")
                    network_options["router_url"] = self._network.start(
                        email or login_email or "", provider, proxy_id, proxy,
                    )
                self._browser = self._browser_executor.submit(
                    self._browser_fn,
                    session_key=session_key,
                    proxy=proxy,
                    **network_options,
                    display=self.display,
                    login_email=login_email,
                    **({"provider": mode} if mode in PROFILE_ONLY_PROVIDERS else {}),
                    **({"codex_dashboard": True} if codex_dashboard and mode == "chatgpt" else {}),
                    **({"profile_dir": self._profile_dir} if self._profile_dir is not None else {}),
                    **({"on_stage": on_stage} if on_stage else {}),
                    **({"notify": notify} if notify else {}),
                    device=device,
                ).result()
                # 桌面没有窗口管理器：由它把浏览器窗口持续铺满虚拟屏，
                # 否则固定 1280x900 的窗口在宽屏右侧留黑、在矮视窗底部被裁掉。
                report("window")
                self._window_fitter = self._window_fitter_fn(self.display)
            except Exception as exc:  # noqa: BLE001
                console.log(f"启动接管会话失败：{exc}")
                self._teardown()
                raise TakeoverError(f"启动接管会话失败：{exc}") from exc
            self._active = True
            self._email = email or None
            self._started_at = self.now_fn()
            self._mode = mode
            self._account_type = provider
            self._proxy = proxy or ""
            self._login_email = login_email or ""
            self._saved_key = session_key or ""
            self._rejected_keys = set()
            self._notify = notify or {}
            self._external_auth = None
            self._external_auth_probe = None
            self._browser_inflight = 0
            console.log(
                f"接管会话已启动：{email}" if mode == "account"
                else f"手动登录会话已启动：{login_email or '（未指定邮箱）'}"
            )
            self._idle_timeout_s = float(idle_timeout_s)
            self._arm_idle_timer_locked()
            return {"email": email, "started_at": self._started_at,
                    "relogin_supported": callable(getattr(self._browser, "relogin", None)),
                    **({"routing": self._network.status()} if self._network else {})}

    def _arm_idle_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer_generation += 1
        generation = self._timer_generation
        self._timer = threading.Timer(
            self._idle_timeout_s, self._idle_stop, args=(generation,),
        )
        self._timer.daemon = True
        self._timer.start()

    def touch(self) -> None:
        """续期活动接管会话的空闲回收计时器。"""
        with self._lock:
            if not self._active:
                raise TakeoverError("当前没有活动的接管会话")
            self._arm_idle_timer_locked()

    def relogin(self, **kwargs) -> str:
        """在活动接管浏览器所属线程执行一次自动重新登录。

        真正等浏览器的那段时间**不能**持着 self._lock：重新登录可能在里面等 Duo/SSO
        确认好几分钟，持锁的话面板轮询状态、代填验证码、结束接管全都会被堵住。
        """
        with self._lock:
            if not self._active or self._browser is None or self._browser_executor is None:
                raise TakeoverError("当前没有活动的接管会话")
            if self._mode in PROFILE_ONLY_PROVIDERS:
                label = "ChatGPT" if self._mode == "chatgpt" else "Google"
                raise TakeoverError(f"请在接管画面中登录 {label}")
            relogin = getattr(self._browser, "relogin", None)
            if not callable(relogin):
                raise TakeoverError("当前接管浏览器不支持重新登录")
            executor = self._browser_executor
            self._browser_inflight += 1
        try:
            return executor.submit(relogin, **kwargs).result()
        except TakeoverError:
            raise
        except Exception as exc:  # noqa: BLE001
            console.log(f"接管浏览器重新登录失败：{exc}")
            raise TakeoverError(str(exc)) from exc
        finally:
            with self._lock:
                self._browser_inflight -= 1

    def read_session_key(self) -> str:
        """在接管浏览器所属线程读取当前 sessionKey Cookie；没有则返回空串。"""
        with self._lock:
            if not self._active or self._browser is None or self._browser_executor is None:
                raise TakeoverError("当前没有活动的接管会话")
            if self._mode in PROFILE_ONLY_PROVIDERS:
                label = "ChatGPT" if self._mode == "chatgpt" else "Google"
                raise TakeoverError(f"{label} 接管不支持提取 Claude sessionKey")
            reader = getattr(self._browser, "session_key", None)
            if not callable(reader):
                raise TakeoverError("当前接管浏览器不支持读取 sessionKey")
            try:
                return self._browser_executor.submit(reader).result() or ""
            except Exception as exc:  # noqa: BLE001
                raise TakeoverError(f"读取 sessionKey 失败：{exc}") from exc

    def mark_saved(self, *, email: str, session_key: str) -> None:
        """记录已入库的 sk，并把会话归属切到对应账号（之后可「重新自动登录」）。"""
        with self._lock:
            if not self._active or self._account_type != "claude":
                return
            if self._staged_profile and not self._profile_email:
                self._profile_email = email
            elif (self._profile_dir and self._profile_email
                  and email.strip().lower() != self._profile_email.strip().lower()):
                # 在 A 的接管中登录 B 后，不能把 B 的站点状态留给下次 A 接管。
                # 标记落盘，异常退出后也不会再次复用混合了两个账号的资料。
                (self._profile_dir / PROFILE_DISCARD_MARKER).touch(mode=0o600)
            self._email = email
            if self._network:
                self._network.set_owner(email, self._account_type)
            self._saved_key = session_key

    def profile_path(self, email: str, *, provider="claude") -> Path | None:
        if self.profiles_dir is None:
            return None
        return profile_path(self.profiles_dir, email, provider)

    def available_profiles(self, email: str) -> list[str]:
        return available_profiles(self.profiles_dir, email) if self.profiles_dir else []

    def _owns_chatgpt_browser(self, email):
        return (self._active and self._account_type == "chatgpt"
                and (self._profile_email or "").casefold() == email.strip().casefold())

    def show_codex_dashboard(self, email):
        with self._lock:
            if not self._active:
                return None
            if not self._owns_chatgpt_browser(email):
                raise TakeoverBusy("另一个账号正在接管，请先结束该会话")
            self._arm_idle_timer_locked()
            task = self._browser_executor.submit(self._browser.open_codex_dashboard)
            info = self.status()
        task.result()
        return info

    def codex_usage(self, email, read_saved):
        """复用该账号的活动接管，或在独占其资料期间打开一次 Chrome。"""
        key = email.strip().lower()
        with self._lock:
            if self._owns_chatgpt_browser(email):
                self._arm_idle_timer_locked()
                task = self._browser_executor.submit(self._browser.codex_usage, email)
            else:
                if key in self._quota_profiles:
                    raise TakeoverBusy("该账号正在查询浏览器额度")
                path = self.profile_path(email, provider="chatgpt")
                if path and (path / PROFILE_DISCARD_MARKER).exists():
                    raise TakeoverError("请在该 ChatGPT 账号的接管浏览器中重新登录")
                self._quota_profiles.add(key)
                task = None
        if task is not None:
            return task.result()
        try:
            return read_saved(path)
        finally:
            with self._lock:
                self._quota_profiles.discard(key)

    def check_profiles_idle(self, emails, account_type: str = "claude") -> None:
        with self._lock:
            targets = {email.strip().lower() for email in emails}
            if account_type == "chatgpt" and targets & self._quota_profiles:
                raise TakeoverBusy("该账号正在查询浏览器额度")
            owners = {email.strip().lower() for email in (self._email, self._profile_email) if email}
            if self._active and self._account_type == account_type and targets & owners:
                raise TakeoverBusy("该账号正在接管，请先结束接管")

    def delete_profile(self, email: str, provider: str = "claude") -> None:
        with self._lock:
            self.check_profiles_idle([email], provider)
            path = self.profile_path(email, provider=provider)
            if path is not None and path.exists():
                shutil.rmtree(path)

    def rename_profile(self, old_email: str, new_email: str, provider: str = "claude") -> None:
        with self._lock:
            self.check_profiles_idle([old_email, new_email], provider)
            old = self.profile_path(old_email, provider=provider)
            new = self.profile_path(new_email, provider=provider)
            if old is None or old == new:
                return
            if new.exists():
                raise FileExistsError("目标邮箱已有该类型的浏览器资料，不能覆盖")
            if old.exists():
                old.rename(new)

    def mark_rejected(self, session_key: str) -> None:
        """记下检测为失效的 sk，轮询时不再重复检测同一个值。"""
        with self._lock:
            if self._active:
                self._rejected_keys.add(session_key)

    def _idle_stop(self, generation: int):
        with self._lock:
            # cancel() 与回调启动可能竞争；旧一代计时器不得关闭
            # 已经被心跳续期的会话。
            if not self._active or generation != self._timer_generation:
                return
            console.log("接管会话空闲超时，自动结束。")
            self.stop()

    def stop(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._timer_generation += 1
            self._teardown()
            self._active = False
            self._email = None
            self._started_at = None
            self._mode = None
            self._account_type = "claude"
            self._proxy = ""
            self._login_email = ""
            self._saved_key = ""
            self._rejected_keys = set()
            self._notify = {}
            self._external_auth = None
            self._external_auth_probe = None
            self._browser_inflight = 0
            self._idle_timeout_s = 0.0

    def _teardown(self):
        # 先停窗口自适应，免得它在浏览器/X 桌面关闭过程中还在操作窗口。
        fitter = self._window_fitter
        self._window_fitter = None
        if fitter is not None:
            try:
                fitter.stop()
            except Exception as exc:  # noqa: BLE001
                console.log(f"停止接管窗口自适应失败：{exc}")
        browser = self._browser
        browser_executor = self._browser_executor
        profile_dir = self._profile_dir
        if (self._active and self._mode in ("account", "manual") and self._saved_key
                and profile_dir is not None and browser_executor is not None):
            reader = getattr(browser, "session_key", None)
            if callable(reader):
                try:
                    current_key = browser_executor.submit(reader).result()
                    if current_key and current_key != self._saved_key:
                        # 关窗前切了账号但面板尚未完成取 sk，也不能保留未知归属的资料。
                        (profile_dir / PROFILE_DISCARD_MARKER).touch(mode=0o600)
                except Exception as exc:  # noqa: BLE001
                    console.log(f"结束接管时无法核对浏览器会话：{type(exc).__name__}")
        self._browser = None
        self._browser_executor = None
        if browser is not None:
            try:
                if browser_executor is not None:
                    browser_executor.submit(browser.close).result()
                else:
                    browser.close()
            except Exception as exc:  # noqa: BLE001
                console.log(f"关闭接管浏览器失败：{exc}")
        if self._network:
            self._network.stop()
        if browser_executor is not None:
            browser_executor.shutdown(wait=True, cancel_futures=True)
        if profile_dir is not None:
            try:
                if (profile_dir / PROFILE_DISCARD_MARKER).exists():
                    shutil.rmtree(profile_dir)
                elif self._staged_profile:
                    target = (
                        self.profile_path(self._profile_email, provider=self._account_type)
                        if self._profile_email else None
                    )
                    if target and not target.exists():
                        profile_dir.rename(target)
                    else:
                        # 未关联的临时目录不能覆盖目标账号原有资料。
                        shutil.rmtree(profile_dir)
            except OSError as exc:
                console.log(f"结束接管时处理浏览器资料失败：{exc}")
        self._profile_dir = None
        self._profile_email = None
        self._staged_profile = False
        # 先停推流再关屏，免得 Selkies 在屏幕消失后报一串采集错误。
        if self._selkies is not None:
            _terminate(self._selkies)
            self._selkies = None
        if self._xvfb is not None:
            _terminate(self._xvfb)
            self._xvfb = None
        if self._runtime_dir is not None:
            shutil.rmtree(self._runtime_dir, ignore_errors=True)
            self._runtime_dir = None
