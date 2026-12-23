"""设备指纹：按账号稳定分散的屏幕、CPU、内存、字体与浏览器启动环境。"""
from __future__ import annotations

import select
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from account_manager import browser
from account_manager.fingerprint import (
    DEFAULT_DEVICE, DeviceProfile, fontconfig_xml, profile_for,
)
from server import takeover_browser
from server.takeover import xvfb_argv
from server.takeover_display import initialize_display


def test_profile_for_is_stable_and_uses_common_hardware_sets():
    first = profile_for(" User@Example.com ")
    assert first == profile_for("user@example.com")
    assert first.screen in {
        (1920, 1080), (1366, 768), (1536, 864), (1600, 900), (1440, 900),
    }
    assert first.cores in {4, 6, 8}
    assert first.memory_gb in {8, 16, 32}
    assert first.font_variant in {0, 1, 2}
    assert profile_for("") == DEFAULT_DEVICE
    assert profile_for(None) == DEFAULT_DEVICE


def test_profiles_vary_across_accounts():
    screens, devices, fonts = set(), set(), set()
    for index in range(80):
        profile = profile_for(f"account-{index}@example.com")
        screens.add(profile.screen)
        devices.add((profile.cores, profile.memory_gb))
        fonts.add(profile.font_variant)
    assert len(screens) >= 4
    assert len(devices) >= 4
    assert fonts == {0, 1, 2}


def test_fontconfig_variants_keep_system_fonts_and_filter_selected_families():
    default = fontconfig_xml(0)
    assert "/etc/fonts/fonts.conf" in default
    assert "<rejectfont>" not in default
    no_liberation = fontconfig_xml(1)
    assert "<rejectfont>" in no_liberation
    assert "Liberation Sans" in no_liberation and "DejaVu Sans" not in no_liberation.split("<rejectfont>")[1]
    no_dejavu = fontconfig_xml(2)
    assert "DejaVu Sans" in no_dejavu.split("<rejectfont>")[1]


def test_device_env_updates_sets_memory_fonts_and_pulse(monkeypatch, tmp_path):
    shim = tmp_path / "fakemem.so"
    shim.write_bytes(b"test")
    monkeypatch.setenv(browser.FAKEMEM_SO_ENV, str(shim))
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    monkeypatch.setenv(browser.PULSE_SERVER_ENV, "unix:/tmp/test-pulse")
    device = DeviceProfile(screen=(1920, 1080), cores=4, memory_gb=16, font_variant=1)
    updates, cleanup = browser.device_env_updates(device)
    try:
        assert updates["LD_PRELOAD"] == str(shim)
        assert updates["ACCOUNT_MANAGER_FAKE_RAM_GB"] == "16"
        assert updates["PULSE_SERVER"] == "unix:/tmp/test-pulse"
        font_conf = Path(updates["FONTCONFIG_FILE"])
        assert font_conf.is_file() and "Liberation Sans" in font_conf.read_text()
        assert font_conf.parent == Path(cleanup)
    finally:
        shutil.rmtree(cleanup, ignore_errors=True)


def test_cpu_affinity_list_uses_only_available_cpus(monkeypatch):
    monkeypatch.setattr(browser, "available_cpu_list", lambda: [3, 5, 7, 9, 11, 13])
    device = DeviceProfile(screen=(1920, 1080), cores=4, memory_gb=8, font_variant=0)
    assert browser.cpu_affinity_list(device) == "3,5,7,9"
    assert browser.cpu_affinity_list(None) is None
    bigger = DeviceProfile(screen=(1920, 1080), cores=8, memory_gb=8, font_variant=0)
    assert browser.cpu_affinity_list(bigger) == "3,5,7,9,11,13"


def test_chrome_taskset_wrapper_reads_no_arguments_and_execs_chrome(tmp_path):
    taskset = shutil.which("taskset")
    if not taskset:
        pytest.skip("需要 taskset")
    wrapper = browser.chrome_taskset_wrapper(tmp_path, "/opt/google/chrome/chrome", "2,4")
    assert wrapper is not None and wrapper.stat().st_mode & 0o111
    text = wrapper.read_text()
    assert taskset in text and "-c 2,4" in text and "/opt/google/chrome/chrome" in text


