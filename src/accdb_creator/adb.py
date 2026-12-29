"""ADB helpers: device detection and reading/replacing accounts.db."""

from __future__ import annotations

import posixpath
import re
import shlex
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import adbutils

REMOTE_TMP_DIR = "/data/local/tmp"
REMOTE_DB_NEW = "/data/system/users/0/accounts.db"
REMOTE_DB_OLD = "/data/system/accounts.db"

_DEVICE_SH = "/system/bin/sh"
_ROOT_UID_RE = re.compile(r"\buid=0(?:\D|$)")
_RC_LINE_RE = re.compile(r"^__ACCDB_RC__(\d+)__[ \t]*(?:\n|$)", re.MULTILINE)
_DB_PATH_RE = re.compile(r"^ACCDB_DB_PATH=(\S+)\s*$", re.MULTILINE)
_ANDROID_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")

# Order matters: standard -c, interactive su fed via stdin (like manual `su`),
# then legacy su syntax variants.
_SU_MODES = ("c", "stdin", "root_c", "0_c")
_SU_SEARCH_PATHS = (
    "/system/xbin/su",
    "/system/bin/su",
    "/sbin/su",
    "/su/bin/su",
    "/su/xbin/su",
    "/vendor/bin/su",
)

_ROOT_HELP = (
    "Разблокируйте экран телефона и разрешите root для «Shell» (ADB) в менеджере root "
    "(SuperSU / Magisk / Superuser). Либо откройте adb shell, введите su и подтвердите "
    "запрос на телефоне. В CyanogenMod/LineageOS включите root для «Приложения и ADB»."
)

# serial -> verified (su_binary, mode)
_ROOT_STRATEGY_CACHE: dict[str, tuple[str, str]] = {}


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


