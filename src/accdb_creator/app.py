"""Slint-based desktop application for accdb-creator."""

from __future__ import annotations

import atexit
import os
import queue
import re
import secrets
import shutil
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from typing import Callable

import slint

from . import adb, auth, db
from .schemas import ANDROID_OPTIONS, option_for_db_version, option_for_sdk

_ANDROID_ID_RE = re.compile(r"^[0-9a-f]{16}$")


class App(
    slint.load_file(Path(__file__).parent / "ui" / "main.slint").AppWindow
):
    def __init__(self) -> None:
        super().__init__()
        self._queue: queue.Queue[tuple] = queue.Queue()
        self._mode = "clean"
        self._pulled_path: str | None = None
        self._work_dir = Path(tempfile.mkdtemp(prefix="accdb-creator-"))
        self._work_db = self._work_dir / "accounts.db"
        self._result_path: Path | None = None
        self._build_inputs: (
            tuple[str, str, str, int, str, str | None, int, str] | None
        ) = None
        self._save_input: str = ""
        atexit.register(shutil.rmtree, self._work_dir, ignore_errors=True)

        self.screen = 0
        self.busy = False
        self.version_index = 3
        self.android_id = ""
        self.email = ""
        self.password = ""
        self.oauth_token = ""
        self.auth_mode = 0
        self.mode_label = ""
        self.start_message = ""
        self.start_error = False
        self.setup_message = ""
        self.setup_error = False
        self.progress_text = ""
        self.summary = ""
        self.save_path = str(Path.cwd() / "accounts.db")
        self.action_message = ""
        self.action_error = False

        self._timer = slint.Timer()
        self._timer.start(slint.TimerMode.Repeated, timedelta(milliseconds=80), self._poll)

    # ------------------------------------------------------------ UI plumbing
    def _poll(self) -> None:
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if kind == "update":
                for key, value in payload.items():
                    setattr(self, key, value)
            elif kind == "call":
                payload()

    def _ui_update(self, **kwargs) -> None:
        self._queue.put(("update", kwargs))

    def _ui_call(self, fn: Callable[[], None]) -> None:
        self._queue.put(("call", fn))

    def _start_thread(self, target: Callable[[], None]) -> None:
        threading.Thread(target=target, daemon=True).start()

    def _random_android_id(self) -> str:
        return secrets.token_hex(8)

    # --------------------------------------------------------------- Callbacks
    @slint.callback
    def create_clean(self) -> None:
        if self.busy:
            return
        self._mode = "clean"
        self._pulled_path = None
        self.mode_label = "Новый accounts.db"
        self.email = ""
        self.password = ""
        self.oauth_token = ""
        self.auth_mode = 0
        self.android_id = self._random_android_id()
        self.setup_message = ""
        self.setup_error = False
        self.screen = 1
        self.busy = True
        self._start_thread(self._do_autodetect)

    @slint.callback
    def pull_from_phone(self) -> None:
        if self.busy:
            return
        self.start_message = ""
        self.start_error = False
        self.busy = True
        self._start_thread(self._do_pull)

    @slint.callback
    def detect_device(self) -> None:
        if self.busy:
            return
        self.setup_message = ""
        self.setup_error = False
        self.busy = True
        self._start_thread(self._do_detect)

    @slint.callback
    def random_id(self) -> None:
        if self.busy:
            return
        self.android_id = self._random_android_id()
        self.setup_message = "Сгенерирован случайный Android ID."
        self.setup_error = False

    @slint.callback
    def go_back(self) -> None:
        if self.busy:
            return
        self.screen = 0
        self.setup_message = ""
        self.setup_error = False

    @slint.callback
    def start_build(self) -> None:
        if self.busy:
            return
        self.setup_message = ""
        self.setup_error = False
        self.action_message = ""
        self.action_error = False
        self.progress_text = "Проверка данных..."
        self._build_inputs = (
            self.email,
            self.password,
            self.android_id,
            int(self.version_index),
            self._mode,
            self._pulled_path,
            int(self.auth_mode),
            self.oauth_token,
        )
        self.screen = 2
        self.busy = True
        self._start_thread(self._do_build)

    @slint.callback
    def save_local(self) -> None:
        if self.busy or self._result_path is None:
            return
        self.action_message = ""
        self.action_error = False
        self._save_input = self.save_path
        self.busy = True
        self._start_thread(self._do_save)

    @slint.callback
    def push_phone(self) -> None:
        if self.busy or self._result_path is None:
            return
        self.action_message = ""
        self.action_error = False
        self.busy = True
        self._start_thread(self._do_push)

    @slint.callback
    def restart(self) -> None:
        if self.busy:
            return
        self._mode = "clean"
        self._pulled_path = None
        self._result_path = None
        self.screen = 0
        self.busy = False
        self.email = ""
        self.password = ""
        self.oauth_token = ""
        self.auth_mode = 0
        self.android_id = ""
        self.version_index = 3
        self.mode_label = ""
        self.start_message = ""
        self.start_error = False
        self.setup_message = ""
        self.setup_error = False
        self.progress_text = ""
        self.summary = ""
        self.action_message = ""
        self.action_error = False

    # ---------------------------------------------------------- Worker methods
    def _fail_setup(self, message: str) -> None:
        self._ui_update(
            screen=1,
            busy=False,
            setup_message=message,
            setup_error=True,
            progress_text="",
        )

    def _do_autodetect(self) -> None:
        try:
            info = adb.detect_device(include_root=False)
        except Exception:
            self._ui_update(
                busy=False,
                setup_message=(
                    "Телефон через ADB не обнаружен. Версию Android и Android ID "
                    "можно указать вручную или сгенерировать случайный ID."
                ),
                setup_error=False,
            )
            return

        index = option_for_sdk(info.sdk)
        updates: dict[str, object] = {"busy": False}
        if info.android_id:
            updates["android_id"] = info.android_id
        if index is not None:
            updates["version_index"] = index
            updates["setup_message"] = (
                f"Телефон подключён: Android {info.release} (API {info.sdk}). "
                "Версия и Android ID определены автоматически."
            )
            updates["setup_error"] = False
        else:
            updates["setup_message"] = (
                f"Обнаружен Android {info.release} (API {info.sdk}). "
                "Поддерживаются только Android 2–6 — выберите версию вручную."
            )
            updates["setup_error"] = True
        self._ui_update(**updates)

    def _do_detect(self) -> None:
        try:
            info = adb.detect_device(include_root=True)
        except Exception as exc:
            self._ui_update(
                busy=False,
                setup_message=str(exc),
                setup_error=True,
            )
            return

        index = option_for_sdk(info.sdk)
        root_text = "да" if info.has_root else "нет"
        if index is None:
            message = (
                f"Android {info.release} (API {info.sdk}) не поддерживается. "
                "Нужны Android 2–6. Root: " + root_text + "."
            )
            updates: dict[str, object] = {
                "busy": False,
                "setup_message": message,
                "setup_error": True,
            }
            if info.android_id:
                updates["android_id"] = info.android_id
        else:
            id_note = (
                "Android ID определён."
                if info.android_id
                else "Android ID определить не удалось — введите его вручную или сгенерируйте случайный."
            )
            updates = {
                "busy": False,
                "version_index": index,
                "setup_message": (
                    f"Android {info.release} (API {info.sdk}), root: {root_text}. {id_note}"
                ),
                "setup_error": not bool(info.android_id),
            }
            if info.android_id:
                updates["android_id"] = info.android_id
        self._ui_update(**updates)

    def _do_pull(self) -> None:
        try:
            info = adb.detect_device(include_root=True)
            index = option_for_sdk(info.sdk)
            if index is None:
                raise adb.AdbError(
                    f"Android {info.release} (API {info.sdk}) не поддерживается. "
                    "Программа работает только с Android 2–6."
                )
            pulled = self._work_dir / "pulled_accounts.db"
            if pulled.exists():
                pulled.unlink()
            adb.pull_accounts_db(pulled)

            try:
                info_db = db.database_summary(pulled)
            except Exception as exc:
                raise adb.AdbError(
                    "Полученный файл не удалось прочитать как accounts.db."
                ) from exc
            db_version = int(info_db["db_version"])
            if db_version == 0:
                # Some very old / custom dumps have no user_version; infer schema.
                index_from_db = 4
            else:
                index_from_db = option_for_db_version(db_version)
            if db_version and index_from_db is None and db_version not in (1, 2, 3):
                raise adb.AdbError(
                    f"Версия схемы accounts.db на телефоне ({db_version}) не поддерживается."
                )
            if db_version in (4, 5, 6, 7, 8):
                index = option_for_db_version(db_version) or index
            elif db_version in (1, 2, 3):
                index = option_for_db_version(4) or index

            self._mode = "phone"
            self._pulled_path = str(pulled)
            root_text = "да" if info.has_root else "нет"
            self._ui_update(
                screen=1,
                busy=False,
                version_index=index,
                android_id=info.android_id or self._random_android_id(),
                email="",
                password="",
                oauth_token="",
                auth_mode=0,
                mode_label="accounts.db с телефона",
                setup_message=(
                    f"Файл получен с телефона: Android {info.release} "
                    f"(API {info.sdk}), root: {root_text}, схема БД v{db_version}. "
                    "Введите данные аккаунта Google."
                ),
                setup_error=False,
                progress_text="",
            )
        except Exception as exc:
            self._ui_update(
                busy=False,
                start_message=str(exc),
                start_error=True,
            )

    def _do_build(self) -> None:
        try:
            if self._build_inputs is None:
                raise RuntimeError("Внутренняя ошибка: данные формы не сохранены.")
            (
                email,
                password,
                android_id,
                option_index,
                mode,
                pulled_path,
                auth_mode,
                oauth_token,
            ) = self._build_inputs
            email = email.strip()
            android_id = android_id.strip().lower()
            if not email or "@" not in email:
                raise ValueError("Введите корректный email Google.")
            if auth_mode == 0:
                if not password:
                    raise ValueError("Введите пароль Google или пароль приложения.")
            else:
                if not auth.normalize_oauth_token(oauth_token):
                    raise ValueError(
                        "Введите значение cookie oauth_token для accounts.google.com."
                    )
            if not _ANDROID_ID_RE.match(android_id):
                raise ValueError(
                    "Android ID должен состоять из 16 шестнадцатеричных символов "
                    "(0-9, a-f)."
                )
            try:
                option = ANDROID_OPTIONS[option_index]
            except IndexError as exc:
                raise ValueError("Выберите версию Android.") from exc

            if auth_mode == 0:
                self._ui_update(
                    progress_text="Вход в аккаунт Google и получение master token..."
                )
                login = auth.login_with_password(email, password, android_id)
            else:
                self._ui_update(
                    progress_text="Обмен oauth_token на master token..."
                )
                login = auth.exchange_oauth_token(email, oauth_token, android_id)

            self._ui_update(progress_text="Формирование базы accounts.db...")
            if mode == "phone" and pulled_path:
                source = Path(pulled_path)
                if not source.exists():
                    raise db.AccountDbError(
                        "Исходный accounts.db с телефона не найден. Повторите попытку."
                    )
                db.copy_file(source, self._work_db)
            else:
                if self._work_db.exists():
                    self._work_db.unlink()

            result = db.apply_account(
                self._work_db,
                db_version=option.db_version,
                email=login.email,
                master_token=login.master_token,
                sid=login.sid,
                lsid=login.lsid,
            )
            info = db.database_summary(self._work_db)
            tokens = []
            if login.sid:
                tokens.append("SID")
            if login.lsid:
                tokens.append("LSID")
            token_text = ", ".join(tokens) if tokens else "нет"
            summary_lines = [
                f"Аккаунт: {result.account_name}",
                f"Android: {option.full_label} (схема accounts.db v{option.db_version})",
                f"Аккаунтов Google в базе: {result.account_count}",
                f"Токены входа: {token_text}",
                f"Размер файла: {int(info['size'])} байт",
            ]
            if mode == "phone":
                summary_lines.append("Режим: обновлён accounts.db, полученный с телефона")
            else:
                summary_lines.append("Режим: создан новый accounts.db")
            if auth_mode == 0:
                summary_lines.append("Вход: email + пароль")
            else:
                summary_lines.append("Вход: OAuth-токен (oauth_token)")
            summary = "\n".join(summary_lines)
            save_path = str(Path.cwd() / "accounts.db")

            self._result_path = self._work_db
            self._ui_update(
                screen=3,
                busy=False,
                progress_text="",
                summary=summary,
                save_path=save_path,
                action_message="",
                action_error=False,
            )
        except (ValueError, auth.AuthError, db.AccountDbError) as exc:
            self._fail_setup(str(exc))
        except Exception as exc:
            self._fail_setup(f"Непредвиденная ошибка: {exc}")

    def _do_save(self) -> None:
        try:
            if self._result_path is None:
                raise RuntimeError("Файл ещё не сформирован.")
            raw_path = self._save_input.strip().strip('"')
            if not raw_path:
                raise ValueError("Укажите путь для сохранения файла.")
            raw_path = os.path.expandvars(os.path.expanduser(raw_path))
            dst = Path(raw_path)
            if dst.exists() and dst.is_dir():
                raise ValueError("Указан путь к папке, а не к файлу accounts.db.")
            dst.parent.mkdir(parents=True, exist_ok=True)
            # Copy to a temporary file next to the destination, then replace.
            tmp = dst.with_name(dst.name + ".tmp")
            try:
                shutil.copyfile(self._result_path, tmp)
                os.replace(tmp, dst)
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
            self._ui_update(
                busy=False,
                action_message=f"Файл сохранён: {dst}",
                action_error=False,
            )
        except Exception as exc:
            self._ui_update(
                busy=False,
                action_message=f"Не удалось сохранить файл: {exc}",
                action_error=True,
            )

    def _do_push(self) -> None:
        try:
            if self._result_path is None:
                raise RuntimeError("Файл ещё не сформирован.")
            remote, reboot_sent = adb.push_accounts_db(self._result_path)
            if reboot_sent:
                message = (
                    f"accounts.db заменён на телефоне ({remote}). Телефон перезагружается — "
                    "после загрузки войдите в аккаунт Google. Резервная копия старой базы "
                    "сохранена в /data/local/tmp."
                )
            else:
                message = (
                    f"accounts.db заменён на телефоне ({remote}), но автоматически "
                    "перезагрузить телефон не удалось. Перезагрузите его вручную, чтобы "
                    "Android загрузил новую базу."
                )
            self._ui_update(
                busy=False,
                action_message=message,
                action_error=False,
            )
        except Exception as exc:
            self._ui_update(
                busy=False,
                action_message=f"Не удалось заменить accounts.db на телефоне.\n{exc}",
                action_error=True,
            )
