#!/bin/sh
# 容器内的 PulseAudio：为 Chrome 提供桌面常见的音频输出和输入设备。
# 没有声卡时用 null sink + 它的 monitor 创建普通设备名，设备标签在未授权时为空，
# 与真实桌面浏览器一致；不依赖宿主 /dev/snd 或 D-Bus。
exec /usr/bin/pulseaudio \
    --system \
    --disallow-exit \
    --exit-idle-time=-1 \
    --disable-shm \
    --daemonize=no \
    --log-target=stderr \
    -n \
    --load="module-native-protocol-unix auth-anonymous=1 socket=/tmp/account-manager-pulse" \
    --load="module-null-sink sink_name=auto_null sink_properties=device.description=Speakers rate=48000" \
    --load="module-virtual-source source_name=auto_null.monitor.virtual source_properties=device.description=Microphone master=auto_null.monitor" \
    --load="module-always-sink"
