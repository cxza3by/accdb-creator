"""ADB helpers: device detection and reading/replacing accounts.db."""

from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path

import adbutils

REMOTE_TMP_DIR = "/data/local/tmp"
REMOTE_DB_NEW = "/data/system/users/0/accounts.db"
REMOTE_DB_OLD = "/data/system/accounts.db"

_ANDROID_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")


class AdbError(Exception):
    """Raised for user-facing ADB/root problems."""


@dataclass
class DeviceInfo:
    serial: str
    release: str
    sdk: int
    android_id: str | None
    has_root: bool | None


def _ready_device(serial: str | None = None) -> adbutils.AdbDevice:
    try:
        infos = adbutils.adb.list()
    except Exception as exc:
        raise AdbError(
            "Не удалось запустить ADB. Убедитесь, что драйверы Android установлены "
            f"и отладка по USB включена. ({exc})"
        ) from exc

    ready = [info for info in infos if info.state == "device"]
    if serial:
        ready = [info for info in ready if info.serial == serial]
    if not ready:
        if infos and not serial:
            states = ", ".join(sorted({info.state for info in infos}))
            if "unauthorized" in states:
                raise AdbError(
                    "Телефон найден, но компьютер не авторизован. Подтвердите доступ "
                    "к отладке по USB на экране телефона."
                )
            if "offline" in states:
                raise AdbError(
                    "Телефон найден, но находится в состоянии offline. Переподключите USB."
                )
            raise AdbError(f"Устройство Android не готово (состояние: {states}).")
        raise AdbError(
            "Телефон Android не найден. Подключите его по USB и включите отладку по USB."
        )
    if len(ready) > 1:
        raise AdbError(
            "Подключено несколько устройств. Оставьте только одно или задайте ANDROID_SERIAL."
        )
    return adbutils.adb.device(serial=ready[0].serial)


def _shell(device: adbutils.AdbDevice, command: str, timeout: float = 30) -> str:
    try:
        output = device.shell(command, timeout=timeout)
        return output if isinstance(output, str) else output.decode("utf-8", "replace")
    except Exception as exc:
        raise AdbError(f"Ошибка выполнения команды ADB: {exc}") from exc


def _root_shell(device: adbutils.AdbDevice, command: str, timeout: float = 60) -> str:
    """Execute a shell command through ``su -c``."""

    # The device shell parses the command line, so quote the argument safely.
    return _shell(device, f"su -c {shlex.quote(command)}", timeout=timeout)


def check_root(device: adbutils.AdbDevice) -> bool:
    try:
        output = _root_shell(device, "id", timeout=45)
    except AdbError:
        return False
    return "uid=0" in output


def _require_root(device: adbutils.AdbDevice) -> None:
    if not check_root(device):
        raise AdbError(
            "Root-доступ недоступен. Убедитесь, что на телефоне есть root (su) "
            "и разрешите приложению/ADB доступ при появлении запроса."
        )


def _detect_android_id(device: adbutils.AdbDevice) -> str | None:
    candidates: list[str] = []

    def collect(output: str) -> None:
        value = output.strip().splitlines()[-1].strip() if output.strip() else ""
        if _ANDROID_ID_RE.match(value):
            candidates.append(value.lower())

    # Works on Android 4.2+ without root.
    try:
        collect(_shell(device, "settings get secure android_id", timeout=15))
    except AdbError:
        pass
    if candidates:
        return candidates[0]

    # Fallback for Android 2.x-4.1 via sqlite3 (requires root).
    try:
        output = _root_shell(
            device,
            "sqlite3 /data/data/com.android.providers.settings/databases/settings.db "
            "\"SELECT value FROM secure WHERE name='android_id'\"",
            timeout=20,
        )
        collect(output)
    except AdbError:
        pass
    if candidates:
        return candidates[0]

    # Some devices expose the value only through a root shell.
    try:
        output = _root_shell(device, "settings get secure android_id", timeout=15)
        collect(output)
    except AdbError:
        pass
    return candidates[0] if candidates else None


def detect_device(serial: str | None = None, *, include_root: bool = True) -> DeviceInfo:
    device = _ready_device(serial)
    sdk_raw = _shell(device, "getprop ro.build.version.sdk")
    release = _shell(device, "getprop ro.build.version.release")
    try:
        sdk = int(sdk_raw.strip().splitlines()[0])
    except (ValueError, IndexError) as exc:
        raise AdbError("Не удалось определить версию Android на устройстве.") from exc
    android_id = _detect_android_id(device)
    return DeviceInfo(
        serial=device.serial,
        release=release.strip() or str(sdk),
        sdk=sdk,
        android_id=android_id,
        has_root=check_root(device) if include_root else None,
    )


