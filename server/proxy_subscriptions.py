"""Subscription lifecycle and the local Xray SOCKS bridge."""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from account_manager import __version__
from account_manager.console import log
from server.config_store import CONFIG_LOCK, PROXY_SOURCE_SUBSCRIPTION, load_config, save_config
from server.subscription_tls import resolve_pins
from server.v2ray_subscription import ParsedNode, SubscriptionParseError, parse_subscription


STATE_FILENAME = "proxy-subscriptions.json"
XRAY_CONFIG_FILENAME = "proxy-subscriptions-xray.json"
PORT_MIN = 20_000
PORT_MAX = 39_999
REFRESH_MIN = 5
REFRESH_MAX = 7 * 24 * 60


class ProxySubscriptionError(ValueError):
    """A subscription cannot be created, refreshed, or deleted."""


def _now_iso(now_fn) -> str:
    return str(now_fn())


def _safe_interval(value) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = 360
    return max(REFRESH_MIN, min(REFRESH_MAX, value))


def _safe_name(value) -> str:
    value = str(value or "").strip()
    if not value:
        raise ProxySubscriptionError("订阅名称不能为空")
    return value[:120]


def _safe_url(value) -> str:
    value = str(value or "").strip()
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ProxySubscriptionError("订阅地址无效") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProxySubscriptionError("订阅地址必须是 HTTP 或 HTTPS URL")
    return value


def _new_subscription(name: str, url: str, interval: int, now: str) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "name": _safe_name(name),
        "url": _safe_url(url),
        "enabled": True,
        "refresh_interval_min": _safe_interval(interval),
        "created_at": now,
        "updated_at": now,
        "last_refresh_at": "",
        "last_refresh_unix": 0.0,
        "last_error": "",
        "nodes": [],
    }


