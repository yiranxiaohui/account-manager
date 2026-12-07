"""外部验证等待在「注册流程」和「接管浏览器」里的接线。用假页面，不开真浏览器。"""
from __future__ import annotations

import pytest

from account_manager import external_auth, flow
from account_manager.external_auth import ExternalAuth
from server import takeover_browser


class _Page:
    def __init__(self, url="", title="", text=""):
        self.url = url
        self._title = title
        self._text = text
        self.waits = []

    def title(self):
        return self._title

    def inner_text(self, selector=None, timeout=None):
        return self._text

    def wait_for_timeout(self, ms):
        self.waits.append(ms)


class _Config:
    external_auth_timeout_s = 45
    external_auth_notify_url = "https://ntfy.sh/topic"
    external_auth_notify_method = "POST"


DUO_PUSH = dict(
    url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt",
    title="Duo Security",
    text="Check for a Duo Push",
)


def _wrap_wait_handoff(page, polls):
    """包装真的 wait_handoff：第 polls 轮后让页面离开 Duo（模拟用户点了 Approve）。

    这样既跑到真实轮询逻辑，又不用真的等很久。
    """
    done = {"n": 0}

    def fake(p, **kw):
        user_tick = kw.pop("on_tick", None)

        def tick(waited_s, current):
            if user_tick is not None:
                user_tick(waited_s, current)
            done["n"] += 1
            if done["n"] >= polls:
                page.url = "https://claude.ai/chat"

        return external_auth.wait_handoff(p, on_tick=tick, **kw)

    return fake


def test_browser_handle_notifies_once_and_continues_after_approval(monkeypatch):
    page = _Page(**DUO_PUSH)
    sent = []
    monkeypatch.setattr(
        takeover_browser, "wait_handoff", _wrap_wait_handoff(page, 3),
    )
    monkeypatch.setattr(
        takeover_browser, "send_async",
        lambda url, title, message, link="", **kw: sent.append((url, title, message)),
    )
    monkeypatch.setattr(takeover_browser, "log", lambda msg: None)

    handle = takeover_browser._BrowserHandle(
        None, None, page,
        notify={"url": "https://ntfy.sh/topic", "method": "POST", "timeout_s": 30,
                "link": "/takeover.html"},
    )
    handle._wait_external_auth()  # 不应抛异常：人点了 Approve

    assert len(sent) == 1
    assert sent[0][0] == "https://ntfy.sh/topic"
    assert "Duo" in sent[0][2]


def test_browser_handle_raises_on_timeout(monkeypatch):
    page = _Page(**DUO_PUSH)
    monkeypatch.setattr(takeover_browser, "log", lambda msg: None)
    monkeypatch.setattr(takeover_browser, "send_async", lambda *a, **k: None)

    handle = takeover_browser._BrowserHandle(
        None, None, page, notify={"url": "", "timeout_s": 0},
    )
    with pytest.raises(RuntimeError) as exc:
        handle._wait_external_auth()
    assert "Duo" in str(exc.value)
    assert "超时" in str(exc.value)


def test_browser_handle_skips_when_not_on_provider(monkeypatch):
    page = _Page(url="https://claude.ai/chat")
    sent = []
    monkeypatch.setattr(takeover_browser, "send_async", lambda *a, **k: sent.append(a))
    handle = takeover_browser._BrowserHandle(
        None, None, page, notify={"url": "https://ntfy.sh/topic"},
    )
    handle._wait_external_auth()
    assert sent == []
    assert page.waits == []


def test_flow_wait_external_auth_times_out(monkeypatch):
    page = _Page(**DUO_PUSH)
    monkeypatch.setattr(flow, "log", lambda msg: None)
    monkeypatch.setattr(flow, "send_async", lambda *a, **k: None)

    class _ZeroConfig(_Config):
        external_auth_timeout_s = 0

    with pytest.raises(RuntimeError) as exc:
        flow._wait_external_auth(page, _ZeroConfig())
    assert "Duo" in str(exc.value)


