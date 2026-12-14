"""Resolve certificate pins for subscriptions which explicitly opt out of PKI."""
from __future__ import annotations

import hashlib
import ipaddress
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor

from server.v2ray_subscription import ParsedNode


def _public_address(address: str) -> bool:
    # Some local DNS resolvers map external domains into the benchmark block.
    ip = ipaddress.ip_address(address)
    return not ip.is_multicast and (ip.is_global or ip in ipaddress.ip_network("198.18.0.0/15"))


def _read_pin(node: ParsedNode) -> str:
    """Learn only the leaf hash. Never send proxy credentials on this connection."""
    outbound = node.outbound
    settings = outbound["settings"]
    server = (settings.get("servers") or settings["vnext"])[0]
    tls = outbound["streamSettings"]["tlsSettings"]
    host, port = server["address"], server["port"]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    if tls.get("alpn"):
        context.set_alpn_protocols(tls["alpn"])
    # Connect only to the checked address. Try IPv4 if IPv6 is unavailable.
    deadline = time.monotonic() + 5
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if not _public_address(address[0]):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with socket.socket(family, kind, proto) as sock:
                sock.settimeout(min(remaining, 3))
                sock.connect(address)
                with context.wrap_socket(sock, server_hostname=tls.get("serverName") or host) as peer:
                    return hashlib.sha256(peer.getpeercert(binary_form=True)).hexdigest()
        except OSError:
            continue
    raise OSError("No reachable public TLS address")


def resolve_pins(nodes: list[ParsedNode], cached: dict[str, str]) -> dict[str, str]:
    """Trust on first use. Reuse pins across refreshes, including certificate changes."""
    pending = [n for n in nodes if n.pin_tls and n.node_id not in cached]
    if not pending:
        return cached
    deadline = time.monotonic() + 40

    def resolve(node):
        for attempt in range(4):
            if time.monotonic() >= deadline:
                break
            try:
                return _read_pin(node)
            except (ValueError, OverflowError, TypeError):
                break
            except OSError:
                if attempt < 3:
                    time.sleep(0.2 * (attempt + 1))
        return None

    pins = cached.copy()
    with ThreadPoolExecutor(max_workers=10, thread_name_prefix="subscription-tls") as pool:
        for node, pin in zip(pending, pool.map(resolve, pending)):
            if pin:
                pins[node.node_id] = pin
    return pins
