from __future__ import annotations

import pytest

from accdb_creator import auth


def test_login_success(monkeypatch):
    def fake_login(email, password, android_id, sdk_version=17):
        assert email == "u@gmail.com"
        assert password == "pw"
        assert android_id == "0123456789abcdef"
        return {
            "Email": "u@gmail.com",
            "Token": "oauth2rt_1/xyz",
            "SID": "sid",
            "LSID": "lsid",
            "firstName": "Test",
            "lastName": "User",
        }

    monkeypatch.setattr(auth.gpsoauth, "perform_master_login", fake_login)
    result = auth.login_with_password("u@gmail.com", "pw", "0123456789abcdef")
    assert result.master_token == "oauth2rt_1/xyz"
    assert result.sid == "sid"
    assert result.lsid == "lsid"


def test_login_error(monkeypatch):
    monkeypatch.setattr(
        auth.gpsoauth,
        "perform_master_login",
        lambda *a, **k: {"Error": "BadAuthentication"},
    )
    with pytest.raises(auth.AuthError) as exc_info:
        auth.login_with_password("u@gmail.com", "wrong", "0123456789abcdef")
    assert "BadAuthentication" in str(exc_info.value)
