"""Creation and editing of Android ``accounts.db`` files."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .schemas import SCHEMA_SQL

GOOGLE_ACCOUNT_TYPE = "com.google"
# AuthType.MasterToken ordinal in the Google login service (see microG JGoogle).
AUTH_TYPE_MASTER_TOKEN = "3"


class AccountDbError(Exception):
    """Raised when an accounts.db file cannot be created or edited."""


@dataclass
class ApplyResult:
    account_id: int
    account_name: str
    account_count: int
    db_version: int


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _table_column_list(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return set(_table_column_list(conn, table))


def _canonical_columns(db_version: int, table: str) -> set[str]:
    """Return the column names of a table in the canonical schema."""

    statements = SCHEMA_SQL[db_version]
    for sql in statements:
        if sql.startswith(f"CREATE TABLE {table} "):
            prefix = sql[len(f"CREATE TABLE {table} ") :]
            # Parse column names from the small, well-known DDL strings.
            inner = prefix[prefix.index("(") + 1 : prefix.rindex(")")]
            cols: set[str] = set()
            depth = 0
            current = ""
            parts: list[str] = []
            for ch in inner:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if ch == "," and depth == 0:
                    parts.append(current)
                    current = ""
                else:
                    current += ch
            parts.append(current)
            for part in parts:
                part = part.strip()
                if not part or part.upper().startswith(("UNIQUE", "PRIMARY KEY")):
                    continue
                cols.add(part.split()[0])
            return cols
    return set()


def _schema_matches(conn: sqlite3.Connection, db_version: int) -> bool:
    if conn.execute("PRAGMA user_version").fetchone()[0] != db_version:
        return False
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table in ("accounts", "authtokens", "extras", "meta", "grants"):
        if table not in tables:
            return False
        if not _canonical_columns(db_version, table).issubset(
            _table_columns(conn, table)
        ):
            return False
    if db_version >= 5 and "shared_accounts" not in tables:
        return False
    if db_version >= 8 and "debug_table" not in tables:
        return False
    trigger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='accountsDelete'"
    ).fetchone()
    return trigger is not None


def _create_schema(conn: sqlite3.Connection, db_version: int) -> None:
    if db_version not in SCHEMA_SQL:
        raise AccountDbError(f"Неподдерживаемая версия схемы: {db_version}")
    conn.execute("BEGIN")
    try:
        for sql in SCHEMA_SQL[db_version]:
            conn.execute(sql)
        conn.execute(f"PRAGMA user_version = {db_version}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _infer_version(conn: sqlite3.Connection) -> int | None:
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "accounts" not in tables:
        return None
    if "debug_table" in tables:
        return 8
    account_cols = _table_columns(conn, "accounts")
    if "last_password_entry_time_millis_epoch" in account_cols:
        return 8  # Version 7 differs only by the debug table; upgrade to 8.
    if "previous_name" in account_cols:
        return 6
    if "shared_accounts" in tables:
        return 5
    return 4


def create_template(path: str | os.PathLike[str], db_version: int) -> None:
    """Create a brand-new, empty accounts.db for ``db_version``."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        _create_schema(conn, db_version)
    finally:
        conn.close()


def _read_legacy_data(conn: sqlite3.Connection) -> dict[str, list[dict[str, object]]]:
    data: dict[str, list[dict[str, object]]] = {}
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table in ("accounts", "authtokens", "extras", "meta", "grants", "shared_accounts"):
        if table not in tables:
            data[table] = []
            continue
        cols = _table_column_list(conn, table)
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        data[table] = [dict(zip(cols, row)) for row in rows]
    return data


