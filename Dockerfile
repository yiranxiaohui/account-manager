# 0) Chrome 内存指纹兼容层（sysinfo/sysconf 拦截，运行镜像里使用）
FROM python:3.13-slim AS fakesys
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && \
    rm -rf /var/lib/apt/lists/*
COPY deploy/fakemem.c /tmp/fakemem.c
RUN gcc -shared -fPIC -O2 -o /usr/local/lib/account-manager-fakemem.so /tmp/fakemem.c -ldl && \
    chmod 0644 /usr/local/lib/account-manager-fakemem.so

# 1) 前端
FROM oven/bun:1 AS web
WORKDIR /web
COPY web/package.json web/bun.lock ./
RUN bun install --frozen-lockfile
COPY web/ ./
RUN bun run build

# 2) 运行镜像（含 Python + Xvfb + Google Chrome Stable）
FROM python:3.13-slim
COPY --from=fakesys /usr/local/lib/account-manager-fakemem.so /usr/local/lib/account-manager-fakemem.so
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
    fonts-dejavu-core \
    fonts-unifont \
    pulseaudio \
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
    apt-get purge -y fonts-wqy-zenhei fonts-ipafont-gothic fonts-tlwg-loma-otf fonts-freefont-ttf && \
    fc-cache -f && \
    rm -rf /var/lib/apt/lists/*
# 使用官方 npm 平台包里的独立客户端，仅供账号页手动查询 Codex。
ARG CODEX_VERSION=0.177.4
ARG CODEX_SHA512_AMD64=0d1bc20aa46de24ac3013cb17046151c79e20ac846912943380c995e9d003ded72f45dd91650e734a6529c656d41550f86347f879b7819e4fc8c2a7f9149df17
ARG CODEX_SHA512_ARM64=be39e4a4f7b466c4118094a29f782343ba719305f08cd2a5e890959dad5a013bab7a5cfbe9ece4b511af8e191963e4fc18afdb1ac8c588181502d397b759ccd5
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) pkg=x64; arch=x86_64; sha="$CODEX_SHA512_AMD64" ;; \
      arm64) pkg=arm64; arch=aarch64; sha="$CODEX_SHA512_ARM64" ;; \
      *) exit 1 ;; \
    esac; \
    curl -fsSL --retry 3 "https://registry.npmjs.org/@openai/codex/-/codex-$CODEX_VERSION-linux-$pkg.tgz" -o /tmp/codex.tgz; \
    echo "$sha  /tmp/codex.tgz" | sha512sum -c -; \
    tar -xOzf /tmp/codex.tgz "package/vendor/$arch-unknown-linux-musl/bin/codex" > /usr/local/bin/codex; \
    chmod 0755 /usr/local/bin/codex; \
    rm /tmp/codex.tgz; \
    codex --version | grep -Fx "codex-cli $CODEX_VERSION"; \
    mkdir -p /usr/share/doc/codex; \
    cd /usr/share/doc/codex; \
    curl -fsSL --retry 3 "https://raw.githubusercontent.com/openai/codex/rust-v$CODEX_VERSION/LICENSE" -o LICENSE; \
    curl -fsSL --retry 3 "https://raw.githubusercontent.com/openai/codex/rust-v$CODEX_VERSION/NOTICE" -o NOTICE; \
    echo "d17f227e4df5da1600391338865ce0f3055211760a36688f816941d58232d8dc  LICENSE" | sha256sum -c -; \
    echo "9d71575ecfd9a843fc1677b0efb08053c6ba9fd686a0de1a6f5382fd3c220915  NOTICE" | sha256sum -c -
COPY account_manager/ ./account_manager/
COPY server/ ./server/
COPY serve.py main.py README.md ./
COPY deploy/nginx.conf /etc/nginx/nginx.conf
COPY deploy/supervisord.conf /etc/supervisor/conf.d/account-manager.conf
COPY deploy/prepare-tls.sh /usr/local/bin/account-manager-prepare-tls
COPY deploy/entrypoint.sh /usr/local/bin/account-manager-entrypoint
COPY deploy/pulseaudio.sh /usr/local/bin/account-manager-pulseaudio
RUN chmod 0755 /usr/local/bin/account-manager-pulseaudio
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
