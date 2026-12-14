"""config.yaml 读写。替代 .env。"""
from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from server.xray_router import validate_routes

REDACTED = "••••"
# 读-改-写 config.yaml 的串行锁：面板保存与后台合并（如从 sub2api 导入代理）
# 可能并发，不加锁会互相覆盖。可重入，调用方可在外层持锁后再调 save_config。
CONFIG_LOCK = threading.RLock()


@dataclass(frozen=True)
class Config:
    panel_password: str = ""
    panel_port: int = 8790
    anymail_api_key: str = ""
    anymail_base_url: str = ""
    anymail_domain: str = ""
    anymail_expires_hours: float = 0.0  # <=0 表示永久（默认）
    register_login_timeout: float = 120.0
    register_auto_login: bool = True
    register_code_regex: str = ""
    register_proxy: str = ""
    saved_proxies: tuple = ()
    xui_enabled: bool = False
    xui_expiry_days: int = 30
    xui_port_min: int = 40000
    xui_port_max: int = 60000
    xui_nodes: tuple = ()
    takeover_enabled: bool = True
    takeover_idle_timeout_min: int = 15
    takeover_routes: tuple = ()
    # Android 模拟器：画面页关闭后多久自动停止（分钟，<=0 表示不自动停止）。
    android_idle_timeout_min: int = 30
    # 外部 SSO / 多因素验证（Duo 等）：需要人确认时最多等多久（秒）。
    external_auth_timeout_s: int = 900
    # 等待外部验证时发提醒的 HTTP 地址与方法（留空不发）。
    external_auth_notify_url: str = ""
    external_auth_notify_method: str = "POST"
    # 开放 API（/api/v1/*）：独立于面板登录，用 API Key 鉴权；默认关闭。
    api_enabled: bool = False
    api_key: str = ""
    # 注册成功（拿到 sessionKey）后自动用它获取 Claude OAuth 令牌；默认关闭。
    oauth_auto_after_register: bool = False
    # sub2api 对接：用于把重新授权得到的 OAuth 令牌写回 sub2api 的账号。
    sub2api_base_url: str = ""
    sub2api_admin_key: str = ""


_NODE_KEYS = ("name", "base_url", "username", "password", "proxy_host")


def _load_node(raw: dict) -> dict:
    d = raw or {}
    return {k: str(d.get(k, "") or "") for k in _NODE_KEYS}


def load_config(path: Path) -> Config:
    # 配置文件被单独 bind mount，保存时原地写入；读者也要等待写入完成，
    # 否则可能把截断窗口里的空内容当成默认配置，导致 API 鉴权偶发失败。
    with CONFIG_LOCK:
        if not Path(path).is_file():
            return Config()
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    panel = raw.get("panel", {}) or {}
    anymail = raw.get("anymail", {}) or {}
    reg = raw.get("register", {}) or {}
    xui = raw.get("xui", {}) or {}
    pr = xui.get("port_range") or [40000, 60000]
    nodes = tuple(_load_node(n) for n in (xui.get("nodes") or []))
    tk = raw.get("takeover", {}) or {}
    ad = raw.get("android", {}) or {}
    ea = raw.get("external_auth", {}) or {}
    api = raw.get("api", {}) or {}
    oa = raw.get("oauth", {}) or {}
    s2 = raw.get("sub2api", {}) or {}
    return Config(
        panel_password=str(panel.get("password", "") or ""),
        panel_port=int(panel.get("port", 8790)),
        anymail_api_key=str(anymail.get("api_key", "") or ""),
        anymail_base_url=str(anymail.get("base_url", "") or ""),
        anymail_domain=str(anymail.get("domain", "") or ""),
        anymail_expires_hours=float(anymail.get("expires_hours", 0.0)),
        register_login_timeout=float(reg.get("login_timeout", 120.0)),
        register_auto_login=bool(reg.get("auto_login", True)),
        register_code_regex=str(reg.get("code_regex", "") or ""),
        register_proxy=str(reg.get("proxy", "") or ""),
        saved_proxies=tuple(reg.get("proxies") or []),
        xui_enabled=bool(xui.get("enabled", False)),
        xui_expiry_days=int(xui.get("expiry_days", 30)),
        xui_port_min=int(pr[0]),
        xui_port_max=int(pr[1]),
        xui_nodes=nodes,
        takeover_enabled=bool(tk.get("enabled", True)),
        takeover_routes=validate_routes(tk.get("routes", [])),
        takeover_idle_timeout_min=int(tk.get("idle_timeout_min", 15)),
        android_idle_timeout_min=int(ad.get("idle_timeout_min", 30)),
        external_auth_timeout_s=int(ea.get("timeout_s", 900)),
        external_auth_notify_url=str(ea.get("notify_url", "") or ""),
        external_auth_notify_method=str(ea.get("notify_method", "POST") or "POST"),
        api_enabled=bool(api.get("enabled", False)),
        api_key=str(api.get("key", "") or ""),
        oauth_auto_after_register=bool(oa.get("auto_after_register", False)),
        sub2api_base_url=str(s2.get("base_url", "") or ""),
        sub2api_admin_key=str(s2.get("admin_key", "") or ""),
    )