def _normalize_out(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _shell(device: adbutils.AdbDevice, command: str, timeout: float = 30) -> str:
    try:
        output = device.shell(command, timeout=timeout)
        if isinstance(output, str):
            return output
        return output.decode("utf-8", "replace")
    except Exception as exc:
        raise AdbError(f"Ошибка выполнения команды ADB: {exc}") from exc


def _cache_key(device: adbutils.AdbDevice) -> str:
    return str(getattr(device, "serial", None) or "default")


def _su_binaries(device: adbutils.AdbDevice) -> list[str]:
    paths = " ".join(shlex.quote(p) for p in _SU_SEARCH_PATHS)
    probe = (
        f"for p in $(command -v su 2>/dev/null || which su 2>/dev/null) {paths}; do "
        '[ -x "$p" ] && echo "$p"; done'
    )
    found: list[str] = []
    try:
        out = _normalize_out(_shell(device, probe, timeout=15))
        for line in out.splitlines():
            value = line.strip()
            if value.startswith("/") and value not in found:
                found.append(value)
    except AdbError:
        pass
    for value in ("su", *_SU_SEARCH_PATHS):
        if value not in found:
            found.append(value)
    return found


def _is_root_shell(device: adbutils.AdbDevice) -> bool:
    """True if the plain ADB shell already runs as root (uid=0, e.g. adbd as root)."""

    for cmd in ("id", "id -u", "whoami"):
        try:
            out = _normalize_out(_shell(device, cmd, timeout=10))
        except AdbError:
            continue
        for line in out.splitlines():
            value = line.strip()
            if not value:
                continue
            if value.startswith("uid="):
                if _ROOT_UID_RE.search(value):
                    return True
                break
            if value == "0":
                return True
            if value.lower() == "root":
                return True
            # Unexpected first token (e.g. toolbox usage error) -> try next probe.
            break
    return False


def _su_run_command(su_bin: str, mode: str, inner: str) -> str:
    if mode == "direct":
        return inner
    quoted_su = shlex.quote(su_bin)
    if mode == "c":
        return f"{quoted_su} -c {shlex.quote(inner)}"
    if mode == "root_c":
        return f"{quoted_su} root -c {shlex.quote(inner)}"
    if mode == "0_c":
        return f"{quoted_su} 0 -c {shlex.quote(inner)}"
    if mode == "stdin":
        delim = f"__ACCDB_STDIN_{uuid.uuid4().hex[:12]}__"
        return f"cat <<'{delim}' | {quoted_su}\n{inner}\nexit\n{delim}"
    raise ValueError(f"Unknown su mode: {mode}")


def _probe_root(
    device: adbutils.AdbDevice, su_bin: str, mode: str, timeout: float = 20
) -> tuple[bool, str]:
    if mode == "direct":
        if _is_root_shell(device):
            return True, "adb shell уже работает от root (uid=0), su не нужен"
        return False, "adb shell не под root (uid != 0)"

    command = _su_run_command(su_bin, mode, "id")
    try:
        out = _normalize_out(_shell(device, command, timeout=timeout))
    except AdbError as exc:
        return False, f"{su_bin} ({mode}): {exc}"
    if _ROOT_UID_RE.search(out):
        return True, out
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    detail = " | ".join(lines[-3:])[:200] if lines else "пустой ответ от su"
    return False, f"{su_bin} ({mode}): {detail}"


def _ordered_strategies(device: adbutils.AdbDevice) -> list[tuple[str, str]]:
    su_bins = _su_binaries(device)
    cached = _ROOT_STRATEGY_CACHE.get(_cache_key(device))
    # If adbd itself is already root, run directly and never touch su.
    pairs: list[tuple[str, str]] = []
    if cached and cached[1] != "direct":
        pairs.append(cached)
        pairs.append(("", "direct"))
        if cached[0] not in su_bins:
            su_bins.insert(0, cached[0])
    else:
        pairs.append(("", "direct"))
    for su_bin in su_bins:
        for mode in _SU_MODES:
            if (su_bin, mode) not in pairs:
                pairs.append((su_bin, mode))
    return pairs


def _ensure_root_strategy(
    device: adbutils.AdbDevice,
    *,
    force_refresh: bool = False,
    verify_cached: bool = True,
) -> tuple[str, str]:
    key = _cache_key(device)
    cached = None if force_refresh else _ROOT_STRATEGY_CACHE.get(key)
    if cached is not None:
        if not verify_cached:
            return cached
        ok, _ = _probe_root(device, cached[0], cached[1])
        if ok:
            return cached
    _ROOT_STRATEGY_CACHE.pop(key, None)

    details: list[str] = []
    for su_bin, mode in _ordered_strategies(device):
        ok, detail = _probe_root(device, su_bin, mode)
        if ok:
            _ROOT_STRATEGY_CACHE[key] = (su_bin, mode)
            return su_bin, mode
        if detail not in details and len(details) < 6:
            details.append(detail)

    suffix = f"\nОтвет устройства: {'; '.join(details)}" if details else ""
    raise AdbError(f"Root-доступ недоступен. {_ROOT_HELP}{suffix}")


def _wrap_root_runner(script: str) -> str:
    body = script.strip()
    return (
        "#!/system/bin/sh\n"
        "PATH=/sbin:/system/sbin:/system/bin:/system/xbin:/su/bin:/su/xbin:/vendor/bin:$PATH\n"
        "export PATH\n"
        "__accdb_uid=$(id -u 2>/dev/null)\n"
        'if [ "$__accdb_uid" != "0" ]; then\n'
        '    case "$(id 2>/dev/null)" in\n'
        "        *uid=0*) __accdb_uid=0 ;;\n"
        "    esac\n"
        "fi\n"
        'if [ "$__accdb_uid" != "0" ]; then\n'
        '    echo "__ACCDB_NOT_ROOT__"\n'
        '    echo "__ACCDB_RC__77__"\n'
        "    exit 0\n"
        "fi\n"
        "(\n"
        f"{body}\n"
        ")\n"
        "__accdb_rc=$?\n"
        'echo "__ACCDB_RC__${__accdb_rc}__"\n'
    )


def _parse_runner_output(output: str) -> tuple[int | None, str]:
    norm = _normalize_out(output)
    matches = list(_RC_LINE_RE.finditer(norm))
    if not matches:
        return None, norm.strip()
    last = matches[-1]
    clean = norm[: last.start()] + norm[last.end() :]
    clean = clean.replace("__ACCDB_NOT_ROOT__", "").strip()
    return int(last.group(1)), clean


def _run_root_script(
    device: adbutils.AdbDevice, script: str, timeout: float = 90
) -> tuple[int, str]:
    """Run a shell script as root (uid=0) and return ``(exit_code, output)``.

    The script is uploaded to ``/data/local/tmp`` (avoiding ``su -c`` quoting and
    length limits) and only executes if ``id`` inside the script reports uid 0.
    """

    remote_script = f"{REMOTE_TMP_DIR}/accdb_cmd_{uuid.uuid4().hex}.sh"
    runner = _wrap_root_runner(script).encode("utf-8")
    try:
        device.sync.push(runner, remote_script, mode=0o755, check=True)
    except Exception as exc:
        raise AdbError(f"Не удалось передать команду на телефон через ADB: {exc}") from exc

    inner = f"{_DEVICE_SH} {shlex.quote(remote_script)} 2>&1"
    last_detail = ""
    try:
        for attempt in range(2):
            su_bin, mode = _ensure_root_strategy(
                device,
                force_refresh=attempt > 0,
                verify_cached=False,
            )
            command = _su_run_command(su_bin, mode, inner)
            try:
                out = _shell(device, command, timeout=timeout)
            except AdbError as exc:
                last_detail = str(exc)
                continue
            rc, clean = _parse_runner_output(out)
            if rc is not None and rc != 77:
                return rc, clean
            last_detail = clean or "su не вернул код выполнения скрипта"
    finally:
        try:
            _shell(device, f"rm -f {shlex.quote(remote_script)}", timeout=15)
        except AdbError:
            pass

    raise AdbError(
        f"Команда root не выполнилась ({last_detail[:400]}). {_ROOT_HELP}"
    )


def _root_shell(device: adbutils.AdbDevice, command: str, timeout: float = 60) -> str:
    rc, out = _run_root_script(device, command, timeout=timeout)
    if rc != 0:
        raise AdbError(_format_clean_error(out))
    return out


def check_root(device: adbutils.AdbDevice) -> bool:
    try:
        _ensure_root_strategy(device)
        return True
    except AdbError:
        return False


def _require_root(device: adbutils.AdbDevice) -> None:
    _ensure_root_strategy(device)


def _format_clean_error(out: str, max_len: int = 1200) -> str:
    lines = [line.strip() for line in _normalize_out(out).splitlines() if line.strip()]
    text = "\n".join(lines[-12:]).strip()
    if not text:
        return "устройство не вернуло подробностей ошибки"
    return text[-max_len:]


def _cleanup_tmp(device: adbutils.AdbDevice, remote_path: str) -> None:
    try:
        _shell(device, f"rm -f {shlex.quote(remote_path)}", timeout=15)
    except AdbError:
        pass


def _detect_android_id(device: adbutils.AdbDevice) -> str | None:
    candidates: list[str] = []

    def collect(output: str) -> None:
        lines = [
            line.strip()
            for line in _normalize_out(output).splitlines()
            if _ANDROID_ID_RE.match(line.strip())
        ]
        if lines:
            candidates.append(lines[-1].lower())

    # Works on Android 4.2+ without root.
    try:
        collect(_shell(device, "settings get secure android_id", timeout=15))
    except AdbError:
        pass
    if candidates:
        return candidates[0]

    # Fallback for Android 2.x-4.1 via sqlite3 (requires root).
    try:
        collect(
            _root_shell(
                device,
                'if command -v sqlite3 >/dev/null 2>&1; then '
                'sqlite3 /data/data/com.android.providers.settings/databases/settings.db '
                '"SELECT value FROM secure WHERE name=\'android_id\'"; fi',
                timeout=25,
            )
        )
    except AdbError:
        pass
    if candidates:
        return candidates[0]

    try:
        collect(_root_shell(device, "settings get secure android_id", timeout=20))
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


def pull_accounts_db(dest_path: str | Path, serial: str | None = None) -> str:
    """Copy accounts.db from the phone to ``dest_path`` via root. Returns its path."""

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    device = _ready_device(serial)
    stamp = f"{time.time_ns()}"
    temp_remote = f"{REMOTE_TMP_DIR}/accdb_pull_{stamp}.db"

    new_q = shlex.quote(REMOTE_DB_NEW)
    old_q = shlex.quote(REMOTE_DB_OLD)
    tmp_q = shlex.quote(temp_remote)
    script = (
        "src=''\n"
        f"if [ -f {new_q} ]; then src={new_q}\n"
        f"elif [ -f {old_q} ]; then src={old_q}\n"
        'else echo "ERR: accounts.db не найден ни в /data/system/users/0, ни в /data/system"; exit 20; fi\n'
        f"rm -f {tmp_q}\n"
        f'if ! cp "$src" {tmp_q}; then\n'
        '    echo "ERR: не удалось скопировать $src"\n'
        "    exit 21\n"
        "fi\n"
        f"chmod 0644 {tmp_q} 2>/dev/null || chmod 0666 {tmp_q} || "
        '{ echo "ERR: chmod копии не удался"; exit 22; }\n'
        'echo "ACCDB_DB_PATH=$src"\n'
    )
    try:
        rc, out = _run_root_script(device, script, timeout=60)
        if rc != 0:
            raise AdbError(
                "Не удалось скопировать accounts.db на телефоне:\n"
                f"{_format_clean_error(out)}"
            )
        device.sync.pull(temp_remote, str(dest_path))
    except AdbError:
        raise
    except Exception as exc:
        raise AdbError(f"Не удалось забрать accounts.db с телефона: {exc}") from exc
    finally:
        _cleanup_tmp(device, temp_remote)

    if not dest_path.exists() or dest_path.stat().st_size == 0:
        raise AdbError("Полученный с телефона файл accounts.db пуст или не был скопирован.")
    return str(dest_path)


def _build_push_script(
    temp_remote: str, backup_remote: str, expected_size: int
) -> str:
    """Overwrite accounts.db in place via cp/cat (never mv across partitions).

    `mv` between filesystems fails on older toolbox implementations (EXDEV), while
    `cp` / `cat >` write directly into the target file and then we delete the
    temporary upload copy.
    """

    src = shlex.quote(temp_remote)
    bak = shlex.quote(backup_remote)
    new_q = shlex.quote(REMOTE_DB_NEW)
    old_q = shlex.quote(REMOTE_DB_OLD)
    new_dir_q = shlex.quote(posixpath.dirname(REMOTE_DB_NEW))
    return f"""src={src}
dst=''
bak={bak}
expected={int(expected_size)}
if [ -f {new_q} ]; then
    dst={new_q}
elif [ -f {old_q} ]; then
    dst={old_q}
elif [ -d {new_dir_q} ]; then
    dst={new_q}
else
    dst={old_q}
fi
echo "ACCDB_DB_PATH=$dst"

set -- $(wc -c < "$src")
got=${{1:-0}}
if [ "$got" -ne "$expected" ]; then
    echo "ERR: загруженный на телефон файл повреждён (размер $got вместо $expected)"
    exit 30
fi

if [ -f "$dst" ]; then
    if cp "$dst" "$bak"; then
        chmod 0644 "$bak" 2>/dev/null || chmod 0666 "$bak" 2>/dev/null || true
        echo "ACCDB_BACKUP=$bak"
    else
        echo "WARN: резервная копия не создана, продолжаем"
    fi
fi

if command -v stop >/dev/null 2>&1; then
    stop >/dev/null 2>&1 || true
    sleep 2
fi

rm -f "$dst-journal" "$dst-wal" "$dst-shm"

installed=0
if cp "$src" "$dst"; then
    installed=1
else
    echo "WARN: cp не удался, пробуем записать через cat"
    if cat "$src" > "$dst"; then
        installed=1
    fi
fi

if [ "$installed" -ne 1 ]; then
    echo "ERR: не удалось записать файл в $dst (cp и cat завершились ошибкой)"
    exit 31
fi

if chown system:system "$dst"; then
    :
elif chown 1000:1000 "$dst"; then
    :
else
    echo "ERR: не удалось задать владельца system:system (chown)"
    exit 32
fi

if chmod 0660 "$dst"; then
    :
elif chmod 660 "$dst"; then
    :
else
    echo "ERR: не удалось задать права 0660 (chmod)"
    exit 33
fi

if command -v restorecon >/dev/null 2>&1; then
    restorecon "$dst" >/dev/null 2>&1 || true
fi

rm -f "$dst-journal" "$dst-wal" "$dst-shm"
rm -f "$src"
sync

if [ ! -f "$dst" ]; then
    echo "ERR: итоговый файл $dst не найден после записи"
    exit 34
fi
set -- $(wc -c < "$dst")
final_size=${{1:-0}}
if [ "$final_size" -ne "$expected" ]; then
    echo "ERR: размер записанного файла не совпадает ($final_size вместо $expected)"
    exit 35
fi
echo "ACCDB_OK"
"""


def _reboot_device(device: adbutils.AdbDevice) -> bool:
    # 1. Native ADB transport reboot (exactly what `adb reboot` does; handled by adbd).
    try:
        conn = device.open_transport(timeout=10)
        try:
            conn.send_command("reboot:")
            try:
                conn.check_okay()
            except Exception:
                # adbd may close the socket immediately while rebooting.
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return True
    except Exception:
        pass

    # 2. Shell reboot command.
    try:
        _shell(device, "reboot", timeout=10)
        return True
    except AdbError:
        pass

    # 3. Root reboot slightly delayed so the script can report its exit code first.
    try:
        rc, _ = _run_root_script(
            device,
            "( sleep 1; reboot ) >/dev/null 2>&1 &\necho REBOOT_SCHEDULED",
            timeout=20,
        )
        return rc == 0
    except AdbError:
        return False


def push_accounts_db(local_path: str | Path, serial: str | None = None) -> tuple[str, bool]:
    """Replace accounts.db on the phone via root and reboot it.

    Returns ``(remote_path, reboot_sent)``.
    """

    local_path = Path(local_path)
    if not local_path.exists() or local_path.stat().st_size == 0:
        raise AdbError("Локальный файл accounts.db не найден или пуст.")
    with local_path.open("rb") as fh:
        header = fh.read(16)
    if header != b"SQLite format 3\x00":
        raise AdbError("Локальный файл accounts.db не является базой SQLite.")

    expected_size = local_path.stat().st_size
    device = _ready_device(serial)
    stamp = f"{time.time_ns()}"
    temp_remote = f"{REMOTE_TMP_DIR}/accdb_upload_{stamp}.db"
    backup_remote = f"{REMOTE_TMP_DIR}/accounts.db.backup-{stamp}"

    try:
        device.sync.push(str(local_path), temp_remote, mode=0o644, check=True)
    except Exception as exc:
        _cleanup_tmp(device, temp_remote)
        raise AdbError(f"Не удалось загрузить файл на телефон: {exc}") from exc

    script = _build_push_script(temp_remote, backup_remote, expected_size)
    try:
        rc, out = _run_root_script(device, script, timeout=120)
    except AdbError as exc:
        _cleanup_tmp(device, temp_remote)
        raise AdbError(str(exc)) from exc
    finally:
        _cleanup_tmp(device, temp_remote)

    match = _DB_PATH_RE.search(_normalize_out(out))
    remote = match.group(1) if match else REMOTE_DB_OLD
    if rc != 0:
        raise AdbError(f"Запись файла на устройство не выполнена:\n{_format_clean_error(out)}")

    reboot_sent = _reboot_device(device)
    return remote, reboot_sent
