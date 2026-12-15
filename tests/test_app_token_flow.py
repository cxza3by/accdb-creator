from __future__ import annotations

import sqlite3

from accdb_creator import app as app_mod
from accdb_creator import auth


def test_app_token_login_flow(monkeypatch, tmp_path):
    def fake_exchange(email, token, android_id, sdk_version=17):
        assert email == "token@gmail.com"
        assert token == "oauth_token=web-token; Path=/"
        assert android_id == "0123456789abcdef"
        return auth.LoginResult(
            email=email,
            master_token="oauth2rt_1/from-token",
            sid="sid-token",
            lsid="lsid-token",
            first_name=None,
            last_name=None,
        )

    monkeypatch.setattr(app_mod.auth, "exchange_oauth_token", fake_exchange)
    app = app_mod.App()
    app.email = "token@gmail.com"
    app.android_id = "0123456789abcdef"
    app._mode = "clean"
    app._pulled_path = None
    app._build_inputs = (
        app.email,
        "",
        app.android_id,
        5,
        "clean",
        None,
        1,
        "oauth_token=web-token; Path=/",
    )
    app._do_build()
    app._poll()

    assert app.screen == 3, app.setup_message
    assert "OAuth-токен" in app.summary
    assert app._result_path is not None and app._result_path.exists()
    conn = sqlite3.connect(app._result_path)
    try:
        row = conn.execute("SELECT name, password FROM accounts").fetchone()
        assert row == ("token@gmail.com", "oauth2rt_1/from-token")
        tokens = dict(conn.execute("SELECT type, authtoken FROM authtokens").fetchall())
        assert tokens == {"SID": "sid-token", "LSID": "lsid-token"}
    finally:
        conn.close()


def test_app_token_validation_requires_token(monkeypatch):
    app = app_mod.App()
    app._mode = "clean"
    app._pulled_path = None
    app._build_inputs = (
        "token@gmail.com",
        "",
        "0123456789abcdef",
        3,
        "clean",
        None,
        1,
        "   ",
    )
    app._do_build()
    app._poll()
    assert app.screen == 1
    assert app.setup_error
    assert "oauth_token" in app.setup_message
