# account-manager

> 本项目原名 `claude-register`。改名后旧部署无需手动迁移：数据目录里只有旧的 `claude-register.db` 时会继续使用它，旧环境变量 `CLAUDE_REGISTER_INTERNAL_PORT` 与旧的批量导入 content-type 仍然兼容。

选一个邮箱后缀，系统自动建邮箱、打开 Claude 登录页填入，并自动收取登录邮件完成登录。

## 准备

CLI 方式（本地跑 `main.py`）：

1. 复制 `.env.example` 为 `.env`，填写 AnyMail 配置
2. 安装依赖：

```text
uv sync
uv run playwright install chrome
```

AnyMail API Key 需要的 scope：`emails:read` + `accounts:write`（若没固定 `ANYMAIL_DOMAIN`，再加 `domains:read`），并限定账号类型为 `Domain`。

`.env` 环境变量仍然兼容，但**推荐改用 `config.yaml`**（见下方「Web 面板部署」）——CLI 也支持 `uv run main.py --config config.yaml` 直接读同一份配置文件，无需再维护两套配置。

## Web 面板部署

项目自带一个 Web 管理面板（登录、触发注册、实时日志、历史/账号列表、设置项），用 Docker 部署：

1. 复制 `config.example.yaml` 为 `config.yaml`，填写 `anymail` 段（API Key / base_url / domain）和 `panel.password`（面板登录密码）
2. 拉镜像并启动：

```text
docker compose pull
docker compose up -d
```

3. 浏览器打开 `https://<部署机器 IP>:8790`，用 `config.yaml` 里的 `panel.password` 登录

面板默认以 **HTTPS** 监听 8790（接管画面依赖浏览器的安全上下文，见下方「Selkies 网页接管」）：

- 首次启动会在 `data/tls/` 生成一张 10 年期自签证书（`panel.crt` / `panel.key`），容器重建后沿用，
  浏览器首次访问时点「高级 → 继续访问」即可；启动日志会打印证书的 SHA-256 指纹，可用来核对。
- 想去掉证书警告，把正式证书（含完整证书链）和私钥放成 `data/tls/panel.crt`、`data/tls/panel.key` 后重启容器。
- 明文 `http://` 访问同一端口会自动跳转到 `https://`，旧书签照常可用；调用开放 API 的脚本请改用
  `https://`（自签证书需让客户端信任它，例如 `curl --cacert data/tls/panel.crt`，或 `-k`）。
- 已由外层反代统一终结 HTTPS 的部署，可在 `docker-compose.yml` 里设置环境变量 `PANEL_TLS=off`
  让容器回到明文 HTTP；此时必须通过外层的 `https://` 地址使用接管功能。

`docker-compose.yml` 默认把 `./data`（sqlite + 运行记录）和 `./config.yaml` 挂进容器；镜像由 GitHub Actions runner（`.github/workflows/build.yml`）构建推送到 `ghcr.io/yiranxiaohui/account-manager`，**部署机器只 `pull`，不在本地跑 `docker build`**。

面板里改的设置会写回 `config.yaml`，接口和日志里 AnyMail Key 等敏感字段做了脱敏。

镜像内置 Xray，供机场订阅和接管浏览器分别启动独立进程。升级旧版时，如果注册代理仍是 `socks5h://127.0.0.1:10808`，启动时会按旧的 `data/xray/config.json` 自动改回原 SOCKS5 上游；上游不是 SOCKS5 或文件缺失时保持原值并在日志提示，需在设置页重新填写。旧配置迁移后仍可删除旧的 `data/xray/config.json`，但请保留订阅功能生成的 `data/xray/proxy-subscriptions-xray.json`。

注册流程使用原有的本地 SOCKS5 中继，仍由 `RELAY_MAX_UPSTREAM` 控制并发，默认 16。

### 接管浏览器的 Xray 路由

- 在「账号管理」启动接管后，接管提示条会显示 **Xray 默认出口**。选择代理池中的节点并点击「测试并切换」，测试通过后更新当前账号的绑定。编辑账号和批量设置代理也会同步切换，账号按邮箱和网站类型区分。测试失败时保留原绑定。切换为直连需要明确选择「不使用代理」。
- 在「代理池 → 接管路由」添加和排序规则。内置拦截优先，随后从上到下匹配第一条自定义规则。可以拦截、跟随账号或选择固定代理。精确域名只匹配自身，域名规则也匹配子域名。IP 和 CIDR 只匹配直接请求的 IP，域名原样交给上游。没有匹配时跟随账号。
- `localhost`、`127.0.0.0/8` 和 `::1` 默认拦截，不转发给代理。Codex 等命令行工具的授权最后会跳到 `http://localhost:<端口>/…?code=…`，接管浏览器会立即显示“无法访问此网站”，此时从地址栏复制完整的回调链接即可。需要访问这些地址时，添加自定义规则覆盖。
- 规则对所有接管浏览器共用，保存到 `config.yaml` 的 `takeover.routes`。保存规则、切换账号代理及修改池中地址对**新连接**生效。HTTP 长连接和 WebSocket 可能继续使用原出口，需重新建立连接。代理故障或订阅节点停用时不会自动直连。浏览器进程的时区在启动时确定。
- 接管支持 SOCKS5、SOCKS5H、HTTP 和 HTTPS 上游。使用 SOCKS4 的账号需先更换节点。订阅节点继续使用各自的本地 SOCKS5 端口。浏览器额度查询也使用这套路由。注册和 Android 各自使用其网络配置。
- 非容器环境需要安装与 Dockerfile 一致的 Xray，放在 `PATH` 中或设置 `ACCOUNT_MANAGER_XRAY_BIN`。每次接管使用独立的本地 SOCKS5 入口，管理接口只监听私有目录中的 Unix socket，结束接管时一并关闭。`TAKEOVER_MAX_UPSTREAM` 继续用于计算 Chrome 的连接池大小，Xray 不使用原 Python 中继的并发队列。

### ChatGPT 订阅与 Codex 额度