_FIELD_MAP = {
    "panel_password": ("panel", "password"),
    "panel_port": ("panel", "port"),
    "anymail_api_key": ("anymail", "api_key"),
    "anymail_base_url": ("anymail", "base_url"),
    "anymail_domain": ("anymail", "domain"),
    "anymail_expires_hours": ("anymail", "expires_hours"),
    "register_login_timeout": ("register", "login_timeout"),
    "register_auto_login": ("register", "auto_login"),
    "register_code_regex": ("register", "code_regex"),
    "register_proxy": ("register", "proxy"),
    "takeover_enabled": ("takeover", "enabled"),
    "takeover_idle_timeout_min": ("takeover", "idle_timeout_min"),
    "android_idle_timeout_min": ("android", "idle_timeout_min"),
    "external_auth_timeout_s": ("external_auth", "timeout_s"),
    "external_auth_notify_url": ("external_auth", "notify_url"),
    "external_auth_notify_method": ("external_auth", "notify_method"),
    "api_enabled": ("api", "enabled"),
    "api_key": ("api", "key"),
    "oauth_auto_after_register": ("oauth", "auto_after_register"),
    "sub2api_base_url": ("sub2api", "base_url"),
    "sub2api_admin_key": ("sub2api", "admin_key"),
}


def save_config(path: Path, updates: dict, *, before_write=None) -> Config:
    with CONFIG_LOCK:
        return _save_config(path, updates, before_write)