def test_chromium_args_use_device_window_and_suppress_root_warning(monkeypatch):
    monkeypatch.setattr(browser, "running_as_root", lambda: True)
    args = browser.chromium_args(
        display=":150", proxied=True, window=(1366, 768),
    )
    assert "--window-size=1366,768" in args
    assert "--window-position=0,0" in args
    assert "--test-type" in args
    assert "--enable-automation" not in args


def test_native_args_use_device_window_and_suppress_root_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(takeover_browser, "running_as_root", lambda: True)
    args = takeover_browser.native_chrome_args(
        profile_dir=tmp_path, url="https://claude.ai/login", window=(1536, 864),
    )
    assert "--window-size=1536,864" in args
    assert "--window-position=0,0" in args
    assert "--no-sandbox" in args and "--test-type" in args
    assert not any(arg.startswith("--remote-debugging") for arg in args)


def test_launch_chromium_applies_device_options_and_cleans_up(monkeypatch, tmp_path):
    shim = tmp_path / "fakemem.so"
    shim.write_bytes(b"test")
    monkeypatch.setenv(browser.FAKEMEM_SO_ENV, str(shim))
    monkeypatch.delenv(browser.PULSE_SERVER_ENV, raising=False)
    monkeypatch.setattr(browser, "find_chrome_binary", lambda: "/usr/bin/google-chrome")
    seen = {}

    class FakeBrowser:
        def close(self):
            seen["closed"] = True

    class FakeChromium:
        def launch(self, **kwargs):
            seen.update(kwargs)
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        def start(self):
            return self

        def stop(self):
            seen["stopped"] = True

    monkeypatch.setattr(browser, "sync_playwright", lambda: FakePlaywright())
    device = DeviceProfile(screen=(1600, 900), cores=4, memory_gb=16, font_variant=0)
    session = browser.launch_chromium(headless=False, display=":150", device=device)
    font_conf = Path(seen["env"]["FONTCONFIG_FILE"])
    wrapper = Path(seen.get("executable_path", ""))
    assert seen["args"] == browser.chromium_args(
        display=":150", proxied=False, window=(1600, 900),
    )
    assert seen["env"]["ACCOUNT_MANAGER_FAKE_RAM_GB"] == "16"
    assert seen["env"]["LD_PRELOAD"] == str(shim)
    assert font_conf.is_file()
    if shutil.which("taskset"):
        assert wrapper.is_file() and "exec" in wrapper.read_text()
    session.close()
    assert seen["closed"] and seen["stopped"]
    assert not font_conf.parent.exists()
    if wrapper.name:
        assert not wrapper.parent.exists()


@pytest.fixture(scope="session")
def fakemem_so(tmp_path_factory):
    compiler = shutil.which("cc") or shutil.which("gcc")
    if not compiler:
        pytest.skip("需要 C 编译器编译 fakemem 兼容层")
    source = Path(__file__).resolve().parent.parent / "deploy" / "fakemem.c"
    output = tmp_path_factory.mktemp("fakemem") / "fakemem.so"
    subprocess.run(
        [compiler, "-shared", "-fPIC", "-O2", "-o", str(output), str(source), "-ldl"],
        check=True,
    )
    return str(output)