在「账号管理」的 ChatGPT 行点击「查询额度」。面板使用该账号已登录的 Chrome 打开[官方 Codex 用量页](https://chatgpt.com/codex/settings/usage)，核对邮箱后显示套餐、5 小时和每周的剩余百分比。首次登录或登录过期时，点击该行的显示器图标，在接管画面完成 ChatGPT 登录后再查询。

- 接管中使用同一浏览器里的临时标签页。浏览器关闭时，通过账号原有的 Chrome 资料、代理和浏览器路由加载用量页。面板仅读取页面加载的用量数据。点击额度查看重置时间，点击刷新更新结果。选项中的「在接管浏览器查看官方用量页」可直接打开该账号的官方页面。
- 官方未返回的窗口显示「未提供」，已过重置时间显示「待刷新」。查询失败保留上次结果。
- 也可在额度详情或「Codex 查询选项」里使用官方 CLI。首次通过设备代码连接，登录保存在 `data/codex/chatgpt/<邮箱 SHA-256>/`（0700）。请妥善保管该目录及备份。镜像内置 Codex CLI 0.177.4，源码运行可设置 `ACCOUNT_MANAGER_CODEX_BIN` 指向该版本。
- 面板内部接口均需登录。使用浏览器查询为 `POST /api/accounts/{email}/codex/browser-usage?account_type=chatgpt`。CLI 查询使用 `POST /api/accounts/{email}/codex/usage?account_type=chatgpt`，首次连接加 `&login=true`，断开连接使用 `DELETE /api/accounts/{email}/codex?account_type=chatgpt`。

### 账号管理（增删改查）

「账号管理」页支持完整的增删改查：

- **新增账号**时选择 Claude、ChatGPT 或 Google，填写邮箱。相同邮箱可以分别添加三种类型，每种类型只保留一行。备注、密码、代理和收件配置分别保存。Claude 账号还可以填写 sessionKey。
- **查询账号**时可按类型、状态和订阅组合筛选，或搜索邮箱、备注、代理、sessionKey 和订阅。点击类型、账号、订阅、额度或存活检测表头可排序，再点反向，第三次恢复默认顺序。编辑抽屉显示 OAuth 授权与「已获取」状态。
- **套餐**：表格「订阅」列显示每个账号的 Claude 套餐徽章（Free / Pro / Max / Ultra / Team / Enterprise），悬停可看各组织的套餐与 `rate_limit_tier`，可按订阅筛选和排序。套餐在检测 sessionKey（单个检测，或勾选后「检测」批量检测）、导入 SK、接管取 sk、列组织和 OAuth 授权时，根据 `claude.ai/api/organizations` 返回的组织信息自动识别：`capabilities` 含 `claude_max` 为 Max 系（`rate_limit_tier` 为 `default_claude_max_20x` 的显示为 Ultra，即原来的 Max 20x，`default_claude_max_5x` 的显示为 Max，即原来的 Max 5x；分不出倍数时显示 Ultra / Max；内部标识仍是 `max_20x` / `max_5x` / `max`），含 `claude_pro` 为 Pro，`raven_type` 为 `enterprise` / `team` 为 Enterprise / Team，只有 `chat` 为 Free。账号属于多个组织时，以 OAuth 授权的组织为准，否则取最高的套餐（只有 `api` 能力的 Console 组织不参与），其它不同套餐的组织在徽章上显示为「+N」。检测失败时保留上次识别的结果。
- **额度**：表格「额度」列显示账号一个组织（工作空间）在 claude.ai 的用量：Pro / Max 为 5 小时（`5h`）、7 天（`7d`）和各模型周限额（如 `Fable`）的已用百分比进度条，颜色随严重程度变绿 / 黄 / 红；Enterprise 为用量额度金额（如 `$0.37 / $1.00`）；Free 的接口不返回限额，显示「无数据」。悬停可看各窗口的重置时间与获取时间，编辑抽屉里有明细；已过重置时间的窗口按 0% 灰显，等下次检测刷新。额度只在检测 sessionKey（单个或批量）时顺带刷新：用同一条代理再请求一次 `claude.ai/api/organizations/{org_uuid}/usage`（claude.ai「设置 → 用量」页背后的未公开接口，优先读 `limits[]`，旧版响应退回 `five_hour` / `seven_day` 字段，Enterprise 读 `spend`），不做后台轮询；获取失败不影响存活判定，并保留上次的额度。点击「额度」表头首次按已用升序排列（剩余多的在前），排序只看 5 小时 / 7 天，不看单模型周限额。
- **多个工作空间的额度**：账号属于多个组织时（如同一所学校的 `Northeastern University` 与 `Premium Seat - Northeastern University` 两个 Enterprise 工作空间，前者只有 `$1.00` 用量额度，后者有 5 小时与单模型周限额），检测 sessionKey 会依次查每个能查用量的组织（Console API 组织除外，一次最多 6 个），按组织缓存在 `accounts.usage_orgs`。额度列上方显示当前工作空间的名称，点击可切换：下拉框列出每个工作空间的套餐、上次的额度摘要与获取时间，选中后立即用同一条代理查询该工作空间（`POST /api/accounts/{email}/usage`，body `{"org_uuid": "…"}`），并记住选择（`accounts.usage_org_uuid`）；查询失败时仍切换并显示该工作空间上次的结果。显示哪个工作空间：手动切换的 → OAuth 授权的 → 套餐最高的（同名次取靠前的）。选中多个账号后，批量操作栏的「额度工作空间」可把它们一起切换到同一个工作空间。切换只影响额度显示与排序，不改 OAuth 授权的组织。Enterprise / Team 工作空间没有「7 天全部模型」限额时不补 `7d` 行。
- **改**：点击邮箱或「编辑」按钮在右侧抽屉中修改上述全部字段，包括邮箱本身（例如把导入时的 `sk-…@sk-import.local` 占位标识改成真实邮箱；正在接管的账号需先结束接管）。勾选账号后可「设置代理」批量更换代理。
- **删**：每行的删除按钮单个删除，或勾选（支持全选当前筛选结果）后「删除所选」批量删除，均需二次确认。

**账号代理只能从代理池选择**，不能手填代理地址。账号记录 `proxy_id`（代理池条目 ID）和 `proxy`（该条目地址的副本，检测、接管、OAuth、导出仍读它）：

- 接口只接受 `proxy_id`（空串表示不使用代理）；传非空的 `proxy` 地址返回 400。
- 启动时自动迁移旧版手填的代理：地址与代理池条目相同（或协议族、主机、端口、凭据都相同，`socks5` 与 `socks5h` 视为同一代理）的直接绑定该条目，否则新建名为「账号迁移 · 主机:端口」的代理池条目再绑定；无法放进代理池的无效地址保持原样，面板显示「代理未入池」，编辑时可改选。迁移是幂等的。
- 注册任务（选代理池代理、设置页固定注册代理或 3x-ui 专属代理）、导入 SK、手动登录 / 接管拿到的代理同样绑定到代理池条目，代理池里没有时自动新增。
- 在代理池修改条目地址或「同步 sub2api」后，已绑定的账号自动改用新地址；仍被账号使用的条目不能删除（`PUT /api/config` 返回 409）。

对应的面板内部接口（需面板登录 Cookie）：`GET /api/accounts`、`POST /api/accounts`、`PATCH /api/accounts/{email}`、`DELETE /api/accounts/{email}`、`POST /api/accounts/batch-delete`（body `{"emails": [...]}`）、`POST /api/accounts/batch-proxy`（body `{"emails": [...], "proxy_id": "…"}`）、`GET /api/proxies/usage`（每个代理池条目绑定的账号数）、`POST /api/accounts/{email}/usage`（切换额度显示的工作空间并查询）。

## Selkies 网页接管

账号列表里的每个账号都可以接管，包括没有 `sessionKey` 的账号。点邮箱所在行的显示器图标，
即可打开该行账号类型对应的网站和 Chrome 资料。画面通过 [Selkies](https://github.com/selkies-project/selkies)
传到网页，点「打开画面」即可操作。

- 接管浏览器挂在独立的 Xvfb 虚拟屏（`:100`）上，Selkies 把这块屏编码成 H.264 视频，经与面板
  同一端口的 WebSocket 推给网页；默认 30 帧，可在接管画面左侧的侧边栏里调帧率、画质和编码。
- **固定桌面分辨率**：接管虚拟屏使用该账号稳定的桌面分辨率（与注册流程一致，按账号在
  `1920×1080`、`1366×768`、`1536×864`、`1600×900`、`1440×900` 等常见尺寸中分配），
  不随面板窗口或手机画布尺寸实时变化，避免网页读到的 `screen.*` 变成非标准的任意尺寸。
  Selkies 把这块固定分辨率的桌面缩放显示到面板窗口中，鼠标和触控坐标仍按流分辨率换算；
  浏览器窗口铺满该虚拟桌面。
- **Chrome 资料**按邮箱和网站隔离。手动登录和列表接管共用同一份资料，保留持久 Cookie、
  Local Storage、IndexedDB 等。网站仍可能让登录过期或要求重新验证。
- **Claude 使用原生 Chrome**：Linux 上 Claude 的接管和手动登录默认直接用 Google Chrome Stable
  启动，不带 Playwright 启动参数、CDP 调试端口或 Blink 自动化开关；代理路由、出口时区、
  WebRTC 防泄漏和窗口适配不变。sessionKey 通过资料目录里的 Cookies 数据库同步和提取。原生模式
  不预填邮箱，也不支持「重新自动登录」、外部验证提示条或面板代填验证码，请在接管画面手动完成。
  Chrome 把 Cookie 刷到磁盘可能需要约 30 秒，登录后提取 sessionKey 可能稍晚出现。
  设置环境变量 `ACCOUNT_MANAGER_NATIVE_CHROME=0` 可回退到 Playwright 接管；ChatGPT 和 Google
  接管、Codex 用量读取以及非 Linux 环境仍使用 Playwright 路径。
- 如果账号只有一份已登记且可用的普通 Chrome 资料，接管时会直接打开它，避免上次使用访客模式后
  停在用户选择页。有多份普通资料时沿用 Chrome 的选择。Chrome 启动超过 30 秒会提示检查资料
  占用或用户选择，并释放接管资源。网页导航仍单独等待最多 45 秒。
- **备份和清理**。Claude 沿用 `data/browser-profiles/<邮箱 SHA-256>/`，ChatGPT 和 Google
  沿用该根目录下的 `chatgpt/<邮箱 SHA-256>/` 和 `google/<邮箱 SHA-256>/`。目录权限为
  `0700`，含登录凭据，应随 `data/` 一起备份。改邮箱或删除账号只会迁移或清理所选类型的资料。
  进行这两项操作前需结束该账号的接管。
- **双向剪贴板**：本机复制的内容可直接在接管画面粘贴（含中文），接管画面里复制的内容也会同步回本机；
  首次使用时浏览器会询问是否允许访问剪贴板。Mac 上的 ⌘ 组合键会映射成 Ctrl。
- 手机和平板可用侧边栏的触控板模式和屏幕键盘（支持中文输入法）。
- **必须通过 HTTPS 打开面板**：Selkies 用浏览器的 WebCodecs 解码视频，浏览器只在 HTTPS（安全上下文）下
  提供它。容器默认就以 HTTPS 提供面板（见上方「Web 面板部署」）；用明文 HTTP 打开接管页时会提示改用 HTTPS。
- 容器内 Nginx 反代 Selkies（路径 `/vnc/`），并用 FastAPI `auth_request` 复用面板密码鉴权；
  **不额外对外开端口**（Selkies 只绑 localhost、只走 WebSocket，不开 WebRTC/UDP）。音频、麦克风、
  摄像头、手柄、打印、文件传输、分享链接等接管用不到的功能全部关闭。
- Selkies 装在镜像里的独立 venv（`/opt/selkies`），版本和哈希锁定在 `deploy/selkies-requirements.txt`。
  其余参数可用容器环境变量 `SELKIES_*` 微调（如 `SELKIES_VIDEO_BITRATE`），面板设定的命令行参数优先。
- 同一时刻只允许一个接管会话；接管页会每 20 秒续期，页面关闭或断网后默认
  15 分钟自动结束（`config.yaml` 的
  `takeover.idle_timeout_min` 可调，`takeover.enabled: false` 可整体关闭）。
- 接管会话用独立的虚拟屏，与注册流程（`:110` 起）并行、互不影响。
- 普通接管和手动登录均允许页面访问超时或连接失败：浏览器与接管画面会保留，
  可在接管画面里手动刷新或访问其他页面。
- sessionKey 是会话级凭证，换环境或过期会失效。Playwright 接管模式（ChatGPT/Google、非 Linux
  或 `ACCOUNT_MANAGER_NATIVE_CHROME=0` 的 Claude）落回登录页时，可在账号页的接管提示条点击
  「重新自动登录」：系统会在当前接管浏览器里重新提交邮箱、收取并打开新的登录链接，成功后自动
  回写 sessionKey；如果账号确实被封则会明确报错且不会循环重试。原生 Chrome 模式不显示该按钮。

这些设置改善的是浏览器资料的连续性和显示环境的一致性，不保证免于站点风控。同一账号在注册、
列表接管和 Codex 查询中使用同一套设备配置；不同账号按邮箱哈希分散到常见的真实桌面组合：

- 屏幕分辨率从常见桌面尺寸中选择，浏览器窗口铺满屏幕并与屏幕尺寸一致，注册和接管保持一致；
- 逻辑 CPU 数通过 `taskset` 限制 Chrome 进程的 CPU affinity，内存大小由容器内的
  `sysinfo` 兼容层提供给 Chrome（`navigator.deviceMemory` 为 8 / 16 / 32 GB 之一）；
- 镜像安装 DejaVu 与 Liberation 字体并移除文泉驿、IPA Gothic、Loma、FreeFont；每个账号的
  字体配置会按变体隐藏 Liberation 或 DejaVu，使默认字体和 Arial/Helvetica 回退呈现真实
  Linux 桌面之间的差异（保留 Unifont 作为中文回退和 Noto Color Emoji）；
- 容器启动 PulseAudio 的 null sink 与虚拟输入源，使 `enumerateDevices()` 返回音频输出/输入
  设备而不是空列表；浏览器退出后临时字体配置和设备环境文件会清理。

Xvfb 上的 Chrome 走 Mesa 的 llvmpipe ANGLE 后端（`--use-angle=gl --ignore-gpu-blocklist`），
WebGL 的 UNMASKED_RENDERER 是普通无 GPU Linux 桌面的 `ANGLE (Mesa, llvmpipe ...)`，不再是
带 `SwiftShader Device (Subzero)` 的软渲染标志；不通过脚本覆写 `navigator`、Canvas 或 WebGL
API，Canvas 文本渲染仅随上述字体配置自然变化。出口 IP 信誉、地区变化及账号操作行为仍会影响
站点判断。升级后已运行的浏览器需结束并重新打开，才会使用新的设备指纹。

### 外部验证（Duo / 学校 SSO）

学校或企业邮箱把登录交给第三方身份验证（WorkOS → 学校 IdP → Cisco Duo 等）时，拿到登录
链接之后仍需要人在设备上确认一次。下列识别、提示和代填仅适用于 Playwright 接管路径；原生
Chrome 接管没有调试通道，无法读取页面文字，请直接在接管画面里完成验证。系统只做「识别 +
等人 + 代填」，**第二个因素始终在账号主人自己的手机上完成**：不生成验证码、不自动批准推送、
不缓存任何验证材料。

- **提前停下而不是白等**：识别到 `duosecurity.com`、`workos.com`、`login.microsoftonline.com`、
  Okta、Shibboleth、CAS 等验证页（以及 claude.ai 自己的 `?sso=` 中转页）时，立即停止后面的
  自动步骤，把浏览器和接管画面留在原地，不再等到 90 秒超时后报一句含糊的错误。
- **等待上限**：`config.yaml` 的 `external_auth.timeout_s`（默认 900 秒，面板「设置 → 外部验证」
  可改）。超时后接管浏览器不会关闭，可在接管画面里继续操作或重新登录。
- **可选提醒**：填 `external_auth.notify_url` 后，第一次检测到等待就发一条 JSON 提醒
  （`title` / `message` / `body` / `text` / `url`，`notify_method: GET` 时改拼查询参数），
  适用于 ntfy、Gotify、Bark 等。发不出去只写日志，不会影响登录。
- **面板提示条**：接管期间账号页顶部的提示条会显示「登录已交给 Duo，需要在你的设备上确认」
  和已等待时长，并说明当前是推送确认还是需要输入验证码。
- **代填验证码**：停在 Passcode 页时，可把**你自己手机上的**一次性验证码填进提示条的输入框
  （`POST /api/takeover/passcode`），由后台填进页面并提交；也可以直接在接管画面里手输。
- **注册流程**：`run_browser` 在打开登录链接或提交验证码之后同样会等这一步；注册是无人值守的，
  所以超时会明确报「请在面板手动登录/接管该账号」，已建好的邮箱和子 key 不会被白白丢弃。

### 手动登录与再次接管

1. 在「账号管理 → 手动登录」选择 Claude、ChatGPT 或 Google，填写邮箱。已有账号沿用该类型的代理，
   新账号默认直连。选择代理池条目只更新当前类型的代理。
2. 浏览器启动成功后，邮箱立即出现在列表中。点「打开画面」登录。即使尚未完成登录就结束接管，
   也可以从列表继续。列表中有记录只表示已保存账号，登录状态由网站决定。
3. 同一邮箱的不同类型分行显示。点击对应行的显示器图标，可以继续使用之前保存的 Chrome 资料。
   升级时，系统根据原账号、最近使用的网站和已知邮箱对应的资料目录拆分记录。新拆出的记录沿用原代理，之后可以分别修改。
   旧版 ChatGPT 或 Google 资料如果只有哈希目录，没有对应的账号记录，用原邮箱和原网站再点一次
   「手动登录」即可关联。旧版已经清理的临时资料无法恢复。

面板接口用 `email` 和 `account_type`（`claude`、`chatgpt`、`google`）定位账号。批量删除和设置代理可传 `accounts` 数组，每项包含这两个字段。旧版按邮箱操作默认指向 Claude。导出时可按 `account_type` 筛选，并选择同名字段。

Claude 额外支持同步 `sessionKey`。账号页在接管期间每 5 秒检查一次，点「结束接管」前再检查一次。
失效的凭据不会写入数据库。检测到切换账号时，凭据按实际邮箱保存，混用的 Claude 资料会在关窗后清理。
ChatGPT 和 Google 接管不调用 Claude 凭据接口。

## Android 模拟器（每个账号一台，走账号代理）

账号列表每行的手机图标会为该账号启动一台 Android 17（API 37.2，16 KB 内存页，带 Google Play）模拟器，画面同样由
Selkies 推到网页（`/android.html`），可以在里面自行安装和使用 Claude App 等应用。

- **每个账号一台独立的虚拟设备**，数据盘长期保留在 `data/android/avd/`（每台 1～3 GB，随用随长），
  停止后再启动仍是上次的状态。Android 17 使用账号目录下的 `android-37.2/` 数据盘。
  首次启动新版会创建独立设备，原 Android 14 数据盘保留在原位。账号改邮箱或删除时会一并处理两代数据。
- **设备标识伪装**：每个账号按邮箱稳定生成一套标识——序列号、IMEI（带 Luhn 校验位）、
  MEID、Android ID、蓝牙和 Wi-Fi MAC，保存在 `data/android/avd/<账号>/identity.json`，
  同一账号每次启动都不变。型号、品牌、序列号在启动时用模拟器的 `-prop` 注入（Android 16+
  的 `ro.*` 归 init 所有，开机后的 `setprop` 会被拒）；SIM 卡状态类属性才由 adb 补写。
  AVD 固定使用 Google 官方可认证的 Pixel 8 Pro 档案（代号 `husky`，摄像头、音频、传感器、
  GPS、通话能力按真机开启），并在首次启动时向 Google 官方 check-in 接口取一份设备档案存入
  `device_profile.json`（7 天内复用）。
  注意：`ro.hardware`、`ro.kernel.qemu`、`ro.build.fingerprint` 来自系统镜像的 `build.prop`
  与模拟器内核，`-prop` 与 adb 都改不掉，`getprop | grep -i qemu` 仍能看到痕迹。Play Integrity
  这类服务端判定的完整性检测还会核对 Google 服务端设备档案和硬件 attestation，无法仅靠客户端
  属性绕过；Play 商店的“设备未通过认证”提示也可能出现在任意非官方机型上。
- **同一时刻只运行一台**。冷启动约 30～90 秒，画面页会显示启动进度；不存快照（快照约等于
  内存大小，每个账号一份太占盘）。点「停止」时先让系统把缓存写回数据盘再关机。
- **只走账号代理**：未绑定代理的账号不能启动。模拟器的全部 TCP 经本地 HTTP 代理转给账号代理
  （支持 socks5/socks5h/http/https，含认证）；DNS 由面板内置的假 DNS 应答，每个域名分到
  `198.19.0.0/16` 里的假地址，连接时再换回域名交给代理远端解析（与 Clash 的 fake-ip 相同）。因此
  DNS 不会从宿主泄露，宿主网关的 fake-ip 也不会干扰；发往域名的 UDP（如 QUIC）打到不可路由的假地址
  自然失败，应用会回退到走代理的 TCP。只有硬编码 IP 的 UDP（如 WebRTC 的 STUN）仍会直连。
  模拟器时区按代理出口 IP 设置。运行中更换账号代理，下次启动才生效。
- **操作**：鼠标左键即触摸，滚轮可滚动；窗口右侧工具栏有电源、音量、旋转、返回/主页/多任务等按键。
  键盘可直接输入英文；中文先在本机复制，再在模拟器里长按输入框粘贴（剪贴板双向同步）。
- **空闲自动停止**：画面页每 20 秒续期，关闭后默认 30 分钟自动停止（`config.yaml` 的
  `android.idle_timeout_min`，`0` 表示不自动停止）。
- 与浏览器接管互不影响：模拟器用虚拟屏 `:101` 和另一个 Selkies（端口 14501，网页路径
  `/android-vnc/`，同样经 Nginx 复用面板登录鉴权）。

### 镜像层改写（实验性，默认关闭）

`server/android_image.py` 能把官方 `system.img` 的 `super` 分区数据前移并等长替换其中的 prop 文本，但官方 Play 镜像里的
`system`/`vendor`/`product` 都带 dm-verity 哈希树，super 自身也有 AVB 签名尾；改任何字节都会
让客户机校验失败、系统起不来；镜像里也没有可在客户机侧关闭校验的开关。默认安装后不改镜像；只有设置
环境变量 `ANDROID_IMAGE_MASK=1` 才会在系统镜像装好后执行一次，原文件备份到
`data/android/image-mask/system.img.orig`（含 `masked-images.sha256` 与处理记录 `system.json`）。
回滚：停止模拟器，用 `.orig` 覆盖 `data/android/sdk/system-images/.../x86_64/system.img`，
再删掉 `data/android/image-mask/system.json` 并把 `ANDROID_IMAGE_MASK` 去掉即可。没有解锁
bootloader / 自签 vbmeta 的完整链路之前，这个开关更适合做镜像分析，不建议在生产账号上打开。

**运行环境按需下载**：模拟器和系统镜像不在镜像里。第一次启动时面板会提示从 Google 官方仓库
下载（完整下载约 2.6 GiB，解压后约 9 GiB，放在 `data/android/sdk/`），版本、大小和 SHA-256 固定在
`server/android_sdk.py`，下载完校验通过才安装；下载即表示同意 Android SDK 许可协议。

**宿主要求**：

- 必须有 KVM。容器要能读写 `/dev/kvm`：在 `docker-compose.yml` 里取消 `devices: ["/dev/kvm:/dev/kvm"]`
  的注释。面板跑在 Proxmox 非特权 LXC 里时，还要先把宿主的 `/dev/kvm` 透传进 LXC（如
  `pct set <vmid> -dev0 /dev/kvm,gid=<LXC 里 kvm 组的 gid>`，或在 LXC 配置里加
  `lxc.cgroup2.devices.allow: c 10:232 rwm` 和对应的 `lxc.mount.entry`）。
- 一台运行中的模拟器约占 3～4 GB 内存、默认 4 个 vCPU（容器环境变量 `ANDROID_EMULATOR_CORES`、
  `ANDROID_EMULATOR_RAM_MB` 可调，默认 4 核 / 2048 MB 客户机内存）。
- 假 DNS 默认监听 `127.0.53.1:53`（模拟器的 `-dns-server` 只能写 IP、端口固定 53），需要面板以 root
  运行（容器默认如此）；地址可用 `ANDROID_DNS_HOST` 改。
- 对应接口：`POST /api/takeover/manual`（`{provider?, email?, proxy_id?}`，`provider` 支持
  `claude`、`chatgpt`、`google`）、`POST /api/takeover/capture`。

## Claude OAuth 授权（sessionKey → access_token / refresh_token）

账号有 `sessionKey` 时，可以直接换取完整的 Claude OAuth 令牌，流程与 sub2api 的
「Cookie 自动授权」一致，全程不开浏览器：

1. `GET https://claude.ai/api/organizations` 取组织（工作空间）列表，确定授权到哪个组织；
2. 本地生成 PKCE（`code_verifier` / S256 `code_challenge` / `state`）；
3. `POST https://claude.ai/v1/oauth/{org}/authorize` 用 sessionKey 拿授权码；
4. `POST https://platform.claude.com/v1/oauth/token` 换取 `access_token` / `refresh_token`。

scope 为 `user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload`
（内部授权接口不支持 `org:create_api_key`）。claude.ai 请求使用浏览器 TLS 指纹，并走账号绑定的代理。

- 账号页每行的「OAuth」按钮为单个账号授权（已授权时显示「重新授权」），勾选后可「获取 OAuth」批量授权；
  「编辑」抽屉里可复制 access_token / refresh_token / 组织名称与 UUID / 账号 UUID。筛选里可按是否已授权过滤。
- **选择组织（工作空间）**：一个 Claude 账号可能同时属于多个组织（如学校的
  「Northeastern University」与「Premium Seat - Northeastern University」）。单个授权 / 重新授权时，
  账号有多个组织就会弹窗让你选，令牌的额度与权限取决于所选组织；只有一个组织时直接授权。
  不选（批量授权、注册后自动授权、开放 API 不传 `org_uuid`）时，沿用该账号上次授权的组织，
  没有则优先 `raven_type` 为 `team` 的组织，再取第一个。
- 「系统设置 → 注册参数」勾选「注册成功后自动获取 Claude OAuth 令牌」后，每次注册拿到 sessionKey 会自动授权；
  授权失败只记日志，不影响注册结果。
- 导出新增字段 `access_token`、`refresh_token`、`oauth_expires_at`、`oauth_scope`、`org_uuid`、`account_uuid`、
  `oauth_at`、`org_name`，以及 `sub2api` 格式：直接生成 sub2api「导入数据」文件（Anthropic · OAuth 账号，附带绑定代理）。
- 开放 API：`POST /api/v1/accounts/organizations`（body `{"email": ...}`）列出组织；
  `POST /api/v1/accounts/oauth`（body `{"email": ..., "org_uuid": 可选}`）返回并保存令牌。
- `access_token` 约 8 小时过期；`refresh_token` 只能用一次，导入 sub2api 后由 sub2api 负责刷新，
  不要把同一份令牌同时交给多个系统。sessionKey 失效时授权返回 422，并把账号检测结果记为失效。

### 对接 sub2api：失效账号重新授权并写回

sub2api 里的 Claude OAuth 账号 refresh_token 失效（如 `invalid_grant`）后会被标成「异常」。
只要本地还有该账号的 sessionKey，就可以在 account-manager 里重新授权并直接写回 sub2api：

1. 「系统设置 → sub2api 对接」填写 sub2api 地址（如 `http://sub2api.syixn.com:8080`）和 sub2api
   管理员 API Key（sub2api 后台 → 系统设置生成；面板只显示占位符，日志与接口不回显）。
2. 打开「sub2api 同步」页：列出 sub2api 里的 Claude OAuth 账号（默认只看异常的），显示状态、错误原因、
   令牌过期时间，并按 `extra.email_address`（缺失时取账号名称里的邮箱）对应到本地账号。
3. 单个点「重新授权」，或勾选后「重新授权所选」：用本地 sessionKey 走账号绑定的代理获取新令牌，
   再调用 sub2api 的 `POST /api/v1/admin/accounts/{id}/apply-oauth-credentials` 写回同一个账号——
   只替换令牌，保留并发、分组、模型映射等配置，并自动清除异常状态。单个重新授权时，账号属于多个组织
   会弹窗选择工作空间（默认选中该 sub2api 账号原来的组织）；批量时直接沿用原来的组织。

安全措施：新令牌所属的 Claude 邮箱必须与 sub2api 账号一致，否则不写库也不推送；本地无对应账号或
无 sessionKey 的不能重新授权；sessionKey 已失效时返回失败并把本地检测结果记为失效。只能手动触发，
不会自动推送；重新授权不会在 sub2api 新建账号。注意 sub2api 地址若是 `http://`，管理员 Key 会明文经过网络。

### 上传 OAuth JSON 并导入 Sub2API

在「系统设置 → sub2api 对接」配置地址和有数据导入权限的管理员 API Key，然后打开
「sub2api 同步 → 上传 OAuth JSON」，可同时选择多个文件，核对账号及来源文件预览后点击「确认导入 Sub2API」。
可在确认导入前逐个修改账号名称，并为整批账号设置统一的账号类型、账号名称前缀、备注、并发、优先级、计费倍率、
代理、分组、账号到期时间、到期自动暂停及模型白名单/映射。代理和可多选的 Anthropic 分组实时读取自 Sub2API；
未选择分组时使用 Sub2API 的默认分组（如果存在），与创建账号流程一致。
导入成功后列表自动切换到「全部」并刷新。

- 账号类型与 Sub2API 创建 Anthropic 账号时的「添加方式」一致：`OAuth`（默认，完整授权，可主动查询用量）或
  `Setup Token（长期有效）`（Sub2API 类型 `setup-token`，仅推理权限，用量来自响应头采样）。所选类型应用到整批，
  只改变 Sub2API 账号类型，不改变凭据内容；文件中的 `type` 可以是 `oauth` 或 `setup-token`，与所选类型不同时
  预览会提示。「sub2api 同步」列表与「重新授权」只处理 OAuth 类型账号，不包含 Setup Token 账号。
- 支持含 `credentials.access_token` 的单账号、账号数组、`{"accounts": [...]}`，以及
  Claude Code 的 `{"claudeAiOauth": {...}}`（`accessToken`、`refreshToken`、`expiresAt`、
  `scopes` 等）。`expiresAt` 按毫秒转为秒，scopes 数组转为空格分隔的字符串。
- 导入名称、OAuth 凭据、并发与优先级；名称优先使用 `name`、`email`、`credentials.email_address`，
  再使用文件名（多账号加序号）。并发/优先级留空时沿用文件，文件缺省为 `1` / `50`；
  「使用 Sub2API 默认值」会填入并发 `10`、优先级 `1`、计费倍率 `1`。模型限制默认沿用文件，
  可改为允许所有模型、完整模型名白名单或源模型到目标模型的映射（仅源模型末尾支持 `*`）。
- 账号名称前缀可选：例如前缀 `batch-`、账号名 `user@example.com`，最终导入名为
  `batch-user@example.com`。前缀和名称均去除首尾空白后直接拼接，不自动添加分隔符；留空保持原名称。
  表格可编辑不含前缀的账号名，并实时显示最终导入名称；拼接后超过 100 个字符会阻止整批导入。
  前缀只改变 Sub2API 账号名称，不修改文件、邮箱或 OAuth 凭据。
- 每批最多 1000 个文件、合计最多 1000 个账号，上传总大小不超过 10 MB，支持带 BOM 的 UTF-8。
  多个文件会合并为一次导入，各自保留文件名作为缺省账号名；全部文件校验通过后才可导入，格式错误会指出来源文件。
  文件仅在内存处理；预览和结果不返回令牌，账号直接新建到 Sub2API。
- 带创建参数的网页导入使用 Sub2API 的 `POST /api/v1/admin/accounts/batch`；旧版未携带参数的请求
  保留 `POST /api/v1/admin/accounts/data` 行为。创建前校验整批参数及代理/分组是否仍可用，展示成功/失败数量及失败账号名。
  部分失败时仅重新提交失败账号；连接中断时先核对 Sub2API 列表，避免重复创建账号。

## 代理池

「代理池」页保存常用代理（`config.yaml` 的 `register.proxies`），注册任务、sessionKey 导入、手动登录、
账号绑定和开放 API 的 `proxy_id` 都从这里选。支持 HTTP(S) 与 SOCKS5（带认证的 SOCKS5 自动经本地中继）。

- **测试**：单个 / 所选 / 全部测试（并发 4），经代理请求 ipinfo.io（失败依次换 ipwho.is、ipapi.co），
  显示出口 IP、地区与延迟。结果只存在浏览器本地，代理的协议 / 主机 / 端口变化后自动作废；接口是
  `POST /api/proxies/test`（body `{"id"}` 或 `{"url"}`），错误信息会抹掉代理凭据。
- **从 sub2api 导入**：用「系统设置 → sub2api 对接」里的地址和管理员 API Key 读取
  `GET /api/v1/admin/proxies/all?with_count=true`（只含启用中的代理），列出协议、地址、地区、延迟、
  使用账号数与状态，勾选后导入。代理密码只在服务端组装地址并写入 `config.yaml`，列表接口不返回
  用户名和密码。已过期、协议不支持、与代理池已有地址重复的不导入；受限管理员 Key
  （自定义 Key，只有 `proxies.read`）读不到凭据，整批不可导入，需改用完整管理员 Key。
- **同步 sub2api**：导入的条目记录来源实例与 sub2api 代理 ID（`source`、`source_id`、
  `source_base_url`）。「同步 sub2api」按 sub2api 当前数据更新这些条目的地址与凭据，保留本地名称和
  条目 ID；sub2api 中已删除或停用的只提示、不自动删除。来自其他 sub2api 实例的条目不参与同步。
- 账号绑定的是代理池条目：编辑或同步条目地址后，绑定它的账号随之更新；每个条目显示绑定的账号数，
  仍被账号使用的条目不能删除（批量删除时跳过它们），需先在账号管理里为这些账号更换代理。
- 面板里所有选择代理池代理的下拉框（账号新增 / 编辑、批量更换代理、导入 SK、手动登录、注册任务）
  在每个条目右侧显示当前绑定它的账号数，每次展开下拉框时从 `GET /api/proxies/usage` 刷新。

### 机场订阅与 V2Ray 节点

「代理池 → 机场订阅」可以保存一个 HTTP(S) 订阅地址，并解析常见的 Clash YAML/JSON、Base64 节点列表和 V2Ray URI。当前支持 VMess、VLESS（包括 Reality）、Trojan、Shadowsocks、HTTP 与 SOCKS5 节点。

每个节点由镜像内的 Xray 核心转换成 `127.0.0.1` 上的独立 SOCKS5 端口，再作为代理池条目供账号绑定。订阅刷新时，仍存在的节点会保留原来的代理池 ID、本地端口和账号绑定，失效节点会标记为停用。订阅状态保存在 `data/proxy-subscriptions.json`，生成的 Xray 配置在 `data/xray/proxy-subscriptions-xray.json`，两者都属于持久数据。

订阅按设置的间隔自动刷新，也可以在面板手动刷新。删除仍被账号使用的订阅节点前，需要先给这些账号更换代理。订阅 URL 可能包含机场访问令牌，只应使用 HTTPS 并按密码处理。

从 v0.3.16 升级后，请刷新已有的 Trojan 订阅以恢复 SNI 等 TLS 参数。刷新会保留原代理池 ID 和本地端口。普通 TLS 节点使用系统证书校验。只有订阅明确指定 `skip-cert-verify: true` 或 `allowInsecure=1` 时，服务才会先进行不带代理凭据的 TLS 握手，把首次收到的服务器证书 SHA-256 指纹固定在 Xray 配置中。首次连接无法验证证书归属，请只使用可信的订阅和网络。

暂时无法取得证书的节点会停用，下次刷新时重试。已固定的指纹会在刷新和重启后保留。服务商换证后，Xray 会拒绝不匹配的新证书。请先向服务商核实变更，再添加一份新订阅并测试，确认成功后再切换绑定并移除旧订阅。

## 开放 API（触发注册、按需导出）

供外部脚本调用，与面板登录互相独立。

**接口文档**（免鉴权，可直接把地址发给调用方或 AI；文档里的地址会按访问域名自动填好）：

| 地址 | 用途 |
|---|---|
| `/api/v1/docs.md` | 完整接口文档（Markdown）：鉴权、参数、响应、字段表、错误码、bash/Python 示例 |
| `/api/v1/openapi.json` | OpenAPI 3.1 规范，可导入 Postman / Apifox 或供 AI 工具生成调用代码 |
| `/api/v1/docs` | Swagger UI 在线调试 |
| `/llms.txt` | 面向 AI 的入口索引，指向上面三份文档 |

文档正文维护在 `server/open_api.md`。接口返回 401/403 时，错误信息里也会带上文档地址。
在面板「系统设置 → 开放 API」打开开关并保存，再点
「生成」得到 API Key（生成即生效；重新生成后旧 Key 立即失效）。请求头任选其一：

```
Authorization: Bearer <key>
X-API-Key: <key>
```

不接受把 Key 放在 URL 参数里（会落进访问日志）。未启用返回 403，Key 错误返回 401。

| 接口 | 说明 |
|---|---|
| `POST /api/v1/register` | 触发一次注册。body 可选 `email`（指定邮箱）、`domain`、`proxy_id`（代理池里的 id）。返回 `202 {"run_id", "status": "running"}`；已有任务在跑返回 `409 {"active_run_id"}` |
| `GET /api/v1/register/{run_id}` | 查询结果。`wait`（0–50 秒）长轮询；`fields` 选择返回字段；`format=text/csv/line` 时额外返回 `export` 文本（`line` 可用 `sep` 指定分隔符，默认 `----`） |
| `GET /api/v1/accounts/export` | 批量导出。`fields`、`format`（`json` 默认 / `text` / `csv` / `line`）、`sep`，过滤：`status`（`success`/`needs_manual`）、`check_status`（`alive`/`dead`/…）、`claimed`（`true`/`false`）、`emails`（逗号分隔）。响应头 `X-Total-Count` 为条数 |
| `POST /api/v1/accounts/claim` | 获取一个账号：每次返回一个注册成功、有 sessionKey、未获取过的账号（默认跳过检测为 `dead`/`blocked` 的，`check_status=alive` 可只取有效的），并标记为「已获取」，不会重复发放。支持 `fields`/`format`/`sep`；返回 `account`、`claimed_at`、`remaining`；没有可用账号返回 `404`。面板账号列表显示「已获取」标签，可在「编辑」里取消标记 |
| `POST /api/v1/accounts/organizations` | 列出账号可授权的组织（工作空间）。body `{"email"}`；返回 `organizations`、`default`、`current` |
| `POST /api/v1/accounts/oauth` | 用账号的 sessionKey 获取 Claude OAuth 令牌并保存。body `{"email", "org_uuid"?}`；`fields` 默认 OAuth 令牌字段；授权失败返回 `422` |
| `GET /api/v1/fields` | 可选字段与格式 |
| `GET /api/v1/proxies` | 代理池里的 `id` 与名称（不返回地址和凭据） |

注册结果 `status`：`running` 进行中、`success` 成功（拿到 sessionKey）、`needs_manual` 流程跑完但没拿到
sessionKey（账号已入库，可在面板接管）、`failed` 失败；后两者附带最近日志 `log_tail`。

可选字段（`fields`，逗号分隔，按给出的顺序输出）：`email`、`session_key`、`proxy`、`mail_base_url`、
`mail_key`、`password`、`display_name`、`domain`、`status`、`check_status`、`checked_at`、`created_at`、
`claimed_at`、`last_run_id`、`access_token`、`refresh_token`、`oauth_expires_at`、`oauth_scope`、`org_uuid`、
`org_name`、`account_uuid`、`oauth_at`。默认是前五项，`text` 格式与面板「导出」的默认输出一致。

示例：触发注册 → 等到完成 → 取邮箱 + sessionKey + 密码：

```bash
KEY=cr_xxx; BASE=https://10.1.42.1:8790/api/v1   # 自签证书时 curl 需加 --cacert data/tls/panel.crt 或 -k
RID=$(curl -s -X POST -H "Authorization: Bearer $KEY" $BASE/register | jq .run_id)
while :; do
  R=$(curl -s -H "Authorization: Bearer $KEY" \
    "$BASE/register/$RID?wait=50&fields=email,session_key,password&format=line")
  [ "$(echo "$R" | jq -r .status)" != running ] && break
done
echo "$R" | jq -r '.status, .export'   # success / email----sessionKey----password
```

批量导出所有检测有效的账号为 CSV：

```bash
curl -H "Authorization: Bearer $KEY" \
  "$BASE/accounts/export?format=csv&check_status=alive&fields=email,session_key,proxy" -o alive.csv
```

面板账号页的「导出…」同样可以勾选字段、选格式和范围，并记住上次的选择。

## 启动（CLI）

选后缀 → 建邮箱 → 自动登录：

```text
uv run main.py
```

直接指定后缀（跳过交互选择）：

```text
uv run main.py -d example.com
```

复用已有邮箱：

```text
uv run main.py -e you@example.com
```

`-e` 与 `-d` 同时给时 `-e` 优先（邮箱本身已含后缀）。

只打印不自动打开 / 调整等待超时 / 跳过等待邮件：

```text
uv run main.py --no-auto-login
uv run main.py --login-timeout 180
uv run main.py --login-timeout 0
```

`--no-auto-code` 和 `--code-timeout` 是旧名别名，仍然可用。

## 登录方式：魔术链接，不是验证码

实测约 40 封真实 Claude 登录邮件，**全部是魔术链接，没有 6 位验证码**：

```text
标题：Secure link to log in to Claude.ai | <时间>
正文：https://claude.ai/magic-link#<32位hex>:<base64(收件邮箱)>
```

所以默认路径是「等登录链接 → 自动在浏览器里打开它」。链接尾部的 base64 解出来就是收件邮箱，程序会拿它和目标邮箱比对，**解不出或对不上都会跳过**，避免拿错邮箱的链接去登录。

程序仍保留了 6 位验证码这条路（`poll_code` / `fill_code`）：Claude 的登录界面上确实存在验证码输入框（点 "Enter verification code" 后出现），只是这些临时邮箱收到的是链接邮件。等链接超时后会再试验证码作为兜底，兜底时长是 `--login-timeout` 总预算的 25%（最多 30 秒），不会让总等待时间超过你设的值。

## 已知的坑

**注册与接管使用正式版 Google Chrome Stable**
（Playwright `channel="chrome"`；Claude 原生接管直接执行 Chrome 二进制）。
Docker 镜像安装 Google 官方的稳定版软件包，不再包含 Chrome for Testing；浏览器版本
固定在发布镜像内，运行期间不会自动更新。CLI 也可直接使用系统中已安装的 Chrome Stable。
手动登录与列表接管均使用持久化的 Chrome 资料。
Playwright 接管启动时去掉了 `--enable-automation`（否则 `navigator.webdriver=true`）和 Blink
自动化特征；原生 Chrome 不带调试端口和自动化开关，`navigator.webdriver` 原生为 `false`。
两种模式配了代理时浏览器时区都按代理出口 IP 对齐，并禁止 WebRTC 走代理以外的 UDP（防真实 IP 泄漏）。
WebRTC 使用 Chromium 的 `--webrtc-ip-handling-policy=disable_non_proxied_udp`；
旧的 `--force-webrtc-ip-handling-policy` 会被当前版本忽略。真实浏览器回归测试使用
本地 STUN 验证注册、手动接管与已有账号资料三种路径，代理不可用时也不得回退到直连 UDP。
更新后需结束旧接管并重新打开浏览器，已运行的进程不会自动获得新参数。

镜像安装 DejaVu 与 Liberation 作为默认拉丁字体，用 Unifont 保留中文显示，并移除
Playwright 依赖默认带入的文泉驿、IPA Gothic、Loma、FreeFont 等异常回退字体；默认
`sans-serif` / `serif` / `monospace` 会解析到 DejaVu 或 Liberation，而不是泰文/日文字体。
root 启动 Chrome 时追加 `--test-type` 关闭 `--no-sandbox` 触发的“不受支持的命令行标志”
警告条（否则会挤占 56px 视口高度并出现在接管画面里）；`--window-position=0,0` 避免窗口
左上方出现非自然的 10px 偏移。Xvfb 有头路径的 WebGL 通过 `--use-angle=gl
--ignore-gpu-blocklist` 使用 Mesa llvmpipe 的 ANGLE 后端；其余不修改 UA 或通过脚本改
写 Canvas/WebGL API。headless 档位（无 Xvfb）下这两个参数不起作用，仍是 SwiftShader。

headless 档位按平台自动选，不用手动改代码：

| 平台 | 档位 | 说明 |
| --- | --- | --- |
| Linux + 装了 Xvfb | `"virtual"` | 自己拉一个 Xvfb（显示号 `:110` 起，避开接管的 `:100`），Chromium 以有头模式挂上去 |
| Windows / macOS | `headless=False` | 桌面本来就是真显示器，会弹出真实浏览器窗口 |
| Linux 无 Xvfb | `headless=True` | 兜底，能跑但指纹弱一档，更容易被 Cloudflare 拦 |

前两档都比真 headless 更能扛住 Cloudflare 挑战。`virtual` 这一档**只有 Linux 能用**
——它本质是 X11 的虚拟帧缓冲。运行前需要安装 Chrome Stable，或跑过一次 `uv run playwright install chrome`
下载浏览器（Docker 镜像构建时已装好）。

**虚拟显示下你看不到浏览器实时画面。** 这条只对 Linux 的 `virtual`/`headless` 档成立；
Windows/macOS 上有真窗口，能直接看到页面。关键步骤在所有平台都会截图到 `output/`。
默认的魔术链接路径全程无需人工实时交互，不受影响；但如果走到验证码那条路弹出了
hCaptcha 拖拽题，在没有图形界面的机器上就没法手动拖拽——需要换到带显示的环境，或接 VNC。

**Cloudflare。** claude.ai 前面有 Cloudflare 挑战。代理出口 IP 风险较高时，Cloudflare 会要求勾选
「Verify you are human」：注册流程会在挑战页停留数秒后自动勾选（每 15 秒重试一次），接管时在画面里
手动点一下即可。超时会自动截图到 `output/waiting_login.png`。

**hCaptcha。** 如果走验证码那条路，点提交后可能弹出 hCaptcha 拖拽验证。程序**只检测、不尝试绕过**——检测到会打印提示并保留浏览器，需要你手动拖拽完成。魔术链接这条路不经过这一步。

**邮箱默认永久保留。** 默认不设 `expires_at`，注册出来的账号邮箱不会被 AnyMail 的到期 cron 清掉（之后还能收改密码、设备验证等邮件）。如果想让邮箱限时自动清理，设 `ANYMAIL_EXPIRES_HOURS=<正数小时>`，到期后 AnyMail 会把邮箱连同邮件一起删除。

**本工具不会自动删除邮箱。** 要清理就按 tag 批量删：`GET /api/accounts?tag=account-manager`。项目改名前（claude-register）创建的邮箱 tag 仍是 `claude-register`，需要另按该 tag 清理。

## 测试

```text
uv run pytest tests/ -v
```

62 个测试，约 1 秒跑完。覆盖：登录链接提取与收件人校验、验证码轮询与退避、`since` 时序不变量、后缀选择、环境变量解析。

浏览器层（`browser.py`）的页面交互以真实 DOM/截图为据，配有轻量假页面单测（见 `tests/test_onboarding.py`）。已实跑验证到：建邮箱 → 填登录邮箱 → 收魔术链接 → `open_magic_link` 打开后落到 `claude.ai/onboarding` 建号页。后续 `finish_after_auth` 会勾选服务条款并点 Create account；建号后若还有名字输入会尝试填默认值。验证码路径上的 hCaptcha 仍只检测不绕过，需人工拖拽。
