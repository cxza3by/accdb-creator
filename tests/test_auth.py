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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("abc123", "abc123"),
        ("  \"abc123\"  ", "abc123"),
        ("oauth_token=abc%2F123=; Path=/; Secure", "abc%2F123="),
        ("SID=xyz; oauth_token=abc; HSID=1", "abc"),
        ("", ""),
    ],
)
def test_normalize_oauth_token(raw, expected):
    assert auth.normalize_oauth_token(raw) == expected


def test_exchange_oauth_token_success(monkeypatch):
    def fake_exchange(email, token, android_id, sdk_version=17):
        assert email == "u@gmail.com"
        assert token == "oauth-secret"
        assert android_id == "0123456789abcdef"
        return {
            "Email": "u@gmail.com",
            "Token": "oauth2rt_1/token",
            "SID": "sid",
            "LSID": "lsid",
        }

    monkeypatch.setattr(auth.gpsoauth, "exchange_token", fake_exchange)
    result = auth.exchange_oauth_token(
        "u@gmail.com",
        "oauth_token=oauth-secret; Path=/",
        "0123456789abcdef",
    )
    assert result.master_token == "oauth2rt_1/token"
    assert result.sid == "sid"
    assert result.lsid == "lsid"


def test_exchange_oauth_token_error(monkeypatch):
    monkeypatch.setattr(
        auth.gpsoauth,
        "exchange_token",
        lambda *a, **k: {"Error": "BadAuthentication"},
    )
    with pytest.raises(auth.AuthError) as exc_info:
        auth.exchange_oauth_token("u@gmail.com", "expired", "0123456789abcdef")
    message = str(exc_info.value)
    assert "OAuth-токен" in message
    assert "BadAuthentication" in message


def test_exchange_oauth_token_empty():
    with pytest.raises(auth.AuthError):
        auth.exchange_oauth_token("u@gmail.com", "   ", "0123456789abcdef")
