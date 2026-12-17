"""CLI client for local/remote AI control of Apple Remote (127.0.0.1:18765 or --host URL)."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("IPAD_REMOTE_URL", "http://127.0.0.1:18765").rstrip("/")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def req(method: str, path: str, body: dict | None = None, base: str = BASE) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with OPENER.open(r, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def main() -> int:
    argv = sys.argv[1:]
    base = BASE
    if len(argv) >= 2 and argv[0] == "--host":
        base = argv[1].rstrip("/")
        argv = argv[2:]

    if not argv:
        print(
            "Usage: ai_ctl.py [--host URL] status | logs | screenshot [--grid] | "
            "tap X Y [hold_ms] [count] | long_press X Y [hold_ms] | swipe X1 Y1 X2 Y2 [ms] | "
            "home | wake | auto_mirror | restart_airplay [d3d11|avdec] | "
            "input_mode [auto|touch|abs_mouse|iphone_mouse] | rotate [deg] | mode [remote|charging]"
        )
        return 1
    cmd = argv[0].lower()
    args = argv[1:]
    if cmd == "status":
        res = req("GET", "/status", base=base)
    elif cmd == "logs":
        res = req("GET", "/logs", base=base)
    elif cmd == "screenshot":
        grid = "1" if "--grid" in args else "0"
        res = req("GET", f"/screenshot?json=1&grid={grid}", base=base)
    elif cmd == "tap":
        body = {"x": float(args[0]), "y": float(args[1])}
        if len(args) > 2:
            body["hold_ms"] = int(args[2])
        if len(args) > 3:
            body["count"] = int(args[3])
        res = req("POST", "/tap", body, base=base)
    elif cmd == "long_press":
        body = {"x": float(args[0]), "y": float(args[1]), "hold_ms": int(args[2]) if len(args) > 2 else 700}
        res = req("POST", "/long_press", body, base=base)
    elif cmd == "swipe":
        body = {
            "x1": float(args[0]),
            "y1": float(args[1]),
            "x2": float(args[2]),
            "y2": float(args[3]),
            "ms": int(args[4]) if len(args) > 4 else 300,
        }
        res = req("POST", "/swipe", body, base=base)
    elif cmd == "home":
        res = req("POST", "/home", {}, base=base)
    elif cmd == "wake":
        res = req("POST", "/wake", {}, base=base)
    elif cmd == "auto_mirror":
        res = req("POST", "/auto_mirror", {}, base=base)
    elif cmd == "restart_airplay":
        body = {"decoder": args[0]} if args else {}
        res = req("POST", "/restart_airplay", body, base=base)
    elif cmd == "input_mode":
        body = {"input_mode": args[0]} if args else {}
        res = req("POST", "/input_mode", body, base=base)
    elif cmd == "rotate":
        body = {"deg": int(args[0])} if args else {}
        res = req("POST", "/rotate", body, base=base)
    elif cmd == "mode":
        res = req("POST", "/mode", {"mode": args[0]}, base=base)
    else:
        res = {"ok": False, "error": f"Unknown command: {cmd}"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
