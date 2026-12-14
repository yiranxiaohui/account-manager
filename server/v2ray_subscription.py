"""Parse common V2Ray and Clash subscription formats into Xray outbounds.

The subscription manager deliberately keeps the parser independent from the
Xray process manager.  A parsed node is an Xray outbound plus a stable
fingerprint.  This makes it possible to refresh a subscription without
changing the local SOCKS port for a node that is still present.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

import yaml


class SubscriptionParseError(ValueError):
    """The response is not a supported subscription document."""


@dataclass(frozen=True)
class ParsedNode:
    node_id: str
    name: str
    protocol: str
    outbound: dict
    pin_tls: bool = False
    legacy_node_id: str = ""


def _text(value, default="") -> str:
    return str(value if value is not None else default).strip()


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _bool(value, default=False) -> bool:
    if isinstance(value, bool):
        return value
    return _text(value).lower() in {"1", "true", "yes", "on"} if value is not None else default


def _decode_base64(value: str) -> bytes:
    compact = re.sub(r"\s+", "", value)
    compact += "=" * (-len(compact) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            return decoder(compact.encode("ascii"))
        except (ValueError, UnicodeError, base64.binascii.Error):
            continue
    raise SubscriptionParseError("订阅内容不是有效的 Base64")


def _query(query: str) -> dict[str, str]:
    return {key: values[-1] for key, values in parse_qs(query, keep_blank_values=True).items() if values}


def _address(host: str, port: int) -> tuple[str, int]:
    host = _text(host)
    port = _int(port)
    if not host or port is None or not 1 <= port <= 65535:
        raise SubscriptionParseError("节点缺少有效的服务器地址或端口")
    return host, port


def _server(value: dict) -> tuple[str, int]:
    host = value.get("server", value.get("address", value.get("add")))
    port = value.get("port")
    return _address(host, port)


def _tls_stream(query: dict[str, str], *, network: str, source: dict | None = None) -> dict:
    source = source or {}
    stream: dict = {"network": network}
    raw_security = query.get("security", source.get("security", ""))
    security = _text(raw_security).lower()
    if not security and _bool(source.get("tls"), False):
        security = "tls"
    if (raw_security is True or security in {"1", "true", "yes", "on"}) and not security == "tls":
        security = "tls"
    if _bool(query.get("tls"), False) and not security:
        security = "tls"
    if security in {"tls", "xtls"}:
        tls: dict = {}
        server_name = _text(query.get("sni", query.get("serverName", source.get("sni", source.get("servername", "")))))
        if server_name:
            tls["serverName"] = server_name
        fingerprint = _text(query.get("fp", query.get("fingerprint", source.get("client-fingerprint", ""))))
        if fingerprint:
            tls["fingerprint"] = fingerprint
        alpn = query.get("alpn") or source.get("alpn")
        if alpn:
            tls["alpn"] = [x for x in (_text(alpn).split(",") if isinstance(alpn, str) else alpn) if x]
        if _bool(query.get("allowInsecure", source.get("skip-cert-verify")), False):
            tls["allowInsecure"] = True
        stream["security"] = "tls"
        stream["tlsSettings"] = tls
    elif security == "reality" or source.get("reality-opts"):
        opts = source.get("reality-opts") or {}
        reality: dict = {}
        server_name = _text(query.get("sni", query.get("serverName", source.get("servername", ""))))
        public_key = _text(query.get("pbk", query.get("publicKey", opts.get("public-key", ""))))
        short_id = _text(query.get("sid", query.get("shortId", opts.get("short-id", ""))))
        spider_x = _text(query.get("spx", query.get("spiderX", opts.get("spider-x", ""))))
        fingerprint = _text(query.get("fp", query.get("fingerprint", source.get("client-fingerprint", ""))))
        if server_name:
            reality["serverName"] = server_name
        if public_key:
            reality["publicKey"] = public_key
        if short_id:
            reality["shortId"] = short_id
        if spider_x:
            reality["spiderX"] = spider_x
        if fingerprint:
            reality["fingerprint"] = fingerprint
        stream["security"] = "reality"
        stream["realitySettings"] = reality
    return stream


def _network_stream(source: dict, query: dict[str, str], *, default="tcp") -> dict:
    network = _text(query.get("type", query.get("network", source.get("network", default)))).lower()
    if network in {"ws", "websocket"}:
        network = "ws"
    if network not in {"tcp", "ws", "grpc", "http", "httpupgrade", "quic"}:
        raise SubscriptionParseError(f"暂不支持网络类型 {network!r}")
    stream = _tls_stream(query, network=network, source=source)
    if network == "ws":
        opts = source.get("ws-opts") or source.get("ws_opts") or {}
        path = _text(query.get("path", opts.get("path", source.get("path", "/")))) or "/"
        headers = opts.get("headers") or {}
        host = _text(query.get("host", headers.get("Host", source.get("host", ""))))
        ws = {"path": path}
        if host:
            ws["headers"] = {"Host": host}
        stream["wsSettings"] = ws
    elif network == "grpc":
        opts = source.get("grpc-opts") or source.get("grpc_opts") or {}
        service_name = _text(query.get("serviceName", opts.get("grpc-service-name", source.get("serviceName", ""))))
        grpc = {"serviceName": service_name}
        if _bool(query.get("mode", opts.get("mode")), False):
            grpc["multiMode"] = True
        stream["grpcSettings"] = grpc
    elif network == "http":
        opts = source.get("http-opts") or source.get("http_opts") or {}
        path = opts.get("path", source.get("path", ["/"]))
        if isinstance(path, str):
            path = [path]
        stream["httpSettings"] = {"path": path or ["/"], "host": opts.get("headers", {}).get("Host", [])}
    elif network == "httpupgrade":
        path = _text(query.get("path", source.get("path", "/"))) or "/"
        stream["httpupgradeSettings"] = {"path": path, "host": _text(query.get("host", source.get("host", "")))}
    elif network == "quic":
        stream["quicSettings"] = {
            "security": _text(query.get("quicSecurity", source.get("quic-opts", {}).get("security", "none"))),
            "key": _text(query.get("key", source.get("quic-opts", {}).get("key", ""))),
            "header": {"type": _text(query.get("headerType", source.get("quic-opts", {}).get("header", "none")))},
        }
    return stream


def _outbound_from_vmess(value: dict, name: str) -> tuple[str, dict]:
    name = _text(value.get("ps"), name) or name
    host, port = _address(value.get("add"), value.get("port"))
    user_id = _text(value.get("id"))
    if not user_id:
        raise SubscriptionParseError("VMess 节点缺少 id")
    user = {
        "id": user_id,
        "alterId": _int(value.get("aid"), 0) or 0,
        "security": _text(value.get("scy", "auto")) or "auto",
    }
    if value.get("flow"):
        user["flow"] = _text(value["flow"])
    query = {
        "network": _text(value.get("net", "tcp")),
        "security": _text(value.get("tls", "")),
        "sni": _text(value.get("sni", "")),
        "fp": _text(value.get("fp", "")),
        "path": _text(value.get("path", "/")),
        "host": _text(value.get("host", "")),
    }
    outbound = {
        "protocol": "vmess",
        "settings": {"vnext": [{"address": host, "port": port, "users": [user]}]},
        "streamSettings": _network_stream(value, query),
    }
    return "vmess", outbound


def _outbound_from_vless(parts, name: str, source: dict | None = None) -> tuple[str, dict]:
    source = source or {}
    host, port = _address(parts.hostname, parts.port)
    user_id = unquote(parts.username or "")
    if not user_id:
        raise SubscriptionParseError("VLESS 节点缺少 UUID")
    query = _query(parts.query)
    user = {"id": user_id, "encryption": _text(query.get("encryption", "none")) or "none"}
    if query.get("flow"):
        user["flow"] = query["flow"]
    return "vless", {
        "protocol": "vless",
        "settings": {"vnext": [{"address": host, "port": port, "users": [user]}]},
        "streamSettings": _network_stream(source, query),
    }


def _outbound_from_trojan(parts, name: str, source: dict | None = None) -> tuple[str, dict]:
    source = source or {}
    host, port = _address(parts.hostname, parts.port)
    password = unquote(parts.username or parts.path.lstrip("/"))
    if not password:
        raise SubscriptionParseError("Trojan 节点缺少密码")
    query = _query(parts.query)
    # Trojan implies TLS. Select it before parsing SNI, ALPN and certificate policy.
    if not query.get("security") and not source.get("security") and not source.get("reality-opts"):
        query["security"] = "tls"
    stream = _network_stream(source, query)
    if not stream.get("security"):
        stream.update(_tls_stream({**query, "security": "tls"}, network=stream["network"], source=source))
    return "trojan", {
        "protocol": "trojan",
        "settings": {"servers": [{"address": host, "port": port, "password": password}]},
        "streamSettings": stream,
    }


def _outbound_from_ss(parts, name: str) -> tuple[str, dict]:
    payload = parts.netloc or parts.path.lstrip("/")
    userinfo, hostport = payload.rsplit("@", 1) if "@" in payload else (payload, "")
    try:
        decoded = _decode_base64(userinfo).decode("utf-8") if ":" not in userinfo else userinfo
    except (SubscriptionParseError, UnicodeDecodeError):
        decoded = userinfo
    if not hostport and "@" in decoded:
        decoded, hostport = decoded.rsplit("@", 1)
    if not hostport and decoded.count(":") >= 2:
        method, password, hostport = decoded.split(":", 2)
        decoded = f"{method}:{password}"
    if ":" not in decoded:
        raise SubscriptionParseError("Shadowsocks 节点缺少方法或密码")
    method, password = decoded.split(":", 1)
    if not hostport:
        raise SubscriptionParseError("Shadowsocks 节点缺少服务器地址")
    host, port_text = hostport.rsplit(":", 1)
    host, port = _address(host.strip("[]"), port_text)
    return "shadowsocks", {
        "protocol": "shadowsocks",
        "settings": {"servers": [{"address": host, "port": port, "method": method, "password": password}]},
    }


def _outbound_from_simple(parts, protocol: str) -> tuple[str, dict]:
    host, port = _address(parts.hostname, parts.port)
    username = unquote(parts.username or "")
    password = unquote(parts.password or "")
    server = {"address": host, "port": port}
    if username or password:
        server["users"] = [{"user": username, "pass": password}]
    return protocol, {"protocol": protocol, "settings": {"servers": [server]}}


def _parse_uri(uri: str, default_name: str) -> tuple[str, dict, str]:
    try:
        parts = urlsplit(uri)
    except ValueError as exc:
        raise SubscriptionParseError("节点 URI 无效") from exc
    scheme = parts.scheme.lower()
    fragment_name = unquote(parts.fragment).strip()
    name = fragment_name or default_name
    if scheme == "vmess":
        raw = _decode_base64(parts.netloc or parts.path).decode("utf-8")
        value = json.loads(raw)
        protocol, outbound = _outbound_from_vmess(value, name)
        return protocol, outbound, _text(value.get("ps"), name) or name
    if scheme == "vless":
        protocol, outbound = _outbound_from_vless(parts, name)
        return protocol, outbound, name
    if scheme == "trojan":
        protocol, outbound = _outbound_from_trojan(parts, name)
        return protocol, outbound, name
    if scheme == "ss":
        protocol, outbound = _outbound_from_ss(parts, name)
        return protocol, outbound, name
    if scheme in {"socks5", "socks", "http", "https"}:
        protocol = "socks" if scheme in {"socks5", "socks"} else "http"
        protocol, outbound = _outbound_from_simple(parts, protocol)
        return protocol, outbound, name
    raise SubscriptionParseError(f"暂不支持节点协议 {scheme!r}")


def _from_clash(item: dict, default_name: str) -> tuple[str, dict, str]:
    kind = _text(item.get("type")).lower()
    name = _text(item.get("name"), default_name) or default_name
    if kind == "vmess":
        protocol, outbound = _outbound_from_vmess({
            "add": item.get("server"), "port": item.get("port"), "id": item.get("uuid"),
            "aid": item.get("alter-id", item.get("alterId", 0)), "scy": item.get("cipher", "auto"),
            "net": item.get("network", "tcp"), "tls": "tls" if item.get("tls") else "",
            "sni": item.get("servername", item.get("sni", "")), "fp": item.get("client-fingerprint", ""),
            "path": (item.get("ws-opts") or {}).get("path", item.get("path", "/")),
            "host": ((item.get("ws-opts") or {}).get("headers") or {}).get("Host", item.get("host", "")),
            **item,
        }, name)
        return protocol, outbound, name
    if kind == "vless":
        host, port = _server(item)
        query = {
            "type": item.get("network", "tcp"), "security": item.get("tls", ""),
            "sni": item.get("servername", item.get("sni", "")),
            "fp": item.get("client-fingerprint", ""), "flow": item.get("flow", ""),
        }
        host_text = f"[{host}]" if ":" in host else host
        fake = urlsplit(f"vless://{quote(_text(item.get('uuid')))}@{host_text}:{port}?{urlencode(query)}")
        protocol, outbound = _outbound_from_vless(fake, name, item)
        return protocol, outbound, name
    if kind == "trojan":
        host, port = _server(item)
        host_text = f"[{host}]" if ":" in host else host
        fake = urlsplit(f"trojan://{quote(_text(item.get('password')), safe='')}@{host_text}:{port}")
        protocol, outbound = _outbound_from_trojan(fake, name, item)
        return protocol, outbound, name
    if kind in {"ss", "shadowsocks"}:
        host, port = _server(item)
        protocol = "shadowsocks"
        outbound = {"protocol": protocol, "settings": {"servers": [{
            "address": host, "port": port, "method": _text(item.get("cipher")),
            "password": _text(item.get("password")),
        }]}}
        if not outbound["settings"]["servers"][0]["method"] or not outbound["settings"]["servers"][0]["password"]:
            raise SubscriptionParseError("Shadowsocks 节点缺少加密方法或密码")
        return protocol, outbound, name
    if kind in {"socks5", "socks", "http"}:
        host, port = _server(item)
        protocol = "socks" if kind in {"socks5", "socks"} else "http"
        server = {"address": host, "port": port}
        username, password = _text(item.get("username")), _text(item.get("password"))
        if username or password:
            server["users"] = [{"user": username, "pass": password}]
        return protocol, {"protocol": protocol, "settings": {"servers": [server]}}, name
    raise SubscriptionParseError(f"暂不支持 Clash 节点协议 {kind!r}")


def _node_id(outbound: dict) -> str:
    raw = json.dumps(outbound, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _node(protocol: str, outbound: dict, name: str) -> ParsedNode:
    # Keep the subscription identity independent of the observed certificate.
    # Xray no longer accepts allowInsecure, even for a single outbound.
    node_id = _node_id(outbound)
    stream = outbound.get("streamSettings", {})
    tls = stream.get("tlsSettings", {})
    pin_tls = tls.pop("allowInsecure", False)
    legacy_id = ""
    if protocol == "trojan" and stream.get("security") == "tls" and (tls or pin_tls):
        # Through 0.3.16 implicit TLS was emitted with empty settings.
        legacy_id = _node_id({**outbound, "streamSettings": {**stream, "tlsSettings": {}}})
    return ParsedNode(node_id, name[:120], protocol, outbound, pin_tls, legacy_id)


def parse_subscription(text: str) -> list[ParsedNode]:
    """Parse a Clash YAML/JSON document or a URI/Base64 line subscription."""
    if not isinstance(text, str) or not text.strip():
        raise SubscriptionParseError("订阅内容为空")
    text = text.lstrip("\ufeff").strip()
    parsed: list[ParsedNode] = []

    def parse_structured(value):
        if not isinstance(value, dict):
            return False
        entries = value.get("proxies")
        if not isinstance(entries, list):
            entries = value.get("outbounds") if isinstance(value.get("outbounds"), list) else None
        if entries is None:
            return False
        for index, item in enumerate(entries, 1):
            if not isinstance(item, dict):
                continue
            try:
                protocol, outbound, name = _from_clash(item, f"节点 {index}")
                parsed.append(_node(protocol, outbound, name))
            except (SubscriptionParseError, TypeError, KeyError, json.JSONDecodeError):
                continue
        return True

    for loader in (json.loads, yaml.safe_load):
        try:
            if parse_structured(loader(text)):
                break
        except (ValueError, yaml.YAMLError, UnicodeError):
            pass
    if parsed:
        return _deduplicate(parsed)

    candidates = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if len(candidates) == 1 and not re.match(r"^[a-z][a-z0-9+.-]*://", candidates[0], re.I):
        try:
            decoded = _decode_base64(candidates[0]).decode("utf-8")
        except (SubscriptionParseError, UnicodeDecodeError):
            decoded = ""
        if decoded and decoded != text:
            candidates = [line.strip() for line in decoded.splitlines() if line.strip()]
    for index, uri in enumerate(candidates, 1):
        if not re.match(r"^[a-z][a-z0-9+.-]*://", uri, re.I):
            continue
        try:
            protocol, outbound, name = _parse_uri(uri, f"节点 {index}")
            parsed.append(_node(protocol, outbound, name))
        except (SubscriptionParseError, TypeError, ValueError, json.JSONDecodeError):
            continue
    if not parsed:
        raise SubscriptionParseError("未找到支持的 VMess、VLESS、Trojan、SS 或 Clash 节点")
    return _deduplicate(parsed)


def _deduplicate(nodes: list[ParsedNode]) -> list[ParsedNode]:
    seen: set[str] = set()
    result: list[ParsedNode] = []
    for node in nodes:
        if node.node_id in seen:
            continue
        seen.add(node.node_id)
        result.append(node)
    return result
