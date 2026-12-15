"""SQLite schemas used by Android's AccountManagerService (accounts.db).

The DDL below mirrors AOSP ``AccountManagerService`` for every database
version shipped with Android 2.x through 6.x:

* database version 4 - Android 2.0 - 4.2.2
* database version 5 - Android 4.3 - 4.4.4
* database version 6 - Android 5.0 - 5.1.1
* database version 8 - Android 6.0 - 6.0.1
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AndroidOption:
    """One selectable Android version group in the UI."""

    short_label: str
    full_label: str
    db_version: int
    min_sdk: int
    max_sdk: int


ANDROID_OPTIONS: tuple[AndroidOption, ...] = (
    AndroidOption("Android 2.x", "Android 2.0–2.3", 4, 5, 10),
    AndroidOption("Android 3.x", "Android 3.0–3.2", 4, 11, 13),
    AndroidOption("Android 4.0–4.2", "Android 4.0–4.2", 4, 14, 17),
    AndroidOption("Android 4.3–4.4", "Android 4.3–4.4", 5, 18, 19),
    AndroidOption("Android 5.x", "Android 5.0–5.1", 6, 21, 22),
    AndroidOption("Android 6.x", "Android 6.0", 8, 23, 23),
)

SHORT_LABELS: tuple[str, ...] = tuple(o.short_label for o in ANDROID_OPTIONS)


def option_for_sdk(sdk: int) -> int | None:
    """Return the UI option index for an Android API level, if supported."""

    for index, option in enumerate(ANDROID_OPTIONS):
        if option.min_sdk <= sdk <= option.max_sdk:
            return index
    return None


def option_for_db_version(db_version: int) -> int | None:
    """Return a sensible default UI option for an accounts.db version."""

    if db_version in (1, 2, 3):
        db_version = 4
    elif db_version == 7:
        db_version = 8
    # Prefer the most common / newest matching option for a database version.
    matches = [i for i, o in enumerate(ANDROID_OPTIONS) if o.db_version == db_version]
    return matches[-1] if matches else None


def _ddl_for_version(db_version: int) -> list[str]:
    if db_version not in (4, 5, 6, 8):
        raise ValueError(f"Unsupported accounts.db version: {db_version}")

    statements = [
        "CREATE TABLE accounts ( "
        "_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "name TEXT NOT NULL, "
        "type TEXT NOT NULL, "
        "password TEXT, "
        + ("previous_name TEXT, " if db_version >= 6 else "")
        + (
            "last_password_entry_time_millis_epoch INTEGER DEFAULT 0, "
            if db_version >= 8
            else ""
        )
        + "UNIQUE(name,type))",
        "CREATE TABLE authtokens ( "
        "_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "accounts_id INTEGER NOT NULL, "
        "type TEXT NOT NULL, "
        "authtoken TEXT, "
        "UNIQUE (accounts_id,type))",
        "CREATE TABLE grants ( "
        "accounts_id INTEGER NOT NULL, "
        "auth_token_type STRING NOT NULL, "
        "uid INTEGER NOT NULL, "
        "UNIQUE (accounts_id,auth_token_type,uid))",
        "CREATE TABLE extras ( "
        "_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "accounts_id INTEGER, "
        "key TEXT NOT NULL, "
        "value TEXT, "
        "UNIQUE(accounts_id,key))",
        "CREATE TABLE meta ( "
        "key TEXT PRIMARY KEY NOT NULL, "
        "value TEXT)",
    ]

    if db_version >= 5:
        statements.append(
            "CREATE TABLE shared_accounts ( "
            "_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL, "
            "type TEXT NOT NULL, "
            "UNIQUE(name,type))"
        )

    statements.append(
        "CREATE TRIGGER accountsDelete DELETE ON accounts BEGIN "
        "DELETE FROM authtokens WHERE accounts_id=OLD._id ; "
        "DELETE FROM extras WHERE accounts_id=OLD._id ; "
        "DELETE FROM grants WHERE accounts_id=OLD._id ; "
        "END"
    )

    if db_version >= 8:
        statements.extend(
            [
                "CREATE TABLE debug_table ( "
                "_id INTEGER,"
                "action_type TEXT NOT NULL, "
                "time DATETIME,"
                "caller_uid INTEGER NOT NULL,"
                "table_name TEXT NOT NULL,"
                "primary_key INTEGER PRIMARY KEY)",
                "CREATE INDEX timestamp_index ON debug_table (time)",
            ]
        )

    return statements


SCHEMA_SQL: dict[int, list[str]] = {v: _ddl_for_version(v) for v in (4, 5, 6, 8)}
