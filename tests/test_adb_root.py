from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from accdb_creator import adb, db


def _find_git_sh() -> str | None:
    candidates = [
        Path(r"C:\Program Files\Git\bin\sh.exe"),
        Path(r"C:\Program Files\Git\usr\bin\sh.exe"),
    ]
    for path in candidates:
        if path.exists():
            return str(path)
    found = shutil.which("sh")
    if found and "system32" not in found.lower():
        return found
    return None


SH_EXE = _find_git_sh()
needs_sh = pytest.mark.skipif(SH_EXE is None, reason="Git sh.exe is required")


def _write_script(path: Path, content: str) -> None:
    data = content.strip() + "\n"
    path.write_bytes(data.replace("\r\n", "\n").encode("utf-8"))


FAKE_SU = r"""#!/bin/sh
mode=$(cat "$FAKE_SU_STATE/mode.txt" 2>/dev/null || echo normal)
echo "$0 $*" >> "$FAKE_SU_STATE/calls.log"
export FAKE_ROOT=1
case "$mode" in
    exit255)
        exit 255
        ;;
    deny)
        echo "su: root manager denied request" >&2
        exit 1
        ;;
    stdin_only)
        if [ -n "$1" ]; then
            echo "su: options are not supported, run su interactively" >&2
            exit 1
        fi
        exec sh
        ;;
    root_c)
        if [ "$1" = "root" ] && [ "$2" = "-c" ] && [ -n "$3" ]; then
            exec sh -c "$3"
        fi
        echo "su: usage: su root -c command" >&2
        exit 1
        ;;
    fake_root)
        unset FAKE_ROOT
        if [ "$1" = "-c" ]; then
            exec sh -c "$2"
        fi
        exec sh
        ;;
    *)
        if [ "$1" = "-c" ]; then
            exec sh -c "$2"
        fi
        exec sh
        ;;
esac
"""

FAKE_ID = r"""#!/bin/sh
if [ "$FAKE_ROOT" = "1" ] || [ -f "$FAKE_SU_STATE/adbd_root" ]; then
    if [ "$1" = "-u" ]; then echo 0; else echo "uid=0(root) gid=0(root) groups=0(root)"; fi
else
    if [ "$1" = "-u" ]; then echo 2000; else echo "uid=2000(shell) gid=2000(shell)"; fi
fi
"""

FAKE_CHOWN = r"""#!/bin/sh
echo "$*" >> "$FAKE_SU_STATE/chown.log"
if [ -f "$FAKE_SU_STATE/fail_chown" ]; then
    echo "chown: simulated permission denied on device" >&2
    exit 1
fi
exit 0
"""

FAKE_STOP = r"""#!/bin/sh
echo "stop" >> "$FAKE_SU_STATE/stop.log"
exit 0
"""

FAKE_SLEEP = "#!/bin/sh\nexit 0"

FAKE_MV_FAIL = r"""#!/bin/sh
echo "$*" >> "$FAKE_SU_STATE/mv.log"
echo "mv: cannot move: Cross-device link" >&2
exit 1
"""


