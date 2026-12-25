"""接管浏览器或 Codex 查询独享的 Xray。管理接口只使用私有目录内的 Unix socket。"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from account_manager.browser import TAKEOVER_DENY_HOSTS, parse_proxy


class RoutingError(RuntimeError):
    """可直接回显的错误，禁止拼接代理地址、配置或 Xray 输出。"""


def validate_routes(raw, proxies=None) -> tuple:
    """只接受面板的有限规则集，不接受 Xray 配置片段或自定义代理地址。"""
    if not isinstance(raw, list) or len(raw) > 256:
        raise ValueError("接管路由应为最多 256 条的规则列表")
    pool = {p["id"]: p for p in proxies or ()}
    rules = []
    for i, item in enumerate(raw, 1):
        label = f"第 {i} 条接管路由"
        if not isinstance(item, dict) or set(item) - {"type", "value", "action", "proxy_id"}:
            raise ValueError(f"{label}格式错误")
        kind, value, action = item.get("type"), item.get("value"), item.get("action")
        if kind not in ("domain", "full", "ip") or not isinstance(value, str):
            raise ValueError(f"{label}的匹配条件无效")
        value = value.strip()
        if kind == "ip":
            try:
                if "%" in value:
                    raise ValueError
                value = str(ipaddress.ip_network(value, strict=False))
            except ValueError:
                raise ValueError(f"{label}需要有效的 IP 地址或 CIDR 网段") from None
        else:
            try:
                value = value.removesuffix(".").encode("idna").decode("ascii").lower()
            except UnicodeError:
                value = ""
            if (len(value) > 253 or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in value.split(".")
            ) or value.split(".")[-1].isdigit()):
                raise ValueError(f"{label}需要域名，请去掉协议、通配符和路径")
        rule = {"type": kind, "value": value, "action": action}
        if action == "proxy":
            pid = item.get("proxy_id")
            if not isinstance(pid, str) or not pid.strip():
                raise ValueError(f"{label}需要选择代理")
            if proxies is not None:
                if pid not in pool or pool[pid].get("active") is False:
                    raise ValueError(f"{label}的代理不存在或已停用")
                try:
                    outbound(pool[pid]["url"], "check")
                except RoutingError as exc:
                    raise ValueError(f"{label}的{exc}") from None
            rule["proxy_id"] = pid
        elif action not in ("account", "block") or item.get("proxy_id"):
            raise ValueError(f"{label}的出口无效")
        rules.append(rule)
    return tuple(rules)


def outbound(url: str, tag: str) -> dict:
    # 只有用户明确选择“不使用代理”才允许直连。未知协议或空地址绝不降级。
    if url == "":
        return {"tag": tag, "protocol": "freedom"}
    try:
        proxy = parse_proxy(url)
    except ValueError:
        raise RoutingError("代理地址无效") from None
    if not proxy:
        raise RoutingError("代理地址无效")
    server = urlsplit(proxy["server"])
    if server.scheme not in ("socks5", "http", "https"):
        raise RoutingError("代理协议不支持 Xray 接管，请使用 SOCKS5 或 HTTP(S)")
    settings = {"address": server.hostname, "port": server.port}
    if "username" in proxy or "password" in proxy:
        settings["users"] = [{"user": proxy.get("username", ""), "pass": proxy.get("password", "")}]
    result = {"tag": tag, "protocol": "socks" if server.scheme == "socks5" else "http",
              "settings": {"servers": [settings]}}
    if server.scheme == "https":
        result["streamSettings"] = {"security": "tls", "tlsSettings": {"serverName": server.hostname}}
    return result


# 回环地址交给远端代理会一直没有响应。CLI 授权最后跳到 http://localhost:<端口>/…?code=…，
# 立即断开后 Chrome 显示错误页，地址栏随即给出完整的回调链接。
LOOPBACK_RULES = (
    {"domain": ["domain:localhost"], "outboundTag": "block"},
    {"ip": ["127.0.0.0/8", "::1/128"], "outboundTag": "block"},
)


def routing_table(routes, pool, default_tag, tag_for):
    """域名原样交给上游解析。IP 规则只匹配浏览器直接请求的 IP。回环拦截排在自定义规则之后，可被覆盖。"""
    rules = [{"domain": ["domain:" + h for h in TAKEOVER_DENY_HOSTS], "outboundTag": "block"}]
    for row in routes:
        kind, value = row["type"], row["value"]
        match = {"ip": [value]} if kind == "ip" else {"domain": [kind + ":" + value]}
        target = "block"
        if row["action"] == "account":
            target = default_tag
        elif row["action"] == "proxy":
            node = pool.get(row["proxy_id"])
            if node and node.get("active", True) and node.get("url"):
                target = tag_for(node["url"])
        rules.append({**match, "outboundTag": target})
    rules.extend(LOOPBACK_RULES)
    rules.append({"network": "tcp", "outboundTag": default_tag})
    return {"domainStrategy": "AsIs", "rules": rules}


class XrayRouter:
    """固定本机入口，浏览器使用 SOCKS5，Codex 使用 HTTP。先注册新出口，再用一次 AddRule 原子替换整张路由表。"""

    def __init__(self):
        self.binary = os.getenv("ACCOUNT_MANAGER_XRAY_BIN") or "xray"
        self._tmp = tempfile.TemporaryDirectory(prefix="am-router-")
        self._socket = Path(self._tmp.name) / "api.sock"
        self._process = None
        self._tags = {}
        self._serial = 0
        self._routing = None

    @property
    def running(self):
        return self._process is not None and self._process.poll() is None

    def start(self, *, http=False):
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            scheme = "http" if http else "socks5"
            self.local_url = f"{scheme}://127.0.0.1:{port}"
            config = {
                "log": {"loglevel": "none"},
                "api": {"tag": "api", "listen": str(self._socket),
                        "services": ["RoutingService", "HandlerService"]},
                "inbounds": [{"listen": "127.0.0.1", "port": port,
                              "protocol": "http" if http else "socks",
                              "settings": {} if http else {"auth": "noauth", "udp": False}}],
                # 即使路由未命中或还没加载，也只能落到拒绝出口。
                "outbounds": [{"tag": "block", "protocol": "blackhole"}],
                "routing": {"rules": [{"network": "tcp", "outboundTag": "block"}]},
            }
            self._process = subprocess.Popen(
                [self.binary, "run", "-config", "stdin:"], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            with self._process.stdin as stream:
                stream.write(json.dumps(config).encode())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.running:
                if self._socket.exists():
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            return
                    except OSError:
                        pass
                time.sleep(.025)
        except OSError:
            pass
        self.stop()
        raise RoutingError("接管 Xray 启动失败，请检查 ACCOUNT_MANAGER_XRAY_BIN 和本地端口")

    def _api(self, command, payload=None, *args):
        if not self.running:
            raise RoutingError("接管 Xray 已停止，请结束并重新接管")
        try:
            # 代理配置仅经管道传递。错误输出可能含用户信息，不写入日志。
            subprocess.run(
                [self.binary, "api", command, f"--server=unix://{self._socket}", *args],
                input=json.dumps(payload).encode() if payload is not None else b"",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            raise RoutingError("无法更新接管 Xray，请检查代理配置和核心状态") from None

    def apply(self, default_url: str | None, routes, pool):
        """None 为失效节点，空串表示明确选择直连。调用方串行化切换和关闭。"""
        if not self.running:
            raise RoutingError("接管 Xray 已停止，请结束并重新接管")
        wanted = {}

        def tag_for(url):
            if url not in wanted:
                if url in self._tags:
                    wanted[url] = self._tags[url]
                else:
                    self._serial += 1
                    wanted[url] = f"route-{self._serial}"
            return wanted[url]

        default = "block" if default_url is None else tag_for(default_url)
        routing = routing_table(routes, pool, default, tag_for)
        if routing == self._routing:
            return
        added = [outbound(url, tag) for url, tag in wanted.items() if url not in self._tags]
        if added:
            self._api("ado", {"outbounds": added})
            self._tags.update(wanted)
        try:
            self._api("adrules", {"routing": routing})
        except RoutingError:
            # RPC 超时时服务端可能已执行。无法恢复旧规则则关闭入口，避免走错出口。
            try:
                if self._routing:
                    self._api("adrules", {"routing": self._routing})
            except RoutingError:
                self.stop()
            raise
        self._routing = routing
        unused = self._tags.keys() - wanted.keys()
        if unused:
            try:
                self._api("rmo", None, *(self._tags[url] for url in unused))
            except RoutingError:
                # 旧 tag 已无路由引用，不能在下一次更新时重复使用。
                pass
        self._tags = wanted

    def stop(self):
        proc, self._process = self._process, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self._tmp.cleanup()
        self._tags.clear()