class ProxySubscriptionManager:
    """Own subscriptions, Xray's local SOCKS ports, and proxy-pool entries."""

    def __init__(
        self,
        data_dir: Path,
        config_path: Path,
        *,
        now_fn,
        usage_fn=None,
        reconcile_fn=None,
        xray_bin: str | None = None,
        fetch_fn=None,
    ):
        self.data_dir = Path(data_dir)
        self.config_path = Path(config_path)
        self.now_fn = now_fn
        self.usage_fn = usage_fn or (lambda: {})
        self.reconcile_fn = reconcile_fn or (lambda: {})
        self.xray_bin = xray_bin or os.environ.get("ACCOUNT_MANAGER_XRAY_BIN", "/usr/local/bin/xray")
        self.fetch_fn = fetch_fn or self._fetch
        self.state_path = self.data_dir / STATE_FILENAME
        self.xray_config_path = self.data_dir / "xray" / XRAY_CONFIG_FILENAME
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._subscriptions = self._load()

    def _load(self) -> list[dict]:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        values = raw.get("subscriptions") if isinstance(raw, dict) else raw
        if not isinstance(values, list):
            return []
        result = []
        for value in values:
            if not isinstance(value, dict):
                continue
            try:
                item = {
                    "id": str(value["id"]),
                    "name": _safe_name(value.get("name")),
                    "url": _safe_url(value.get("url")),
                    "enabled": bool(value.get("enabled", True)),
                    "refresh_interval_min": _safe_interval(value.get("refresh_interval_min", 360)),
                    "created_at": str(value.get("created_at", "")),
                    "updated_at": str(value.get("updated_at", "")),
                    "last_refresh_at": str(value.get("last_refresh_at", "")),
                    "last_refresh_unix": float(value.get("last_refresh_unix", 0) or 0),
                    "last_error": str(value.get("last_error", "") or ""),
                    "nodes": [],
                }
                for node in value.get("nodes", []) or []:
                    if not isinstance(node, dict) or not node.get("node_id") or not isinstance(node.get("outbound"), dict):
                        continue
                    # Old cached outbounds must not prevent the whole core from starting.
                    tls = node["outbound"].get("streamSettings", {}).get("tlsSettings", {})
                    tls.pop("allowInsecure", None)
                    item["nodes"].append({
                        "node_id": str(node["node_id"]),
                        "name": str(node.get("name", "节点"))[:120],
                        "protocol": str(node.get("protocol", "")),
                        "outbound": node["outbound"],
                        "local_port": int(node.get("local_port", 0) or 0),
                        "proxy_id": str(node.get("proxy_id", "") or ""),
                        "active": bool(node.get("active", True)),
                    })
                result.append(item)
            except (KeyError, TypeError, ValueError, ProxySubscriptionError):
                continue
        return result

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "subscriptions": self._subscriptions}
        temporary = self.state_path.with_name(f".{self.state_path.name}.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, self.state_path)

    def start(self) -> None:
        """Start the periodic refresher and restore local ports after boot."""
        with self._lock:
            self._stop_event.clear()
            self._sync_proxy_entries()
            self._restart_xray(quiet=True)
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._refresh_loop, name="proxy-subscriptions", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2)
        self._thread = None
        with self._lock:
            self._stop_xray()

    def list(self) -> list[dict]:
        with self._lock:
            return [self._public(item) for item in self._subscriptions]

    def get(self, subscription_id: str) -> dict:
        with self._lock:
            return self._public(self._find(subscription_id))

    def create(self, name: str, url: str, *, interval: int = 360, enabled: bool = True) -> dict:
        now = _now_iso(self.now_fn)
        item = _new_subscription(name, url, interval, now)
        item["enabled"] = bool(enabled)
        with self._lock:
            self._subscriptions.append(item)
            self._save()
        try:
            self.refresh(item["id"])
        except ProxySubscriptionError as exc:
            with self._lock:
                item["last_error"] = str(exc)
                item["updated_at"] = _now_iso(self.now_fn)
                self._save()
        return self.get(item["id"])

    def update(self, subscription_id: str, body: dict) -> dict:
        with self._lock:
            item = self._find(subscription_id)
            old_url = item["url"]
            if "name" in body:
                item["name"] = _safe_name(body["name"])
            if "url" in body:
                item["url"] = _safe_url(body["url"])
            if "refresh_interval_min" in body:
                item["refresh_interval_min"] = _safe_interval(body["refresh_interval_min"])
            if "enabled" in body:
                item["enabled"] = bool(body["enabled"])
            item["updated_at"] = _now_iso(self.now_fn)
            if item["url"] != old_url:
                for node in item["nodes"]:
                    node["active"] = False
            self._save()
        if item["url"] != old_url or item["enabled"]:
            try:
                self.refresh(subscription_id)
            except ProxySubscriptionError as exc:
                with self._lock:
                    item["last_error"] = str(exc)
                    self._save()
        else:
            with self._lock:
                self._apply_runtime_state()
        return self.get(subscription_id)

    def delete(self, subscription_id: str) -> None:
        with self._lock:
            item = self._find(subscription_id)
            ids = {node.get("proxy_id") for node in item["nodes"] if node.get("proxy_id")}
            usage = self.usage_fn() or {}
            used = [pid for pid in ids if usage.get(pid)]
            if used:
                raise ProxySubscriptionError("订阅节点仍被账号使用，请先给这些账号更换代理")
            keep = [entry for entry in load_config(self.config_path).saved_proxies
                    if entry.get("id") not in ids]
            save_config(self.config_path, {"saved_proxies": [dict(entry) for entry in keep]})
            self._subscriptions = [value for value in self._subscriptions if value["id"] != subscription_id]
            self._save()
            self.reconcile_fn()
            self._restart_xray()

    def refresh(self, subscription_id: str) -> dict:
        with self._refresh_lock:
            with self._lock:
                item = self._find(subscription_id)
                url = item["url"]
                enabled = item["enabled"]
                cached = {
                    n["node_id"]: pin for n in item["nodes"]
                    if (pin := n["outbound"].get("streamSettings", {}).get("tlsSettings", {}).get("pinnedPeerCertSha256"))
                }
            if self._stop_event.is_set():
                raise ProxySubscriptionError("订阅管理器正在停止")
            try:
                nodes = parse_subscription(self.fetch_fn(url))
                pins = resolve_pins(nodes, cached) if enabled else cached
            except (SubscriptionParseError, httpx.HTTPError, OSError) as exc:
                message = str(exc) or "订阅读取失败"
                with self._lock:
                    item["last_error"] = message[:500]
                    item["last_refresh_unix"] = time.time()
                    item["updated_at"] = _now_iso(self.now_fn)
                    self._save()
                raise ProxySubscriptionError(message) from exc
            with self._lock:
                if self._stop_event.is_set() or self._find(subscription_id) is not item or (
                    item["url"] != url or item["enabled"] != enabled
                ):
                    raise ProxySubscriptionError("订阅状态已改变，本次刷新已取消")
                missing = self._merge_nodes(item, nodes, pins)
                item["last_refresh_at"] = _now_iso(self.now_fn)
                item["last_refresh_unix"] = time.time()
                item["last_error"] = (
                    f"{missing} 个节点未能获取 TLS 证书，已暂时停用，可刷新重试" if missing and enabled else ""
                )
                item["updated_at"] = item["last_refresh_at"]
                self._save()
                self._apply_runtime_state()
                return self._public(item)

    def _find(self, subscription_id: str) -> dict:
        item = next((value for value in self._subscriptions if value["id"] == subscription_id), None)
        if item is None:
            raise ProxySubscriptionError("订阅不存在")
        return item

    def _public(self, item: dict) -> dict:
        result = {key: value for key, value in item.items() if key != "nodes"}
        result["nodes"] = [
            {
                "node_id": node["node_id"], "name": node["name"], "protocol": node["protocol"],
                "local_port": node["local_port"], "proxy_id": node.get("proxy_id", ""),
                "active": node.get("active", True),
            }
            for node in item["nodes"]
        ]
        return result

    def _merge_nodes(self, item: dict, nodes: list[ParsedNode], pins: dict[str, str]) -> int:
        old = {node["node_id"]: node for node in item["nodes"]}
        present = {node.node_id for node in nodes}
        merged = []
        missing = 0
        for parsed in nodes:
            previous = old.pop(parsed.node_id, None)
            if previous is None and parsed.legacy_node_id and parsed.legacy_node_id not in present:
                previous = old.pop(parsed.legacy_node_id, None)
            previous = previous or {}
            outbound = parsed.outbound
            active = True
            if parsed.pin_tls:
                if pin := pins.get(parsed.node_id):
                    outbound = copy.deepcopy(outbound)
                    outbound["streamSettings"]["tlsSettings"]["pinnedPeerCertSha256"] = pin
                else:
                    active = False
                    missing += 1
            merged.append({
                "node_id": parsed.node_id,
                "name": parsed.name,
                "protocol": parsed.protocol,
                "outbound": outbound,
                "local_port": previous.get("local_port", 0),
                "proxy_id": previous.get("proxy_id") or str(uuid.uuid4()),
                "active": active,
            })
        for previous in old.values():
            merged.append({**previous, "active": False})
        item["nodes"] = merged
        self._assign_ports(item)
        return missing

    def _assign_ports(self, item: dict) -> None:
        used = {int(node.get("local_port", 0)) for value in self._subscriptions for node in value["nodes"]
                if int(node.get("local_port", 0) or 0) > 0}
        for node in item["nodes"]:
            port = int(node.get("local_port", 0) or 0)
            if port and port in used and any(other is not node and other.get("local_port") == port
                                            for other in item["nodes"]):
                port = 0
            if port <= 0:
                seed = int(node["node_id"][:8], 16)
                for offset in range(PORT_MAX - PORT_MIN + 1):
                    candidate = PORT_MIN + ((seed + offset) % (PORT_MAX - PORT_MIN + 1))
                    if candidate not in used and self._port_available(candidate):
                        port = candidate
                        break
                if port <= 0:
                    raise ProxySubscriptionError("没有可分配的本地 SOCKS 端口")
            node["local_port"] = port
            used.add(port)

    @staticmethod
    def _port_available(port: int) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False

    def _subscription_entry(self, item: dict, node: dict) -> dict:
        proxy_id = node.get("proxy_id") or str(uuid.uuid4())
        node["proxy_id"] = proxy_id
        return {
            "id": proxy_id,
            "name": f"{item['name']} · {node['name']}"[:120],
            "url": f"socks5://127.0.0.1:{node['local_port']}",
            "source": PROXY_SOURCE_SUBSCRIPTION,
            "subscription_id": item["id"],
            "subscription_node_id": node["node_id"],
            "active": bool(item["enabled"] and node.get("active", True)),
        }

    def _sync_proxy_entries(self) -> None:
        with CONFIG_LOCK:
            current = [dict(entry) for entry in load_config(self.config_path).saved_proxies]
            by_id = {entry.get("id"): entry for entry in current}
            desired: dict[str, dict] = {}
            for item in self._subscriptions:
                for node in item["nodes"]:
                    entry = self._subscription_entry(item, node)
                    desired[entry["id"]] = entry
                    old = by_id.get(entry["id"])
                    if old is None:
                        current.append(entry)
                    else:
                        old.update(entry)
            usage = self.usage_fn() or {}
            stale_ids = {
                entry.get("id") for entry in current
                if entry.get("source") == PROXY_SOURCE_SUBSCRIPTION
                and entry.get("id") not in desired
            }
            if stale_ids:
                current = [
                    entry for entry in current
                    if entry.get("id") not in stale_ids or usage.get(entry.get("id"))
                ]
            save_config(self.config_path, {"saved_proxies": current})
        self.reconcile_fn()

    def _apply_runtime_state(self) -> None:
        if self._stop_event.is_set():
            return
        self._sync_proxy_entries()
        self._restart_xray()

    def _active_nodes(self) -> list[tuple[dict, dict]]:
        return [
            (item, node)
            for item in self._subscriptions if item["enabled"]
            for node in item["nodes"] if node.get("active", True)
        ]

    def _xray_config(self) -> dict:
        inbounds, outbounds, rules = [], [], []
        for item, node in self._active_nodes():
            tag = f"subscription-{node['proxy_id']}"
            inbounds.append({
                "tag": tag,
                "listen": "127.0.0.1",
                "port": node["local_port"],
                "protocol": "socks",
                "settings": {"auth": "noauth", "udp": False},
                "sniffing": {"enabled": False},
            })
            outbound = copy.deepcopy(node["outbound"])
            outbound["tag"] = tag
            outbounds.append(outbound)
            rules.append({"type": "field", "inboundTag": [tag], "outboundTag": tag})
        return {
            "log": {"loglevel": "warning"},
            "inbounds": inbounds,
            "outbounds": outbounds + [{"tag": "direct", "protocol": "freedom"}],
            "routing": {"domainStrategy": "AsIs", "rules": rules},
        }

    def _restart_xray(self, *, quiet: bool = False) -> None:
        active = self._active_nodes()
        if not active:
            self._stop_xray()
            return
        executable = shutil.which(self.xray_bin) or (self.xray_bin if Path(self.xray_bin).is_file() else None)
        if not executable:
            message = f"找不到 Xray 核心：{self.xray_bin}"
            if quiet:
                log(message)
                return
            raise ProxySubscriptionError(message)
        self.xray_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.xray_config_path.write_text(
            json.dumps(self._xray_config(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            self.xray_config_path.chmod(0o600)
        except OSError:
            pass
        if Path(executable).name == "xray":
            try:
                checked = subprocess.run(
                    [executable, "run", "-test", "-config", str(self.xray_config_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ProxySubscriptionError("Xray 配置检查超时") from exc
            if checked.returncode:
                raise ProxySubscriptionError(f"Xray 配置无效：{checked.stderr.strip()[-500:] or '配置检查失败'}")
        self._stop_xray()
        process = subprocess.Popen(
            [executable, "run", "-config", str(self.xray_config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.15)
        if process.poll() is not None:
            raise ProxySubscriptionError("Xray 启动失败：进程已退出")
        self._process = process

    def _stop_xray(self) -> None:
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)

    def _refresh_loop(self) -> None:
        while not self._stop_event.wait(30):
            with self._lock:
                due = [
                    item["id"] for item in self._subscriptions
                    if item["enabled"] and (
                        not item["last_refresh_unix"]
                        or time.time() - item["last_refresh_unix"] >= item["refresh_interval_min"] * 60
                    )
                ]
            for subscription_id in due:
                try:
                    self.refresh(subscription_id)
                except ProxySubscriptionError as exc:
                    log(f"代理订阅刷新失败：{exc}")

    @staticmethod
    def _fetch(url: str) -> str:
        # Subscription providers can select the document format by User-Agent.
        headers = {"User-Agent": f"AccountManager/{__version__} (Clash compatible)"}
        with httpx.Client(follow_redirects=True, timeout=30, headers=headers) as client:
            response = client.get(url)
            response.raise_for_status()
            if len(response.content) > 10 * 1024 * 1024:
                raise ProxySubscriptionError("订阅内容超过 10 MB")
            return response.text
