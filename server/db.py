"""SQLite 数据访问：runs / accounts。纯数据层，无业务逻辑。"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from server.account_identity import ACCOUNT_TYPES, available_profiles

_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT, domain TEXT, status TEXT,
  started_at TEXT, finished_at TEXT, output_dir TEXT
);
"""
_ACCOUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  email TEXT COLLATE NOCASE NOT NULL, account_type TEXT NOT NULL DEFAULT 'claude'
    CHECK(account_type IN ('claude','chatgpt','google')),
  domain TEXT, created_at TEXT, expires_at TEXT,
  mailbox_id TEXT, last_run_id INTEGER, status TEXT,
  password TEXT, session_key TEXT, proxy TEXT, proxy_id TEXT, display_name TEXT,
  mail_key TEXT, mail_base_url TEXT,
  check_status TEXT, checked_at TEXT, claimed_at TEXT,
  access_token TEXT, refresh_token TEXT, oauth_expires_at TEXT, oauth_scope TEXT,
  org_uuid TEXT, account_uuid TEXT, oauth_at TEXT, org_name TEXT,
  plan TEXT, plan_orgs TEXT, plan_checked_at TEXT,
  usage TEXT, usage_checked_at TEXT, usage_orgs TEXT, usage_org_uuid TEXT,
  browser_provider TEXT,
  UNIQUE(email, account_type)
);
"""

_CLAUDE_FIELDS = (
    "session_key", "check_status", "checked_at", "access_token",
    "refresh_token", "oauth_expires_at", "oauth_scope", "org_uuid", "account_uuid",
    "oauth_at", "org_name", "plan", "plan_orgs", "plan_checked_at", "usage",
    "usage_checked_at", "usage_orgs", "usage_org_uuid", "mailbox_id", "last_run_id",
)


_ACCOUNT_EXTRA_COLS = (
    ("password", "TEXT"),
    ("session_key", "TEXT"),
    ("proxy", "TEXT"),
    # 绑定的代理池条目 id（config.yaml register.proxies[].id）；proxy 是该条目地址的副本
    ("proxy_id", "TEXT"),
    ("display_name", "TEXT"),
    ("mail_key", "TEXT"),
    ("mail_base_url", "TEXT"),
    ("check_status", "TEXT"),
    ("checked_at", "TEXT"),
    ("claimed_at", "TEXT"),
    # Claude OAuth 令牌（sessionKey 自动授权得到）
    ("access_token", "TEXT"),
    ("refresh_token", "TEXT"),
    ("oauth_expires_at", "TEXT"),
    ("oauth_scope", "TEXT"),
    ("org_uuid", "TEXT"),
    ("account_uuid", "TEXT"),
    ("oauth_at", "TEXT"),
    ("org_name", "TEXT"),
    # 套餐（account_manager.plan）：plan 是主套餐标识，plan_orgs 是各组织套餐的 JSON 摘要
    ("plan", "TEXT"),
    ("plan_orgs", "TEXT"),
    ("plan_checked_at", "TEXT"),
    # 用量额度（account_manager.usage / server.account_usage）：usage 是当前显示的组织的用量摘要
    # JSON，usage_orgs 是各组织用量摘要的 JSON 列表，usage_org_uuid 是手动切换显示的组织
    ("usage", "TEXT"),
    ("usage_checked_at", "TEXT"),
    ("usage_orgs", "TEXT"),
    ("usage_org_uuid", "TEXT"),
    ("browser_provider", "TEXT"),
)


def _migrate_accounts(conn: sqlite3.Connection, profiles: Path) -> None:
    """迁移旧版单邮箱表，再补齐后续增加的列。"""
    existing = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(accounts)").fetchall()
    }
    if "account_type" not in existing:
        _rebuild_accounts(conn, profiles)
        return
    for col, typ in _ACCOUNT_EXTRA_COLS:
        if col not in existing:
            conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} {typ}")


def _rebuild_accounts(conn: sqlite3.Connection, profiles: Path) -> None:
    """旧表只记录最近的网站，按已知邮箱匹配其他资料。保持原账号的领取顺序。"""
    conn.execute("ALTER TABLE accounts RENAME TO accounts_legacy")
    conn.execute(_ACCOUNTS_SCHEMA)
    columns = [str(row[1]) for row in conn.execute("PRAGMA table_info(accounts)")]
    insert = f"INSERT INTO accounts({','.join(columns)}) VALUES({','.join('?' * len(columns))})"
    for legacy in conn.execute("SELECT * FROM accounts_legacy ORDER BY rowid"):
        row = dict(legacy)
        last = (row.get("browser_provider") or "").strip().lower()
        kinds = set(available_profiles(profiles, row["email"]))
        kinds.add(last if last in ACCOUNT_TYPES else "claude")
        if any(row.get(field) for field in _CLAUDE_FIELDS) or row.get("status") == "needs_manual":
            kinds.add("claude")
        owner = "claude" if "claude" in kinds else last
        for kind in ACCOUNT_TYPES:
            if kind not in kinds:
                continue
            # 只有原记录保留密码、邮箱密钥、OAuth 等信息。拆出的行沿用旧代理，之后独立管理。
            values = row.copy() if kind == owner else {
                key: row.get(key) for key in ("email", "domain", "created_at", "proxy_id", "proxy")
            }
            if kind != owner:
                values["status"] = "success"
            values.update(account_type=kind, browser_provider=kind)
            conn.execute(insert, [values.get(col) for col in columns])
    conn.execute("DROP TABLE accounts_legacy")


def init_db(path: Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            # 显式开始事务，保证重建表和复制数据一起提交或回滚。
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_RUNS_SCHEMA)
            conn.execute(_ACCOUNTS_SCHEMA)
            _migrate_accounts(conn, Path(path).parent / "browser-profiles")
    except Exception:
        conn.close()
        raise
    return conn


def create_run(conn, email, domain, output_dir, now) -> int:
    cur = conn.execute(
        "INSERT INTO runs(email,domain,status,started_at,output_dir) "
        "VALUES(?,?,'running',?,?)",
        (email, domain, now, output_dir),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id, status, now) -> None:
    conn.execute("UPDATE runs SET status=?, finished_at=? WHERE id=?",
                 (status, now, run_id))
    conn.commit()


def _row(r) -> dict | None:
    return dict(r) if r is not None else None


def list_runs(conn, limit=50, offset=0) -> list[dict]:
    rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ? OFFSET ?",
                        (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_run(conn, run_id) -> dict | None:
    return _row(conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())


def active_run(conn) -> dict | None:
    return _row(conn.execute(
        "SELECT * FROM runs WHERE status='running' ORDER BY id DESC LIMIT 1").fetchone())


def mark_stale_running_as_failed(conn) -> int:
    cur = conn.execute("UPDATE runs SET status='failed' WHERE status='running'")
    conn.commit()
    return cur.rowcount


def upsert_account(
    conn,
    email,
    domain,
    expires_at,
    mailbox_id,
    last_run_id,
    status,
    *,
    password: str = "",
    session_key: str = "",
    proxy: str = "",
    proxy_id: str = "",
    display_name: str = "",
    created_at: str = "",
    mail_key: str = "",
    mail_base_url: str = "",
    account_type: str = "claude",
) -> None:
    conn.execute(
        "INSERT INTO accounts(email,account_type,domain,created_at,expires_at,mailbox_id,last_run_id,status,"
        "password,session_key,proxy,proxy_id,display_name,mail_key,mail_base_url,browser_provider) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(email,account_type) DO UPDATE SET domain=excluded.domain, "
        "expires_at=excluded.expires_at, mailbox_id=excluded.mailbox_id, "
        "last_run_id=excluded.last_run_id, status=excluded.status, "
        "password=excluded.password, session_key=excluded.session_key, "
        "proxy=excluded.proxy, proxy_id=excluded.proxy_id, display_name=excluded.display_name, "
        "mail_key=excluded.mail_key, mail_base_url=excluded.mail_base_url, "
        "browser_provider=excluded.browser_provider",
        (
            email,
            account_type,
            domain,
            created_at or "",
            expires_at,
            mailbox_id,
            last_run_id,
            status,
            password or "",
            session_key or "",
            proxy or "",
            proxy_id or "",
            display_name or "",
            mail_key or "",
            mail_base_url or "",
            account_type,
        ),
    )
    conn.commit()


def list_accounts(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM accounts ORDER BY rowid DESC").fetchall()
    return [dict(r) for r in rows]


def get_account(conn, email, account_type: str = "claude") -> dict | None:
    row = conn.execute("SELECT * FROM accounts WHERE email=? AND account_type=?",
                       (email, account_type)).fetchone()
    return dict(row) if row else None


# 可写入的账号字段；email/status 等由注册流程维护，不开放。proxy / proxy_id 只能由
# 服务端按代理池条目成对写入（面板只传 proxy_id，见 server.account_proxy）。
ACCOUNT_EDITABLE_FIELDS = (
    "password", "session_key", "proxy", "proxy_id", "display_name", "mail_key",
    "mail_base_url",
)


class AccountExists(Exception):
    """新建 / 改名时目标邮箱已被其他账号占用。"""


def create_account(conn, email, fields: dict, *, created_at: str,
                   status: str = "success", account_type: str = "claude") -> dict:
    """面板手动新增一个账号；同类型邮箱已存在抛 AccountExists，不覆盖已有数据。"""
    vals = {k: str(fields.get(k) or "") for k in ACCOUNT_EDITABLE_FIELDS}
    vals["browser_provider"] = account_type
    cols = ("email", "account_type", "domain", "created_at", "expires_at", "mailbox_id", "status",
            *vals.keys())
    params = (email, account_type, email.split("@", 1)[-1], created_at, "", "", status, *vals.values())
    try:
        conn.execute(
            f"INSERT INTO accounts({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
            params,
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        raise AccountExists(email) from None
    conn.commit()
    return get_account(conn, email, account_type)


def save_browser_account(conn, email: str, provider: str, *, created_at: str,
                         proxy_id: str = "", proxy: str = "") -> None:
    """浏览器启动成功后保存该类型的账号。已有账号只在明确选了代理时更新绑定。"""
    conn.execute(
        "INSERT INTO accounts(email, account_type, domain, created_at, status, browser_provider, proxy_id, proxy) "
        "VALUES(?, ?, ?, ?, 'success', ?, ?, ?) "
        "ON CONFLICT(email, account_type) DO UPDATE SET browser_provider=excluded.browser_provider, "
        "proxy_id=CASE WHEN excluded.proxy_id<>'' THEN excluded.proxy_id ELSE accounts.proxy_id END, "
        "proxy=CASE WHEN excluded.proxy_id<>'' THEN excluded.proxy ELSE accounts.proxy END",
        (email, provider, email.split("@", 1)[-1], created_at, provider, proxy_id, proxy),
    )
    conn.commit()


def rename_account(conn, old_email, new_email, account_type: str = "claude") -> bool:
    """修改账号邮箱（同时更新 domain）；目标已被占用抛 AccountExists。"""
    if old_email == new_email:
        return get_account(conn, old_email, account_type) is not None
    if old_email.lower() != new_email.lower() and get_account(conn, new_email, account_type) is not None:
        raise AccountExists(new_email)
    try:
        cur = conn.execute(
            "UPDATE accounts SET email=?, domain=? WHERE email=? AND account_type=?",
            (new_email, new_email.split("@", 1)[-1], old_email, account_type),
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        raise AccountExists(new_email) from None
    conn.commit()
    return cur.rowcount > 0


def update_account_fields(conn, email, fields: dict, account_type: str = "claude") -> bool:
    """仅更新 ACCOUNT_EDITABLE_FIELDS 里的字段，返回是否有行被更新。"""
    sets = {k: str(v or "") for k, v in fields.items() if k in ACCOUNT_EDITABLE_FIELDS}
    if not sets:
        return False
    sql = "UPDATE accounts SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE email=? AND account_type=?"
    cur = conn.execute(sql, (*sets.values(), email, account_type))
    conn.commit()
    return cur.rowcount > 0


def set_account_refs_proxy(conn, refs, proxy_id: str, proxy: str) -> int:
    """按邮箱和类型批量绑定代理。"""
    with conn:
        cur = conn.executemany(
            "UPDATE accounts SET proxy_id=?, proxy=? WHERE email=? AND account_type=?",
            [(proxy_id or "", proxy or "", *ref) for ref in dict.fromkeys(refs)],
        )
    return cur.rowcount


def proxy_usage(conn) -> dict[str, int]:
    """每个代理池条目被多少个账号使用：{proxy_id: 账号数}。"""
    rows = conn.execute(
        "SELECT proxy_id, COUNT(*) FROM accounts WHERE COALESCE(proxy_id,'')<>'' "
        "GROUP BY proxy_id"
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def proxy_accounts(conn) -> dict[str, list[dict]]:
    """每个代理池条目绑定的账号，按创建时间排列。"""
    rows = conn.execute(
        "SELECT proxy_id, email, account_type, display_name, check_status FROM accounts "
        "WHERE COALESCE(proxy_id,'')<>'' ORDER BY created_at, rowid"
    ).fetchall()
    out: dict[str, list[dict]] = {}
    for proxy_id, email, account_type, display_name, check_status in rows:
        out.setdefault(str(proxy_id), []).append({
            "email": email or "",
            "account_type": account_type,
            "display_name": display_name or "",
            "check_status": check_status or "",
        })
    return out


def update_account_check(conn, email, status, checked_at, account_type: str = "claude") -> bool:
    """更新单个账号的存活检测结果，返回是否有行被更新。"""
    cur = conn.execute(
        "UPDATE accounts SET check_status=?, checked_at=? WHERE email=? AND account_type=?",
        (status, checked_at, email, account_type),
    )
    conn.commit()
    return cur.rowcount > 0


def set_codex_quota(conn, email, plan="", usage="", checked_at="") -> dict:
    """套餐和用量来自同一次查询，按 ChatGPT 账号一次写入或一起清空。"""
    fields = {"plan": plan, "usage": usage, "plan_checked_at": checked_at, "usage_checked_at": checked_at}
    cur = conn.execute(
        "UPDATE accounts SET plan=:plan, usage=:usage, plan_checked_at=:plan_checked_at, "
        "usage_checked_at=:usage_checked_at WHERE email=:email AND account_type='chatgpt'",
        {**fields, "email": email},
    )
    conn.commit()
    return fields if cur.rowcount else {}


def update_account_plan(conn, email, plan: str, plan_orgs: str, checked_at: str,
                        account_type: str = "claude") -> bool:
    """写入账号套餐（plan_orgs 为 JSON 文本），返回是否有行被更新。"""
    cur = conn.execute(
        "UPDATE accounts SET plan=?, plan_orgs=?, plan_checked_at=? "
        "WHERE email=? AND account_type=?",
        (plan or "", plan_orgs or "", checked_at or "", email, account_type),
    )
    conn.commit()
    return cur.rowcount > 0


def update_account_usage(conn, email, usage: str, checked_at: str,
                         usage_orgs: str | None = None,
                         account_type: str = "claude") -> bool:
    """写入账号用量额度（usage / usage_orgs 为 JSON 文本；usage_orgs 为 None 时不改），
    返回是否有行被更新。"""
    if usage_orgs is None:
        cur = conn.execute(
            "UPDATE accounts SET usage=?, usage_checked_at=? WHERE email=? AND account_type=?",
            (usage or "", checked_at or "", email, account_type),
        )
    else:
        cur = conn.execute(
            "UPDATE accounts SET usage=?, usage_checked_at=?, usage_orgs=? "
            "WHERE email=? AND account_type=?",
            (usage or "", checked_at or "", usage_orgs, email, account_type),
        )
    conn.commit()
    return cur.rowcount > 0


def set_account_usage_org(conn, email, org_uuid: str, account_type: str = "claude") -> bool:
    """记下手动切换显示用量的组织（空串表示恢复默认），返回是否有行被更新。"""
    cur = conn.execute(
        "UPDATE accounts SET usage_org_uuid=? WHERE email=? AND account_type=?",
        (org_uuid or "", email, account_type),
    )
    conn.commit()
    return cur.rowcount > 0


OAUTH_FIELDS = (
    "access_token", "refresh_token", "oauth_expires_at", "oauth_scope",
    "org_uuid", "account_uuid", "oauth_at", "org_name",
)


def update_account_oauth(conn, email, values: dict, account_type: str = "claude") -> bool:
    """写入 / 覆盖 OAuth 令牌字段（只认 OAUTH_FIELDS），返回是否有行被更新。"""
    sets = {k: str(values.get(k) or "") for k in OAUTH_FIELDS}
    sql = "UPDATE accounts SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE email=? AND account_type=?"
    cur = conn.execute(sql, (*sets.values(), email, account_type))
    conn.commit()
    return cur.rowcount > 0


# 已知不可用的检测结果：领取时默认跳过
UNUSABLE_CHECK_STATUSES = ("dead", "blocked")
_claim_lock = threading.Lock()


def _claimable_where(check_status: str | None) -> tuple[str, list]:
    """可领取：注册成功、有 sessionKey、未获取；check_status 为空时跳过已知失效/被拦截的，
    指定时只取该检测结果的账号。"""
    where = ["account_type='claude'", "status='success'", "COALESCE(session_key,'')<>''",
             "COALESCE(claimed_at,'')=''"]
    params: list = []
    if check_status:
        where.append("check_status=?")
        params.append(check_status)
    else:
        where.append(
            "COALESCE(check_status,'') NOT IN ("
            + ",".join("?" * len(UNUSABLE_CHECK_STATUSES)) + ")"
        )
        params.extend(UNUSABLE_CHECK_STATUSES)
    return " AND ".join(where), params


def count_claimable(conn, *, check_status: str | None = None) -> int:
    where, params = _claimable_where(check_status)
    return conn.execute(f"SELECT COUNT(*) FROM accounts WHERE {where}", params).fetchone()[0]


def claim_account(conn, now, *, check_status: str | None = None) -> dict | None:
    """领取一个可领取的账号并打上「已获取」标记（claimed_at），没有返回 None。

    按入库顺序先进先出；加锁 + 条件 UPDATE，并发调用不会把同一个账号发给两个调用方。
    """
    where, params = _claimable_where(check_status)
    sql = f"SELECT rowid, email FROM accounts WHERE {where} ORDER BY rowid ASC LIMIT 1"
    with _claim_lock:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE accounts SET claimed_at=? WHERE rowid=? AND COALESCE(claimed_at,'')=''",
            (now, row["rowid"]),
        )
        conn.commit()
        if cur.rowcount == 0:  # 理论上不会发生（锁内），保险起见
            return None
        return _row(conn.execute("SELECT * FROM accounts WHERE rowid=?", (row["rowid"],)).fetchone())


def set_account_claimed(conn, email, claimed_at: str, account_type: str = "claude") -> bool:
    """面板手动标记/取消「已获取」；claimed_at 为空串表示取消。"""
    cur = conn.execute("UPDATE accounts SET claimed_at=? WHERE email=? AND account_type=?",
                       (claimed_at or "", email, account_type))
    conn.commit()
    return cur.rowcount > 0


def delete_account(conn, email, account_type: str = "claude") -> bool:
    cur = conn.execute("DELETE FROM accounts WHERE email=? AND account_type=?",
                       (email, account_type))
    conn.commit()
    return cur.rowcount > 0


def delete_account_refs(conn, refs) -> int:
    with conn:
        cur = conn.executemany(
            "DELETE FROM accounts WHERE email=? AND account_type=?", list(dict.fromkeys(refs)),
        )
    return cur.rowcount
