#!/usr/bin/env python3
r"""Local CLI client for Home PC iPad Remote API over SSH Tunnel (http://127.0.0.1:18765).

Zero external dependencies. Always bypasses system HTTP/HTTPS proxies via ProxyHandler({}).

Examples:
  python ipad_ctl.py status
  python ipad_ctl.py screenshot --grid --out ipad_screen.png
  python ipad_ctl.py tap 0.5 0.5
  python ipad_ctl.py tap 0.5 0.5 --count 2 --hold 85
  python ipad_ctl.py long_press 0.5 0.5 --hold 700
  python ipad_ctl.py swipe 0.5 0.8 0.5 0.2 --ms 300
  python ipad_ctl.py pinch 0.5 0.5 0.12 0.35 --ms 350
  python ipad_ctl.py home
  python ipad_ctl.py wake
  python ipad_ctl.py auto_mirror
  python ipad_ctl.py rotate --deg 90
  python ipad_ctl.py mode remote
  python ipad_ctl.py mode charging
  python ipad_ctl.py push C:\path\to\photo_or_video.mp4
  python ipad_ctl.py drop_status
"""

import argparse
import base64
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = os.environ.get("IPAD_API_URL", "http://127.0.0.1:18765").rstrip("/")
DEFAULT_IPHONE_URL = os.environ.get("IPHONE_API_URL", "http://127.0.0.1:18768").rstrip("/")
TARGET_URLS = {
    "ipad": DEFAULT_BASE_URL,
    "iphone": DEFAULT_IPHONE_URL,
}
DEFAULT_SSH_HOST = os.environ.get("IPAD_SSH_HOST", "")
HOME_DROP_DIR = os.environ.get("APPLE_REMOTE_DROP_DIR", str(Path(__file__).resolve().parent / "drop"))
HOME_DROP_PORT = 18766
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api_request_full(
    base_url: str,
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: float = 20.0,
) -> tuple[int, str, bytes, dict[str, str]]:
    url = f"{base_url}{path}"
    data = None
    headers = {"Accept": "*/*"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, ctype, resp.read(), resp_headers
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        sys.stderr.write(f"HTTP {e.code} from {method} {url}: {body}\n")
        sys.exit(2)
    except urllib.error.URLError as e:
        sys.stderr.write(
            f"Connection failed to {url}: {e.reason}\n"
            "Hint: Make sure the Bridge is running or SSH tunnel is active:\n"
            "  ssh -N -L 18765:127.0.0.1:18765 user@<tailscale-ip>\n"
        )
        sys.exit(1)


def api_request(base_url: str, method: str, path: str, payload: dict | None = None, timeout: float = 20.0) -> tuple[int, str, bytes]:
    code, ctype, raw, _hdrs = api_request_full(base_url, method, path, payload=payload, timeout=timeout)
    return code, ctype, raw


def print_json_response(raw: bytes) -> None:
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        obj = json.loads(text)
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    except json.JSONDecodeError:
        print(text)


def png_dimensions(raw: bytes) -> tuple[int, int] | None:
    if len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        return struct.unpack(">II", raw[16:24])
    return None


def cmd_status(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "GET", "/status", timeout=args.timeout)
    print_json_response(raw)


def cmd_logs(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "GET", "/logs", timeout=args.timeout)
    print_json_response(raw)


def cmd_screenshot(args: argparse.Namespace) -> None:
    path = "/screenshot?grid=1" if args.grid else "/screenshot"
    _, ctype, raw, hdrs = api_request_full(args.url, "GET", path, timeout=max(args.timeout, 25.0))
    dims = png_dimensions(raw)
    if dims is None:
        sys.stderr.write(
            f"Expected PNG binary from {path} (got Content-Type={ctype!r}, {len(raw)} bytes): "
            f"{raw[:300].decode('utf-8', errors='replace')}\n"
        )
        sys.exit(3)
    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(raw)
    w, h = dims
    warn = ""
    s_healthy = hdrs.get("x-stream-healthy")
    s_state = hdrs.get("x-stream-state", "")
    streak = int(hdrs.get("x-same-frame-streak", "0") or "0")
    if s_healthy == "0" or streak >= 3:
        age = hdrs.get("x-last-visual-change-age", "")
        warn = f" [WARN stream_state={s_state or 'stalled'} same_frame_streak={streak}" + (f" unchanged={age}s" if age else "") + "]"
    print(f"SAVED {out_path} ({w}x{h}, {len(raw):,} bytes, grid={args.grid}){warn}")


def cmd_tap(args: argparse.Namespace) -> None:
    body = {"x": args.x, "y": args.y, "hold_ms": args.hold, "count": args.count}
    _, _, raw = api_request(args.url, "POST", "/tap", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_long_press(args: argparse.Namespace) -> None:
    body = {"x": args.x, "y": args.y, "hold_ms": args.hold}
    _, _, raw = api_request(args.url, "POST", "/long_press", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_swipe(args: argparse.Namespace) -> None:
    body: dict = {"x1": args.x1, "y1": args.y1, "x2": args.x2, "y2": args.y2, "ms": args.ms}
    if getattr(args, "settle", False):
        body["settle"] = True
        body["settle_timeout"] = float(args.settle_timeout)
    t_out = max(args.timeout, float(getattr(args, "settle_timeout", 2.5)) + 6.0) if getattr(args, "settle", False) else args.timeout
    _, _, raw = api_request(args.url, "POST", "/swipe", body, timeout=t_out)
    print_json_response(raw)


def _parse_region(region_str: str | None) -> list[float] | None:
    if not region_str:
        return None
    parts = [float(p.strip()) for p in region_str.split(",") if p.strip()]
    if len(parts) != 4:
        sys.stderr.write("--region must be 4 comma-separated floats: x1,y1,x2,y2\n")
        sys.exit(1)
    return parts


def cmd_wait_settled(args: argparse.Namespace) -> None:
    body = {
        "timeout": float(args.settle_timeout),
        "stable_ms": int(args.stable_ms),
        "poll_ms": int(args.poll_ms),
        "max_diff": float(args.max_diff),
    }
    _, _, raw = api_request(args.url, "POST", "/wait_settled", body, timeout=max(args.timeout, args.settle_timeout + 6.0))
    print_json_response(raw)


def cmd_ocr(args: argparse.Namespace) -> None:
    q = "0" if args.cached else "1"
    _, _, raw = api_request(args.url, "GET", f"/ocr?fresh={q}", timeout=max(args.timeout, 20.0))
    if args.compact:
        data = json.loads(raw.decode("utf-8", errors="replace"))
        print(f"engine={data.get('engine')} elapsed={data.get('elapsed_ms')}ms size={data.get('width')}x{data.get('height')} lines={len(data.get('lines') or [])}")
        for ln in data.get("lines") or []:
            print(f"  ({ln['cx']:.3f}, {ln['cy']:.3f}) [{ln['x']:.3f}..{ln['x']+ln['w']:.3f}] {ln['text']}")
        return
    print_json_response(raw)


def cmd_tap_text(args: argparse.Namespace) -> None:
    body: dict = {
        "text": args.text,
        "index": int(args.index),
        "exact": bool(args.exact),
        "case_sensitive": bool(args.case_sensitive),
        "timeout": float(args.wait_timeout),
        "offset_x": float(args.offset_x),
        "offset_y": float(args.offset_y),
        "settle": bool(args.settle),
        "hold_ms": int(args.hold),
        "count": int(args.count),
    }
    reg = _parse_region(args.region)
    if reg:
        body["region"] = reg
    _, _, raw = api_request(args.url, "POST", "/tap_text", body, timeout=max(args.timeout, args.wait_timeout + 8.0))
    print_json_response(raw)


def cmd_tap_toggle(args: argparse.Namespace) -> None:
    body: dict = {
        "label": args.label,
        "target_state": args.state,
        "timeout": float(args.wait_timeout),
        "exact": bool(args.exact),
        "case_sensitive": bool(args.case_sensitive),
    }
    if args.toggle_x is not None:
        body["toggle_x"] = float(args.toggle_x)
    reg = _parse_region(args.region)
    if reg:
        body["region"] = reg
    _, _, raw = api_request(args.url, "POST", "/tap_toggle", body, timeout=max(args.timeout, args.wait_timeout + 10.0))
    print_json_response(raw)


def cmd_wait_for_text(args: argparse.Namespace) -> None:
    body: dict = {
        "text": args.text,
        "timeout": float(args.wait_timeout),
        "interval": float(args.interval),
        "gone": bool(args.gone),
        "exact": bool(args.exact),
        "case_sensitive": bool(args.case_sensitive),
    }
    reg = _parse_region(args.region)
    if reg:
        body["region"] = reg
    _, _, raw = api_request(args.url, "POST", "/wait_for_text", body, timeout=max(args.timeout, args.wait_timeout + 8.0))
    print_json_response(raw)


def cmd_scroll_to_text(args: argparse.Namespace) -> None:
    body: dict = {
        "text": args.text,
        "direction": args.direction,
        "max_swipes": int(args.max_swipes),
        "swipe_distance": float(args.distance),
        "x": float(args.x),
        "tap": bool(args.tap),
        "exact": bool(args.exact),
        "case_sensitive": bool(args.case_sensitive),
        "settle_timeout": float(args.settle_timeout),
        "ms": int(args.ms),
    }
    if args.y_start is not None:
        body["y_start"] = float(args.y_start)
    if args.y_end is not None:
        body["y_end"] = float(args.y_end)
    reg = _parse_region(args.region)
    if reg:
        body["region"] = reg
    est = max(args.timeout, args.max_swipes * (args.settle_timeout + 1.5) + 10.0)
    _, _, raw = api_request(args.url, "POST", "/scroll_to_text", body, timeout=est)
    print_json_response(raw)


def cmd_clipboard(args: argparse.Namespace) -> None:
    if args.get or (args.text is None and not args.file):
        path = "/clipboard?json=1" if args.json else "/clipboard"
        _, _, raw = api_request(args.url, "GET", path, timeout=args.timeout)
        if args.json:
            print_json_response(raw)
        else:
            print(raw.decode("utf-8", errors="replace"))
        return
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8-sig")
    else:
        text = args.text
    _, _, raw = api_request(args.url, "POST", "/clipboard", {"text": text}, timeout=args.timeout)
    print_json_response(raw)


def cmd_hid_type(args: argparse.Namespace) -> None:
    body = {"text": args.text, "delay_ms": int(args.delay_ms), "press_enter": bool(args.enter)}
    est = max(args.timeout, len(args.text) * max(25, int(args.delay_ms)) * 2.5 / 1000.0 + 8.0)
    _, _, raw = api_request(args.url, "POST", "/hid_type", body, timeout=est)
    print_json_response(raw)


def cmd_hid_hotkey(args: argparse.Namespace) -> None:
    body: dict = {"combo": args.combo, "hold_ms": int(args.hold)}
    _, _, raw = api_request(args.url, "POST", "/hid_hotkey", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_smart_type(args: argparse.Namespace) -> None:
    """Fastest safe text input: uses BLE HID Keyboard (Report ID 5) when subscribed & pure ASCII;
    stages to /clipboard when non-ASCII/emoji (or --stage-clipboard); otherwise falls back to on-screen tap typing."""
    text = Path(args.file).read_text(encoding="utf-8-sig") if args.file else (args.text or "")
    is_pure_ascii = all(32 <= ord(ch) <= 126 or ch in "\n\r\t" for ch in text)

    hid_kb_ready = False
    try:
        _, _, st_raw = api_request(args.url, "GET", "/status", timeout=min(args.timeout, 6.0))
        st = json.loads(st_raw.decode("utf-8", errors="replace"))
        hid_kb_ready = bool(st.get("hid_keyboard_subscribed", 0) > 0)
    except Exception:
        pass

    if hid_kb_ready and is_pure_ascii and not args.stage_clipboard:
        body = {"text": text, "delay_ms": int(args.delay_ms), "press_enter": bool(args.enter)}
        est = max(args.timeout, len(text) * max(25, int(args.delay_ms)) * 2.5 / 1000.0 + 8.0)
        _, _, raw = api_request(args.url, "POST", "/hid_type", body, timeout=est)
        res = json.loads(raw.decode("utf-8", errors="replace"))
        res["strategy"] = "hid_type"
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if (not is_pure_ascii) or args.stage_clipboard:
        _, _, raw = api_request(args.url, "POST", "/clipboard", {"text": text}, timeout=args.timeout)
        res = json.loads(raw.decode("utf-8", errors="replace"))
        res["strategy"] = "clipboard_staged"
        res["note"] = "Run 'Sync Clipboard' Shortcut on device (<0.3s) then tap Paste to insert full UTF-8/emoji text."
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    res = _run_type_text(
        args.url,
        text,
        url_keyboard=bool(args.url_keyboard),
        telex=bool(args.telex),
        delay_ms=max(180, int(args.tap_delay_ms)),
        hold_ms=85,
        layout=args.layout,
        timeout=args.timeout,
    )
    res["strategy"] = "onscreen_tap_type"
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_pinch(args: argparse.Namespace) -> None:
    body = {"cx": args.cx, "cy": args.cy, "r1": args.r1, "r2": args.r2, "ms": args.ms}
    _, _, raw = api_request(args.url, "POST", "/pinch", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_scroll(args: argparse.Namespace) -> None:
    body = {"x": args.x, "y": args.y, "wheel": args.wheel, "steps": args.steps, "delay_ms": args.delay_ms}
    _, _, raw = api_request(args.url, "POST", "/scroll", body, timeout=max(args.timeout, 20.0))
    print_json_response(raw)


def cmd_button(args: argparse.Namespace) -> None:
    body = {"button": args.button, "report": args.report, "hold_ms": args.hold}
    if args.x is not None and args.y is not None:
        body["x"] = args.x
        body["y"] = args.y
    _, _, raw = api_request(args.url, "POST", "/button", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_home(args: argparse.Namespace) -> None:
    body = {"method": args.method} if getattr(args, "method", None) else {}
    _, _, raw = api_request(args.url, "POST", "/home", body, timeout=max(args.timeout, 20.0))
    print_json_response(raw)


def cmd_simple_post(endpoint: str):
    def _run(args: argparse.Namespace) -> None:
        min_to = 65.0 if endpoint == "/auto_mirror" else 30.0
        _, _, raw = api_request(args.url, "POST", endpoint, {}, timeout=max(args.timeout, min_to))
        print_json_response(raw)
    return _run


def cmd_restart_airplay(args: argparse.Namespace) -> None:
    body: dict = {}
    if getattr(args, "decoder", None):
        body["decoder"] = args.decoder
    if getattr(args, "audio_off", None) is not None:
        body["audio_off"] = bool(args.audio_off)
    if getattr(args, "save", False):
        body["save"] = True
    if getattr(args, "reason", None):
        body["reason"] = args.reason
    _, _, raw = api_request(args.url, "POST", "/restart_airplay", body, timeout=max(args.timeout, 30.0))
    print_json_response(raw)


def cmd_rotate(args: argparse.Namespace) -> None:
    body = {} if args.deg is None else {"deg": args.deg}
    _, _, raw = api_request(args.url, "POST", "/rotate", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_mode(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "POST", "/mode", {"mode": args.mode}, timeout=args.timeout)
    print_json_response(raw)


def cmd_device(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "POST", "/device", {"device": args.device}, timeout=args.timeout)
    print_json_response(raw)


def cmd_unlock(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "POST", "/unlock", {"pin": args.pin}, timeout=max(args.timeout, 20.0))
    print_json_response(raw)


# --- Calibrated iPhone portrait keyboard + Vietnamese Telex (VI EN) escaper ---
_VN_ONSETS = {
    "", "b", "c", "ch", "d", "g", "gh", "gi", "h", "k", "kh", "l", "m",
    "n", "ng", "ngh", "nh", "p", "ph", "q", "qu", "r", "s", "t", "th", "tr", "v", "x",
}
_VN_CODAS = {"", "c", "ch", "m", "n", "ng", "nh", "p", "t"}
_VOWELS = set("aeiouy")
_TELEX_TONES = set("sfrxj")
_TELEX_DIGRAPHS = {"aa", "ee", "oo", "dd", "aw", "ow", "uw"}


def escape_vietnamese_telex(text: str) -> str:
    """Escape English ASCII text so iOS Vietnamese Telex (VI EN) outputs exact literal ASCII.

    Rules verified live on iOS 26 VI-EN keyboard:
      1. Telex digraphs (aa/ee/oo/dd/aw/ow/uw) anywhere in a word -> repeat 2nd char to cancel (ee -> eee).
      2. Tone keys (s/f/r/x/j) inside a single-syllable Vietnamese-shaped word (valid VN onset + vowel
         nucleus + optional VN coda, no prior syllable break) -> repeat tone key once to cancel
         (us -> uss, here -> herre, official -> offficial, lips -> lipss, more -> morre).
      3. English non-VN onsets (st, sh, sp, fl, br, ...) and multi-syllable words (camera, notification)
         are NOT escaped unnecessarily.
    """
    out: list[str] = []
    # Process word-by-word (Telex resets on any non-alpha separator)
    for token in re.findall(r"[A-Za-z]+|[^A-Za-z]+", text):
        if not token[0].isalpha():
            out.append(token)
            continue
        low = token.lower()
        # Find leading consonant onset
        idx = 0
        while idx < len(low) and low[idx] not in _VOWELS:
            idx += 1
        onset = low[:idx]
        valid_vn_onset = onset in _VN_ONSETS

        word_out: list[str] = []
        seen_vowel = False
        coda_chars: list[str] = []
        multi_syllable = False
        tone_already_escaped = False

        for i, ch in enumerate(token):
            cl = ch.lower()
            prev_cl = token[i - 1].lower() if i > 0 else ""

            # Rule 1: Telex digraphs (aa, ee, oo, dd, aw, ow, uw) — only inside valid VN onsets
            # (non-VN onsets like 'f' in 'Feedback' are recognized as English by iOS VI-EN!)
            if valid_vn_onset and prev_cl and (prev_cl + cl) in _TELEX_DIGRAPHS:
                word_out.append(ch)
                word_out.append(ch)
                if cl in _VOWELS:
                    seen_vowel = True
                continue

            # Rule 2: Tone keys inside a single-syllable VN-shaped word
            if (
                valid_vn_onset
                and seen_vowel
                and not multi_syllable
                and not tone_already_escaped
                and cl in _TELEX_TONES
                and "".join(coda_chars) in _VN_CODAS
            ):
                word_out.append(ch)
                word_out.append(ch)
                tone_already_escaped = True
                continue

            word_out.append(ch)
            if cl in _VOWELS:
                if coda_chars:
                    multi_syllable = True
                seen_vowel = True
            elif seen_vowel:
                coda_chars.append(cl)

        out.append("".join(word_out))
    return "".join(out)


# Visual normalized (0..1) coordinates of iOS portrait QWERTY keyboard (server applies abs_scale_x/y automatically)
# Supports both FaceID 19.5:9 iPhone (500x1080) and Home-button 16:9 iPhone SE (608x1080).
def _build_kb_maps(layout: str = "iphone_notch") -> dict:
    if layout == "iphone_se":
        r1, r2, r3, r4 = 0.720, 0.795, 0.870, 0.955
        k123_x, bs_x, space_x, dot_x, slash_x = 0.075, 0.93, 0.55, 0.34, 0.49
    elif layout == "iphone_notch_ios18":
        # Measured live on iPhone XS Max (iPhone11,6, iOS 18.7, 500x1080, abs_scale=1.0)
        r1, r2, r3, r4 = 0.700, 0.760, 0.825, 0.885
        k123_x, bs_x, space_x, dot_x, slash_x = 0.13, 0.93, 0.50, 0.34, 0.50
    else:
        r1, r2, r3, r4 = 0.675, 0.745, 0.810, 0.875
        k123_x, bs_x, space_x, dot_x, slash_x = 0.13, 0.92, 0.50, 0.34, 0.49
    alpha = {
        "q": (0.05, r1), "w": (0.15, r1), "e": (0.25, r1), "r": (0.35, r1), "t": (0.45, r1),
        "y": (0.55, r1), "u": (0.65, r1), "i": (0.75, r1), "o": (0.85, r1), "p": (0.95, r1),
        "a": (0.10, r2), "s": (0.20, r2), "d": (0.30, r2), "f": (0.40, r2), "g": (0.50, r2),
        "h": (0.60, r2), "j": (0.70, r2), "k": (0.80, r2), "l": (0.90, r2),
        "z": (0.20, r3), "x": (0.30, r3), "c": (0.40, r3), "v": (0.50, r3),
        "b": (0.60, r3), "n": (0.70, r3), "m": (0.80, r3),
        " ": (space_x, r4),
    }
    # Row 4 '.' and '/' stay in the exact same spot on BOTH alpha and 123 pages of iOS URL keyboards
    url_extra = {".": (dot_x, r4), "/": (slash_x, r4)}
    k123 = {
        "1": (0.05, r1), "2": (0.15, r1), "3": (0.25, r1), "4": (0.35, r1), "5": (0.45, r1),
        "6": (0.55, r1), "7": (0.65, r1), "8": (0.75, r1), "9": (0.85, r1), "0": (0.95, r1),
        "-": (0.05, r2), "/": (0.15, r2), ":": (0.25, r2), ";": (0.35, r2), "(": (0.45, r2),
        ")": (0.55, r2), "$": (0.65, r2), "&": (0.75, r2), "@": (0.85, r2), '"': (0.95, r2),
        ".": (0.20, r3), ",": (0.33, r3), "?": (0.47, r3), "!": (0.60, r3), "'": (0.73, r3),
    }
    # iOS URL keyboard 123 sub-page (verified live on iOS 18 Shortcuts/Safari URL fields)
    url_123 = {
        "1": (0.05, r1), "2": (0.15, r1), "3": (0.25, r1), "4": (0.35, r1), "5": (0.45, r1),
        "6": (0.55, r1), "7": (0.65, r1), "8": (0.75, r1), "9": (0.85, r1), "0": (0.95, r1),
        "@": (0.11, r2), "&": (0.22, r2), "%": (0.33, r2), "?": (0.44, r2), ",": (0.55, r2),
        "=": (0.66, r2), "[": (0.77, r2), "]": (0.88, r2),
        "_": (0.24, r3), ":": (0.41, r3), "-": (0.58, r3), "+": (0.75, r3),
    }
    return {
        "layout": layout,
        "alpha": alpha,
        "url_extra": url_extra,
        "k123": k123,
        "url_123": url_123,
        "shift": (0.07, r3),
        "bs": (bs_x, r3),
        "k123_key": (k123_x, r4),
        "ret": (0.87, r4),
    }


def _detect_kb_layout(base_url: str, layout: str = "auto", timeout: float = 5.0) -> str:
    if layout in ("iphone_se", "iphone_notch", "iphone_notch_ios18"):
        return layout
    try:
        _, _, raw = api_request(base_url, "GET", "/status", timeout=min(timeout, 5.0))
        st = json.loads(raw.decode("utf-8", errors="replace"))
        prof = str(st.get("device_profile", "")).lower()
        vsize = str(st.get("video_size", "")).lower()
        model = str(st.get("ipad_model", "")).lower()
        sx = float(st.get("abs_scale_x", 0.93) or 0.93)
        if prof == "iphone_se" or vsize == "608x1080" or model in ("iphone12,8", "iphone14,6"):
            return "iphone_se"
        if model.startswith("iphone11,") or (prof == "iphone" and sx >= 0.99):
            return "iphone_notch_ios18"
    except Exception:
        pass
    return "iphone_notch"


_DEFAULT_KB = _build_kb_maps("iphone_notch")
_KB_BS = _DEFAULT_KB["bs"]


def cmd_type(args: argparse.Namespace) -> None:
    res = _run_type_text(
        args.url,
        args.text,
        url_keyboard=bool(args.url_keyboard),
        telex=bool(args.telex),
        delay_ms=int(args.delay_ms),
        hold_ms=int(args.hold_ms),
        layout=getattr(args, "layout", "auto"),
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_clear_text(args: argparse.Namespace) -> None:
    """Clear current iOS text input cleanly via long-press on Backspace (auto-detects SE 16:9 vs FaceID keyboard)."""
    hold_ms = max(800, min(3000, int(args.hold_ms)))
    kb = _build_kb_maps(_detect_kb_layout(args.url, "auto", timeout=args.timeout))
    bs = kb["bs"]
    _, _, raw = api_request(
        args.url,
        "POST",
        "/long_press",
        {"x": bs[0], "y": bs[1], "hold_ms": hold_ms},
        timeout=max(args.timeout, hold_ms / 1000.0 + 8.0),
    )
    time.sleep(0.4)
    print_json_response(raw)


def _get_abs_scale(base_url: str, timeout: float = 8.0) -> tuple[float, float]:
    """Read live abs_scale_x/y from Bridge /status so raw abs_move matches visual coordinates 1:1."""
    try:
        _, _, raw = api_request(base_url, "GET", "/status", timeout=timeout)
        st = json.loads(raw.decode("utf-8", errors="replace"))
        prof = str(st.get("device_profile", "")).lower()
        sx = float(st.get("abs_scale_x", 0.93 if prof == "iphone" else 1.0))
        sy = float(st.get("abs_scale_y", 0.93 if prof == "iphone" else 1.0))
        return max(0.75, min(1.25, sx)), max(0.75, min(1.25, sy))
    except Exception:
        return (0.93, 0.93)


def _do_hold_drag(
    base_url: str,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    button: int = 3,
    ms: int = 600,
    steps: int = 16,
    settle_ms: int = 200,
    timeout: float = 20.0,
) -> dict:
    """Drag an object (e.g. IG Story sticker) on iOS 26 AssistiveTouch using a button mapped to 'Hold and Drag'.

    Critical iOS 26 facts verified live:
      1. AssistiveTouch 'Hold and Drag' grabs at the VISUAL pointer dot (direct u*10000, v*10000 — NO /0.93!).
      2. Keep the mapped button bitmask HELD (buttons=mask, e.g. 4 for Button 3) throughout every abs_move step,
         then release buttons=0 at destination (x2, y2).
    """
    mask = {1: 1, 2: 2, 3: 4}.get(int(button), 4)

    def _to_axis(u: float, v: float) -> tuple[int, int]:
        ax = int(round(max(0.0, min(1.0, u)) * 10000))
        ay = int(round(max(0.0, min(1.0, v)) * 10000))
        return ax, ay

    ax1, ay1 = _to_axis(x1, y1)
    ax2, ay2 = _to_axis(x2, y2)

    # 1. Move pointer cleanly to visual start (x1, y1) with no buttons pressed
    api_request(base_url, "POST", "/hid_test", {"action": "abs_move", "x": ax1, "y": ay1, "buttons": 0}, timeout=timeout)
    time.sleep(max(0.15, settle_ms / 1000.0))

    # 2. Press AND HOLD the 'Hold and Drag' button at (x1, y1)
    api_request(base_url, "POST", "/hid_test", {"action": "abs_move", "x": ax1, "y": ay1, "buttons": mask}, timeout=timeout)
    time.sleep(0.18)

    # 3. Glide smoothly to (x2, y2) while KEEPING buttons=mask held continuously
    n_steps = max(6, min(40, int(steps)))
    dt = max(0.018, (max(200, int(ms)) / 1000.0) / n_steps)
    for i in range(1, n_steps + 1):
        t = i / n_steps
        ax = int(round(ax1 + (ax2 - ax1) * t))
        ay = int(round(ay1 + (ay2 - ay1) * t))
        api_request(
            base_url,
            "POST",
            "/hid_test",
            {"action": "abs_move", "x": ax, "y": ay, "buttons": mask},
            timeout=timeout,
        )
        time.sleep(dt)

    time.sleep(0.15)
    # 4. Release button at destination (x2, y2)
    api_request(base_url, "POST", "/hid_test", {"action": "abs_move", "x": ax2, "y": ay2, "buttons": 0}, timeout=timeout)
    return {
        "ok": True,
        "action": "hold_drag",
        "button": int(button),
        "mask": mask,
        "from": [round(x1, 4), round(y1, 4)],
        "to": [round(x2, 4), round(y2, 4)],
        "steps": n_steps,
    }


def cmd_hold_drag(args: argparse.Namespace) -> None:
    res = _do_hold_drag(
        args.url,
        args.x1,
        args.y1,
        args.x2,
        args.y2,
        button=args.button,
        ms=args.ms,
        steps=args.steps,
        settle_ms=args.settle_ms,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _do_paste(
    base_url: str,
    x: float,
    y: float,
    *,
    offset_y: float = 0.055,
    wait_ms: int = 500,
    timeout: float = 15.0,
) -> dict:
    """Tap a text field to reveal the iOS Paste callout bubble and tap Paste (~1s vs ~30s Telex typing)."""
    api_request(base_url, "POST", "/tap", {"x": x, "y": y, "hold_ms": 85, "count": 1}, timeout=timeout)
    time.sleep(max(0.25, wait_ms / 1000.0))
    py = max(0.04, min(0.96, y - offset_y))
    api_request(base_url, "POST", "/tap", {"x": x, "y": py, "hold_ms": 85, "count": 1}, timeout=timeout)
    return {"ok": True, "action": "paste", "field": [x, y], "paste_tap": [x, round(py, 4)]}


def cmd_paste(args: argparse.Namespace) -> None:
    res = _do_paste(args.url, args.x, args.y, offset_y=args.offset_y, wait_ms=args.wait_ms, timeout=args.timeout)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _run_type_text(
    base_url: str,
    raw_text: str,
    *,
    url_keyboard: bool = False,
    telex: bool = True,
    delay_ms: int = 300,
    hold_ms: int = 85,
    layout: str = "auto",
    timeout: float = 15.0,
) -> dict:
    kb_layout = _detect_kb_layout(base_url, layout, timeout=timeout)
    kb = _build_kb_maps(kb_layout)
    kb_alpha = kb["alpha"]
    kb_url_extra = kb["url_extra"]
    kb_123 = kb["url_123"] if url_keyboard else kb["k123"]
    kb_shift = kb["shift"]
    kb_123_key = kb["k123_key"]

    to_type = escape_vietnamese_telex(raw_text) if telex else raw_text
    delay_s = max(0.18, delay_ms / 1000.0)
    hold_ms = max(60, hold_ms)
    mode_delay_s = max(0.42, delay_s + 0.15)
    shift_delay_s = max(0.24, delay_s)

    def _tap_key(pt: tuple[float, float], wait_s: float) -> None:
        api_request(base_url, "POST", "/tap", {"x": pt[0], "y": pt[1], "hold_ms": hold_ms, "count": 1}, timeout=timeout)
        time.sleep(wait_s)

    in_123 = False
    sent_keys = 0
    for ch in to_type:
        low = ch.lower()
        if low in kb_alpha:
            if in_123:
                _tap_key(kb_123_key, mode_delay_s)
                in_123 = False
            if ch.isupper():
                _tap_key(kb_shift, shift_delay_s)
            _tap_key(kb_alpha[low], delay_s)
            sent_keys += 1
        elif url_keyboard and ch in kb_url_extra:
            # '.' and '/' live on Row 4 of BOTH alpha and 123 pages on iOS URL keyboards — no mode toggle needed!
            _tap_key(kb_url_extra[ch], delay_s)
            sent_keys += 1
        elif ch in kb_123:
            if not in_123:
                _tap_key(kb_123_key, mode_delay_s)
                in_123 = True
            _tap_key(kb_123[ch], delay_s)
            sent_keys += 1
    if in_123:
        _tap_key(kb_123_key, mode_delay_s)
    return {
        "ok": True,
        "input": raw_text,
        "typed_sequence": to_type,
        "keyboard_layout": kb_layout,
        "telex_escaped": bool(telex),
        "keys_sent": sent_keys,
        "delay_ms": delay_ms,
        "hold_ms": hold_ms,
    }


def _save_screenshot(base_url: str, out: str, *, grid: bool = True, timeout: float = 25.0) -> dict:
    path = "/screenshot?grid=1" if grid else "/screenshot"
    _, ctype, raw = api_request(base_url, "GET", path, timeout=max(timeout, 25.0))
    dims = png_dimensions(raw)
    if dims is None:
        raise RuntimeError(f"Expected PNG from {path}, got {ctype!r} ({len(raw)} bytes)")
    out_path = Path(out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(raw)
    return {"ok": True, "saved": str(out_path), "size": list(dims), "bytes": len(raw), "grid": grid}


def cmd_batch(args: argparse.Namespace) -> None:
    """Execute a JSON list of actions in one CLI call to eliminate slow 1-tap-per-LLM-turn loops.

    Each step is a list or dict, e.g.:
      [["tap", 0.89, 0.145], ["sleep", 0.9], ["tap", 0.80, 0.585], ["sleep", 1.0], ["screenshot", "out.png"]]
    Supported ops: tap, long_press, swipe, scroll, button, hold_drag, paste, type, clear_text,
                   home, wake, unlock, sleep, screenshot.
    """
    spec_text = args.spec
    if Path(spec_text).is_file():
        loaded = json.loads(Path(spec_text).read_text(encoding="utf-8-sig"))
    else:
        loaded = json.loads(spec_text)
    if isinstance(loaded, dict) and isinstance(loaded.get("steps"), list):
        steps = loaded["steps"]
    else:
        steps = loaded
    if not isinstance(steps, list):
        sys.stderr.write("batch spec must be a JSON array of steps (or {\"steps\": [...]})\n")
        sys.exit(1)

    if getattr(args, "server", False):
        _, _, raw = api_request(args.url, "POST", "/batch", {"steps": steps}, timeout=max(args.timeout, 90.0))
        res = json.loads(raw.decode("utf-8", errors="replace"))
        if args.out:
            res["final_screenshot"] = _save_screenshot(args.url, args.out, grid=True, timeout=args.timeout)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    results: list[dict] = []
    for idx, step in enumerate(steps):
        if isinstance(step, list):
            op = str(step[0]).lower()
            sargs = step[1:]
            kw: dict = {}
        elif isinstance(step, dict):
            op = str(step.get("op") or step.get("action") or "").lower()
            sargs = []
            kw = step
        else:
            raise ValueError(f"Invalid step #{idx}: {step!r}")

        if op == "sleep":
            if sargs:
                sec = float(sargs[0])
            elif kw.get("ms") is not None and kw.get("sec") is None:
                sec = float(kw["ms"]) / 1000.0
            else:
                sec = float(kw.get("sec", 0.5))
            time.sleep(max(0.0, sec))
            results.append({"step": idx, "op": "sleep", "sec": round(sec, 4)})
        elif op == "safe_tap":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            body = {
                "x": x,
                "y": y,
                "hold_ms": int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 85)),
                "count": int(sargs[3] if len(sargs) > 3 else kw.get("count", 1)),
                "force": bool(kw.get("force", False)),
                "fresh_ocr": bool(kw.get("fresh_ocr", True)),
            }
            _, _, raw = api_request(args.url, "POST", "/safe_tap", body, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "safe_tap", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "check_preview":
            _, _, raw = api_request(args.url, "POST", "/guard/check_preview", {"out": kw.get("out")}, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "check_preview", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "assert_account":
            exp = str(sargs[0] if sargs else kw.get("expected", kw.get("account", "")))
            _, _, raw = api_request(args.url, "POST", "/guard/assert_account", {"expected": exp}, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "assert_account", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "check_music":
            q = str(sargs[0] if sargs else kw.get("query", ""))
            _, _, raw = api_request(args.url, "POST", "/guard/check_music", {"query": q}, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "check_music", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "tap":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 85))
            count = int(sargs[3] if len(sargs) > 3 else kw.get("count", 1))
            _, _, raw = api_request(args.url, "POST", "/tap", {"x": x, "y": y, "hold_ms": hold, "count": count}, timeout=args.timeout)
            results.append({"step": idx, "op": "tap", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "long_press":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 700))
            _, _, raw = api_request(args.url, "POST", "/long_press", {"x": x, "y": y, "hold_ms": hold}, timeout=args.timeout)
            results.append({"step": idx, "op": "long_press", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "swipe":
            x1, y1, x2, y2 = (float(sargs[i]) for i in range(4)) if len(sargs) >= 4 else (float(kw["x1"]), float(kw["y1"]), float(kw["x2"]), float(kw["y2"]))
            ms = int(sargs[4] if len(sargs) > 4 else kw.get("ms", 300))
            body = {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "ms": ms}
            if kw.get("settle"):
                body["settle"] = True
                body["settle_timeout"] = float(kw.get("settle_timeout", 2.5))
            _, _, raw = api_request(args.url, "POST", "/swipe", body, timeout=max(args.timeout, 15.0))
            results.append({"step": idx, "op": "swipe", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "wait_settled":
            body = {
                "timeout": float(sargs[0] if sargs else kw.get("timeout", 3.5)),
                "stable_ms": int(kw.get("stable_ms", 420)),
                "poll_ms": int(kw.get("poll_ms", 110)),
                "max_diff": float(kw.get("max_diff", 0.004)),
            }
            _, _, raw = api_request(args.url, "POST", "/wait_settled", body, timeout=max(args.timeout, body["timeout"] + 6.0))
            results.append({"step": idx, "op": "wait_settled", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "ocr":
            q = "0" if kw.get("fresh") is False else "1"
            _, _, raw = api_request(args.url, "GET", f"/ocr?fresh={q}", timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "ocr", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "tap_text":
            body = dict(kw)
            body.pop("op", None)
            body.pop("action", None)
            if sargs:
                body["text"] = str(sargs[0])
            _, _, raw = api_request(args.url, "POST", "/tap_text", body, timeout=max(args.timeout, float(body.get("timeout", 5.0)) + 8.0))
            results.append({"step": idx, "op": "tap_text", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "tap_toggle":
            body = dict(kw)
            body.pop("op", None)
            body.pop("action", None)
            if len(sargs) > 0:
                body["label"] = str(sargs[0])
            if len(sargs) > 1:
                body["target_state"] = sargs[1]
            _, _, raw = api_request(args.url, "POST", "/tap_toggle", body, timeout=max(args.timeout, float(body.get("timeout", 5.0)) + 10.0))
            results.append({"step": idx, "op": "tap_toggle", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "wait_for_text":
            body = dict(kw)
            body.pop("op", None)
            body.pop("action", None)
            if sargs:
                body["text"] = str(sargs[0])
            _, _, raw = api_request(args.url, "POST", "/wait_for_text", body, timeout=max(args.timeout, float(body.get("timeout", 10.0)) + 8.0))
            results.append({"step": idx, "op": "wait_for_text", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "scroll_to_text":
            body = dict(kw)
            body.pop("op", None)
            body.pop("action", None)
            if sargs:
                body["text"] = str(sargs[0])
            _, _, raw = api_request(args.url, "POST", "/scroll_to_text", body, timeout=max(args.timeout, 45.0))
            results.append({"step": idx, "op": "scroll_to_text", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "clipboard":
            txt = str(sargs[0] if sargs else kw.get("text", ""))
            _, _, raw = api_request(args.url, "POST", "/clipboard", {"text": txt}, timeout=args.timeout)
            results.append({"step": idx, "op": "clipboard", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "hid_type":
            txt = str(sargs[0] if sargs else kw["text"])
            body = {"text": txt, "delay_ms": int(kw.get("delay_ms", 25)), "press_enter": bool(kw.get("press_enter", kw.get("enter", False)))}
            _, _, raw = api_request(args.url, "POST", "/hid_type", body, timeout=max(args.timeout, 30.0))
            results.append({"step": idx, "op": "hid_type", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "hid_hotkey":
            body = {"modifiers": sargs[0] if sargs else kw.get("combo", kw.get("modifiers", "")), "key": str(sargs[1]) if len(sargs) > 1 else str(kw.get("key", ""))}
            _, _, raw = api_request(args.url, "POST", "/hid_hotkey", body, timeout=args.timeout)
            results.append({"step": idx, "op": "hid_hotkey", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "scroll":
            wheel = int(sargs[0] if len(sargs) > 0 else kw["wheel"])
            n_steps = int(sargs[1] if len(sargs) > 1 else kw.get("steps", 6))
            x = float(kw.get("x", 0.5))
            y = float(kw.get("y", 0.5))
            _, _, raw = api_request(args.url, "POST", "/scroll", {"x": x, "y": y, "wheel": wheel, "steps": n_steps, "delay_ms": int(kw.get("delay_ms", 35))}, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "scroll", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "button":
            btn = int(sargs[0] if len(sargs) > 0 else kw["button"])
            body = {"button": btn, "report": kw.get("report", "abs"), "hold_ms": int(kw.get("hold_ms", 85))}
            if len(sargs) >= 3:
                body["x"], body["y"] = float(sargs[1]), float(sargs[2])
            elif "x" in kw and "y" in kw:
                body["x"], body["y"] = float(kw["x"]), float(kw["y"])
            _, _, raw = api_request(args.url, "POST", "/button", body, timeout=args.timeout)
            results.append({"step": idx, "op": "button", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "hold_drag":
            x1, y1, x2, y2 = (float(sargs[i]) for i in range(4)) if len(sargs) >= 4 else (float(kw["x1"]), float(kw["y1"]), float(kw["x2"]), float(kw["y2"]))
            res = _do_hold_drag(args.url, x1, y1, x2, y2, button=int(kw.get("button", 3)), ms=int(kw.get("ms", 600)), steps=int(kw.get("steps", 16)), timeout=args.timeout)
            results.append({"step": idx, **res})
        elif op == "paste":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            res = _do_paste(args.url, x, y, offset_y=float(kw.get("offset_y", 0.055)), timeout=args.timeout)
            results.append({"step": idx, **res})
        elif op == "type":
            txt = str(sargs[0] if sargs else kw["text"])
            res = _run_type_text(
                args.url,
                txt,
                url_keyboard=bool(kw.get("url_keyboard", False)),
                telex=bool(kw.get("telex", True)),
                delay_ms=int(kw.get("delay_ms", 300)),
                hold_ms=int(kw.get("hold_ms", 85)),
                layout=str(kw.get("layout", "auto")),
                timeout=args.timeout,
            )
            results.append({"step": idx, "op": "type", "layout": res["keyboard_layout"], "keys_sent": res["keys_sent"], "typed": res["typed_sequence"]})
        elif op == "clear_text":
            hold = int(sargs[0] if sargs else kw.get("hold_ms", 1800))
            kb = _build_kb_maps(_detect_kb_layout(args.url, str(kw.get("layout", "auto")), timeout=args.timeout))
            bs = kb["bs"]
            api_request(args.url, "POST", "/long_press", {"x": bs[0], "y": bs[1], "hold_ms": hold}, timeout=max(args.timeout, 12.0))
            time.sleep(0.4)
            results.append({"step": idx, "op": "clear_text", "hold_ms": hold, "layout": kb["layout"]})
        elif op in ("home", "wake"):
            _, _, raw = api_request(args.url, "POST", f"/{op}", {}, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": op, "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "unlock":
            pin = str(sargs[0] if sargs else kw["pin"])
            _, _, raw = api_request(args.url, "POST", "/unlock", {"pin": pin}, timeout=max(args.timeout, 20.0))
            results.append({"step": idx, "op": "unlock", "resp": json.loads(raw.decode("utf-8", errors="replace"))})
        elif op == "screenshot":
            out = str(sargs[0] if sargs else kw.get("out", "ipad_screen_grid.png"))
            grid = bool(kw.get("grid", True))
            res = _save_screenshot(args.url, out, grid=grid, timeout=args.timeout)
            results.append({"step": idx, "op": "screenshot", **res})
        else:
            raise ValueError(f"Unsupported batch op at step #{idx}: {op!r}")

    if args.out:
        res = _save_screenshot(args.url, args.out, grid=True, timeout=args.timeout)
        results.append({"step": len(steps), "op": "screenshot", **res})
    print(json.dumps({"ok": True, "executed": len(results), "results": results}, ensure_ascii=False, indent=2))


def cmd_ig_link_sticker(args: argparse.Namespace) -> None:
    """Automated Instagram Story Link Sticker flow on iPhone 11 Pro (iOS 26, abs_scale=0.93).

    Starts from the IG Story editor screen (photo already selected). Opens Sticker tray -> taps LINK ->
    enters URL (either 1s Clipboard Paste via --use-clipboard or Telex-safe slow typing) -> optionally
    fills Customize sticker text -> takes QA screenshot (and optionally taps Done + hold_drag to target Y).
    """
    log: list[dict] = []
    # 1. Open Sticker tray -> tap LINK
    api_request(args.url, "POST", "/tap", {"x": 0.89, "y": 0.145, "hold_ms": 90, "count": 1}, timeout=args.timeout)
    time.sleep(0.95)
    api_request(args.url, "POST", "/tap", {"x": 0.80, "y": 0.585, "hold_ms": 90, "count": 1}, timeout=args.timeout)
    time.sleep(1.0)
    log.append({"stage": "opened_link_modal"})

    # 2. Fill URL (Paste 1s or slow Telex-safe typing)
    if args.use_clipboard:
        log.append(_do_paste(args.url, 0.45, 0.195, offset_y=0.055, timeout=args.timeout))
        time.sleep(0.5)
    else:
        log.append(_run_type_text(args.url, args.link_url, url_keyboard=True, telex=True, delay_ms=args.delay_ms, hold_ms=85, timeout=args.timeout))
        time.sleep(0.4)

    # 3. Optional Customize sticker text
    if args.label:
        api_request(args.url, "POST", "/tap", {"x": 0.35, "y": 0.305, "hold_ms": 90, "count": 1}, timeout=args.timeout)
        time.sleep(0.6)
        log.append(_run_type_text(args.url, args.label, url_keyboard=False, telex=True, delay_ms=args.delay_ms, hold_ms=85, timeout=args.timeout))
        time.sleep(0.4)

    # 4. Optional Done + Hold-and-Drag placement
    if args.done:
        api_request(args.url, "POST", "/tap", {"x": 0.88, "y": 0.12, "hold_ms": 90, "count": 1}, timeout=args.timeout)
        time.sleep(1.0)
        log.append({"stage": "tapped_done"})
        if args.drag_y is not None:
            log.append(_do_hold_drag(args.url, 0.50, 0.46, 0.50, float(args.drag_y), button=args.drag_button, ms=650, steps=18, timeout=args.timeout))
            time.sleep(0.6)

    if args.out:
        log.append(_save_screenshot(args.url, args.out, grid=True, timeout=args.timeout))
    print(json.dumps({"ok": True, "stages": log}, ensure_ascii=False, indent=2))


def _ssh_ps(ssh_host: str, ps_script: str, timeout: float = 30.0) -> str:
    b64 = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_host, f"powershell -NoProfile -EncodedCommand {b64}"],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        sys.stderr.write(f"SSH command failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}\n")
        sys.exit(proc.returncode or 1)
    return proc.stdout.strip()


def cmd_push(args: argparse.Namespace) -> None:
    src = Path(args.file).expanduser().resolve()
    if not src.is_file():
        sys.stderr.write(f"Local file not found: {src}\n")
        sys.exit(1)

    raw_name = args.name.strip() if args.name else src.name
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).lstrip("._") or f"media{src.suffix.lower()}"
    if not Path(safe_name).suffix and src.suffix:
        safe_name += src.suffix.lower()

    # Ensure drop dir & server are up before/after upload
    clear_clause = ""
    if args.clear:
        clear_clause = f"Get-ChildItem '{HOME_DROP_DIR}' -File | Remove-Item -Force -ErrorAction SilentlyContinue\n"
    _ssh_ps(
        args.ssh_host,
        f"New-Item -ItemType Directory -Force -Path '{HOME_DROP_DIR}' | Out-Null\n{clear_clause}",
    )

    remote_scp = f"{args.ssh_host}:{HOME_DROP_DIR.replace(chr(92), '/')}/{safe_name}"
    proc = subprocess.run(
        ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", str(src), remote_scp],
        capture_output=True,
        text=True,
        timeout=max(args.timeout, 180.0),
    )
    if proc.returncode != 0:
        sys.stderr.write(f"SCP upload failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}\n")
        sys.exit(proc.returncode or 1)

    # Mark _latest.txt, ensure media_drop_server.py is running, and return LAN URL
    ps_post = f"""
Set-Content -Path '{HOME_DROP_DIR}\\_latest.txt' -Value '{safe_name}' -Encoding UTF8 -NoNewline
$alive = $false
try {{
  $h = Invoke-RestMethod -Uri 'http://127.0.0.1:{HOME_DROP_PORT}/health' -TimeoutSec 2
  $alive = $true
}} catch {{}}
if (-not $alive) {{
  Start-Process -WindowStyle Hidden python -ArgumentList 'media_drop_server.py'
  Start-Sleep -Seconds 2
  $h = Invoke-RestMethod -Uri 'http://127.0.0.1:{HOME_DROP_PORT}/health' -TimeoutSec 3
}}
$latest = Invoke-RestMethod -Uri 'http://127.0.0.1:{HOME_DROP_PORT}/latest.json' -TimeoutSec 3
[PSCustomObject]@{{
  ok = $true
  filename = $latest.filename
  size = $latest.size
  mime = $latest.mime
  lan_ip = $h.lan_ip
  port = $h.port
  latest_url = "http://$($h.lan_ip):$($h.port)/latest"
  file_url = "http://$($h.lan_ip):$($h.port)$($latest.url)"
  page_url = "http://$($h.lan_ip):$($h.port)/"
}} | ConvertTo-Json -Compress
"""
    out = _ssh_ps(args.ssh_host, ps_post)
    print_json_response(out.encode("utf-8"))


def cmd_drop_status(args: argparse.Namespace) -> None:
    ps = f"""
try {{
  $h = Invoke-RestMethod -Uri 'http://127.0.0.1:{HOME_DROP_PORT}/health' -TimeoutSec 3
  $h | ConvertTo-Json -Compress
}} catch {{
  [PSCustomObject]@{{ ok = $false; error = $_.Exception.Message }} | ConvertTo-Json -Compress
}}
"""
    out = _ssh_ps(args.ssh_host, ps)
    print_json_response(out.encode("utf-8"))


def _import_app_module(name: str):
    app_dir = str(Path(__file__).resolve().parent / "app")
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    return __import__(name)


def _import_fleet():
    return _import_app_module("fleet")


def cmd_fleet(args: argparse.Namespace) -> None:
    fleet = _import_fleet()
    results = fleet.probe_fleet_parallel(timeout=args.timeout if args.timeout < 5 else 2.5)
    if args.json:
        out = []
        for item in results:
            n = item["node"]
            st = item.get("status") or {}
            m = item.get("media") or {}
            out.append({
                "id": n.id,
                "name": n.name,
                "bridge_url": n.bridge_url,
                "online": item["online"],
                "latency_ms": item["latency_ms"],
                "device_name": st.get("device_name"),
                "profile": st.get("device_profile") or n.profile,
                "hid_subscribed": st.get("hid_subscribed"),
                "airplay_window": st.get("airplay_window"),
                "video_size": st.get("video_size"),
                "media_count": m.get("total_count"),
                "error": item["error"],
            })
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    print(f"{'ID':<15} {'STATUS':<8} {'MS':>5} {'DEVICE':<18} {'HID':>4} {'AIRPLAY':<12} {'INBOX':>5}  URL")
    print("-" * 96)
    for item in results:
        n = item["node"]
        st = item.get("status") or {}
        m = item.get("media") or {}
        if item["online"]:
            stat = "LIVE" if st.get("airplay_window") else "STANDBY"
            dev = str(st.get("device_name") or n.name)[:17]
            hid = str(st.get("hid_subscribed", 0))
            air = str(st.get("video_size") or ("wait" if st.get("uxplay_up") else "off"))[:11]
            inbox = str(m.get("total_count")) if m else "-"
        else:
            stat = "OFFLINE"
            dev = n.name[:17]
            hid = "-"
            air = "-"
            inbox = "-"
        print(f"{n.id:<15} {stat:<8} {item['latency_ms']:>4}ms {dev:<18} {hid:>4} {air:<12} {inbox:>5}  {n.bridge_url}")


def cmd_fleet_add(args: argparse.Namespace) -> None:
    fleet = _import_fleet()
    url = args.bridge_url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    node = fleet.FleetNode(
        id=args.id.strip(),
        name=(args.name or args.id).strip(),
        bridge_url=url,
        profile=args.profile,
        tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
    )
    fleet.upsert_node(node)
    print(json.dumps({"ok": True, "node": node.__dict__}, indent=2, ensure_ascii=False))


def cmd_push_media(args: argparse.Namespace) -> None:
    uploaded = []
    preflight_report = []
    last_manifest = None
    auto_ios_safe = not bool(getattr(args, "raw", False))
    vp_mod = _import_app_module("video_preflight") if auto_ios_safe else None

    for idx, fpath in enumerate(args.files):
        src = Path(fpath).expanduser().resolve()
        if not src.is_file():
            sys.stderr.write(f"File not found: {src}\n")
            sys.exit(1)
        upload_src = src
        if vp_mod is not None and src.suffix.lower() in vp_mod.VIDEO_EXTENSIONS:
            pf = vp_mod.ensure_ios_safe_video(src)
            preflight_report.append({
                "source": src.name,
                "ok": pf.get("ok"),
                "transcoded": pf.get("transcoded", False),
                "before_issues": pf.get("before_issues", []),
                "elapsed_sec": pf.get("elapsed_sec"),
                "output": Path(pf["path"]).name if pf.get("path") else src.name,
                "error": pf.get("error"),
            })
            if not pf.get("ok"):
                sys.stderr.write(f"iOS-safe video preflight FAILED for {src.name}: {pf.get('error')}\n")
                sys.stderr.write("Pass --raw to bypass preflight intentionally.\n")
                sys.exit(2)
            upload_src = Path(pf["path"])
        raw = upload_src.read_bytes()
        q = "?clear=1" if (args.clear and idx == 0) else ""
        url = f"{args.url}/media/upload{q}"
        req = urllib.request.Request(
            url,
            data=raw,
            headers={"Content-Type": "application/octet-stream", "X-Filename": upload_src.name},
            method="POST",
        )
        try:
            with OPENER.open(req, timeout=max(args.timeout, 90.0)) as resp:
                res = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            sys.stderr.write(f"Upload HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}\n")
            sys.exit(2)
        except Exception as e:
            sys.stderr.write(f"Upload failed to {url}: {e}\n")
            sys.exit(1)
        if not res.get("ok"):
            sys.stderr.write(f"Upload rejected: {res}\n")
            sys.exit(2)
        uploaded.append(res.get("filename", upload_src.name))
        last_manifest = res.get("manifest")

    usb_res = None
    if args.usb:
        _, _, usb_raw = api_request(
            args.url,
            "POST",
            "/media/usb_push",
            {"files": uploaded, "bundle_id": args.bundle_id or ""},
            timeout=max(args.timeout, 90.0),
        )
        usb_res = json.loads(usb_raw.decode("utf-8", errors="replace"))

    print(
        json.dumps(
            {
                "ok": True,
                "target_url": args.url,
                "ios_safe_preflight": auto_ios_safe,
                "uploaded_count": len(uploaded),
                "uploaded": uploaded,
                "preflight": preflight_report,
                "manifest_url": (last_manifest or {}).get("pending_manifest_url"),
                "shortcut_page_url": (last_manifest or {}).get("shortcut_page_url"),
                "usb": usb_res,
            },
            indent=2,
            ensure_ascii=False,
        )
    )


def cmd_media_status(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "GET", "/media/status", timeout=args.timeout)
    print_json_response(raw)


def cmd_media_clear(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "POST", "/media/clear", {}, timeout=args.timeout)
    print_json_response(raw)


def cmd_usb_push(args: argparse.Namespace) -> None:
    payload = {"files": args.files or None, "bundle_id": args.bundle_id or ""}
    _, _, raw = api_request(args.url, "POST", "/media/usb_push", payload, timeout=max(args.timeout, 90.0))
    print_json_response(raw)


# --- v4 Safety Guardrails, Video Preflight, Post Pack Linter & IG Workflow ---

def cmd_preflight_video(args: argparse.Namespace) -> None:
    vp = _import_app_module("video_preflight")
    if args.fix or args.force:
        res = vp.ensure_ios_safe_video(args.file, out_path=args.out, force_transcode=bool(args.force))
    else:
        pr = vp.probe_video(args.file)
        sf = vp.check_ios_reel_safety(pr) if pr.get("ok") else {"safe": False, "issues": [pr.get("error", "probe failed")], "warnings": []}
        res = {"ok": bool(sf.get("safe")), "probe": pr, "safety": sf}
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_pack_init(args: argparse.Namespace) -> None:
    pp = _import_app_module("post_pack")
    ai_val = None if args.ai_label is None else (args.ai_label == "on")
    pack = pp.build_post_pack(
        account=args.account,
        video=args.video,
        cover=args.cover or "",
        caption_line1=args.line1 or "",
        hashtags=args.tags or "",
        caption=args.caption or "",
        tiktok_caption=args.tiktok_caption or "",
        node=args.pack_node or "",
        channel_rule=args.rule or "",
        platform=args.platform,
        mode=args.mode,
        add_ai_label=ai_val,
        audio_mode=args.audio_mode,
        audio_query=args.audio_query or "",
        allow_off_hours=bool(args.allow_off_hours),
    )
    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding="utf-8")
    val = pp.validate_post_pack(pack, fix_video=False, check_video=not args.no_video_check)
    print(json.dumps({"ok": val["ok"], "path": str(out), "pack": pack, "validation": val}, indent=2, ensure_ascii=False))
    if not val["ok"]:
        sys.exit(2)


def cmd_pack_lint(args: argparse.Namespace) -> None:
    pp = _import_app_module("post_pack")
    p = Path(args.pack).expanduser().resolve()
    if not p.is_file():
        sys.stderr.write(f"Post Pack not found: {p}\n")
        sys.exit(1)
    pack = json.loads(p.read_text(encoding="utf-8-sig"))
    if args.allow_off_hours:
        pack["allow_off_hours"] = True
    val = pp.validate_post_pack(pack, fix_video=bool(args.fix_video), check_video=True)
    if args.fix_video and val.get("ok") and val.get("resolved_video") and val["resolved_video"] != pack.get("video"):
        pack["video"] = val["resolved_video"]
        p.write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(val, indent=2, ensure_ascii=False))
    if not val.get("ok"):
        sys.exit(2)


def cmd_pack_edit(args: argparse.Namespace) -> None:
    pp = _import_app_module("post_pack")
    p = Path(args.pack).expanduser().resolve()
    if not p.is_file():
        sys.stderr.write(f"Post Pack not found: {p}\n")
        sys.exit(1)
    pack = json.loads(p.read_text(encoding="utf-8-sig"))
    if args.account is not None:
        pack["account"] = pp.norm_handle(args.account)
    if args.platform is not None:
        pack["platform"] = args.platform
    if args.tiktok_caption is not None:
        pack["tiktok_caption"] = args.tiktok_caption.strip()
    if args.line1 is not None:
        pack["caption_line1"] = args.line1.strip()
        pack["caption"] = ""
    if args.tags is not None:
        pack["hashtags"] = pp.normalize_hashtags(args.tags)
        pack["caption"] = ""
    if args.caption is not None:
        pack["caption"] = args.caption.strip()
    if args.video is not None:
        pack["video"] = str(Path(args.video).expanduser().resolve())
    if args.cover is not None:
        pack["cover"] = str(Path(args.cover).expanduser().resolve()) if args.cover else ""
    if args.ai_label is not None:
        pack["add_ai_label"] = args.ai_label == "on"
    if args.mode is not None:
        pack["mode"] = args.mode
    if args.audio_query is not None:
        pack["audio_query"] = args.audio_query.strip()
    if args.allow_off_hours is not None:
        pack["allow_off_hours"] = args.allow_off_hours == "on"
    p.write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding="utf-8")
    val = pp.validate_post_pack(pack, fix_video=False, check_video=not args.no_video_check)
    print(json.dumps({"ok": val["ok"], "path": str(p), "pack": pack, "validation": val}, indent=2, ensure_ascii=False))
    if not val.get("ok"):
        sys.exit(2)


def cmd_account_check(args: argparse.Namespace) -> None:
    pp = _import_app_module("post_pack")
    if args.handle:
        res = pp.check_account_readiness(args.handle)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not res.get("ready"):
            sys.exit(2)
        return
    reg = pp.load_account_registry()
    all_res = {h: pp.check_account_readiness(h) for h in sorted(reg.keys())}
    print(json.dumps(all_res, indent=2, ensure_ascii=False))


def cmd_account_set(args: argparse.Namespace) -> None:
    pp = _import_app_module("post_pack")
    updates: dict = {}
    if args.node is not None:
        updates["node"] = args.node
    if args.account_type is not None:
        updates["account_type"] = args.account_type
    if args.highest_quality is not None:
        updates["highest_quality_on"] = args.highest_quality == "on"
    if args.save_archive is not None:
        updates["save_story_archive_on"] = args.save_archive == "on"
    if args.min_age is not None:
        updates["min_age_countries"] = [x.strip() for x in args.min_age.split(",") if x.strip()]
    if args.ios_perms is not None:
        updates["ios_permissions_granted"] = [x.strip() for x in args.ios_perms.split(",") if x.strip()]
    if args.auto_update_disabled is not None:
        updates["auto_update_disabled"] = args.auto_update_disabled == "on"
    if args.notes is not None:
        updates["notes"] = args.notes
    if getattr(args, "bio_link", None) is not None:
        updates["bio_link"] = args.bio_link
    if getattr(args, "bio_text", None) is not None:
        updates["bio_text"] = args.bio_text
    ts: dict = {}
    if getattr(args, "followers", None) is not None:
        ts["followers"] = args.followers
    if getattr(args, "views_7d", None) is not None:
        ts["views_7d"] = args.views_7d
    if getattr(args, "us_pct", None) is not None:
        ts["us_pct"] = args.us_pct
    if getattr(args, "clicks_7d", None) is not None:
        ts["link_clicks_7d"] = args.clicks_7d
    if getattr(args, "story_views_avg", None) is not None:
        ts["story_views_avg"] = args.story_views_avg
    if getattr(args, "traffic_note", None) is not None:
        ts["note"] = args.traffic_note
    if ts:
        updates["traffic_snapshot"] = ts
    rec = pp.update_account_record(args.handle, updates)
    chk = pp.check_account_readiness(args.handle)
    print(json.dumps({"ok": True, "record": rec, "readiness": chk}, indent=2, ensure_ascii=False))


def cmd_safe_tap(args: argparse.Namespace) -> None:
    body = {
        "x": args.x,
        "y": args.y,
        "hold_ms": args.hold,
        "count": args.count,
        "force": bool(args.force),
        "fresh_ocr": not bool(args.cached_ocr),
    }
    _, _, raw = api_request(args.url, "POST", "/safe_tap", body, timeout=max(args.timeout, 20.0))
    print_json_response(raw)


def cmd_guard_screen(args: argparse.Namespace) -> None:
    q = f"/guard/screen?fresh={'0' if args.cached else '1'}&preview={'1' if args.preview else '0'}"
    _, _, raw = api_request(args.url, "GET", q, timeout=max(args.timeout, 20.0))
    if args.compact:
        d = json.loads(raw.decode("utf-8", errors="replace"))
        compact = {
            "ok": d.get("ok"),
            "capture_size": d.get("capture_size"),
            "stream_state": d.get("stream_state"),
            "blocking_modal": d.get("blocking_modal"),
            "preview_qa": d.get("preview_qa"),
            "ocr_lines": len(((d.get("ocr") or {}).get("lines")) or []),
        }
        print(json.dumps(compact, indent=2, ensure_ascii=False))
        return
    print_json_response(raw)


def cmd_check_preview(args: argparse.Namespace) -> None:
    _, _, raw = api_request(args.url, "POST", "/guard/check_preview", {"out": args.out}, timeout=max(args.timeout, 20.0))
    print_json_response(raw)


def cmd_assert_account(args: argparse.Namespace) -> None:
    pp = _import_app_module("post_pack")
    exp = pp.norm_handle(args.account)
    reg = pp.load_account_registry()
    others = [h for h in reg.keys() if h != exp]
    _, _, raw = api_request(
        args.url,
        "POST",
        "/guard/assert_account",
        {"expected": exp, "known_other_handles": others, "fresh": not bool(args.cached)},
        timeout=max(args.timeout, 20.0),
    )
    print_json_response(raw)


def cmd_check_music(args: argparse.Namespace) -> None:
    _, _, raw = api_request(
        args.url,
        "POST",
        "/guard/check_music",
        {"query": args.query or "", "fresh": not bool(args.cached)},
        timeout=max(args.timeout, 20.0),
    )
    print_json_response(raw)


def cmd_guard_qa(args: argparse.Namespace) -> None:
    wf = _import_app_module("ig_workflow")
    res = wf.run_ig_guard_qa(
        args.url,
        args.account,
        check_preview=not bool(args.no_preview),
        out_path=args.out,
        timeout=max(args.timeout, 25.0),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("pass_to_share"):
        sys.exit(2)


def cmd_fast_caption(args: argparse.Namespace) -> None:
    wf = _import_app_module("ig_workflow")
    text = Path(args.file).read_text(encoding="utf-8-sig") if args.file else (args.text or "")
    xy = (float(args.x), float(args.y)) if (args.x is not None and args.y is not None) else None
    res = wf.fast_input_caption(
        args.url,
        text,
        field_xy=xy,
        sync_shortcut_name=args.shortcut_name,
        clear_existing=not bool(args.no_clear),
        delay_ms=int(args.delay_ms),
        timeout=max(args.timeout, 25.0),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_ig_stage(args: argparse.Namespace) -> None:
    wf = _import_app_module("ig_workflow")
    res = wf.run_ig_stage_workflow(
        args.url,
        args.pack,
        dry_run=bool(args.dry_run),
        confirm_publish=bool(args.confirm_publish),
        allow_off_hours=bool(args.allow_off_hours),
        fix_video=not bool(args.no_fix_video),
        skip_upload=bool(args.skip_upload),
        verify_live_screen=not bool(args.skip_live_guard),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_ig_finalize(args: argparse.Namespace) -> None:
    wf = _import_app_module("ig_workflow")
    res = wf.run_ig_finalize_reel(
        args.url,
        args.pack,
        skip_caption=bool(args.skip_caption),
        skip_ai_label=bool(args.skip_ai_label),
        confirm_publish=bool(args.confirm_publish),
        allow_off_hours=bool(args.allow_off_hours),
        qa_out=args.qa_out,
        timeout=max(args.timeout, 25.0),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


# --- v5 TikTok US Organic Workflow & Studio Mini App Launcher ---

def cmd_tiktok_check_env(args: argparse.Namespace) -> None:
    tw = _import_app_module("tiktok_workflow")
    res = tw.run_tiktok_check_env(
        args.url,
        expected_account=args.account or "",
        timeout=max(args.timeout, 20.0),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_tiktok_stage(args: argparse.Namespace) -> None:
    tw = _import_app_module("tiktok_workflow")
    res = tw.run_tiktok_stage(
        args.url,
        args.pack,
        dry_run=bool(args.dry_run),
        confirm_publish=bool(args.confirm_publish),
        allow_off_hours=bool(args.allow_off_hours),
        fix_video=not bool(args.no_fix_video),
        skip_upload=bool(args.skip_upload),
        verify_live_screen=not bool(args.skip_live_guard),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_tiktok_finalize(args: argparse.Namespace) -> None:
    tw = _import_app_module("tiktok_workflow")
    res = tw.run_tiktok_finalize(
        args.url,
        args.pack,
        skip_caption=bool(args.skip_caption),
        skip_ai_label=bool(args.skip_ai_label),
        confirm_publish=bool(args.confirm_publish),
        allow_off_hours=bool(args.allow_off_hours),
        qa_out=args.qa_out,
        timeout=max(args.timeout, 25.0),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_studio(args: argparse.Namespace) -> None:
    sh = _import_app_module("studio_hub")
    app_url = f"{args.url.rstrip('/')}/app"
    if args.install_shortcut:
        res = sh.install_windows_desktop_mini_app(app_url)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not res.get("ok"):
            sys.exit(1)
        if not args.open:
            return
    res = sh.launch_windows_mini_app(app_url)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_pack_progress(args: argparse.Namespace) -> None:
    """1-call fast bulk update of Post lifecycle, Draft, Audio, Title, Preview, Story & Traffic (~5ms)."""
    updates: dict = {}
    if args.stage:
        updates["stage"] = args.stage
    if args.audio_source:
        updates["audio_source"] = args.audio_source
    if args.audio_track is not None:
        updates["audio_track"] = args.audio_track
    if args.karaoke_checked:
        updates["audio_karaoke_checked"] = True
    if args.title_status:
        updates["title_status"] = args.title_status
    if args.cover_set:
        updates["cover_set"] = True
    if args.preview_ok:
        updates["preview_9x16_ok"] = True
    if args.preview_img:
        updates["preview_image_path"] = str(Path(args.preview_img).expanduser().resolve())
    if args.ai_label:
        updates["ai_label_applied"] = args.ai_label == "on"
    if args.draft_loc is not None:
        updates["draft_location"] = args.draft_loc
    if args.schedule is not None:
        updates["scheduled_time_vn"] = args.schedule
    if args.handoff is not None:
        updates["handoff_note"] = args.handoff
    if args.story_status:
        updates["story_status"] = args.story_status
    if args.story_link is not None:
        updates["story_link"] = args.story_link
    if args.story_note is not None:
        updates["story_note"] = args.story_note
    if args.published_url is not None:
        updates["published_url"] = args.published_url
    if args.account_ok:
        updates["account_verified"] = True
    if args.vpn_ok:
        updates["vpn_us_verified"] = True
    if args.tt_env_ok:
        updates["tiktok_env_verified"] = True
    if args.golden_ok:
        updates["golden_time_verified"] = True

    tr: dict = {}
    if args.views is not None:
        tr["views"] = args.views
    if args.likes is not None:
        tr["likes"] = args.likes
    if args.saves is not None:
        tr["saves"] = args.saves
    if args.shares is not None:
        tr["shares"] = args.shares
    if args.clicks is not None:
        tr["link_clicks"] = args.clicks
    if args.us_pct is not None:
        tr["us_pct"] = args.us_pct
    if args.traffic_status:
        tr["status"] = args.traffic_status
    if args.traffic_note is not None:
        tr["note"] = args.traffic_note
    if tr:
        updates["traffic"] = tr

    body = {"pack_id": args.pack_id, "updates": updates, "auto_checklist": not bool(args.no_auto_checklist)}
    if args.local:
        sh = _import_app_module("studio_hub")
        hub = sh.StudioHub(None, None)
        pimg = updates.pop("preview_image_path", None)
        if pimg and Path(pimg).is_file():
            fn = hub.save_preview_proof(args.pack_id, pimg)
            if fn:
                updates["preview_image"] = fn
        res = hub.queue.update_pack_progress(args.pack_id, updates, auto_checklist=not bool(args.no_auto_checklist))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not res.get("ok"):
            sys.exit(2)
        return
    _, _, raw = api_request(args.url, "POST", "/hub/api/pack_progress", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_device_setup(args: argparse.Namespace) -> None:
    """View or bulk-update per-device Tool Setup checklist (iPhone abs_mouse vs iPad touch)."""
    pp = _import_app_module("post_pack")
    node_id = args.setup_node or args.node or ("home-ipad" if args.target == "ipad" else "work-iphone")
    if args.set_item:
        upd: dict[str, bool] = {}
        for pair in args.set_item:
            if "=" in pair:
                k, v = pair.split("=", 1)
                upd[k.strip()] = v.strip().lower() in ("1", "true", "on", "yes")
            else:
                upd[pair.strip()] = True
        if args.local:
            res = pp.update_device_setup(node_id, upd)
            print(json.dumps({"ok": True, "device_setup": res}, indent=2, ensure_ascii=False))
            return
        _, _, raw = api_request(args.url, "POST", "/hub/api/device_setup_toggle", {"node": node_id, "items": upd}, timeout=args.timeout)
        print_json_response(raw)
        return
    res = pp.get_device_setup_status(node_id)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ready") and args.strict:
        sys.exit(2)


def cmd_bio_check(args: argparse.Namespace) -> None:
    """Live HTTP verification of an account's Bio link (updates account_registry.json)."""
    if args.local:
        sh = _import_app_module("studio_hub")
        res = sh.StudioHub(None, None).check_bio_link(args.handle)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not res.get("ok"):
            sys.exit(2)
        return
    _, _, raw = api_request(args.url, "POST", "/hub/api/bio_check", {"handle": args.handle}, timeout=max(args.timeout, 15.0))
    print_json_response(raw)


def cmd_bt_diag(args: argparse.Namespace) -> None:
    """GET /diagnostics/bt (USB Apple devices, WinRT Classic/BLE states & BLE HID conflicts)."""
    _, _, raw = api_request(args.url, "GET", "/diagnostics/bt", timeout=max(args.timeout, 12.0))
    print_json_response(raw)


def cmd_device_register(args: argparse.Namespace) -> None:
    """POST /devices/upsert (hot-register & switch device profile in RAM without restarting Bridge)."""
    body: dict = {
        "name": args.name,
        "mac": args.mac or "",
        "profile": args.profile or "",
        "input_mode": args.input_mode or "",
        "screen_size": args.screen_size or "",
        "model": args.model or "",
        "select": not bool(args.no_select),
    }
    if args.abs_scale is not None:
        body["abs_scale"] = float(args.abs_scale)
    if args.ios_major is not None:
        body["ios_major"] = int(args.ios_major)
    _, _, raw = api_request(args.url, "POST", "/devices/upsert", body, timeout=args.timeout)
    print_json_response(raw)


def cmd_onboard(args: argparse.Namespace) -> None:
    """Run deterministic 1-shot device onboarding (or --preflight-only) with live JSON status logs."""
    ow = _import_app_module("onboard_workflow")
    node_id = args.node or ("home-ipad" if args.target == "ipad" else "work-iphone")
    if args.preflight_only:
        res = ow.run_onboard_preflight(args.url, node=node_id)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not res.get("ready_for_onboard") and args.strict:
            sys.exit(2)
        return
    skips = set(s.strip() for s in (args.skip_steps or "").split(",") if s.strip())
    res = ow.run_device_onboard(
        args.url,
        node=node_id,
        device_name=args.name or "",
        pin=args.pin or "",
        platform=args.platform,
        account=args.account or "",
        proxy_ip=args.proxy_ip or "",
        pc_name=args.pc_name or "",
        from_step=args.from_step or "",
        skip_steps=skips,
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        sys.exit(2)


def cmd_onboard_status(args: argparse.Namespace) -> None:
    """Inspect latest onboarding run status & step logs (live from Bridge or local onboard_logs/)."""
    node_id = args.node or ("home-ipad" if args.target == "ipad" else "work-iphone")
    if args.local:
        ow = _import_app_module("onboard_workflow")
        res = {
            "ok": True,
            "node": node_id,
            "latest": ow.load_latest_onboard_log(node_id),
            "history": ow.list_onboard_logs(limit=8),
            "shortcut_links": ow.load_shortcut_links(),
        }
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    _, _, raw = api_request(args.url, "GET", f"/hub/api/onboard_status?node={urllib.parse.quote(node_id)}", timeout=args.timeout)
    print_json_response(raw)


def cmd_shortcut_links(args: argparse.Namespace) -> None:
    """View or save 1-tap iCloud Shortcut links (sync Media / Sync Clipboard) for Remote Studio & onboard."""
    upd: dict = {}
    if args.sync_media is not None:
        upd["sync_media_url"] = args.sync_media
    if args.sync_clipboard is not None:
        upd["sync_clipboard_url"] = args.sync_clipboard
    if args.local:
        ow = _import_app_module("onboard_workflow")
        res = {"ok": True, "shortcut_links": ow.save_shortcut_links(upd) if upd else ow.load_shortcut_links()}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    if upd:
        _, _, raw = api_request(args.url, "POST", "/hub/api/shortcut_links", upd, timeout=args.timeout)
    else:
        _, _, raw = api_request(args.url, "GET", "/hub/api/shortcut_links", timeout=args.timeout)
    print_json_response(raw)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Control Apple device mesh via Tailscale/Local HTTP API (iPad, iPhone, Multi-Node Fleet).")
    p.add_argument("--node", default=None, help="Fleet node ID from app/fleet.json (e.g. home-ipad, work-iphone)")
    p.add_argument("--target", choices=["ipad", "iphone"], default="ipad", help="Device target shortcut: ipad=:18765, iphone=:18768")
    p.add_argument("--url", default=None, help=f"Explicit API base URL (overrides --node/--target)")
    p.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds (default: 15)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_st = sub.add_parser("status", help="GET /status")
    s_st.set_defaults(func=cmd_status)

    s_lg = sub.add_parser("logs", help="GET /logs")
    s_lg.set_defaults(func=cmd_logs)

    s_sc = sub.add_parser("screenshot", help="GET /screenshot[?grid=1] and save PNG")
    s_sc.add_argument("--grid", action="store_true", help="Overlay 0.1..0.9 coordinate grid (?grid=1)")
    s_sc.add_argument("--out", default="ipad_screen.png", help="Output PNG path (default: ipad_screen.png)")
    s_sc.set_defaults(func=cmd_screenshot)

    s_tap = sub.add_parser("tap", help="POST /tap")
    s_tap.add_argument("x", type=float, help="Normalized X (0.0..1.0)")
    s_tap.add_argument("y", type=float, help="Normalized Y (0.0..1.0)")
    s_tap.add_argument("--hold", type=int, default=85, help="Hold duration ms (default: 85)")
    s_tap.add_argument("--count", type=int, default=1, help="Tap count (default: 1, use 2 for double-tap)")
    s_tap.set_defaults(func=cmd_tap)

    s_lp = sub.add_parser("long_press", help="POST /long_press")
    s_lp.add_argument("x", type=float, help="Normalized X (0.0..1.0)")
    s_lp.add_argument("y", type=float, help="Normalized Y (0.0..1.0)")
    s_lp.add_argument("--hold", type=int, default=700, help="Hold duration ms (default: 700)")
    s_lp.set_defaults(func=cmd_long_press)

    s_sw = sub.add_parser("swipe", help="POST /swipe (optional --settle waits for inertia to stop)")
    s_sw.add_argument("x1", type=float)
    s_sw.add_argument("y1", type=float)
    s_sw.add_argument("x2", type=float)
    s_sw.add_argument("y2", type=float)
    s_sw.add_argument("--ms", type=int, default=300, help="Swipe duration ms (default: 300)")
    s_sw.add_argument("--settle", action="store_true", help="Wait for screen motion/inertia to settle after swipe")
    s_sw.add_argument("--settle-timeout", type=float, default=2.5, help="Max wait seconds for --settle (default: 2.5)")
    s_sw.set_defaults(func=cmd_swipe)

    # v3 Local WinRT OCR, Anti-Inertia Settle, Smart Toggle/Scroll, Clipboard & HID Keyboard commands
    s_ws = sub.add_parser("wait_settled", help="POST /wait_settled (wait until screen frames stop moving)")
    s_ws.add_argument("--settle-timeout", type=float, default=3.5, help="Max wait seconds (default: 3.5)")
    s_ws.add_argument("--stable-ms", type=int, default=420, help="Required stable window ms (default: 420)")
    s_ws.add_argument("--poll-ms", type=int, default=110, help="Frame polling interval ms (default: 110)")
    s_ws.add_argument("--max-diff", type=float, default=0.004, help="Max normalized 64x64 pixel diff (default: 0.004)")
    s_ws.set_defaults(func=cmd_wait_settled)

    s_ocr = sub.add_parser("ocr", help="GET /ocr (local Windows WinRT OCR returning lines & normalized [0..1] coords)")
    s_ocr.add_argument("--cached", action="store_true", help="Allow returning cached OCR within 1.5s")
    s_ocr.add_argument("--compact", action="store_true", help="Print compact 1-line-per-text summary instead of full JSON")
    s_ocr.set_defaults(func=cmd_ocr)

    s_tt = sub.add_parser("tap_text", help="POST /tap_text (OCR-locate text and tap it cleanly)")
    s_tt.add_argument("text", help="Text to locate and tap")
    s_tt.add_argument("--index", type=int, default=0, help="Match index when multiple matches exist (default: 0)")
    s_tt.add_argument("--exact", action="store_true", help="Require exact full-line match")
    s_tt.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    s_tt.add_argument("--wait-timeout", type=float, default=5.0, help="Seconds to wait for text (default: 5.0)")
    s_tt.add_argument("--offset-x", type=float, default=0.0, help="Horizontal normalized offset (default: 0.0)")
    s_tt.add_argument("--offset-y", type=float, default=0.0, help="Vertical normalized offset (default: 0.0)")
    s_tt.add_argument("--region", default=None, help="Optional normalized region filter x1,y1,x2,y2")
    s_tt.add_argument("--no-settle", dest="settle", action="store_false", default=True, help="Skip settle check before tap")
    s_tt.add_argument("--hold", type=int, default=85, help="Hold duration ms (default: 85)")
    s_tt.add_argument("--count", type=int, default=1, help="Tap count (default: 1)")
    s_tt.set_defaults(func=cmd_tap_text)

    s_tg = sub.add_parser("tap_toggle", help="POST /tap_toggle (OCR label -> inspect iOS toggle pill ON/OFF -> tap if needed)")
    s_tg.add_argument("label", help="Row label text (e.g. 'Add AI Label')")
    s_tg.add_argument("--state", choices=["on", "off"], default=None, help="Desired state (omit to always flip)")
    s_tg.add_argument("--toggle-x", type=float, default=None, help="Optional hint X for toggle pill")
    s_tg.add_argument("--wait-timeout", type=float, default=5.0, help="Seconds to wait for label (default: 5.0)")
    s_tg.add_argument("--exact", action="store_true", help="Require exact full-line match")
    s_tg.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    s_tg.add_argument("--region", default=None, help="Optional normalized region filter x1,y1,x2,y2")
    s_tg.set_defaults(func=cmd_tap_toggle)

    s_wt = sub.add_parser("wait_for_text", help="POST /wait_for_text (poll OCR until text appears or disappears)")
    s_wt.add_argument("text", help="Text to wait for")
    s_wt.add_argument("--wait-timeout", type=float, default=10.0, help="Max wait seconds (default: 10.0)")
    s_wt.add_argument("--interval", type=float, default=0.45, help="Polling interval seconds (default: 0.45)")
    s_wt.add_argument("--gone", action="store_true", help="Wait until text disappears instead of appearing")
    s_wt.add_argument("--exact", action="store_true", help="Require exact full-line match")
    s_wt.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    s_wt.add_argument("--region", default=None, help="Optional normalized region filter x1,y1,x2,y2")
    s_wt.set_defaults(func=cmd_wait_for_text)

    s_stx = sub.add_parser("scroll_to_text", help="POST /scroll_to_text (swipe + wait_settled + OCR loop until text appears)")
    s_stx.add_argument("text", help="Target text to scroll into view")
    s_stx.add_argument("--direction", choices=["down", "up", "left", "right"], default="down", help="Scroll direction (default: down)")
    s_stx.add_argument("--max-swipes", type=int, default=8, help="Max swipes before giving up (default: 8)")
    s_stx.add_argument("--distance", type=float, default=0.28, help="Normalized swipe distance (default: 0.28)")
    s_stx.add_argument("--x", type=float, default=0.5, help="Swipe X position (default: 0.5)")
    s_stx.add_argument("--y-start", type=float, default=None, help="Explicit start Y")
    s_stx.add_argument("--y-end", type=float, default=None, help="Explicit end Y")
    s_stx.add_argument("--tap", action="store_true", help="Also tap the matched text once found")
    s_stx.add_argument("--exact", action="store_true", help="Require exact full-line match")
    s_stx.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    s_stx.add_argument("--region", default=None, help="Optional normalized region filter x1,y1,x2,y2")
    s_stx.add_argument("--settle-timeout", type=float, default=2.5, help="Settle wait after each swipe (default: 2.5)")
    s_stx.add_argument("--ms", type=int, default=340, help="Swipe duration ms (default: 340)")
    s_stx.set_defaults(func=cmd_scroll_to_text)

    s_cb = sub.add_parser("clipboard", help="Stage/read UTF-8 clipboard text (emoji + Vietnamese) for <0.3s iOS Shortcut paste")
    s_cb.add_argument("text", nargs="?", default=None, help="Text to stage (omit with --get to read)")
    s_cb.add_argument("--file", default=None, help="Read UTF-8 text from file instead of CLI argument")
    s_cb.add_argument("--get", action="store_true", help="Read current staged clipboard text")
    s_cb.add_argument("--json", action="store_true", help="Return JSON metadata when using --get")
    s_cb.set_defaults(func=cmd_clipboard)

    s_ht = sub.add_parser("hid_type", help="POST /hid_type (ultra-fast BLE HID Keyboard typing when Report ID 5 is enabled)")
    s_ht.add_argument("text", help="ASCII text to type via HID Keyboard")
    s_ht.add_argument("--delay-ms", type=int, default=25, help="Delay per keystroke ms (default: 25)")
    s_ht.add_argument("--enter", action="store_true", help="Press Enter at the end")
    s_ht.set_defaults(func=cmd_hid_type)

    s_hk = sub.add_parser("hid_hotkey", help="POST /hid_hotkey (e.g. cmd+v, cmd+a, cmd+c, enter, backspace, esc)")
    s_hk.add_argument("combo", help="Key combo string (e.g. cmd+v, cmd+a, enter)")
    s_hk.add_argument("--hold", type=int, default=45, help="Key hold ms (default: 45)")
    s_hk.set_defaults(func=cmd_hid_hotkey)

    s_sm = sub.add_parser("smart_type", help="Smart typing: HID Keyboard if ready & ASCII, else /clipboard for emoji/UTF-8 or tap typing")
    s_sm.add_argument("text", nargs="?", default="", help="Text to input")
    s_sm.add_argument("--file", default=None, help="Read UTF-8 text from file")
    s_sm.add_argument("--delay-ms", type=int, default=25, help="HID Keyboard delay ms (default: 25)")
    s_sm.add_argument("--tap-delay-ms", type=int, default=300, help="Fallback on-screen tap typing delay ms (default: 300)")
    s_sm.add_argument("--enter", action="store_true", help="Press Enter when using HID Keyboard")
    s_sm.add_argument("--stage-clipboard", action="store_true", help="Always stage to /clipboard instead of typing")
    s_sm.add_argument("--url-keyboard", action="store_true", help="Use URL keyboard layout if falling back to tap typing")
    s_sm.add_argument("--no-telex", dest="telex", action="store_false", default=True, help="Disable Telex escaping on fallback")
    s_sm.add_argument("--layout", choices=["auto", "iphone_notch", "iphone_notch_ios18", "iphone_se"], default="auto")
    s_sm.set_defaults(func=cmd_smart_type)

    s_pi = sub.add_parser("pinch", help="POST /pinch")
    s_pi.add_argument("cx", type=float)
    s_pi.add_argument("cy", type=float)
    s_pi.add_argument("r1", type=float)
    s_pi.add_argument("r2", type=float)
    s_pi.add_argument("--ms", type=int, default=350, help="Pinch duration ms (default: 350)")
    s_pi.set_defaults(func=cmd_pinch)

    s_scr = sub.add_parser("scroll", help="POST /scroll (HID Mouse Wheel, works even with Perform Touch Gestures OFF)")
    s_scr.add_argument("wheel", type=int, help="Signed wheel delta per tick (e.g. -5 or 5)")
    s_scr.add_argument("--steps", type=int, default=6, help="Number of wheel ticks (default: 6)")
    s_scr.add_argument("--x", type=float, default=0.5, help="Pointer X before scroll (default: 0.5)")
    s_scr.add_argument("--y", type=float, default=0.5, help="Pointer Y before scroll (default: 0.5)")
    s_scr.add_argument("--delay-ms", type=int, default=35, help="Delay between ticks in ms (default: 35)")
    s_scr.set_defaults(func=cmd_scroll)

    s_btn = sub.add_parser("button", help="POST /button (click mouse button 1/2/3 via Report ID 1/3)")
    s_btn.add_argument("button", type=int, choices=[1, 2, 3], help="Mouse button number: 1=Left, 2=Right, 3=Middle")
    s_btn.add_argument("--report", choices=["rel", "abs", "both"], default="rel", help="HID report path (default: rel)")
    s_btn.add_argument("--x", type=float, default=None, help="Optional pointer X before click")
    s_btn.add_argument("--y", type=float, default=None, help="Optional pointer Y before click")
    s_btn.add_argument("--hold", type=int, default=85, help="Hold duration ms (default: 85)")
    s_btn.set_defaults(func=cmd_button)

    s_hm = sub.add_parser("home", help="POST /home")
    s_hm.add_argument("--method", choices=["auto", "button2", "ac_home", "swipe"], default="auto", help="Home trigger method")
    s_hm.set_defaults(func=cmd_home)

    for name, ep in [("wake", "/wake"), ("auto_mirror", "/auto_mirror")]:
        sp = sub.add_parser(name, help=f"POST {ep}")
        sp.set_defaults(func=cmd_simple_post(ep))

    s_ra = sub.add_parser("restart_airplay", help="POST /restart_airplay (preserves BLE HID; optional decoder/audio switch)")
    s_ra.add_argument("--decoder", choices=["auto", "d3d11", "avdec"], default=None, help="Override video decoder")
    s_ra.add_argument("--audio-off", dest="audio_off", action="store_true", default=None, help="Disable AirPlay audio (-as 0)")
    s_ra.add_argument("--audio-on", dest="audio_off", action="store_false", help="Enable AirPlay audio")
    s_ra.add_argument("--save", action="store_true", help="Persist decoder/audio_off changes to Bridge config.json")
    s_ra.add_argument("--reason", default=None, help="Custom log reason")
    s_ra.set_defaults(func=cmd_restart_airplay)

    s_rot = sub.add_parser("rotate", help="POST /rotate")
    s_rot.add_argument("--deg", type=int, choices=[0, 90, 180, 270], default=None, help="Target rotation deg (omit to cycle)")
    s_rot.set_defaults(func=cmd_rotate)

    s_mode = sub.add_parser("mode", help="POST /mode")
    s_mode.add_argument("mode", choices=["remote", "charging"], help="Target operating mode")
    s_mode.set_defaults(func=cmd_mode)

    s_dev = sub.add_parser("device", help="POST /device (switch separate profile & coords: ipad | iphone)")
    s_dev.add_argument("device", help="Target device profile or name (ipad | iphone)")
    s_dev.set_defaults(func=cmd_device)

    s_ul = sub.add_parser("unlock", help="POST /unlock (wake via Consumer AC Home + enter passcode digits)")
    s_ul.add_argument("--pin", required=True, help="Passcode digits (e.g. 8989)")
    s_ul.set_defaults(func=cmd_unlock)

    s_ty = sub.add_parser("type", help="Type text slowly & accurately on iPhone portrait keyboard (auto SE 16:9 / FaceID 19.5:9 + Telex safe)")
    s_ty.add_argument("text", help="Text to type")
    s_ty.add_argument("--url-keyboard", action="store_true", help="Use iOS URL keyboard row-4 layout (dedicated . and /)")
    s_ty.add_argument("--no-telex", dest="telex", action="store_false", default=True, help="Disable Vietnamese Telex escaping")
    s_ty.add_argument("--layout", choices=["auto", "iphone_notch", "iphone_notch_ios18", "iphone_se"], default="auto", help="Keyboard layout (default: auto from /status)")
    s_ty.add_argument("--delay-ms", type=int, default=300, help="Delay between keystrokes in ms (default: 300, min: 180)")
    s_ty.add_argument("--hold-ms", type=int, default=85, help="Key press hold duration in ms (default: 85)")
    s_ty.set_defaults(func=cmd_type)

    s_cl = sub.add_parser("clear_text", help="Clear current iOS text input via safe long-press on Backspace")
    s_cl.add_argument("--hold-ms", type=int, default=1800, help="Backspace hold duration in ms (default: 1800)")
    s_cl.set_defaults(func=cmd_clear_text)

    s_hd = sub.add_parser("hold_drag", help="Drag an IG Sticker / icon on iOS 26 AssistiveTouch via button mapped to Hold and Drag")
    s_hd.add_argument("x1", type=float)
    s_hd.add_argument("y1", type=float)
    s_hd.add_argument("x2", type=float)
    s_hd.add_argument("y2", type=float)
    s_hd.add_argument("--button", type=int, choices=[1, 2, 3], default=3, help="Mouse button mapped to Hold and Drag (default: 3)")
    s_hd.add_argument("--ms", type=int, default=600, help="Drag glide duration ms (default: 600)")
    s_hd.add_argument("--steps", type=int, default=16, help="Smooth glide move steps (default: 16)")
    s_hd.add_argument("--settle-ms", type=int, default=260, help="Wait after engaging Hold and Drag before moving (default: 260)")
    s_hd.set_defaults(func=cmd_hold_drag)

    s_pa = sub.add_parser("paste", help="Tap field (x, y) and tap iOS Paste bubble (~1s instead of 30s Telex typing)")
    s_pa.add_argument("x", type=float)
    s_pa.add_argument("y", type=float)
    s_pa.add_argument("--offset-y", type=float, default=0.055, help="Vertical offset above field where Paste bubble appears (default: 0.055)")
    s_pa.add_argument("--wait-ms", type=int, default=500, help="Delay before tapping Paste bubble (default: 500)")
    s_pa.set_defaults(func=cmd_paste)

    s_ba = sub.add_parser("batch", help="Run a JSON array of actions in one call (supports v3 OCR/settle/toggle/scroll/clipboard)")
    s_ba.add_argument("spec", help="JSON array string or path to .json file of steps")
    s_ba.add_argument("--server", action="store_true", help="Execute entire batch server-side via POST /batch in 1 HTTP roundtrip")
    s_ba.add_argument("--out", default=None, help="Optional final grid screenshot path after all steps finish")
    s_ba.set_defaults(func=cmd_batch)

    s_ig = sub.add_parser("ig_link_sticker", help="One-shot IG Story Link Sticker macro on iPhone 11 Pro iOS 26")
    s_ig.add_argument("link_url", help="Destination URL (ignored if --use-clipboard is set)")
    s_ig.add_argument("--label", default=None, help="Optional Customize sticker text")
    s_ig.add_argument("--use-clipboard", action="store_true", help="Paste URL from iPhone Clipboard in 1s instead of typing")
    s_ig.add_argument("--delay-ms", type=int, default=300, help="Typing delay ms if not using clipboard (default: 300)")
    s_ig.add_argument("--done", action="store_true", help="Also tap Done after filling (omit to inspect QA screenshot first)")
    s_ig.add_argument("--drag-y", type=float, default=None, help="If --done is set, drag sticker from y=0.46 to this target Y via hold_drag")
    s_ig.add_argument("--drag-button", type=int, choices=[1, 2, 3], default=3, help="Button mapped to Hold and Drag (default: 3)")
    s_ig.add_argument("--out", default=None, help="Save final QA grid screenshot to this path")
    s_ig.set_defaults(func=cmd_ig_link_sticker)

    s_push = sub.add_parser("push", help="Push a local photo/video to Home PC LAN drop server for iPad 1-tap save")
    s_push.add_argument("file", help="Local photo or video file path")
    s_push.add_argument("--name", default=None, help="Optional target filename on Home PC")
    s_push.add_argument("--clear", action="store_true", help="Clear previous files in drop/ before pushing")
    s_push.add_argument("--ssh-host", default=DEFAULT_SSH_HOST, help=f"SSH host alias (default: {DEFAULT_SSH_HOST})")
    s_push.set_defaults(func=cmd_push)

    s_ds = sub.add_parser("drop_status", help="Check Home PC LAN media drop server health & latest staged file")
    s_ds.add_argument("--ssh-host", default=DEFAULT_SSH_HOST, help=f"SSH host alias (default: {DEFAULT_SSH_HOST})")
    s_ds.set_defaults(func=cmd_drop_status)

    # Multi-Device Phone Mesh & HTTP/USB Media Inbox commands
    s_fl = sub.add_parser("fleet", help="Ping all nodes in app/fleet.json in parallel and show mesh status")
    s_fl.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    s_fl.set_defaults(func=cmd_fleet)

    s_fa = sub.add_parser("fleet-add", help="Add or update a Bridge node in app/fleet.json")
    s_fa.add_argument("id", help="Unique node ID (e.g. iphone-ig2)")
    s_fa.add_argument("bridge_url", help="Tailscale Bridge URL (e.g. http://100.64.0.10:18768)")
    s_fa.add_argument("--name", default=None, help="Display name")
    s_fa.add_argument("--profile", choices=["auto", "ipad", "iphone", "iphone_se"], default="iphone_se")
    s_fa.add_argument("--tags", default="", help="Comma-separated tags (e.g. VPN,IG)")
    s_fa.set_defaults(func=cmd_fleet_add)

    s_pm = sub.add_parser("push_media", help="Upload 1+ photos/videos to Bridge Media Inbox (auto iOS-safe MP4 preflight by default)")
    s_pm.add_argument("files", nargs="+", help="Local photo/video file path(s)")
    s_pm.add_argument("--clear", action="store_true", help="Clear existing inbox files before uploading")
    s_pm.add_argument("--raw", action="store_true", help="Skip automatic iOS-safe MP4 preflight/transcode")
    s_pm.add_argument("--usb", action="store_true", help="Also push uploaded files over USB cable (AFC, immune to VPN)")
    s_pm.add_argument("--bundle-id", default="", help="Optional iOS app bundle ID for --usb (default: auto VLC/Chrome)")
    s_pm.set_defaults(func=cmd_push_media)

    s_ms = sub.add_parser("media_status", help="GET /media/status (list staged files & Shortcut manifest URL)")
    s_ms.set_defaults(func=cmd_media_status)

    s_mc = sub.add_parser("media_clear", help="POST /media/clear (clear Media Inbox queue)")
    s_mc.set_defaults(func=cmd_media_clear)

    s_up = sub.add_parser("usb_push", help="POST /media/usb_push (push staged inbox files over USB AFC to iPhone/iPad)")
    s_up.add_argument("files", nargs="*", help="Optional subset of filenames already in inbox")
    s_up.add_argument("--bundle-id", default="", help="Optional iOS app bundle ID (default: auto VLC/Chrome)")
    s_up.set_defaults(func=cmd_usb_push)

    # v4 Safety Guardrails, Video Preflight, Post Pack Staging & Deterministic IG Workflow
    s_pf = sub.add_parser("preflight_video", help="Probe MP4/MOV against iOS IG Reels constraints (optional --fix auto-transcode)")
    s_pf.add_argument("file", help="Local video path")
    s_pf.add_argument("--fix", action="store_true", help="Auto-transcode to iOS-safe H.264/AAC/+faststart if unsafe")
    s_pf.add_argument("--force", action="store_true", help="Force re-encode even if probe passes")
    s_pf.add_argument("--out", default=None, help="Optional output path when transcoding")
    s_pf.set_defaults(func=cmd_preflight_video)

    s_pi2 = sub.add_parser("pack_init", help="Create & lint a PC-side Post Pack JSON before touching the phone")
    s_pi2.add_argument("out", help="Output .json path for Post Pack")
    s_pi2.add_argument("--account", required=True, help="Target IG handle (e.g. demo_shop, demo_skincare)")
    s_pi2.add_argument("--video", required=True, help="Local MP4 video path")
    s_pi2.add_argument("--cover", default="", help="Optional 3:4 cover image path")
    s_pi2.add_argument("--line1", default="", help="Caption Line 1 (Caption 2.0: 3-7 words, <=42 chars)")
    s_pi2.add_argument("--tags", default="", help="Space/comma-separated hashtags")
    s_pi2.add_argument("--caption", default="", help="Optional full raw caption override")
    s_pi2.add_argument("--platform", choices=["instagram", "tiktok", "dual"], default="instagram", help="Target platform (default: instagram)")
    s_pi2.add_argument("--tiktok-caption", default="", help="Optional TikTok-specific caption override")
    s_pi2.add_argument("--pack-node", default="", help="Target node ID (default: inferred from channel rule)")
    s_pi2.add_argument("--rule", default="", help="Channel rule profile override")
    s_pi2.add_argument("--mode", choices=["draft", "publish"], default="draft")
    s_pi2.add_argument("--ai-label", choices=["on", "off"], default=None)
    s_pi2.add_argument("--audio-mode", choices=["original", "ig_native_trending"], default="original")
    s_pi2.add_argument("--audio-query", default="", help="Optional trending audio search query")
    s_pi2.add_argument("--allow-off-hours", action="store_true")
    s_pi2.add_argument("--no-video-check", action="store_true")
    s_pi2.set_defaults(func=cmd_pack_init)

    s_pl = sub.add_parser("pack_lint", help="Validate Post Pack caption, compliance words, video codec, account & US hours")
    s_pl.add_argument("pack", help="Path to Post Pack .json")
    s_pl.add_argument("--fix-video", action="store_true", help="Auto-transcode unsafe video & update pack path")
    s_pl.add_argument("--allow-off-hours", action="store_true")
    s_pl.set_defaults(func=cmd_pack_lint)

    s_pe = sub.add_parser("pack_edit", help="Edit Post Pack fields instantly on PC and re-lint")
    s_pe.add_argument("pack", help="Path to Post Pack .json")
    s_pe.add_argument("--account", default=None)
    s_pe.add_argument("--platform", choices=["instagram", "tiktok", "dual"], default=None)
    s_pe.add_argument("--tiktok-caption", default=None)
    s_pe.add_argument("--line1", default=None)
    s_pe.add_argument("--tags", default=None)
    s_pe.add_argument("--caption", default=None)
    s_pe.add_argument("--video", default=None)
    s_pe.add_argument("--cover", default=None)
    s_pe.add_argument("--ai-label", choices=["on", "off"], default=None)
    s_pe.add_argument("--mode", choices=["draft", "publish"], default=None)
    s_pe.add_argument("--audio-query", default=None)
    s_pe.add_argument("--allow-off-hours", choices=["on", "off"], default=None)
    s_pe.add_argument("--no-video-check", action="store_true")
    s_pe.set_defaults(func=cmd_pack_edit)

    s_ac = sub.add_parser("account_check", help="Check per-account IG & iOS health readiness checklist")
    s_ac.add_argument("handle", nargs="?", default=None, help="Optional @handle (omit to list all accounts)")
    s_ac.set_defaults(func=cmd_account_check)

    s_as = sub.add_parser("account_set", help="Record verified per-account IG/iOS settings in account_registry.json")
    s_as.add_argument("handle", help="Target @handle")
    s_as.add_argument("--node", default=None)
    s_as.add_argument("--account-type", default=None, help="e.g. Creator")
    s_as.add_argument("--highest-quality", choices=["on", "off"], default=None)
    s_as.add_argument("--save-archive", choices=["on", "off"], default=None)
    s_as.add_argument("--min-age", default=None, help="Comma-separated list, e.g. 'Default 18+, India 25+, Iran 25+'")
    s_as.add_argument("--ios-perms", default=None, help="Comma-separated list, e.g. 'Photos, Camera, Microphone, Local Network'")
    s_as.add_argument("--auto-update-disabled", choices=["on", "off"], default=None)
    s_as.add_argument("--bio-link", default=None, help="Account Bio URL (e.g. https://example.com/shop)")
    s_as.add_argument("--bio-text", default=None, help="Bio copy summary")
    s_as.add_argument("--followers", type=int, default=None)
    s_as.add_argument("--views-7d", type=int, default=None)
    s_as.add_argument("--us-pct", type=float, default=None, help="US audience percentage")
    s_as.add_argument("--clicks-7d", type=int, default=None, help="Bio link clicks 7d")
    s_as.add_argument("--story-views-avg", type=int, default=None)
    s_as.add_argument("--traffic-note", default=None)
    s_as.add_argument("--notes", default=None)
    s_as.set_defaults(func=cmd_account_set)

    s_st2 = sub.add_parser("safe_tap", help="POST /safe_tap (blocks taps on TCC modals & Voice/Discard/Delete unless --force)")
    s_st2.add_argument("x", type=float)
    s_st2.add_argument("y", type=float)
    s_st2.add_argument("--hold", type=int, default=85)
    s_st2.add_argument("--count", type=int, default=1)
    s_st2.add_argument("--force", action="store_true", help="Override danger-zone protection intentionally")
    s_st2.add_argument("--cached-ocr", action="store_true")
    s_st2.set_defaults(func=cmd_safe_tap)

    s_gs = sub.add_parser("guard_screen", help="GET /guard/screen (live TCC/Update modal + optional 9:16 preview QA)")
    s_gs.add_argument("--preview", action="store_true", help="Also run Visual 9:16 Shrink Detector on current screen")
    s_gs.add_argument("--cached", action="store_true")
    s_gs.add_argument("--compact", action="store_true")
    s_gs.set_defaults(func=cmd_guard_screen)

    s_cp = sub.add_parser("check_preview", help="POST /guard/check_preview (HARD Visual 9:16 Shrink/Letterbox QA Gate)")
    s_cp.add_argument("--out", default=None, help="Optional PNG path on Bridge to save QA proof frame")
    s_cp.set_defaults(func=cmd_check_preview)

    s_aa = sub.add_parser("assert_account", help="POST /guard/assert_account (verify active @handle matches target)")
    s_aa.add_argument("account", help="Expected @handle")
    s_aa.add_argument("--cached", action="store_true")
    s_aa.set_defaults(func=cmd_assert_account)

    s_cm = sub.add_parser("check_music", help="POST /guard/check_music (filter out Karaoke/Instrumental/Cover traps)")
    s_cm.add_argument("--query", default="", help="Optional song/artist query to rank matches")
    s_cm.add_argument("--cached", action="store_true")
    s_cm.set_defaults(func=cmd_check_music)

    s_qa = sub.add_parser("guard_qa", help="Single-call HARD QA Gate before Share/Save Draft (Modal + 9:16 Preview + Account)")
    s_qa.add_argument("account", help="Expected @handle")
    s_qa.add_argument("--no-preview", action="store_true", help="Skip 9:16 preview check (only modal + account)")
    s_qa.add_argument("--out", default=None, help="Optional PNG path to save QA proof image")
    s_qa.set_defaults(func=cmd_guard_qa)

    s_fc = sub.add_parser("fast_caption", help="Ultra-fast caption entry (~1.5s via HID KB / Spotlight Sync Clipboard + Cmd+V)")
    s_fc.add_argument("text", nargs="?", default="", help="Caption text")
    s_fc.add_argument("--file", default=None, help="Read UTF-8 caption from file")
    s_fc.add_argument("--x", type=float, default=None, help="Optional field X to tap before pasting")
    s_fc.add_argument("--y", type=float, default=None, help="Optional field Y to tap before pasting")
    s_fc.add_argument("--shortcut-name", default="Sync Clipboard", help="iOS Shortcut name (default: Sync Clipboard)")
    s_fc.add_argument("--no-clear", action="store_true", help="Do not send Cmd+A + Backspace before typing/pasting")
    s_fc.add_argument("--delay-ms", type=int, default=22)
    s_fc.set_defaults(func=cmd_fast_caption)

    s_igs = sub.add_parser("ig_stage", help="Phase 1: Lint Post Pack -> Auto iOS-Safe MP4 -> Upload Media + Stage Clipboard + Guard")
    s_igs.add_argument("pack", help="Path to Post Pack .json")
    s_igs.add_argument("--dry-run", action="store_true", help="Validate only on PC without uploading or touching device")
    s_igs.add_argument("--confirm-publish", action="store_true", help="Required if pack mode='publish'")
    s_igs.add_argument("--allow-off-hours", action="store_true")
    s_igs.add_argument("--no-fix-video", action="store_true")
    s_igs.add_argument("--skip-upload", action="store_true")
    s_igs.add_argument("--skip-live-guard", action="store_true")
    s_igs.set_defaults(func=cmd_ig_stage)

    s_igf = sub.add_parser("ig_finalize", help="Phase 2: Finish IG New Reel composer (Caption + AI Label + HARD Preview 9:16 Gate + Save Draft/Share)")
    s_igf.add_argument("pack", help="Path to Post Pack .json")
    s_igf.add_argument("--skip-caption", action="store_true", help="Skip caption entry (e.g. already pasted)")
    s_igf.add_argument("--skip-ai-label", action="store_true", help="Skip Add AI Label toggle")
    s_igf.add_argument("--confirm-publish", action="store_true", help="Required when pack mode='publish'")
    s_igf.add_argument("--allow-off-hours", action="store_true")
    s_igf.add_argument("--qa-out", default=None, help="Optional PNG path on Bridge to save Preview QA proof")
    s_igf.set_defaults(func=cmd_ig_finalize)

    # v5 TikTok US Organic Workflow & Studio Mini App
    s_tte = sub.add_parser("tiktok_check_env", help="GET /guard/tiktok_env (audit live TikTok US locale, VN leaks & restrictions)")
    s_tte.add_argument("--account", default="", help="Optional expected @handle to assert")
    s_tte.set_defaults(func=cmd_tiktok_check_env)

    s_tts = sub.add_parser("tiktok_stage", help="Phase 1 TikTok: Lint TikTok rules -> iOS-Safe MP4 -> Upload + Clipboard + US Env Guard")
    s_tts.add_argument("pack", help="Path to Post Pack .json")
    s_tts.add_argument("--dry-run", action="store_true")
    s_tts.add_argument("--confirm-publish", action="store_true")
    s_tts.add_argument("--allow-off-hours", action="store_true")
    s_tts.add_argument("--no-fix-video", action="store_true")
    s_tts.add_argument("--skip-upload", action="store_true")
    s_tts.add_argument("--skip-live-guard", action="store_true")
    s_tts.set_defaults(func=cmd_tiktok_stage)

    s_ttf = sub.add_parser("tiktok_finalize", help="Phase 2 TikTok: Fast Caption + More options -> AI-generated content ON + Guard + Drafts/Post")
    s_ttf.add_argument("pack", help="Path to Post Pack .json")
    s_ttf.add_argument("--skip-caption", action="store_true")
    s_ttf.add_argument("--skip-ai-label", action="store_true")
    s_ttf.add_argument("--confirm-publish", action="store_true")
    s_ttf.add_argument("--allow-off-hours", action="store_true")
    s_ttf.add_argument("--qa-out", default=None)
    s_ttf.set_defaults(func=cmd_tiktok_finalize)

    s_stu = sub.add_parser("studio", help="Launch Apple Remote Studio Mini App (standalone --app= window) or create Desktop icon")
    s_stu.add_argument("--install-shortcut", action="store_true", help="Create 'Apple Remote Studio.lnk' quick-launch icon on Desktop")
    s_stu.add_argument("--open", action="store_true", help="Also open the Mini App after --install-shortcut")
    s_stu.set_defaults(func=cmd_studio)

    # v5.2 Ultra-fast 1-call Agent sync (Lifecycle, Draft, Audio, Story, Traffic, Device Setup, Bio Check)
    s_pp = sub.add_parser("pack_progress", help="1-call bulk sync of Post lifecycle, Draft, Audio, Preview, Story & Traffic (~5ms)")
    s_pp.add_argument("--pack-id", default=None, help="Target pack ID (omit to update active pack)")
    s_pp.add_argument("--stage", choices=["pc_raw", "preflight_ok", "photos_synced", "draft_saved", "ready_to_publish", "published", "blocked"], default=None)
    s_pp.add_argument("--audio-source", choices=["baked_in_video", "platform_pending", "platform_added"], default=None)
    s_pp.add_argument("--audio-track", default=None, help="Track name / artist (for platform audio)")
    s_pp.add_argument("--karaoke-checked", action="store_true")
    s_pp.add_argument("--title-status", choices=["pending", "lint_ok", "pasted_in_draft", "error"], default=None)
    s_pp.add_argument("--cover-set", action="store_true")
    s_pp.add_argument("--preview-ok", action="store_true")
    s_pp.add_argument("--preview-img", default=None, help="Path to 9:16 Preview proof screenshot to show on Mini App")
    s_pp.add_argument("--ai-label", choices=["on", "off"], default=None)
    s_pp.add_argument("--draft-loc", default=None, help="e.g. 'IG Drafts', 'TikTok Drafts'")
    s_pp.add_argument("--schedule", default=None, help="Scheduled publish time VN (e.g. '12:20 VN')")
    s_pp.add_argument("--handoff", default=None, help="Short handoff note between Agent and owner")
    s_pp.add_argument("--story-status", choices=["none", "pending", "posted", "posted_with_link", "highlight_saved"], default=None)
    s_pp.add_argument("--story-link", default=None, help="Story Link Sticker URL")
    s_pp.add_argument("--story-note", default=None)
    s_pp.add_argument("--views", type=int, default=None)
    s_pp.add_argument("--likes", type=int, default=None)
    s_pp.add_argument("--saves", type=int, default=None)
    s_pp.add_argument("--shares", type=int, default=None)
    s_pp.add_argument("--clicks", type=int, default=None, help="Link/Bio clicks attributed to post")
    s_pp.add_argument("--us-pct", type=float, default=None, help="US audience percentage")
    s_pp.add_argument("--traffic-status", choices=["tracking", "us_clean", "zero_view_warn", "non_us_skew"], default=None)
    s_pp.add_argument("--traffic-note", default=None)
    s_pp.add_argument("--published-url", default=None)
    s_pp.add_argument("--account-ok", action="store_true")
    s_pp.add_argument("--vpn-ok", action="store_true")
    s_pp.add_argument("--tt-env-ok", action="store_true")
    s_pp.add_argument("--golden-ok", action="store_true")
    s_pp.add_argument("--no-auto-checklist", action="store_true")
    s_pp.add_argument("--local", action="store_true", help="Write directly to local queue.json without HTTP")
    s_pp.set_defaults(func=cmd_pack_progress)

    s_ds2 = sub.add_parser("device_setup", help="Inspect or update per-device Tool Setup checklist (iPhone abs_mouse vs iPad touch)")
    s_ds2.add_argument("--setup-node", default=None, help="Node ID (work-iphone / home-ipad)")
    s_ds2.add_argument("--set", dest="set_item", action="append", default=[], help="key=on|off (repeatable)")
    s_ds2.add_argument("--strict", action="store_true", help="Exit 2 if required setup items are missing")
    s_ds2.add_argument("--local", action="store_true")
    s_ds2.set_defaults(func=cmd_device_setup)

    s_bc = sub.add_parser("bio_check", help="Live HTTP check of an account's Bio URL (updates account_registry.json)")
    s_bc.add_argument("handle", help="Account @handle (e.g. demo_skincare, demo_shop)")
    s_bc.add_argument("--local", action="store_true")
    s_bc.set_defaults(func=cmd_bio_check)

    # v5.3 1-Shot New Device Onboarding, Hot Registration, BT Diagnostics & Live Status Logs
    s_bt = sub.add_parser("bt_diag", help="GET /diagnostics/bt (USB Apple devices, WinRT BT states & BLE HID conflict guard)")
    s_bt.set_defaults(func=cmd_bt_diag)

    s_dr = sub.add_parser("device_register", help="POST /devices/upsert (hot-register & switch device profile in RAM, 0 restart)")
    s_dr.add_argument("--name", required=True, help="Friendly device label (e.g. 'iPhone XS Max')")
    s_dr.add_argument("--mac", default="", help="Bluetooth Classic MAC (e.g. aa:bb:cc:dd:ee:ff)")
    s_dr.add_argument("--profile", choices=["", "ipad", "iphone", "iphone_se"], default="")
    s_dr.add_argument("--input-mode", choices=["", "touch", "abs_mouse", "iphone_mouse"], default="")
    s_dr.add_argument("--abs-scale", type=float, default=None)
    s_dr.add_argument("--screen-size", default="")
    s_dr.add_argument("--model", default="", help="Apple hardware identifier (e.g. iPhone11,6)")
    s_dr.add_argument("--ios-major", type=int, default=None)
    s_dr.add_argument("--no-select", action="store_true", help="Save without switching active device")
    s_dr.set_defaults(func=cmd_device_register)

    s_ob = sub.add_parser("onboard", help="Deterministic 7-step new iPhone onboarding with live JSON status logs")
    s_ob.add_argument("--preflight-only", action="store_true", help="Run 1s read-only USB/BT/HID/AirPlay preflight check only")
    s_ob.add_argument("--strict", action="store_true", help="With --preflight-only, exit 2 if not ready")
    s_ob.add_argument("--name", default="", help="Optional friendly label for saved_devices")
    s_ob.add_argument("--pin", default="", help="Optional lockscreen passcode (e.g. 000000) for auto-unlock")
    s_ob.add_argument("--platform", choices=["tiktok", "instagram", "dual"], default="tiktok")
    s_ob.add_argument("--account", default="", help="Optional expected @handle")
    s_ob.add_argument("--proxy-ip", default="", help="Optional explicit US proxy IP (skip Shadowrocket OCR)")
    s_ob.add_argument("--pc-name", default="", help="Override Windows PC Bluetooth name (default: COMPUTERNAME)")
    s_ob.add_argument("--from-step", default="", help="Resume from a specific step ID")
    s_ob.add_argument("--skip-steps", default="", help="Comma-separated step IDs to skip")
    s_ob.add_argument("--dry-run", action="store_true", help="Validate host/geo/links without tapping the phone")
    s_ob.set_defaults(func=cmd_onboard)

    s_os = sub.add_parser("onboard_status", help="Inspect latest onboarding run log & step statuses")
    s_os.add_argument("--local", action="store_true")
    s_os.set_defaults(func=cmd_onboard_status)

    s_sl = sub.add_parser("shortcut_links", help="View or save 1-tap iCloud Shortcut links (sync Media / Sync Clipboard)")
    s_sl.add_argument("--sync-media", default=None, help="iCloud Shortcut URL for 'sync Media'")
    s_sl.add_argument("--sync-clipboard", default=None, help="iCloud Shortcut URL for 'Sync Clipboard'")
    s_sl.add_argument("--local", action="store_true")
    s_sl.set_defaults(func=cmd_shortcut_links)

    return p


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    if not args.url:
        if args.node:
            fleet = _import_fleet()
            node = fleet.find_node(args.node)
            if not node:
                sys.stderr.write(f"Fleet node '{args.node}' not found in app/fleet.json\n")
                sys.exit(1)
            args.url = node.normalized_url()
        else:
            args.url = TARGET_URLS.get(args.target, DEFAULT_BASE_URL)
    args.url = args.url.rstrip("/")
    args.func(args)


if __name__ == "__main__":
    main()
