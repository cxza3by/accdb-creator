"""Google authentication helper built on top of gpsoauth."""

from __future__ import annotations

from dataclasses import dataclass

import gpsoauth


class AuthError(Exception):
    """Raised when Google rejects the login or the network request fails."""


@dataclass
class LoginResult:
    email: str
    master_token: str
    sid: str | None
    lsid: str | None
    first_name: str | None
    last_name: str | None


_ERROR_HINTS = {
    "BadAuthentication": (
        "Неверный email или пароль. Если включена двухэтапная аутентификация, "
        "используйте пароль приложения Google."
    ),
    "NeedsBrowser": (
        "Google требует подтвердить вход через браузер. Создайте пароль приложения "
        "в настройках аккаунта Google и укажите его вместо обычного пароля."
    ),
    "CaptchaRequired": (
        "Google требует ввод капчи. Попробуйте позже или используйте пароль приложения."
    ),
    "NotVerified": "Аккаунт Google не подтверждён.",
    "TermsNotSigned": "Для аккаунта не приняты условия Google.",
    "AccountDisabled": "Аккаунт Google отключён.",
    "ServiceDisabled": "Доступ к сервису Google для аккаунта отключён.",
    "Unknown": "Google отклонил вход (Unknown).",
}

_TOKEN_ERROR_HINTS = {
    "BadAuthentication": (
        "OAuth-токен недействителен или уже истёк. Получите новый cookie "
        "oauth_token на accounts.google.com и повторите попытку."
    ),
    "NeedsBrowser": (
        "Google требует дополнительное подтверждение. Войдите заново и получите "
        "свежий cookie oauth_token."
    ),
    "CaptchaRequired": (
        "Google требует ввод капчи. Попробуйте позже или войдите по паролю приложения."
    ),
    "NotVerified": "Аккаунт Google не подтверждён.",
    "TermsNotSigned": "Для аккаунта не приняты условия Google.",
    "AccountDisabled": "Аккаунт Google отключён.",
    "ServiceDisabled": "Доступ к сервису Google для аккаунта отключён.",
    "Unknown": "Google отклонил вход по OAuth-токену (Unknown).",
}


def normalize_oauth_token(raw: str) -> str:
    """Accept either a bare token value or a pasted ``oauth_token=...; ...`` cookie string."""

    token = raw.strip().strip("\"'")
    if not token:
        return ""
    if ";" in token:
        for part in token.split(";"):
            part = part.strip()
            if part.startswith("oauth_token="):
                token = part.split("=", 1)[1].strip().strip("\"'")
                break
    if token.startswith("oauth_token="):
        token = token.split("=", 1)[1].strip().strip("\"'")
    return token.strip()


def _login_result(response: dict[str, str], email: str, *, token_mode: bool) -> LoginResult:
    error = response.get("Error")
    if error:
        hints = _TOKEN_ERROR_HINTS if token_mode else _ERROR_HINTS
        fallback = (
            "Google отклонил вход по OAuth-токену."
            if token_mode
            else "Google отклонил вход."
        )
        hint = hints.get(error, fallback)
        raise AuthError(f"{hint} (код: {error})")

    master_token = response.get("Token", "")
    if not master_token:
        if token_mode:
            raise AuthError(
                "Google не вернул master token. Проверьте oauth_token, email и Android ID."
            )
        raise AuthError(
            "Google не вернул master token. Проверьте email, пароль и Android ID."
        )

    return LoginResult(
        email=response.get("Email") or email,
        master_token=master_token,
        sid=response.get("SID") or None,
        lsid=response.get("LSID") or None,
        first_name=response.get("firstName") or None,
        last_name=response.get("lastName") or None,
    )


def login_with_password(
    email: str, password: str, android_id: str, *, sdk_version: int = 17
) -> LoginResult:
    """Log in to Google using gpsoauth and return the master token and SID/LSID."""

    try:
        response = gpsoauth.perform_master_login(
            email,
            password,
            android_id,
            sdk_version=sdk_version,
        )
    except Exception as exc:  # requests/SSL/OS errors
        raise AuthError(f"Сетевая ошибка при обращении к Google: {exc}") from exc

    return _login_result(response, email, token_mode=False)


def exchange_oauth_token(
    email: str, oauth_token: str, android_id: str, *, sdk_version: int = 17
) -> LoginResult:
    """Exchange a web ``oauth_token`` cookie for a Google master token."""

    token = normalize_oauth_token(oauth_token)
    if not token:
        raise AuthError("Введите значение cookie oauth_token.")

    try:
        response = gpsoauth.exchange_token(
            email,
            token,
            android_id,
            sdk_version=sdk_version,
        )
    except Exception as exc:  # requests/SSL/OS errors
        raise AuthError(f"Сетевая ошибка при обращении к Google: {exc}") from exc

    return _login_result(response, email, token_mode=True)
