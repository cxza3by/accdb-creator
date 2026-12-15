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

    error = response.get("Error")
    if error:
        hint = _ERROR_HINTS.get(error, "Google отклонил вход.")
        raise AuthError(f"{hint} (код: {error})")

    master_token = response.get("Token", "")
    if not master_token:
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
