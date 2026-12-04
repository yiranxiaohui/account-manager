"""在浏览器启动前设置真实 X11 桌面尺寸，保留 Xvfb 的后续扩展上限。"""
from __future__ import annotations

from account_manager.browser import CHROMIUM_WINDOW


def initialize_display(display: str, size: tuple[int, int] = CHROMIUM_WINDOW) -> None:
    """只操作接管专用的单输出 Xvfb；失败时不继续打开网页。"""
    from Xlib import display as xdisplay
    from Xlib.ext import randr

    width, height = size
    conn = xdisplay.Display(display)
    try:
        root = conn.screen().root
        resources = randr.get_screen_resources(root)
        if len(resources.outputs) != 1 or len(resources.crtcs) != 1:
            raise RuntimeError("接管虚拟屏必须只有一个输出")
        output, crtc = resources.outputs[0], resources.crtcs[0]
        name = f"{width}x{height}"
        # Xvfb 无物理扫描信号；提供有效的虚拟 60 Hz 时序供 RandR/Selkies 查询。
        mode = randr.create_mode(root, {
            "id": 0, "width": width, "height": height,
            "dot_clock": width * height * 60,
            "h_sync_start": width, "h_sync_end": width, "h_total": width, "h_skew": 0,
            "v_sync_start": height, "v_sync_end": height, "v_total": height,
            "name_length": len(name), "flags": 0,
        }, name).mode
        randr.add_output_mode(conn, output, mode)
        conn.sync()
        status = randr.set_crtc_config(
            conn, crtc, resources.config_timestamp, 0, 0, 0, randr.Rotate_0, [],
        ).status
        if status != randr.SetConfigSuccess:
            raise RuntimeError("无法暂停接管虚拟屏输出")
        randr.set_screen_size(root, width, height, round(width * 25.4 / 96),
                              round(height * 25.4 / 96))
        status = randr.set_crtc_config(
            conn, crtc, resources.config_timestamp, 0, 0, mode, randr.Rotate_0, [output],
        ).status
        conn.sync()
        geometry = root.get_geometry()
        if status != randr.SetConfigSuccess or (geometry.width, geometry.height) != (width, height):
            raise RuntimeError("接管虚拟屏尺寸初始化失败")
    finally:
        conn.close()
