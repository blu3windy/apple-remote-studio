#!/usr/bin/env python3
"""Compatibility entry point forwarding to the single unified Apple Remote app (`app/main.py`).

There is only ONE version of Apple Remote for both machines, with 2 built-in modes:
  - Bridge (`--mode bridge`): PC near iPhone/iPad running BLE HID + AirPlay + API 18765.
  - Use    (`--mode use`):    Remote PC viewing & controlling the Bridge over Tailscale / SSH Tunnel.
  - Auto   (default):         Auto-detects Bridge vs Use (or respects `app/config.json`).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR / "app"
MAIN_SCRIPT = APP_DIR / "main.py"
VENV_PY = BASE_DIR / "IceScreenTouch" / "poc" / "poc2-ble-hid" / ".venv" / "Scripts" / "pythonw.exe"


def main() -> None:
    # If launched with system python on Bridge PC where .venv holds WinRT, delegate cleanly to .venv.
    if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        subprocess.Popen([str(VENV_PY), "-X", "utf8", str(MAIN_SCRIPT), *sys.argv[1:]], cwd=str(APP_DIR), creationflags=flags)
        return

    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    from main import main as run_unified_app

    run_unified_app()


if __name__ == "__main__":
    main()
