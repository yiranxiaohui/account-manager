from server import db


def test_create_and_get_run(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    rid = db.create_run(conn, "a@x.com", "x.com", "data/runs/1", "2026-07-29T00:00:00Z")
    row = db.get_run(conn, rid)
    assert row["email"] == "a@x.com"
    assert row["status"] == "running"


def test_active_run_and_finish(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    rid = db.create_run(conn, "a@x.com", "x.com", "d", "2026-07-29T00:00:00Z")
    assert db.active_run(conn)["id"] == rid
    db.finish_run(conn, rid, "success", "2026-07-29T00:01:00Z")
    assert db.active_run(conn) is None
    assert db.get_run(conn, rid)["status"] == "success"


def test_mark_stale(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    db.create_run(conn, "a@x.com", "x.com", "d", "2026-07-29T00:00:00Z")
    assert db.mark_stale_running_as_failed(conn) == 1
    assert db.active_run(conn) is None


def test_upsert_account_unique(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    db.upsert_account(conn, "a@x.com", "x.com", None, "m1", 1, "success")
    db.upsert_account(conn, "a@x.com", "x.com", None, "m2", 2, "success")
    rows = db.list_accounts(conn)
    assert len(rows) == 1
    assert rows[0]["mailbox_id"] == "m2"
    assert rows[0]["last_run_id"] == 2


def test_upsert_account_session_fields(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    db.upsert_account(
        conn,
        "a@x.com",
        "x.com",
        None,
        "m1",
        1,
        "success",
        password="",
        session_key="sk-ant-1",
        proxy="socks5://127.0.0.1:1",
        display_name="Alex",
        created_at="2026-07-30T00:00:00Z",
    )
    row = db.list_accounts(conn)[0]
    assert row["session_key"] == "sk-ant-1"
    assert row["proxy"].startswith("socks5://")
    assert row["display_name"] == "Alex"


def test_upsert_account_mail_key_fields(tmp_path):
    """面板 /api/accounts 从这张表出数据，落库必须带上 mail_key/mail_base_url，
    否则 web 端注册出来的账号永远拿不到子 key。"""
    conn = db.init_db(tmp_path / "t.db")
    db.upsert_account(
        conn,
        "a@x.com",
        "x.com",
        None,
        "m1",
        1,
        "success",
        session_key="sk-ant-1",
        mail_key="ak_child",
        mail_base_url="https://mail.test",
    )
    row = db.list_accounts(conn)[0]
    assert row["mail_key"] == "ak_child"
    assert row["mail_base_url"] == "https://mail.test"


def test_upsert_account_mail_key_defaults_empty(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    db.upsert_account(conn, "a@x.com", "x.com", None, "m1", 1, "success")
    row = db.list_accounts(conn)[0]
    assert row["mail_key"] == ""
    assert row["mail_base_url"] == ""


def test_migrate_adds_mail_key_columns(tmp_path):
    """旧库只有 session 相关列（无 mail_key/mail_base_url）时 init_db 要补齐。"""
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE accounts (
          email TEXT UNIQUE, domain TEXT, created_at TEXT, expires_at TEXT,
          mailbox_id TEXT, last_run_id INTEGER, status TEXT,
          password TEXT, session_key TEXT, proxy TEXT, display_name TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    conn2 = db.init_db(path)
    cols = {r[1] for r in conn2.execute("PRAGMA table_info(accounts)").fetchall()}
    assert "mail_key" in cols
    assert "mail_base_url" in cols


def test_migrate_adds_session_columns(tmp_path):
    """旧库只有基础列时 init_db 会补 session 相关列。"""
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE accounts (
          email TEXT UNIQUE, domain TEXT, created_at TEXT, expires_at TEXT,
          mailbox_id TEXT, last_run_id INTEGER, status TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    conn2 = db.init_db(path)
    cols = {r[1] for r in conn2.execute("PRAGMA table_info(accounts)").fetchall()}
    assert "session_key" in cols
    assert "proxy" in cols
    assert "browser_provider" in cols


def test_update_account_check(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    db.upsert_account(conn, email="a@x.com", domain="x.com", created_at="t0",
                      expires_at=None, mailbox_id="m", last_run_id=1, status="success")
    assert db.update_account_check(conn, "a@x.com", "alive", "2026-07-31T00:00:00Z") is True
    row = db.get_account(conn, "a@x.com")
    assert row["check_status"] == "alive"
    assert row["checked_at"] == "2026-07-31T00:00:00Z"


def test_update_account_check_missing(tmp_path):
    conn = db.init_db(tmp_path / "t.db")
    assert db.update_account_check(conn, "none@x.com", "dead", "t") is False


def test_migrate_adds_check_columns(tmp_path):
    """旧库无 check_status/checked_at 列时 init_db 要补齐。"""
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE accounts (
          email TEXT UNIQUE, domain TEXT, created_at TEXT, expires_at TEXT,
          mailbox_id TEXT, last_run_id INTEGER, status TEXT,
          password TEXT, session_key TEXT, proxy TEXT, display_name TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    conn2 = db.init_db(path)
    cols = {r[1] for r in conn2.execute("PRAGMA table_info(accounts)").fetchall()}
    assert "check_status" in cols and "checked_at" in cols


def test_migrate_legacy_account_and_profiles_once(tmp_path):
    import sqlite3
    from server.account_identity import profile_path, PROFILE_DISCARD_MARKER

    path = tmp_path / "old.db"
    root = tmp_path / "browser-profiles"
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE accounts (email TEXT UNIQUE, browser_provider TEXT, session_key TEXT,
              password TEXT, mail_key TEXT, proxy_id TEXT, access_token TEXT, display_name TEXT);
            INSERT INTO accounts VALUES ('A@x.com','google','sk','pwd','mail','p','token','remark');
            INSERT INTO accounts VALUES ('b@x.com','chatgpt',NULL,NULL,NULL,'p',NULL,'b');
        """)
    old.close()
    chat = profile_path(root, "a@x.com", "chatgpt")
    chat.mkdir(parents=True)
    (chat / "state").write_text("saved")
    discarded = profile_path(root, "b@x.com", "google")
    discarded.mkdir(parents=True)
    (discarded / PROFILE_DISCARD_MARKER).touch()
    conn = db.init_db(path)
    rows = db.list_accounts(conn)
    assert len(rows) == 4
    assert {r["account_type"] for r in rows if r["email"] == "A@x.com"} == set(db.ACCOUNT_TYPES)
    assert db.get_account(conn, "b@x.com", "chatgpt")["display_name"] == "b"
    primary = db.get_account(conn, "a@x.com")
    assert (primary["session_key"], primary["access_token"], primary["mail_key"]) == ("sk", "token", "mail")
    for kind in ("google", "chatgpt"):
        other = db.get_account(conn, "a@x.com", kind)
        assert other["proxy_id"] == "p"
        assert not any(other[k] for k in ("session_key", "access_token", "mail_key", "password"))
    conn.close()
    reopened = db.init_db(path)
    assert db.list_accounts(reopened) == rows
    assert (chat / "state").read_text() == "saved"
    assert reopened.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_migration_conflict_preserves_original_table(tmp_path):
    import sqlite3
    import pytest

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE accounts (email TEXT UNIQUE);
            INSERT INTO accounts VALUES ('a@x.com'), ('A@x.com');
        """)
    old.close()
    with pytest.raises(sqlite3.IntegrityError):
        db.init_db(path)
    with sqlite3.connect(path) as original:
        assert original.execute("SELECT * FROM accounts ORDER BY rowid").fetchall() == [
            ("a@x.com",), ("A@x.com",),
        ]
        assert not original.execute("SELECT name FROM sqlite_master WHERE name='accounts_legacy'").fetchall()
