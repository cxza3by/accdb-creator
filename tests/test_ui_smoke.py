from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_background_gc_does_not_crash_slint():
    """Regression test: Slint struct values must not be collected off the UI thread."""

    root = Path(__file__).resolve().parents[1]
    script = (
        "import gc, threading\n"
        "from accdb_creator.app import App\n"
        "app = App()\n"
        "result = []\n"
        "t = threading.Thread(target=lambda: result.append(gc.collect()))\n"
        "t.start(); t.join()\n"
        "assert result and isinstance(result[0], int)\n"
    )
    env = os.environ.copy()
    src = str(root / "src")
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