class _FakeTransportConn:
    def __init__(self, owner: "FakeDevice") -> None:
        self.owner = owner
        self.commands: list[str] = []

    def send_command(self, cmd: str) -> None:
        self.commands.append(cmd)
        if cmd.startswith("reboot"):
            self.owner.transport_reboots += 1

    def check_okay(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakeSync:
    def __init__(self, device: "FakeDevice") -> None:
        self.device = device

    def push(self, src, dst, mode=0o755, check=False):
        if isinstance(src, (bytes, bytearray)):
            data = bytes(src)
        else:
            data = Path(src).read_bytes()
        target = self.device.to_win_path(str(dst))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.device.pushed.append(str(dst))
        return len(data)

    def pull(self, src, dst, exist_ok=False):
        source = self.device.to_win_path(str(src))
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        Path(dst).write_bytes(data)
        return len(data)


class FakeDevice:
    def __init__(self, root_dir: Path, posix_root: str, state_dir: Path, sh_exe: str):
        self.serial = "FAKESERIAL"
        self.root_dir = root_dir
        self.posix_root = posix_root
        self.state_dir = state_dir
        self.sh_exe = sh_exe
        self.pushed: list[str] = []
        self.transport_reboots = 0
        self.sync = _FakeSync(self)
        self.shell_calls: list[str] = []

    def to_win_path(self, posix_path: str) -> Path:
        # Convert MSYS paths back to native Windows paths via cygpath -w.
        escaped = posix_path.replace("'", "'\\''")
        out = subprocess.run(
            [self.sh_exe, "-c", f"cygpath -w '{escaped}'"],
            capture_output=True,
            check=True,
        ).stdout
        return Path(out.decode("utf-8").strip())

    def shell(self, cmd, timeout=30, **kwargs):
        self.shell_calls.append(cmd)
        env = os.environ.copy()
        posix_state = self._to_posix(self.state_dir)
        env["FAKE_SU_STATE"] = posix_state
        proc = subprocess.run(
            [self.sh_exe, "-c", cmd],
            cwd=str(self.root_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout or 30,
        )
        return proc.stdout.decode("utf-8", "replace")

    def _to_posix(self, win_path: Path) -> str:
        out = subprocess.run(
            [self.sh_exe, "-c", f"cygpath '{str(win_path).replace(chr(92), '/')}'"],
            capture_output=True,
            check=True,
        ).stdout
        return out.decode("utf-8").strip()

    def open_transport(self, timeout=10):
        return _FakeTransportConn(self)


class SandboxEnv:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sh_exe: str):
        self.root_dir = tmp_path / "android_sandbox"
        self.tmp_dir = self.root_dir / "local_tmp"
        self.legacy_dir = self.root_dir / "system"
        self.new_dir = self.root_dir / "users0"
        self.state_dir = self.root_dir / "state"
        self.stub_bin = self.root_dir / "stub_bin"
        for directory in (
            self.tmp_dir,
            self.legacy_dir,
            self.state_dir,
            self.stub_bin,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.sh_exe = sh_exe
        self.posix_root = self._to_posix(self.root_dir)
        monkeypatch.setattr(adb, "REMOTE_TMP_DIR", self._to_posix(self.tmp_dir))
        monkeypatch.setattr(adb, "REMOTE_DB_OLD", self._to_posix(self.legacy_dir / "accounts.db"))
        monkeypatch.setattr(
            adb, "REMOTE_DB_NEW", self._to_posix(self.new_dir / "accounts.db")
        )
        monkeypatch.setattr(adb, "_DEVICE_SH", "sh")
        monkeypatch.setattr(adb, "_ROOT_STRATEGY_CACHE", {})

        (self.state_dir / "mode.txt").write_text("normal\n", encoding="utf-8")
        _write_script(self.stub_bin / "su", FAKE_SU)
        _write_script(self.stub_bin / "id", FAKE_ID)
        _write_script(self.stub_bin / "chown", FAKE_CHOWN)
        _write_script(self.stub_bin / "stop", FAKE_STOP)
        _write_script(self.stub_bin / "sleep", FAKE_SLEEP)

        self.device = FakeDevice(
            self.root_dir, self.posix_root, self.state_dir, sh_exe
        )
        posix_stub = self._to_posix(self.stub_bin)

        orig_shell = self.device.shell

        def shell_with_path(cmd, timeout=30, **kwargs):
            export_cmd = (
                f"export FAKE_SU_STATE='{self._to_posix(self.state_dir)}'; "
                f"export PATH='{posix_stub}':$PATH; "
            )
            return orig_shell(export_cmd + cmd, timeout=timeout, **kwargs)

        self.device.shell = shell_with_path  # type: ignore[method-assign]

        def ready_device(serial=None):
            return self.device

        monkeypatch.setattr(adb, "_ready_device", ready_device)

    def _to_posix(self, win_path: Path) -> str:
        out = subprocess.run(
            [self.sh_exe, "-c", f"cygpath '{str(win_path).replace(chr(92), '/')}'"],
            capture_output=True,
            check=True,
        ).stdout
        return out.decode("utf-8").strip()

    def set_su_mode(self, mode: str) -> None:
        (self.state_dir / "mode.txt").write_text(mode + "\n", encoding="utf-8")

    def make_local_db(self, name: str = "new_accounts.db") -> Path:
        path = self.root_dir / name
        db.create_template(path, 4)
        db.apply_account(
            path,
            db_version=4,
            email="test@gmail.com",
            master_token="oauth2rt_1/test",
            sid="sid1",
            lsid="lsid1",
        )
        return path


# ---------------------------------------------------------------- Pure unit tests


def test_su_run_command_modes():
    assert adb._su_run_command("/system/xbin/su", "c", "id") == (
        "/system/xbin/su -c id"
    )
    inner = 'cp "a b" "c" && echo "it\'s ok"'
    cmd_c = adb._su_run_command("su", "c", inner)
    assert "su -c " in cmd_c
    cmd_root = adb._su_run_command("su", "root_c", inner)
    assert cmd_root.startswith("su root -c ")
    cmd_0 = adb._su_run_command("su", "0_c", inner)
    assert cmd_0.startswith("su 0 -c ")

    cmd_stdin = adb._su_run_command("su", "stdin", inner)
    lines = cmd_stdin.splitlines()
    assert lines[0].startswith("cat <<'") and lines[0].endswith("' | su")
    delim = lines[0][len("cat <<'") : -len("' | su")]
    assert lines[1] == inner
    assert lines[2] == "exit"
    assert lines[-1] == delim


def test_parse_runner_output_crlf_and_banners():
    raw = "su banner\r\nfirst line\r\n__ACCDB_RC__0__\r\nprompt> "
    rc, clean = adb._parse_runner_output(raw)
    assert rc == 0
    assert clean == "su banner\nfirst line\nprompt>"

    rc_missing, clean_missing = adb._parse_runner_output("Permission denied")
    assert rc_missing is None
    assert "Permission denied" in clean_missing


def test_push_rejects_missing_and_non_sqlite(tmp_path, monkeypatch):
    class ExplodingDevice:
        def __getattr__(self, name):
            raise AssertionError("device must not be touched for invalid local file")

    monkeypatch.setattr(adb, "_ready_device", lambda serial=None: ExplodingDevice())

    with pytest.raises(adb.AdbError, match="не найден"):
        adb.push_accounts_db(tmp_path / "missing.db")

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a sqlite database at all")
    with pytest.raises(adb.AdbError, match="SQLite"):
        adb.push_accounts_db(bad)


# ------------------------------------------- Shell integration tests with fake su


@needs_sh
def test_push_replaces_legacy_db_cleans_journals_and_reboots(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    legacy_win = env.legacy_dir / "accounts.db"
    legacy_win.write_bytes(b"old-database-bytes")
    for suffix in ("-journal", "-wal", "-shm"):
        (env.legacy_dir / f"accounts.db{suffix}").write_bytes(b"stale")

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)

    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True
    assert legacy_win.read_bytes() == local_db.read_bytes()
    for suffix in ("-journal", "-wal", "-shm"):
        assert not (env.legacy_dir / f"accounts.db{suffix}").exists()
    # Old database backed up into REMOTE_TMP_DIR.
    backups = list(env.tmp_dir.glob("accounts.db.backup-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"old-database-bytes"
    # Temporary upload and helper scripts cleaned up.
    assert not list(env.tmp_dir.glob("accdb_upload_*.db"))
    assert not list(env.tmp_dir.glob("accdb_cmd_*.sh"))
    assert (env.state_dir / "stop.log").exists()
    assert env.device.transport_reboots == 1
    assert "system:system" in (env.state_dir / "chown.log").read_text()


@needs_sh
def test_push_activates_root_via_interactive_su_stdin(tmp_path, monkeypatch):
    """User's case: `su -c` fails, root only activates by entering interactive `su`."""
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.set_su_mode("stdin_only")
    legacy_win = env.legacy_dir / "accounts.db"
    legacy_win.write_bytes(b"previous")

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)

    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True
    assert legacy_win.read_bytes() == local_db.read_bytes()
    calls = (env.state_dir / "calls.log").read_text()
    # `su -c` was tried and rejected, then interactive `su` (no args) succeeded.
    assert " -c " in calls


@needs_sh
def test_push_finds_su_outside_noninteractive_path(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    # Move su out of PATH into a custom xbin-like directory.
    custom_dir = env.root_dir / "custom_xbin"
    custom_dir.mkdir()
    su_path = custom_dir / "su"
    shutil.move(str(env.stub_bin / "su"), str(su_path))
    monkeypatch.setattr(adb, "_SU_SEARCH_PATHS", (env._to_posix(su_path),))

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)
    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True


@needs_sh
def test_push_supports_legacy_su_root_c_syntax(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.set_su_mode("root_c")

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)
    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True


@needs_sh
def test_push_rejects_fake_su_that_does_not_elevate_uid(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.set_su_mode("fake_root")
    legacy_win = env.legacy_dir / "accounts.db"
    legacy_win.write_bytes(b"untouched")

    local_db = env.make_local_db()
    with pytest.raises(adb.AdbError, match="Root-доступ недоступен"):
        adb.push_accounts_db(local_db)

    assert legacy_win.read_bytes() == b"untouched"
    assert env.device.transport_reboots == 0


@needs_sh
def test_push_root_denied_includes_real_device_message(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.set_su_mode("deny")

    local_db = env.make_local_db()
    with pytest.raises(adb.AdbError) as exc_info:
        adb.push_accounts_db(local_db)

    msg = str(exc_info.value)
    assert "Root-доступ недоступен" in msg
    assert "root manager denied request" in msg
    assert env.device.transport_reboots == 0


@needs_sh
def test_push_never_uses_mv_and_removes_temp_copy(tmp_path, monkeypatch):
    """Even if mv always fails with EXDEV (Android 2.3.6), push must not call mv."""
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    _write_script(env.stub_bin / "mv", FAKE_MV_FAIL)
    legacy_win = env.legacy_dir / "accounts.db"
    legacy_win.write_bytes(b"old-content")

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)

    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True
    assert legacy_win.read_bytes() == local_db.read_bytes()
    assert not (env.state_dir / "mv.log").exists(), "mv must never be invoked"
    assert not list(env.tmp_dir.glob("accdb_upload_*.db"))
    assert not list(env.legacy_dir.glob("*.accdb_new"))


@needs_sh
def test_push_falls_back_to_cat_when_cp_fails(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    real_cp = Path(SH_EXE).resolve().parent.parent / "usr" / "bin" / "cp.exe"
    if not real_cp.exists():
        real_cp = Path("/usr/bin/cp")
    legacy_target = env._to_posix(env.legacy_dir / "accounts.db")
    fake_cp = (
        "#!/bin/sh\n"
        f'if [ "$2" = "{legacy_target}" ]; then\n'
        '    echo "cp: simulated cross-device copy error" >&2\n'
        "    exit 1\n"
        "fi\n"
        f'exec "{env._to_posix(real_cp)}" "$@"\n'
    )
    _write_script(env.stub_bin / "cp", fake_cp)
    legacy_win = env.legacy_dir / "accounts.db"
    legacy_win.write_bytes(b"old-content")

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)

    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True
    assert legacy_win.read_bytes() == local_db.read_bytes()
    assert not list(env.tmp_dir.glob("accdb_upload_*.db"))


@needs_sh
def test_push_chown_failure_reports_actual_stderr(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    (env.state_dir / "fail_chown").touch()

    local_db = env.make_local_db()
    with pytest.raises(adb.AdbError) as exc_info:
        adb.push_accounts_db(local_db)

    msg = str(exc_info.value)
    assert "chown: simulated permission denied on device" in msg
    assert "не удалось задать владельца" in msg
    assert env.device.transport_reboots == 0


@needs_sh
def test_push_prefers_per_user_db_when_present(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.new_dir.mkdir(parents=True, exist_ok=True)
    new_win = env.new_dir / "accounts.db"
    legacy_win = env.legacy_dir / "accounts.db"
    new_win.write_bytes(b"per-user-old")
    legacy_win.write_bytes(b"legacy-old")

    local_db = env.make_local_db()
    remote, _ = adb.push_accounts_db(local_db)

    assert remote == adb.REMOTE_DB_NEW
    assert new_win.read_bytes() == local_db.read_bytes()
    assert legacy_win.read_bytes() == b"legacy-old"


@needs_sh
def test_push_uses_users0_when_dir_exists_but_db_missing(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.new_dir.mkdir(parents=True, exist_ok=True)

    local_db = env.make_local_db()
    remote, _ = adb.push_accounts_db(local_db)

    assert remote == adb.REMOTE_DB_NEW
    assert (env.new_dir / "accounts.db").read_bytes() == local_db.read_bytes()


@needs_sh
def test_pull_works_with_interactive_su(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    env.set_su_mode("stdin_only")
    (env.legacy_dir / "accounts.db").write_bytes(b"pulled-phone-db")
    dest = tmp_path / "pulled" / "accounts.db"

    result = adb.pull_accounts_db(dest)
    assert Path(result) == dest
    assert dest.read_bytes() == b"pulled-phone-db"
    assert not list(env.tmp_dir.glob("accdb_pull_*.db"))


@needs_sh
def test_check_root_true_and_false(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    assert adb.check_root(env.device) is True
    env.set_su_mode("deny")
    assert adb.check_root(env.device) is False


def test_wrap_root_runner_marker_format_matches_regex():
    wrapped = adb._wrap_root_runner("echo ok")
    assert 'echo "__ACCDB_RC__${__accdb_rc}__"' in wrapped
    rc, clean = adb._parse_runner_output("ACCDB_OK\n__ACCDB_RC__0__\n")
    assert (rc, clean) == (0, "ACCDB_OK")
    rc_err, _ = adb._parse_runner_output("boom\n__ACCDB_RC__32__\n")
    assert rc_err == 32


@needs_sh
def test_run_root_script_returns_real_exit_code(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    rc, out = adb._run_root_script(env.device, 'echo HELLO_BODY\nexit 7')
    assert rc == 7
    assert "HELLO_BODY" in out
    assert "__ACCDB_RC" not in out

    rc_ok, out_ok = adb._run_root_script(env.device, 'echo ONLY_ONCE')
    assert rc_ok == 0
    assert out_ok.count("ONLY_ONCE") == 1


@needs_sh
def test_root_adbd_shell_skips_su_entirely(tmp_path, monkeypatch):
    """Like LineageOS userdebug with ro.secure=0: adbd is root and `su` exits 255."""
    env = SandboxEnv(tmp_path, monkeypatch, SH_EXE)  # type: ignore[arg-type]
    (env.state_dir / "adbd_root").touch()
    env.set_su_mode("exit255")

    assert adb.check_root(env.device) is True

    legacy_win = env.legacy_dir / "accounts.db"
    legacy_win.write_bytes(b"initial-phone-db")
    pulled = tmp_path / "pull_direct.db"
    assert Path(adb.pull_accounts_db(pulled)) == pulled
    assert pulled.read_bytes() == b"initial-phone-db"

    local_db = env.make_local_db()
    remote, rebooted = adb.push_accounts_db(local_db)
    assert remote == adb.REMOTE_DB_OLD
    assert rebooted is True
    assert legacy_win.read_bytes() == local_db.read_bytes()

    # su binary must never have been invoked for any of the above operations.
    assert not (env.state_dir / "calls.log").exists()
