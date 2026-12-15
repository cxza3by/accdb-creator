from __future__ import annotations

import sqlite3

import pytest

from accdb_creator import db
from accdb_creator.schemas import ANDROID_OPTIONS, SCHEMA_SQL, option_for_db_version, option_for_sdk


@pytest.mark.parametrize("db_version", [4, 5, 6, 8])
def test_create_template_schema(tmp_path, db_version):
    path = tmp_path / "accounts.db"
    db.create_template(path, db_version)

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db_version
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert {"accounts", "authtokens", "extras", "meta", "grants"} <= tables
        assert ("shared_accounts" in tables) == (db_version >= 5)
        assert ("debug_table" in tables) == (db_version >= 8)
        account_cols = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        assert ("previous_name" in account_cols) == (db_version >= 6)
        assert ("last_password_entry_time_millis_epoch" in account_cols) == (
            db_version >= 8
        )
        # No rows and no broken DDL.
        assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
        indexes = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='timestamp_index'"
            )
        ]
        assert bool(indexes) == (db_version >= 8)
    finally:
        conn.close()


def test_apply_account_and_update(tmp_path):
    path = tmp_path / "accounts.db"
    result = db.apply_account(
        path,
        db_version=6,
        email="User@Gmail.com",
        master_token="oauth2rt_1/abc",
        sid="sid-token",
        lsid="lsid-token",
    )
    assert result.account_count == 1

    conn = sqlite3.connect(path)
    try:
        account = conn.execute(
            "SELECT name, type, password FROM accounts"
        ).fetchone()
        assert account == ("User@Gmail.com", "com.google", "oauth2rt_1/abc")
        extras = dict(conn.execute("SELECT key, value FROM extras").fetchall())
        assert extras["authTokenType"] == "3"
        tokens = dict(conn.execute("SELECT type, authtoken FROM authtokens").fetchall())
        assert tokens == {"SID": "sid-token", "LSID": "lsid-token"}
    finally:
        conn.close()

    # Updating the same address in different case must reuse the account row.
    result2 = db.apply_account(
        path,
        db_version=6,
        email="user@gmail.com",
        master_token="oauth2rt_1/new",
        sid="sid-2",
        lsid=None,
    )
    assert result2.account_count == 1
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT name, password FROM accounts").fetchall()
        assert rows == [("User@Gmail.com", "oauth2rt_1/new")]
        tokens = dict(conn.execute("SELECT type, authtoken FROM authtokens").fetchall())
        assert tokens == {"SID": "sid-2", "LSID": "lsid-token"}
    finally:
        conn.close()


def test_rebuild_preserves_existing_data_across_versions(tmp_path):
    path = tmp_path / "accounts.db"
    db.create_template(path, 4)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO accounts (name, type, password) VALUES (?, ?, ?)",
            ("old@example.com", "com.google", "token-old"),
        )
        old_id = conn.execute("SELECT _id FROM accounts").fetchone()[0]
        conn.execute(
            "INSERT INTO authtokens (accounts_id, type, authtoken) VALUES (?, ?, ?)",
            (old_id, "SID", "old-sid"),
        )
        conn.execute(
            "INSERT INTO extras (accounts_id, key, value) VALUES (?, ?, ?)",
            (old_id, "custom", "value"),
        )
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("k", "v"))
        conn.commit()
    finally:
        conn.close()

    # Upgrade schema to Android 6 (v8) and add a new Google account.
    db.apply_account(
        path,
        db_version=8,
        email="new@example.com",
        master_token="token-new",
        sid="new-sid",
        lsid="new-lsid",
    )
    summary = db.database_summary(path)
    assert summary["db_version"] == 8
    assert summary["account_count"] == 2

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT password FROM accounts WHERE name='old@example.com'").fetchone()[0] == "token-old"
        assert conn.execute("SELECT authtoken FROM authtokens WHERE type='SID' AND accounts_id=?", (old_id,)).fetchone()[0] == "old-sid"
        assert conn.execute("SELECT value FROM extras WHERE accounts_id=? AND key='custom'", (old_id,)).fetchone()[0] == "value"
        assert conn.execute("SELECT value FROM meta WHERE key='k'").fetchone()[0] == "v"
    finally:
        conn.close()

    # Rebuild back down to v5 preserving rows and new schema shape.
    db.ensure_schema(path, 5)
    summary = db.database_summary(path)
    assert summary["db_version"] == 5
    assert summary["account_count"] == 2
    conn = sqlite3.connect(path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        assert "previous_name" not in cols
        assert conn.execute("SELECT COUNT(*) FROM shared_accounts").fetchone()[0] == 0
    finally:
        conn.close()


def test_apply_account_rejects_garbage_file(tmp_path):
    path = tmp_path / "broken.db"
    path.write_bytes(b"this is not sqlite")
    with pytest.raises(db.AccountDbError):
        db.apply_account(
            path,
            db_version=4,
            email="a@b.com",
            master_token="token",
        )


def test_version_mappings():
    assert option_for_sdk(10) == 0
    assert option_for_sdk(13) == 1
    assert option_for_sdk(17) == 2
    assert option_for_sdk(19) == 3
    assert option_for_sdk(22) == 4
    assert option_for_sdk(23) == 5
    assert option_for_sdk(24) is None
    assert option_for_db_version(4) == 2
    assert option_for_db_version(5) == 3
    assert option_for_db_version(6) == 4
    assert option_for_db_version(7) == 5
    assert option_for_db_version(8) == 5
    assert {o.db_version for o in ANDROID_OPTIONS} == {4, 5, 6, 8}
    assert set(SCHEMA_SQL) == {4, 5, 6, 8}
