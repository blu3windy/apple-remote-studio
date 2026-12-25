"""Server-side iOS keyboard coordinate maps, Vietnamese Telex escaper, and 1-call multi-step macros.

Running ``type_text``, ``clear_text``, ``paste``, and ``hold_drag`` directly inside the Bridge server
eliminates 15-40 network roundtrips per action over Tailscale.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend import RemoteEngine

_VN_ONSETS = {
    "", "b", "c", "ch", "d", "g", "gh", "gi", "h", "k", "kh", "l", "m",
    "n", "ng", "ngh", "nh", "p", "ph", "q", "qu", "r", "s", "t", "th", "tr", "v", "x",
}
_VN_CODAS = {"", "c", "ch", "m", "n", "ng", "nh", "p", "t"}
_VOWELS = set("aeiouy")
_TELEX_TONES = set("sfrxj")
_TELEX_DIGRAPHS = {"aa", "ee", "oo", "dd", "aw", "ow", "uw"}


def escape_vietnamese_telex(text: str) -> str:
    """Escape English ASCII text so iOS Vietnamese Telex (VI EN) outputs exact literal ASCII."""
    out: list[str] = []
    for token in re.findall(r"[A-Za-z]+|[^A-Za-z]+", text):
        if not token[0].isalpha():
            out.append(token)
            continue
        low = token.lower()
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

            if valid_vn_onset and prev_cl and (prev_cl + cl) in _TELEX_DIGRAPHS:
                word_out.append(ch)
                word_out.append(ch)
                if cl in _VOWELS:
                    seen_vowel = True
                continue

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


def build_kb_maps(layout: str = "iphone_notch") -> dict:
    if layout == "iphone_se":
        r1, r2, r3, r4 = 0.720, 0.795, 0.870, 0.955
        k123_x, bs_x, space_x, dot_x, slash_x = 0.075, 0.93, 0.55, 0.34, 0.49
    elif layout == "iphone_notch_ios18":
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
    url_extra = {".": (dot_x, r4), "/": (slash_x, r4)}
    k123 = {
        "1": (0.05, r1), "2": (0.15, r1), "3": (0.25, r1), "4": (0.35, r1), "5": (0.45, r1),
        "6": (0.55, r1), "7": (0.65, r1), "8": (0.75, r1), "9": (0.85, r1), "0": (0.95, r1),
        "-": (0.05, r2), "/": (0.15, r2), ": (0.25, r2)" if False else ":": (0.25, r2), ";": (0.35, r2),
        "(": (0.45, r2), ")": (0.55, r2), "$": (0.65, r2), "&": (0.75, r2), "@": (0.85, r2), '"': (0.95, r2),
        ".": (0.20, r3), ",": (0.33, r3), "?": (0.47, r3), "!": (0.60, r3), "'": (0.73, r3),
    }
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


def resolve_kb_layout(
    *,
    layout: str = "auto",
    device_profile: str = "",
    video_size: str = "",
    ipad_model: str = "",
    abs_scale_x: float = 0.93,
) -> str:
    if layout in ("iphone_se", "iphone_notch", "iphone_notch_ios18"):
        return layout
    prof = (device_profile or "").lower()
    vsize = (video_size or "").lower()
    model = (ipad_model or "").lower()
    if prof == "iphone_se" or vsize == "608x1080" or model in ("iphone12,8", "iphone14,6"):
        return "iphone_se"
    if model.startswith("iphone11,") or (prof == "iphone" and float(abs_scale_x or 0.93) >= 0.99):
        return "iphone_notch_ios18"
    return "iphone_notch"


def run_server_type_text(
    engine: "RemoteEngine",
    raw_text: str,
    *,
    url_keyboard: bool = False,
    telex: bool = True,
    delay_ms: int = 260,
    hold_ms: int = 80,
    layout: str = "auto",
    prefer_hid: bool = True,
) -> dict:
    """Type text entirely server-side (uses BLE HID Keyboard Report ID 5 at 25ms/key when ready & ASCII)."""
    st = engine.get_status()
    is_pure_ascii = all(32 <= ord(ch) <= 126 or ch in "\n\r\t" for ch in raw_text)
    hid_kb_ready = bool(
        prefer_hid
        and is_pure_ascii
        and engine.config.enable_hid_keyboard
        and engine._hid
        and engine._hid.subscribed(5) > 0
    )
    if hid_kb_ready:
        res = engine.ai_hid_type_sync(raw_text, delay_ms=min(40, max(18, int(delay_ms))), press_enter=False)
        if res.get("ok"):
            res["strategy"] = "hid_keyboard"
            res["input"] = raw_text
            return res

    kb_layout = resolve_kb_layout(
        layout=layout,
        device_profile=engine.resolved_device_profile(),
        video_size=st.video_size or "",
        ipad_model=st.ipad_model or "",
        abs_scale_x=engine.config.abs_scale_x,
    )
    kb = build_kb_maps(kb_layout)
    kb_alpha = kb["alpha"]
    kb_url_extra = kb["url_extra"]
    kb_123 = kb["url_123"] if url_keyboard else kb["k123"]
    kb_shift = kb["shift"]
    kb_123_key = kb["k123_key"]

    to_type = escape_vietnamese_telex(raw_text) if telex else raw_text
    delay_s = max(0.15, int(delay_ms) / 1000.0)
    hold_ms_i = max(55, int(hold_ms))
    mode_delay_s = max(0.38, delay_s + 0.14)
    shift_delay_s = max(0.22, delay_s)

    def _tap_key(pt: tuple[float, float], wait_s: float) -> tuple[bool, str]:
        ok, msg = engine.ai_tap_sync(pt[0], pt[1], hold_ms=hold_ms_i, count=1)
        if ok:
            time.sleep(wait_s)
        return ok, msg

    in_123 = False
    sent_keys = 0
    for ch in to_type:
        low = ch.lower()
        if low in kb_alpha:
            if in_123:
                ok, err = _tap_key(kb_123_key, mode_delay_s)
                if not ok:
                    return {"ok": False, "error": err, "keys_sent": sent_keys}
                in_123 = False
            if ch.isupper():
                ok, err = _tap_key(kb_shift, shift_delay_s)
                if not ok:
                    return {"ok": False, "error": err, "keys_sent": sent_keys}
            ok, err = _tap_key(kb_alpha[low], delay_s)
            if not ok:
                return {"ok": False, "error": err, "keys_sent": sent_keys}
            sent_keys += 1
        elif url_keyboard and ch in kb_url_extra:
            ok, err = _tap_key(kb_url_extra[ch], delay_s)
            if not ok:
                return {"ok": False, "error": err, "keys_sent": sent_keys}
            sent_keys += 1
        elif ch in kb_123:
            if not in_123:
                ok, err = _tap_key(kb_123_key, mode_delay_s)
                if not ok:
                    return {"ok": False, "error": err, "keys_sent": sent_keys}
                in_123 = True
            ok, err = _tap_key(kb_123[ch], delay_s)
            if not ok:
                return {"ok": False, "error": err, "keys_sent": sent_keys}
            sent_keys += 1
    if in_123:
        _tap_key(kb_123_key, mode_delay_s)

    return {
        "ok": True,
        "strategy": "server_touch_keyboard",
        "input": raw_text,
        "typed_sequence": to_type,
        "keyboard_layout": kb_layout,
        "telex_escaped": bool(telex),
        "keys_sent": sent_keys,
        "delay_ms": int(delay_ms),
        "hold_ms": hold_ms_i,
    }


def run_server_clear_text(engine: "RemoteEngine", *, hold_ms: int = 1800, layout: str = "auto") -> dict:
    st = engine.get_status()
    kb_layout = resolve_kb_layout(
        layout=layout,
        device_profile=engine.resolved_device_profile(),
        video_size=st.video_size or "",
        ipad_model=st.ipad_model or "",
        abs_scale_x=engine.config.abs_scale_x,
    )
    bs = build_kb_maps(kb_layout)["bs"]
    hold_i = max(600, min(3500, int(hold_ms)))
    ok, msg = engine.ai_tap_sync(bs[0], bs[1], hold_ms=hold_i, count=1)
    if ok:
        time.sleep(0.32)
    return {"ok": ok, "action": "clear_text", "keyboard_layout": kb_layout, "backspace": list(bs), "message": msg}


def run_server_paste(
    engine: "RemoteEngine",
    x: float,
    y: float,
    *,
    offset_y: float = 0.055,
    wait_ms: int = 460,
) -> dict:
    ok1, msg1 = engine.ai_tap_sync(x, y, hold_ms=85, count=1)
    if not ok1:
        return {"ok": False, "action": "paste", "error": msg1}
    time.sleep(max(0.22, int(wait_ms) / 1000.0))
    py = max(0.04, min(0.96, float(y) - float(offset_y)))
    ok2, msg2 = engine.ai_tap_sync(x, py, hold_ms=85, count=1)
    return {
        "ok": ok2,
        "action": "paste",
        "field": [round(float(x), 4), round(float(y), 4)],
        "paste_tap": [round(float(x), 4), round(py, 4)],
        "message": msg2,
    }


def run_server_hold_drag(
    engine: "RemoteEngine",
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    button: int = 3,
    ms: int = 600,
    steps: int = 16,
    settle_ms: int = 200,
) -> dict:
    """Execute smooth iOS AssistiveTouch Hold-and-Drag entirely inside the Bridge (1 HTTP request, 0 network jitter)."""
    mask = {1: 1, 2: 2, 3: 4}.get(int(button), 4)
    ax1 = int(round(max(0.0, min(1.0, float(x1))) * 10000))
    ay1 = int(round(max(0.0, min(1.0, float(y1))) * 10000))
    ax2 = int(round(max(0.0, min(1.0, float(x2))) * 10000))
    ay2 = int(round(max(0.0, min(1.0, float(y2))) * 10000))
    n_steps = max(6, min(40, int(steps)))

    async def _coro() -> tuple[bool, str]:
        ok, err = engine._check_hid_ready()
        if not ok:
            return False, err
        await engine._hid_test_async({"action": "abs_move", "x": ax1, "y": ay1, "buttons": 0})
        import asyncio

        await asyncio.sleep(max(0.14, int(settle_ms) / 1000.0))
        await engine._hid_test_async({"action": "abs_move", "x": ax1, "y": ay1, "buttons": mask})
        await asyncio.sleep(0.16)
        dt = max(0.016, (max(180, int(ms)) / 1000.0) / n_steps)
        for i in range(1, n_steps + 1):
            t = i / n_steps
            ax = int(round(ax1 + (ax2 - ax1) * t))
            ay = int(round(ay1 + (ay2 - ay1) * t))
            await engine._hid_test_async({"action": "abs_move", "x": ax, "y": ay, "buttons": mask})
            await asyncio.sleep(dt)
        await asyncio.sleep(0.14)
        await engine._hid_test_async({"action": "abs_move", "x": ax2, "y": ay2, "buttons": 0})
        return True, f"Hold-drag ({x1:.3f},{y1:.3f}) -> ({x2:.3f},{y2:.3f})"

    ok, msg = engine._run_ai_coro(_coro(), timeout=max(12.0, int(ms) / 1000.0 + 6.0))
    return {
        "ok": ok,
        "action": "hold_drag",
        "button": int(button),
        "mask": mask,
        "from": [round(float(x1), 4), round(float(y1), 4)],
        "to": [round(float(x2), 4), round(float(y2), 4)],
        "steps": n_steps,
        "message": msg,
    }