def _rebuild_to_version(path: Path, target_version: int) -> None:
    conn = sqlite3.connect(path)
    try:
        data = _read_legacy_data(conn)
    finally:
        conn.close()

    # Work on a temporary copy in the same directory and atomically replace.
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        conn = sqlite3.connect(tmp_path)
        try:
            _create_schema(conn, target_version)

            target_cols = {
                t: _table_columns(conn, t)
                for t in ("accounts", "authtokens", "extras", "meta", "grants", "shared_accounts")
            }
            conn.execute("BEGIN")
            for row in data["accounts"]:
                values = {
                    "_id": row.get("_id"),
                    "name": row.get("name"),
                    "type": row.get("type"),
                    "password": row.get("password"),
                    "previous_name": row.get("previous_name"),
                    "last_password_entry_time_millis_epoch": row.get(
                        "last_password_entry_time_millis_epoch", 0
                    ),
                }
                if values["type"] == "com.google.GAIA":
                    values["type"] = GOOGLE_ACCOUNT_TYPE
                cols = [c for c in target_cols["accounts"] if c in values]
                if "name" not in cols or "type" not in cols:
                    continue
                conn.execute(
                    f"INSERT INTO accounts ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    tuple(values[c] for c in cols),
                )
            for table in ("authtokens", "extras", "grants", "shared_accounts"):
                cols = sorted(target_cols[table])
                if not cols:
                    continue
                for row in data[table]:
                    values = [row.get(c) for c in cols]
                    conn.execute(
                        f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) "
                        f"VALUES ({','.join('?' for _ in cols)})",
                        values,
                    )
            for row in data["meta"]:
                if "key" in row:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (row.get("key"), row.get("value")),
                    )
            conn.execute("COMMIT")
        finally:
            conn.close()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_schema(path: str | os.PathLike[str], target_version: int) -> None:
    """Make sure ``path`` is an accounts.db of ``target_version``.

    A missing/empty file is initialized as a fresh database. Existing data
    from a different schema version is preserved when the schema is rebuilt.
    """

    path = Path(path)
    if target_version not in SCHEMA_SQL:
        raise AccountDbError(f"Неподдерживаемая версия схемы: {target_version}")
    if not path.exists() or path.stat().st_size == 0:
        create_template(path, target_version)
        return

    try:
        conn = sqlite3.connect(path)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            has_accounts = _table_exists(conn, "accounts")
            if has_accounts and version == target_version and _schema_matches(conn, target_version):
                return
            # An unversioned SQLite file with no accounts table is not an accounts.db.
            if not has_accounts and version == 0:
                raise AccountDbError("Файл не является базой данных accounts.db")
            if not has_accounts and version != 0:
                raise AccountDbError("Файл повреждён или не является accounts.db")
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise AccountDbError(f"Не удалось открыть accounts.db: {exc}") from exc

    _rebuild_to_version(path, target_version)


def _upsert(conn: sqlite3.Connection, table: str, keys: dict[str, object], values: dict[str, object]) -> None:
    where = " AND ".join(f"{k}=?" for k in keys)
    row = conn.execute(
        f"SELECT 1 FROM {table} WHERE {where}", tuple(keys.values())
    ).fetchone()
    if row:
        assignments = ", ".join(f"{k}=?" for k in values)
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE {where}",
            (*values.values(), *keys.values()),
        )
    else:
        cols = [*keys.keys(), *values.keys()]
        conn.execute(
            f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            (*keys.values(), *values.values()),
        )


def apply_account(
    path: str | os.PathLike[str],
    *,
    db_version: int,
    email: str,
    master_token: str,
    sid: str | None = None,
    lsid: str | None = None,
) -> ApplyResult:
    """Add or update a Google account in an accounts.db file."""

    path = Path(path)
    ensure_schema(path, db_version)
    email = email.strip()
    if not email:
        raise AccountDbError("Не указан email")
    if not master_token:
        raise AccountDbError("Не получен master token Google")

    conn = sqlite3.connect(path)
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT _id, name FROM accounts WHERE type=? AND LOWER(name)=LOWER(?) "
            "ORDER BY _id LIMIT 1",
            (GOOGLE_ACCOUNT_TYPE, email),
        ).fetchone()
        if row:
            account_id, stored_name = int(row[0]), str(row[1])
            conn.execute(
                "UPDATE accounts SET password=? WHERE _id=?",
                (master_token, account_id),
            )
        else:
            stored_name = email
            cur = conn.execute(
                "INSERT INTO accounts (name, type, password) VALUES (?, ?, ?)",
                (email, GOOGLE_ACCOUNT_TYPE, master_token),
            )
            account_id = int(cur.lastrowid)

        _upsert(
            conn,
            "extras",
            {"accounts_id": account_id, "key": "authTokenType"},
            {"value": AUTH_TYPE_MASTER_TOKEN},
        )
        if sid:
            _upsert(
                conn,
                "authtokens",
                {"accounts_id": account_id, "type": "SID"},
                {"authtoken": sid},
            )
        if lsid:
            _upsert(
                conn,
                "authtokens",
                {"accounts_id": account_id, "type": "LSID"},
                {"authtoken": lsid},
            )
        conn.execute("COMMIT")
        account_count = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE type=?", (GOOGLE_ACCOUNT_TYPE,)
        ).fetchone()[0]
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return ApplyResult(
        account_id=account_id,
        account_name=stored_name,
        account_count=int(account_count),
        db_version=db_version,
    )


def copy_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def database_summary(path: str | os.PathLike[str]) -> dict[str, object]:
    path = Path(path)
    conn = sqlite3.connect(path)
    try:
        db_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        accounts = [
            (int(r[0]), str(r[1]), str(r[2]))
            for r in conn.execute("SELECT _id, name, type FROM accounts ORDER BY _id")
        ]
        tokens = int(conn.execute("SELECT COUNT(*) FROM authtokens").fetchone()[0])
        extras = int(conn.execute("SELECT COUNT(*) FROM extras").fetchone()[0])
    finally:
        conn.close()
    return {
        "db_version": db_version,
        "accounts": accounts,
        "account_count": len(accounts),
        "token_count": tokens,
        "extra_count": extras,
        "size": path.stat().st_size,
    }
