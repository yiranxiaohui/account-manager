"""按账号稳定生成的设备指纹配置。

同一账号在注册和后续接管中使用同一套屏幕、CPU、内存与字体配置，避免注册时和登录时
呈现两台不同“电脑”；不同账号之间分散到常见的真实桌面组合，避免所有账号共享同一个
硬件指纹。值只影响浏览器启动参数和字体配置，不注入或修改页面 JavaScript。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class DeviceProfile:
    screen: tuple[int, int]
    cores: int
    memory_gb: int
    font_variant: int

    @property
    def window_size(self) -> tuple[int, int]:
        return self.screen


# 2026 年仍常见的无 GPU/软件渲染 Linux 桌面分辨率；按大致占比分配。
_SCREEN_CHOICES = (
    ((1920, 1080), 40),
    ((1366, 768), 22),
    ((1536, 864), 15),
    ((1600, 900), 12),
    ((1440, 900), 11),
)
# (逻辑 CPU 数, 内存 GB)。硬件并发数由 Chrome 进程的 CPU affinity 决定，
# 内存大小通过容器里的 sysinfo 兼容层提供，值都与现代常见桌面相符。
_DEVICE_CHOICES = (
    (4, 8),
    (6, 16),
    (8, 16),
    (8, 32),
    (4, 16),
)
_FONT_VARIANT_COUNT = 3
DEFAULT_DEVICE = DeviceProfile(
    screen=(1920, 1080), cores=8, memory_gb=8, font_variant=0,
)


def normalize_seed(seed: str | None) -> str:
    return (seed or "").strip().casefold()


def profile_for(seed: str | None) -> DeviceProfile:
    """由邮箱等稳定标识生成设备配置；空标识使用默认的常见桌面配置。"""
    text = normalize_seed(seed)
    if not text:
        return DEFAULT_DEVICE
    digest = hashlib.sha256(("account-manager-device:" + text).encode("utf-8")).digest()

    bucket = digest[0] % 100
    screen = _SCREEN_CHOICES[0][0]
    for candidate, weight in _SCREEN_CHOICES:
        if bucket < weight:
            screen = candidate
            break
        bucket -= weight

    cores, memory_gb = _DEVICE_CHOICES[digest[1] % len(_DEVICE_CHOICES)]
    return DeviceProfile(
        screen=screen,
        cores=cores,
        memory_gb=memory_gb,
        font_variant=digest[2] % _FONT_VARIANT_COUNT,
    )


def _rejected_font_families(variant: int) -> tuple[str, ...]:
    if variant == 1:
        # 没有安装 Liberation 的 Linux 桌面：Arial/Helvetica 回退到 DejaVu Sans。
        return ("Liberation Sans", "Liberation Serif", "Liberation Mono")
    if variant == 2:
        # 只带 Liberation 的精简桌面：默认无衬线字体变成 Liberation Sans。
        return ("DejaVu Sans", "DejaVu Serif", "DejaVu Sans Mono")
    return ()


def fontconfig_xml(variant: int) -> str:
    """生成字体配置。包含系统 fonts.conf，再按指纹变体隐藏部分字体家族。"""
    rejected = _rejected_font_families(variant)
    reject_xml = ""
    if rejected:
        patterns = "".join(
            f'<pattern><patelt name="family"><string>{family}</string></patelt></pattern>'
            for family in rejected
        )
        reject_xml = f"<selectfont><rejectfont>{patterns}</rejectfont></selectfont>"
    return (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n'
        "<fontconfig>\n"
        '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\n'
        f"  {reject_xml}\n"
        "</fontconfig>\n"
    )