@pytest.fixture
def desktop():
    if not shutil.which("Xvfb"):
        pytest.skip("需要 Xvfb")
    argv = xvfb_argv(":0")
    proc = subprocess.Popen([argv[0], "-displayfd", "1", *argv[2:]],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert select.select([proc.stdout], [], [], 10)[0], "Xvfb 未启动"
        number = proc.stdout.readline().decode().strip()
        assert number.isdigit()
        display = f":{number}"
        initialize_display(display, (1280, 900))
        yield display
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def _expected_cores(device):
    available = browser.available_cpu_list()
    return max(1, min(device.cores, len(available))) if available else device.cores


def test_real_native_chrome_reports_device_memory_cores_and_fonts(
        tmp_path, desktop, fakemem_so, monkeypatch):
    installed = shutil.which("google-chrome") or Path("/opt/google/chrome/chrome").is_file()
    if not installed:
        pytest.skip("需要 Google Chrome Stable")
    monkeypatch.setenv(browser.FAKEMEM_SO_ENV, fakemem_so)
    monkeypatch.delenv(browser.PULSE_SERVER_ENV, raising=False)
    device = DeviceProfile(screen=(1280, 900), cores=2, memory_gb=8, font_variant=0)

    import http.server
    import socketserver
    import urllib.parse
    from queue import Queue

    results = Queue()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/report":
                results.put(urllib.parse.parse_qs(parsed.query))
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""<!doctype html><script>
              function canvasHash(font) {
                const c = document.createElement('canvas'); c.width = 260; c.height = 80;
                const g = c.getContext('2d'); g.font = font; g.fillStyle = '#123';
                g.fillText('Fingerprint 123 abc', 8, 32);
                const text = c.toDataURL();
                let h = 2166136261;
                for (let i = 0; i < text.length; i++) {
                  h ^= text.charCodeAt(i); h = Math.imul(h, 16777619) >>> 0;
                }
                return h.toString(16) + ':' + text.length;
              }
              fetch('/report?' + new URLSearchParams({
                hc: String(navigator.hardwareConcurrency), dm: String(navigator.deviceMemory),
                sw: String(screen.width), sh: String(screen.height),
                iw: String(innerWidth), ih: String(innerHeight),
                arial: canvasHash('18px Arial'), sans: canvasHash('18px sans-serif'),
                wd: String(navigator.webdriver), langs: navigator.languages.join(','),
              }));
            </script>""")

        def log_message(self, *args):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        (tmp_path / "default").mkdir()
        session = takeover_browser.launch_native_chromium(
            display=desktop, profile_dir=tmp_path / "default", url=url, device=device,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and results.empty():
                time.sleep(0.05)
            assert not results.empty(), "原生 Chrome 没有上报指纹"
            data = results.get_nowait()
        finally:
            session.close()
        assert data["hc"] == [str(_expected_cores(device))]
        assert data["dm"] == ["8"]
        assert data["sw"] == ["1280"] and data["sh"] == ["900"]
        assert data["iw"] == ["1279"]
        assert data["wd"] == ["false"]
        assert data["langs"] == ["en-US,en"]

        # 变体 1 隐藏 Liberation，Arial/Helvetica 回退到 DejaVu，Canvas 文本渲染随之变化。
        fc_match = shutil.which("fc-match")
        font_check = (subprocess.run([fc_match, "-f", "%{family}", "Liberation Sans"],
                                     capture_output=True, text=True)
                      if fc_match else None)
        if font_check is not None and "Liberation" in font_check.stdout:
            other = DeviceProfile(screen=(1280, 900), cores=2, memory_gb=8, font_variant=1)
            (tmp_path / "no-liberation").mkdir()
            session2 = takeover_browser.launch_native_chromium(
                display=desktop, profile_dir=tmp_path / "no-liberation", url=url, device=other,
            )
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and results.empty():
                    time.sleep(0.05)
                assert not results.empty()
                data2 = results.get_nowait()
            finally:
                session2.close()
            assert data2["arial"] != data["arial"]
    finally:
        server.shutdown()
        server.server_close()


def test_real_playwright_launch_uses_wrapper_memory_and_fonts(
        tmp_path, desktop, fakemem_so, monkeypatch):
    installed = shutil.which("google-chrome") or Path("/opt/google/chrome/chrome").is_file()
    if not installed:
        pytest.skip("需要 Google Chrome Stable")
    monkeypatch.setenv(browser.FAKEMEM_SO_ENV, fakemem_so)
    monkeypatch.delenv(browser.PULSE_SERVER_ENV, raising=False)
    device = DeviceProfile(screen=(1280, 900), cores=2, memory_gb=8, font_variant=0)
    import http.server
    import socketserver

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<!doctype html><title>device test</title>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    session = browser.launch_chromium(
        headless=False, display=desktop, device=device,
    )
    try:
        page = browser.new_context(session.browser).new_page()
        page.goto(url)
        values = page.evaluate("""() => ({
          hc: navigator.hardwareConcurrency, dm: navigator.deviceMemory,
          sw: screen.width, sh: screen.height, wd: navigator.webdriver,
        })""")
        assert values["hc"] == _expected_cores(device)
        assert values["dm"] == 8
        assert values["sw"] == 1280 and values["sh"] == 900
        assert values["wd"] is False
    finally:
        session.close()
        server.shutdown()
        server.server_close()
