# 1) 前端
FROM oven/bun:1 AS web
WORKDIR /web
COPY web/package.json ./
RUN bun install
COPY web/ ./
RUN bun run build

# 2) 运行镜像（含 Python + Xvfb + Google Chrome Stable）
FROM python:3.13-slim
# Chromium 自身的系统依赖由下面的 `playwright install --with-deps` 按官方清单安装；
# 这里只装 Xvfb（注册/接管的虚拟显示）、字体和面板运行所需的服务。
# Mesa 软件 GL 显式安装（以前由其他软件包间接带入），保持虚拟屏上浏览器的 GL 环境不变；
# libgbm/pixman/xkbcommon/drm 是 Selkies 编码库 pixelflux 的系统依赖。
# libpulse0/libx11-xcb1 是 Android 模拟器窗口版 qemu 的动态依赖（模拟器本体不在镜像里，
# 由面板按需下载到数据目录，见 server/android_sdk.py）。
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    libgl1-mesa-dri \
    libglx-mesa0 \
    libgbm1 \
    libpixman-1-0 \
    libxkbcommon0 \
    libdrm2 \
    libpulse0 \
    libx11-xcb1 \
    fonts-liberation \
    fonts-unifont \
    nginx \
    supervisor \
    openssl \
    ca-certificates \
    curl \
    unzip && \
    rm -rf /var/lib/apt/lists/*
ARG XRAY_VERSION=26.11.9
ARG XRAY_SHA256_AMD64=b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82
ARG XRAY_SHA256_ARM64=64ed6858982a7f5eb85d88b811089063bd4f17561f4c8f44e0f1dc8e6f6430be
RUN arch="$(dpkg --print-architecture)" && \
    case "$arch" in \
      amd64) asset="Xray-linux-64.zip"; sha="$XRAY_SHA256_AMD64" ;; \
      arm64) asset="Xray-linux-arm64-v8a.zip"; sha="$XRAY_SHA256_ARM64" ;; \
      *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac && \
    curl -fsSL --retry 3 "https://github.com/XTLS/Xray-core/releases/download/v${XRAY_VERSION}/${asset}" -o /tmp/xray.zip && \
    echo "$sha  /tmp/xray.zip" | sha256sum -c - && \
    unzip -p /tmp/xray.zip xray > /usr/local/bin/xray && \
    mkdir -p /usr/share/doc/xray && \
    unzip -p /tmp/xray.zip LICENSE > /usr/share/doc/xray/LICENSE && \
    chmod 0755 /usr/local/bin/xray && \
    /usr/local/bin/xray version && \
    rm -f /tmp/xray.zip
ENV ACCOUNT_MANAGER_XRAY_BIN=/usr/local/bin/xray
RUN pip install --no-cache-dir uv
# Selkies：把接管虚拟屏以 H.264 视频流经 WebSocket 推给网页。
# 装在独立 venv，依赖不与面板混在一起；面板只按 ACCOUNT_MANAGER_SELKIES_BIN 调用它。
# 版本与哈希锁定在 deploy/selkies-requirements.txt。
COPY deploy/selkies-requirements.txt /tmp/selkies-requirements.txt
RUN uv venv /opt/selkies --python /usr/local/bin/python3 && \
    uv pip install --python /opt/selkies/bin/python --no-cache --require-hashes \
      -r /tmp/selkies-requirements.txt && \
    rm /tmp/selkies-requirements.txt && \
    /opt/selkies/bin/selkies --help > /dev/null
ENV ACCOUNT_MANAGER_SELKIES_BIN=/opt/selkies/bin/selkies
WORKDIR /app
COPY pyproject.toml uv.lock ./
# 此时源码还没拷入，只装第三方依赖；项目本体（hatchling 构建需要 README.md/源码）留到下面装
RUN uv sync --frozen --no-dev --no-install-project
# 安装 Google 官方正式版 Chrome Stable；Playwright 的 chrome 通道使用
# /opt/google/chrome/chrome。注册与接管均以有头模式挂在 Xvfb 上。
# 每次发布记录镜像内实际安装的版本，运行时不下载或更新浏览器。
# Playwright 的通用依赖会额外装入文泉驿；镜像使用上面的 Unifont 作中文回退。
# 删除具体字体包，不修改 Canvas / 字体枚举，也不影响 Noto Color Emoji。
RUN uv run --no-sync playwright install --with-deps chrome && \
    google-chrome --version && \
    apt-get purge -y fonts-wqy-zenhei && \
    fc-cache -f && \
    rm -rf /var/lib/apt/lists/*
COPY account_manager/ ./account_manager/
COPY server/ ./server/
COPY serve.py main.py README.md ./
COPY deploy/nginx.conf /etc/nginx/nginx.conf
COPY deploy/supervisord.conf /etc/supervisor/conf.d/account-manager.conf
COPY deploy/prepare-tls.sh /usr/local/bin/account-manager-prepare-tls
COPY deploy/entrypoint.sh /usr/local/bin/account-manager-entrypoint
# 构建时校验 HTTPS 与明文两种监听配置，镜像里默认留明文那份；
# 容器启动时入口脚本按 PANEL_TLS 重新生成（默认 HTTPS）。
RUN TLS_DIR=/tmp/tls-check /usr/local/bin/account-manager-prepare-tls && nginx -t && \
    rm -rf /tmp/tls-check && \
    PANEL_TLS=off /usr/local/bin/account-manager-prepare-tls && nginx -t
RUN uv sync --frozen --no-dev
COPY --from=web /web/dist ./web/dist
ENV ACCOUNT_MANAGER_INTERNAL_PORT=8791
EXPOSE 8790
CMD ["/usr/local/bin/account-manager-entrypoint"]