def _find_remote_db_path(device: adbutils.AdbDevice, *, must_exist: bool) -> str:
    for path in (REMOTE_DB_NEW, REMOTE_DB_OLD):
        try:
            output = _root_shell(device, f"[ -f {path} ] && echo YES || echo NO")
        except AdbError:
            output = ""
        if "YES" in output:
            return path
    if must_exist:
        raise AdbError(
            "В системе не найден accounts.db. Возможно, на телефоне ещё не создан "
            "ни один аккаунт или прошивка использует другое расположение."
        )
    # No database yet: prefer the per-user path when it exists, otherwise legacy.
    try:
        output = _root_shell(device, f"[ -d /data/system/users/0 ] && echo YES || echo NO")
    except AdbError:
        output = ""
    return REMOTE_DB_NEW if "YES" in output else REMOTE_DB_OLD


def pull_accounts_db(dest_path: str | Path, serial: str | None = None) -> str:
    """Copy accounts.db from the phone to ``dest_path`` via root. Returns its path."""

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    device = _ready_device(serial)
    _require_root(device)
    remote = _find_remote_db_path(device, must_exist=True)
    stamp = f"{time.time_ns()}"
    temp_remote = f"{REMOTE_TMP_DIR}/accdb_pull_{stamp}.db"
    try:
        output = _root_shell(
            device,
            f"cp {remote} {temp_remote} && chmod 666 {temp_remote} && echo ACCDB_OK",
        )
        if "ACCDB_OK" not in output:
            raise AdbError(
                "Не удалось скопировать accounts.db. Проверьте root-доступ и свободное место."
            )
        device.sync.pull(temp_remote, str(dest_path))
    except AdbError:
        raise
    except Exception as exc:
        raise AdbError(f"Не удалось забрать accounts.db с телефона: {exc}") from exc
    finally:
        try:
            _root_shell(device, f"rm -f {temp_remote}", timeout=15)
        except AdbError:
            pass
    if not dest_path.exists() or dest_path.stat().st_size == 0:
        raise AdbError("Полученный с телефона файл accounts.db пуст или не был скопирован.")
    return str(dest_path)


def push_accounts_db(local_path: str | Path, serial: str | None = None) -> tuple[str, bool]:
    """Replace accounts.db on the phone and reboot it.

    Returns ``(remote_path, reboot_sent)``.
    """

    local_path = Path(local_path)
    if not local_path.exists() or local_path.stat().st_size == 0:
        raise AdbError("Локальный файл accounts.db не найден.")
    device = _ready_device(serial)
    _require_root(device)
    remote = _find_remote_db_path(device, must_exist=False)
    stamp = f"{time.time_ns()}"
    temp_remote = f"{REMOTE_TMP_DIR}/accdb_upload_{stamp}.db"

    try:
        device.sync.push(str(local_path), temp_remote)
    except Exception as exc:
        raise AdbError(f"Не удалось загрузить файл на телефон: {exc}") from exc

    backup_remote = f"{REMOTE_TMP_DIR}/accounts.db.backup-{stamp}"
    command = (
        f"[ -f {remote} ] && cp {remote} {backup_remote} && chmod 666 {backup_remote}; "
        f"rm -f {remote}-journal {remote}-wal {remote}-shm {remote}.new; "
        f"( cp {temp_remote} {remote}.new && chown system:system {remote}.new "
        f"&& chmod 660 {remote}.new "
        f"&& (restorecon {remote}.new 2>/dev/null || true) "
        f"&& mv -f {remote}.new {remote} "
        f"&& chown system:system {remote} && chmod 660 {remote} "
        f"&& (restorecon {remote} 2>/dev/null || true) "
        f"&& rm -f {temp_remote} {remote}-journal {remote}-wal {remote}-shm "
        f"&& sync && echo ACCDB_OK ) || echo ACCDB_FAIL"
    )
    try:
        output = _root_shell(device, command, timeout=90)
    except AdbError as exc:
        raise AdbError(f"Не удалось заменить accounts.db на телефоне: {exc}") from exc
    if "ACCDB_OK" not in output:
        raise AdbError(
            "Не удалось заменить accounts.db на телефоне. Проверьте root-доступ."
        )

    reboot_sent = False
    try:
        _shell(device, "reboot", timeout=10)
        reboot_sent = True
    except AdbError:
        try:
            _root_shell(device, "reboot", timeout=10)
            reboot_sent = True
        except AdbError:
            reboot_sent = False

    return remote, reboot_sent
