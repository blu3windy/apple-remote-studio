"""Headless macOS Bridge + Studio Web UI entrypoint for the self-contained Apple Remote.app bundle."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config import AppConfig, DATA_DIR  # noqa: E402
from macos_backend import MacRemoteEngine  # noqa: E402


def main() -> int:
    cfg = AppConfig.load()
    env_port = (os.environ.get("APPLE_REMOTE_PORT") or "").strip()
    if env_port.isdigit():
        cfg.ai_port = int(env_port)
    cfg.ai_control_enabled = True

    engine = MacRemoteEngine(cfg)
    engine.start_engine()

    pid_file = Path(os.environ.get("APPLE_REMOTE_HOME") or DATA_DIR) / "agent.pid"
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass

    stop_flag = {"stop": False}

    def _on_sig(_signum, _frame) -> None:
        stop_flag["stop"] = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    try:
        while not stop_flag["stop"]:
            time.sleep(0.5)
    finally:
        engine.shutdown()
        try:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink(missing_ok=True)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
