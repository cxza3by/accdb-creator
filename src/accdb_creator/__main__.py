"""Entry point for accdb-creator."""

from __future__ import annotations

import sys


def main() -> int:
    try:
        from .app import App
    except Exception as exc:  # pragma: no cover - startup diagnostics
        print(f"Не удалось запустить интерфейс: {exc}", file=sys.stderr)
        return 1

    app = App()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