def _save_config(path: Path, updates: dict, before_write=None) -> Config:
    original = cfg = load_config(path)
    # 密码/密钥留空 = 不修改
    clean = dict(updates)
    for secret in ("panel_password", "anymail_api_key", "api_key", "sub2api_admin_key"):
        if secret in clean and clean[secret] in ("", REDACTED, None):
            clean.pop(secret)
    # xui 标量：不在 _FIELD_MAP，手动并入
    xui_scalar = {}
    for k in ("xui_enabled", "xui_expiry_days", "xui_port_min", "xui_port_max"):
        if k in clean:
            xui_scalar[k] = clean.pop(k)
    incoming_proxies = clean.pop("saved_proxies", None)
    if "saved_proxies" in updates:
        cfg = replace(cfg, saved_proxies=validate_saved_proxies(incoming_proxies))
    if "takeover_routes" in clean:
        routes = validate_routes(clean.pop("takeover_routes"), cfg.saved_proxies)
        cfg = replace(cfg, takeover_routes=routes)
    if "saved_proxies" in updates:
        keep = {item["id"] for item in cfg.saved_proxies}
        if any(r.get("proxy_id") and r["proxy_id"] not in keep for r in cfg.takeover_routes):
            raise ValueError("代理仍被接管路由引用，请先修改路由规则")
    incoming_nodes = clean.pop("xui_nodes", None)
    cfg = replace(cfg, **{k: v for k, v in clean.items() if k in _FIELD_MAP})
    cfg = replace(cfg, **xui_scalar)
    if incoming_nodes is not None:
        old_by_base = {n["base_url"]: n for n in cfg.xui_nodes}
        merged = []
        for raw_node in incoming_nodes:
            node = _load_node(raw_node)
            if node["password"] in ("", REDACTED):
                node["password"] = old_by_base.get(node["base_url"], {}).get("password", "")
            merged.append(node)
        cfg = replace(cfg, xui_nodes=tuple(merged))
    out: dict = {"panel": {}, "anymail": {}, "register": {}, "xui": {}, "takeover": {},
                 "android": {}, "api": {}, "oauth": {}, "sub2api": {},
                 "external_auth": {}}
    for field, (section, key) in _FIELD_MAP.items():
        out[section][key] = getattr(cfg, field)
    out["takeover"]["routes"] = list(cfg.takeover_routes)
    out["register"]["proxies"] = [dict(p) for p in cfg.saved_proxies]
    out["xui"] = {
        "enabled": cfg.xui_enabled,
        "expiry_days": cfg.xui_expiry_days,
        "port_range": [cfg.xui_port_min, cfg.xui_port_max],
        "nodes": [dict(n) for n in cfg.xui_nodes],
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(out, allow_unicode=True, sort_keys=False)
    if before_write:
        before_write(cfg)
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError:
        if before_write:
            before_write(original)
        raise
    return cfg


def to_dict(cfg: Config) -> dict:
    d = {f: getattr(cfg, f) for f in _FIELD_MAP}
    # sub2api 管理员 Key 只回显占位符；保存时占位符 = 不修改
    d["sub2api_admin_key"] = REDACTED if cfg.sub2api_admin_key else ""
    d["takeover_routes"] = list(cfg.takeover_routes)
    d["saved_proxies"] = [dict(p) for p in cfg.saved_proxies]
    d["xui_enabled"] = cfg.xui_enabled
    d["xui_expiry_days"] = cfg.xui_expiry_days
    d["xui_port_min"] = cfg.xui_port_min
    d["xui_port_max"] = cfg.xui_port_max
    d["xui_nodes"] = [dict(n) for n in cfg.xui_nodes]
    return d


# 代理条目来源：手动添加的条目不带 source；从 sub2api 或订阅导入的条目记录来源，
# 之后刷新时据此更新地址，并与手动条目区分展示。
PROXY_SOURCE_SUB2API = "sub2api"
PROXY_SOURCE_SUBSCRIPTION = "subscription"
_PROXY_LABEL_MAX = 120


def _proxy_source(entry: dict) -> dict:
    source = entry.get("source")
    if source in (None, "", "manual"):
        return {}
    if source == PROXY_SOURCE_SUBSCRIPTION:
        subscription_id = entry.get("subscription_id")
        node_id = entry.get("subscription_node_id")
        if not isinstance(subscription_id, str) or not subscription_id.strip():
            raise ValueError("订阅代理缺少订阅 ID")
        if not isinstance(node_id, str) or not node_id.strip():
            raise ValueError("订阅代理缺少节点 ID")
        out = {
            "source": source,
            "subscription_id": subscription_id.strip(),
            "subscription_node_id": node_id.strip(),
            "active": bool(entry.get("active", True)),
        }
        location = entry.get("location")
        if isinstance(location, str) and location.strip():
            out["location"] = location.strip()[:_PROXY_LABEL_MAX]
        return out
    if source != PROXY_SOURCE_SUB2API:
        raise ValueError("代理来源无效")
    source_id = entry.get("source_id")
    base = entry.get("source_base_url")
    if type(source_id) is not int or source_id <= 0:
        raise ValueError("sub2api 代理 ID 无效")
    if not isinstance(base, str) or not base.strip():
        raise ValueError("sub2api 代理缺少来源地址")
    out = {"source": source, "source_id": source_id, "source_base_url": base.strip()}
    location = entry.get("location")
    if isinstance(location, str) and location.strip():
        out["location"] = location.strip()[:_PROXY_LABEL_MAX]
    return out


def validate_saved_proxies(raw) -> tuple:
    from account_manager.browser import validate_proxy

    if not isinstance(raw, list):
        raise ValueError("代理池必须为列表")
    entries = []
    ids = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("代理条目格式错误")
        if any(not isinstance(entry.get(k), str) or not entry[k].strip()
               for k in ("id", "name", "url")):
            raise ValueError("代理 ID、名称和地址不能为空")
        proxy = {k: entry[k].strip() for k in ("id", "name", "url")}
        if proxy["id"] in ids:
            raise ValueError("代理 ID 不能重复")
        try:
            validate_proxy(proxy["url"])
        except ValueError:
            raise ValueError("代理地址无效，请使用带端口的 HTTP(S) 或 SOCKS 代理地址") from None
        proxy.update(_proxy_source(entry))
        ids.add(proxy["id"])
        entries.append(proxy)
    return tuple(entries)
