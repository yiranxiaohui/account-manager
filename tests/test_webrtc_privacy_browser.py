"""真实 Chromium + 本地 STUN：代理不能被 WebRTC 的 UDP 绕过。"""
from __future__ import annotations

import json
import shutil
import socket
import struct
import threading
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from account_manager import browser
from account_manager.display import VirtualDisplay


@pytest.fixture
def rtc_display():
    if not shutil.which("Xvfb"):
        pytest.skip("需要 Xvfb")
    with sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).is_file():
            pytest.skip("需要 Playwright Chromium")
    display = VirtualDisplay().start()
    try:
        yield display.name
    finally:
        display.stop()


@pytest.fixture
def local_stun():
    """只监听 loopback，返回文档示例 IP，既验证网络行为又不外传真实 IP。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.1)
    stop = threading.Event()
    packets = []

    def serve():
        while not stop.is_set():
            try:
                data, peer = sock.recvfrom(2048)
            except socket.timeout:
                continue
            if len(data) < 20 or data[:2] != b"\x00\x01":
                continue
            packets.append(data)
            # RFC 5389 Binding Success + XOR-MAPPED-ADDRESS。
            mapped = struct.pack(
                "!BBHI", 0, 1, 54321 ^ 0x2112,
                int.from_bytes(socket.inet_aton("203.0.113.77"), "big") ^ 0x2112A442,
            )
            sock.sendto(
                struct.pack("!HHI", 0x0101, 12, 0x2112A442) + data[8:20]
                + struct.pack("!HH", 0x0020, 8) + mapped,
                peer,
            )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield sock.getsockname()[1], packets
    finally:
        stop.set()
        thread.join(timeout=2)
        sock.close()


def gather_candidates(page, port):
    return page.evaluate("""async port => {
      const pc = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.1:${port}`} ]});
      const candidates = [];
      pc.onicecandidate = event => {
        if (event.candidate) candidates.push({
          type: event.candidate.type, address: event.candidate.address,
          protocol: event.candidate.protocol,
        });
      };
      let timer;
      const done = new Promise(resolve => {
        pc.onicegatheringstatechange = () => {
          if (pc.iceGatheringState === 'complete') resolve();
        };
        timer = setTimeout(resolve, 5000);
      });
      try {
        pc.createDataChannel('local-privacy-probe');
        await pc.setLocalDescription(await pc.createOffer());
        await done;
        return {candidates, state: pc.iceGatheringState};
      } finally {
        clearTimeout(timer);
        pc.close();
      }
    }""", port)


def test_stun_control_detects_direct_udp(rtc_display, local_stun):
    port, packets = local_stun
    session = browser.launch_chromium(headless=False, display=rtc_display)
    try:
        context = browser.new_context(session.browser)
        result = gather_candidates(context.new_page(), port)
        assert result["state"] == "complete"
        assert packets, "对照组必须能向本地 STUN 发 UDP，避免检测失效时误判安全"
        assert any(c["address"] == "203.0.113.77" and c["type"] == "srflx"
                   for c in result["candidates"])
    finally:
        session.close()


@pytest.mark.parametrize("mode", ["registration", "manual_takeover", "account_takeover"])
def test_proxied_browser_never_sends_direct_stun(tmp_path, rtc_display, local_stun, mode):
    port, packets = local_stun
    options = {}
    if mode != "registration":
        options["proxy_pool_limits"] = (12, 6)
    if mode == "account_takeover":
        # 已存在的 profile 即使保留宽松的用户设置，启动保护也必须生效。
        profile = tmp_path / "profile"
        (profile / "Default").mkdir(parents=True)
        (profile / "Default" / "Preferences").write_text(json.dumps({
            "webrtc": {"ip_handling_policy": "default"},
        }))
        options["profile_dir"] = profile
    session = browser.launch_chromium(
        headless=False, display=rtc_display,
        # 代理故障时也不能回退直连；网页使用空白页，无外部请求。
        proxy={"server": "socks5://127.0.0.1:9"}, **options,
    )
    try:
        context = session.context or browser.new_context(session.browser)
        result = gather_candidates(context.new_page(), port)
        assert result["state"] == "complete"
        assert not packets, "WebRTC 绕过了代理，向 STUN 发出了 UDP"
        assert not result["candidates"], "没有可用代理时不应暴露任何直连 IP 候选"
    finally:
        session.close()