def test_flow_wait_external_auth_sends_one_reminder(monkeypatch):
    page = _Page(**DUO_PUSH)
    sent = []
    monkeypatch.setattr(flow, "log", lambda msg: None)
    monkeypatch.setattr(flow, "send_async", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(flow, "wait_handoff", _wrap_wait_handoff(page, 2))
    flow._wait_external_auth(page, _Config())
    assert len(sent) == 1
    assert "Duo" in sent[0][1]


def test_flow_wait_external_auth_noop_without_provider(monkeypatch):
    page = _Page(url="https://claude.ai/chat")
    called = []
    monkeypatch.setattr(flow, "wait_handoff", lambda *a, **k: called.append(1))
    flow._wait_external_auth(page, _Config())
    assert called == []


def test_flow_timeout_defaults_when_config_missing():
    assert flow._external_auth_timeout(None) == 900.0

    class _Bad:
        external_auth_timeout_s = "abc"

    assert flow._external_auth_timeout(_Bad()) == 900.0


def test_external_auth_state_helper_returns_dict():
    page = _Page(**DUO_PUSH)
    handle = takeover_browser._BrowserHandle(None, None, page, notify={})
    state = handle.external_auth_state()
    assert isinstance(state, ExternalAuth)
    assert state.provider == "duo"
    assert state.to_dict()["waiting"] is True


def test_handle_snapshot_is_thread_safe_and_cleared_after_wait(monkeypatch):
    """快照只存普通值：别的线程读它不会碰页面。"""
    page = _Page(**DUO_PUSH)
    monkeypatch.setattr(takeover_browser, "log", lambda msg: None)
    monkeypatch.setattr(takeover_browser, "send_async", lambda *a, **k: None)
    monkeypatch.setattr(
        takeover_browser, "wait_handoff", _wrap_wait_handoff(page, 2),
    )
    handle = takeover_browser._BrowserHandle(None, None, page, notify={})
    assert handle.external_auth_snapshot() is None
    handle._wait_external_auth()
    # 等待结束后不再显示「正在等确认」。
    assert handle.external_auth_snapshot() is None


def test_handle_consumes_pending_passcode_inside_wait_loop(monkeypatch):
    """从 HTTP 线程递进来的验证码，由浏览器线程的等待循环取走填入，不需要互等。"""
    page = _Page(
        url="https://api-1a2b.duosecurity.com/frame/v4/auth/prompt",
        title="Duo Security",
        text="Enter a passcode",
    )
    filled = []
    monkeypatch.setattr(takeover_browser, "log", lambda msg: None)
    monkeypatch.setattr(takeover_browser, "send_async", lambda *a, **k: None)
    monkeypatch.setattr(
        takeover_browser, "fill_external_auth_code",
        lambda p, code: filled.append(code) or True,
    )
    handle = takeover_browser._BrowserHandle(None, None, page, notify={})
    handle.submit_passcode("123456")  # 相当于面板 POST 进来

    done = {"n": 0}

    def tick(waited_s, current):
        done["n"] += 1
        if done["n"] >= 3:
            page.url = "https://claude.ai/chat"

    def fake_wait(p, **kw):
        # 真实的 wait_handoff 只调一个 on_tick；这里把它和测试用的撞针串起来。
        user_tick = kw.pop("on_tick")

        def chained(waited_s, current):
            user_tick(waited_s, current)
            tick(waited_s, current)

        return external_auth.wait_handoff(p, on_tick=chained, **kw)

    monkeypatch.setattr(takeover_browser, "wait_handoff", fake_wait)
    handle._wait_external_auth()

    assert filled == ["123456"]
    assert handle._take_pending_code() is None


def test_manager_does_not_submit_probe_while_browser_busy(monkeypatch):
    """浏览器线程在跑长操作时不排探测任务，直接返回循环写下的快照。"""
    from server.takeover import TakeoverManager

    class _Browser:
        def external_auth_snapshot(self):
            return {"provider": "duo", "kind": "push", "label": "Duo"}

        def external_auth_state(self):  # pragma: no cover - 不应被调用
            raise AssertionError("浏览器忙时不应探测页面")

    class _Executor:
        def submit(self, *a, **k):  # pragma: no cover - 不应被调用
            raise AssertionError("浏览器忙时不应提交任务")

    m = TakeoverManager(now_fn=lambda: "t")
    m._active = True
    m._browser = _Browser()
    m._browser_executor = _Executor()
    m._browser_inflight = 1
    assert m.external_auth_state()["provider"] == "duo"


def test_manager_fill_passcode_queues_without_touching_executor(monkeypatch):
    from server.takeover import TakeoverError, TakeoverManager

    queued = []

    class _Browser:
        def submit_passcode(self, code):
            queued.append(code)

    m = TakeoverManager(now_fn=lambda: "t")
    m._active = True
    m._browser = _Browser()
    m._browser_executor = None
    assert m.fill_passcode(code="654321") is True
    assert queued == ["654321"]

    m._active = False
    with pytest.raises(TakeoverError):
        m.fill_passcode(code="1")


def test_relogin_does_not_hold_manager_lock_while_waiting():
    """重新登录期间可能在等 Duo 好几分钟，那时面板轮询/代填/停止都必须还能进来。"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from server.takeover import TakeoverManager

    started = threading.Event()
    release = threading.Event()
    status_ok = threading.Event()

    class _Browser:
        def relogin(self, **_kwargs):
            started.set()
            release.wait(timeout=10)
            return "sk-new"

    m = TakeoverManager(now_fn=lambda: "t")
    m._active = True
    m._email = "a@x.com"
    m._browser = _Browser()
    m._browser_executor = ThreadPoolExecutor(max_workers=1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(m.relogin, email="a@x.com")
        assert started.wait(timeout=5)

        # 主线程此刻还在等浏览器：别的请求必须立刻能拿到状态，而不是被锁住。
        def read_status():
            m.status()
            status_ok.set()

        reader = threading.Thread(target=read_status, daemon=True)
        reader.start()
        assert status_ok.wait(timeout=2), "重新登录期间 status() 被阻塞了"
        assert m.external_auth_state() is None  # 浏览器忙时不探测页面

        release.set()
        assert pending.result(timeout=10) == "sk-new"


def test_probe_returns_cached_snapshot_while_previous_probe_runs():
    """上一轮探测还没跑完时不再排队，避免面板每 3 秒堆一个任务。"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from server.takeover import TakeoverManager

    gate = threading.Event()
    submitted = []

    class _Browser:
        def external_auth_snapshot(self):
            return None

        def external_auth_state(self):
            submitted.append(1)
            gate.wait(timeout=10)
            raise RuntimeError("never used")

    m = TakeoverManager(now_fn=lambda: "t")
    m._active = True
    m._browser = _Browser()
    m._browser_executor = ThreadPoolExecutor(max_workers=1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(m.external_auth_state)
        # 等第一轮真的进了浏览器线程
        for _ in range(100):
            if submitted:
                break
            threading.Event().wait(0.01)
        assert submitted == [1]
        # 第二次调用必须立刻返回（不阻塞、不重复排队）
        assert m.external_auth_state() is None
        assert submitted == [1]
        gate.set()
        first.result(timeout=10)
