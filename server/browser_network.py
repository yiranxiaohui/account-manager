"""对接浏览器、账号绑定和代理池。仅在接管期间运行独立的 Xray。"""
from __future__ import annotations

from account_manager import proxy_probe
from server.config_store import CONFIG_LOCK
from server.xray_router import RoutingError, XrayRouter, outbound


class BrowserNetwork:
    def __init__(self, config):
        self.config = config
        self.router = None
        self.owner = None
        self.proxy_id = ""
        self.proxy = ""
        self.blocked = False

    def start(self, email, kind, proxy_id, proxy):
        with CONFIG_LOCK:
            self.owner = (email.strip().lower(), kind)
            self.proxy_id, self.proxy = proxy_id, proxy
            self.router = XrayRouter()
            try:
                self.router.start()
                self.refresh()
                return self.router.local_url
            except Exception:
                self.stop()
                raise

    def stop(self):
        with CONFIG_LOCK:
            if self.router:
                self.router.stop()
            self.router = self.owner = None
            self.proxy_id = self.proxy = ""
            self.blocked = False

    def set_owner(self, email, kind):
        with CONFIG_LOCK:
            if self.router:
                self.owner = (email.strip().lower(), kind)

    def bound_url(self):
        with CONFIG_LOCK:
            return self.proxy

    def status(self):
        with CONFIG_LOCK:
            return {"proxy_id": self.proxy_id, "running": bool(self.router and self.router.running),
                    "blocked": self.blocked, "direct": not self.proxy_id and not self.proxy}

    def refresh(self, cfg=None):
        """代理池和规则更新时重新解析 ID，包括暂时停用的订阅节点。"""
        with CONFIG_LOCK:
            if not self.router:
                return
            cfg = cfg or self.config()
            pool = {p["id"]: p for p in cfg.saved_proxies}
            url = self.proxy
            if self.proxy_id:
                entry = pool.get(self.proxy_id)
                url = (entry.get("url") or None) if entry and entry.get("active", True) else None
            self.router.apply(url, cfg.takeover_routes, pool)
            self.blocked = url is None
            if url is not None:
                self.proxy = url

    def update_binding(self, refs, proxy_id, url, write):
        """只对当前邮箱及类型切换。探测不占配置锁，提交前再检查并发修改。"""
        with CONFIG_LOCK:
            if self.owner not in refs or (proxy_id, url) == (self.proxy_id, self.proxy):
                return write()
            before = self.router, self.owner, self.proxy_id, self.proxy
        outbound(url, "check")
        if url and not proxy_probe.probe_proxy(url, timeout=3)["ok"]:
            raise RoutingError("新代理连通性测试失败，未修改账号绑定")
        with CONFIG_LOCK:
            if before != (self.router, self.owner, self.proxy_id, self.proxy):
                raise RoutingError("接管或账号绑定已变更，请刷新后重试")
            if proxy_id and not any(p["id"] == proxy_id and p["url"] == url and p.get("active", True)
                                    for p in self.config().saved_proxies):
                raise RoutingError("所选代理已更改或停用，请刷新后重试")
            self.proxy_id, self.proxy = proxy_id, url
            try:
                self.refresh()
                return write()
            except Exception:
                self.proxy_id, self.proxy = before[2:]
                try:
                    self.refresh()
                except RoutingError:
                    self.router.stop()
                raise
