"""Hard mechanical safety guardrails for Apple Remote Mesh v4.

Pure Python + PIL (zero extra pip dependencies, <10ms per check):
  1. ``detect_system_blocking_modal``: Catches iOS/iPadOS TCC permission alerts
     (Microphone/Camera/Photos/Local Network), Software Update sheets, USB Trust,
     and Apple Account prompts so automation halts cleanly instead of blind-tapping.
  2. ``check_danger_tap``: Blocks accidental taps on hazardous UI controls
     (e.g. IG Editor 'Voice' button that triggers un-dismissible iOS 26 Mic TCC,
     'Discard', 'Delete', 'Remove', 'Log out') unless ``force=True``.
  3. ``inspect_preview_frame``: Pure-PIL visual 9:16 full-bleed QA check that
     catches shrunk/letterboxed/pillarboxed/blank IG Reel previews (such as the
     hyperframes/nvenc 1/3 brown-matte shrink bug) before Save Draft / Share.
  4. ``assert_account_handle``: Verifies the active social handle visible via OCR
     matches the target account and does not belong to another account.
  5. ``inspect_music_candidates``: Filters out Karaoke / Instrumental / Cover /
     Tribute audio tracks when picking IG/TikTok trending audio.
"""

from __future__ import annotations

import re
from statistics import median
from typing import Any

from PIL import Image

# --- 1. Blocking iOS / iPadOS System Modal Detector --------------------------

_MODAL_RULES: list[dict[str, Any]] = [
    {
        "kind": "tcc_permission",
        "severity": "hard",
        "dismissible": False,
        "any_phrases": (
            "would like to access",
            "would like to find and connect",
            "would like to send you notifications",
            "would like to use bluetooth",
            "access the microphone",
            "access your photos",
            "access the camera",
        ),
        "hint": (
            "iOS/iPadOS TCC system permission alert is blocking remote HID input. "
            "Tap Allow directly on the physical device once (or grant permission in iOS Settings)."
        ),
    },
    {
        "kind": "ios_update",
        "severity": "hard",
        "dismissible": False,
        "all_groups": (
            ("software update", "update ready", "ios 26", "ios 18", "ipados"),
            ("install now", "install tonight", "remind me later", "later", "download and install"),
        ),
        "hint": (
            "iOS Software Update modal is blocking the screen. Tap 'Later' / 'Remind Me Later' "
            "on the device and disable Automatic Updates in Settings -> General -> Software Update."
        ),
    },
    {
        "kind": "usb_trust",
        "severity": "hard",
        "dismissible": False,
        "any_phrases": (
            "trust this computer",
            "trust this device",
        ),
        "hint": "iOS USB Trust modal is active. Tap Trust directly on the device.",
    },
    {
        "kind": "apple_id_auth",
        "severity": "hard",
        "dismissible": False,
        "any_phrases": (
            "sign in to apple account",
            "sign in with apple id",
            "apple account password",
            "apple id password",
            "double-click to install",
        ),
        "hint": "Apple Account / App Store authentication prompt requires physical confirmation.",
    },
    {
        "kind": "low_battery",
        "severity": "warning",
        "dismissible": True,
        "any_phrases": (
            "low battery",
            "20% of battery remaining",
            "10% of battery remaining",
        ),
        "hint": "Low Battery alert detected (can usually be dismissed via Close / Low Power Mode).",
    },
]


def _normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def detect_system_blocking_modal(ocr_result: dict[str, Any] | None) -> dict[str, Any]:
    """Inspect WinRT OCR output for iOS/iPadOS blocking system modals."""
    if not isinstance(ocr_result, dict) or not ocr_result.get("ok"):
        return {
            "blocked": False,
            "kind": None,
            "severity": None,
            "dismissible": True,
            "title": "",
            "hint": "",
            "matched_lines": [],
        }

    lines = ocr_result.get("lines") or []
    norm_lines = [(_normalize_space(str(ln.get("text", ""))), ln) for ln in lines if ln.get("text")]
    joined = "\n".join(txt for txt, _ in norm_lines)

    for rule in _MODAL_RULES:
        matched: list[str] = []
        hit = False
        if "any_phrases" in rule:
            for ph in rule["any_phrases"]:
                if ph in joined:
                    hit = True
                    for txt, ln in norm_lines:
                        if ph in txt and str(ln.get("text", "")) not in matched:
                            matched.append(str(ln.get("text", "")))
        elif "all_groups" in rule:
            all_ok = True
            for grp in rule["all_groups"]:
                grp_hit = False
                for ph in grp:
                    if ph in joined:
                        grp_hit = True
                        for txt, ln in norm_lines:
                            if ph in txt and str(ln.get("text", "")) not in matched:
                                matched.append(str(ln.get("text", "")))
                if not grp_hit:
                    all_ok = False
                    break
            hit = all_ok

        if hit:
            return {
                "blocked": rule["severity"] == "hard",
                "warning": rule["severity"] == "warning",
                "kind": rule["kind"],
                "severity": rule["severity"],
                "dismissible": bool(rule["dismissible"]),
                "title": matched[0] if matched else rule["kind"],
                "hint": rule["hint"],
                "matched_lines": matched[:6],
            }

    return {
        "blocked": False,
        "warning": False,
        "kind": None,
        "severity": None,
        "dismissible": True,
        "title": "",
        "hint": "",
        "matched_lines": [],
    }


# --- 2. Danger-Zone / No-Go Tap Guard ----------------------------------------

DEFAULT_DANGER_RULES: list[dict[str, Any]] = [
    {
        "label": "voice",
        "exact_word": True,
        "min_y": 0.55,
        "reason": "IG Editor 'Voice' button triggers un-dismissible iOS 26 Microphone TCC popup",
    },
    {
        "label": "voiceover",
        "exact_word": False,
        "min_y": 0.50,
        "reason": "IG Editor 'Voiceover' triggers iOS Microphone TCC popup",
    },
    {
        "label": "discard",
        "exact_word": False,
        "min_y": 0.0,
        "reason": "Destructive 'Discard' action blocked unless force=True",
    },
    {
        "label": "delete",
        "exact_word": True,
        "min_y": 0.0,
        "reason": "Destructive 'Delete' action blocked unless force=True",
    },
    {
        "label": "remove",
        "exact_word": True,
        "min_y": 0.0,
        "reason": "Destructive 'Remove' action blocked unless force=True",
    },
    {
        "label": "discard post",
        "exact_word": False,
        "min_y": 0.0,
        "reason": "Destructive TikTok 'Discard post' action blocked unless force=True",
    },
    {
        "label": "log out",
        "exact_word": False,
        "min_y": 0.0,
        "reason": "Account sign-out action blocked unless force=True",
    },
]


def _point_in_box(x: float, y: float, box: dict[str, Any], margin_x: float, margin_y: float) -> bool:
    bx = float(box.get("x", 0.0))
    by = float(box.get("y", 0.0))
    bw = float(box.get("w", 0.0))
    bh = float(box.get("h", 0.0))
    return (bx - margin_x) <= x <= (bx + bw + margin_x) and (by - margin_y) <= y <= (by + bh + margin_y)


def check_danger_tap(
    ocr_result: dict[str, Any] | None,
    x: float,
    y: float,
    *,
    extra_danger_labels: list[str] | None = None,
    margin_x: float = 0.032,
    margin_y: float = 0.036,
) -> dict[str, Any]:
    """Verify that normalized tap (x, y) does not hit a hazardous UI button (Voice, Discard, Delete, ...)."""
    if not isinstance(ocr_result, dict) or not ocr_result.get("ok"):
        return {"blocked": False, "label": None, "reason": "", "box": None}

    rules = list(DEFAULT_DANGER_RULES)
    for lbl in extra_danger_labels or []:
        clean = _normalize_space(str(lbl))
        if clean:
            rules.append({
                "label": clean,
                "exact_word": False,
                "min_y": 0.0,
                "reason": f"Custom danger label '{clean}' blocked unless force=True",
            })

    for ln in ocr_result.get("lines") or []:
        ltxt = _normalize_space(str(ln.get("text", "")))
        if not ltxt:
            continue
        words = ln.get("words") or []
        for rule in rules:
            target = rule["label"]
            min_y = float(rule.get("min_y", 0.0))
            if rule.get("exact_word"):
                # Check individual words first for precise bounding box
                word_hit = False
                for w in words:
                    wtxt = _normalize_space(str(w.get("text", "")))
                    if wtxt == target:
                        word_hit = True
                        wy = float(w.get("cy", w.get("y", 0.0)))
                        if wy >= min_y and _point_in_box(x, y, w, margin_x, margin_y):
                            return {
                                "blocked": True,
                                "label": str(w.get("text", target)),
                                "reason": rule["reason"],
                                "box": w,
                            }
                if not word_hit and ltxt == target:
                    ly = float(ln.get("cy", ln.get("y", 0.0)))
                    if ly >= min_y and _point_in_box(x, y, ln, margin_x, margin_y):
                        return {
                            "blocked": True,
                            "label": str(ln.get("text", target)),
                            "reason": rule["reason"],
                            "box": ln,
                        }
            else:
                if target in ltxt:
                    ly = float(ln.get("cy", ln.get("y", 0.0)))
                    # Note: for IG Editor toolbar buttons, icon sits slightly above the text label
                    up_margin = max(margin_y, 0.055) if target in ("voice", "voiceover") else margin_y
                    bx = float(ln.get("x", 0.0))
                    by = float(ln.get("y", 0.0))
                    bw = float(ln.get("w", 0.0))
                    bh = float(ln.get("h", 0.0))
                    if ly >= min_y and (bx - margin_x) <= x <= (bx + bw + margin_x) and (by - up_margin) <= y <= (by + bh + margin_y):
                        return {
                            "blocked": True,
                            "label": str(ln.get("text", target)),
                            "reason": rule["reason"],
                            "box": ln,
                        }

    # Special case: Voice icon sits right above the 'Voice' label (~0.045 higher on SE2/iPhone)
    for ln in ocr_result.get("lines") or []:
        for w in ln.get("words") or []:
            wtxt = _normalize_space(str(w.get("text", "")))
            if wtxt == "voice":
                wy = float(w.get("cy", w.get("y", 0.0)))
                wx = float(w.get("cx", w.get("x", 0.0)))
                if wy >= 0.55 and abs(x - wx) <= 0.055 and (wy - 0.068) <= y <= (wy + 0.025):
                    return {
                        "blocked": True,
                        "label": "Voice",
                        "reason": "IG Editor 'Voice' icon/button triggers un-dismissible iOS 26 Microphone TCC popup",
                        "box": w,
                    }

    return {"blocked": False, "label": None, "reason": "", "box": None}


# --- 3. Visual 9:16 Preview Shrink / Letterbox / Blank QA Detector -----------

def _trim_black_dpi_padding(img: Image.Image) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Trim pure-black right/bottom DPI-scaling dead margins (e.g. 125% scaling leaving 20% black border)."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w < 80 or h < 80:
        return rgb, (0, 0, w, h)

    sw, sh = min(240, w), min(320, h)
    small = rgb.resize((sw, sh), Image.BILINEAR)
    px = small.load()

    def col_nonblack_ratio(cx: int) -> float:
        hits = 0
        for cy in range(sh):
            r, g, b = px[cx, cy]
            if r > 2 or g > 2 or b > 2:
                hits += 1
        return hits / float(sh)

    def row_nonblack_ratio(cy: int) -> float:
        hits = 0
        for cx in range(sw):
            r, g, b = px[cx, cy]
            if r > 2 or g > 2 or b > 2:
                hits += 1
        return hits / float(sw)

    # Scan inward from right and bottom; ignore sparse 1px cyan grid overlay lines (ratio < 0.08)
    x2_s = sw
    while x2_s > int(sw * 0.45) and col_nonblack_ratio(x2_s - 1) < 0.08:
        x2_s -= 1

    y2_s = sh
    while y2_s > int(sh * 0.45) and row_nonblack_ratio(y2_s - 1) < 0.08:
        y2_s -= 1

    rx = x2_s / float(sw)
    ry = y2_s / float(sh)
    # Windows DPI scaling padding ALWAYS leaves proportional pure-black margins on BOTH right & bottom
    # (e.g. 0.80x0.80 at 125% DPI, 0.67x0.67 at 150% DPI). Never trim a single-axis letterbox/pillarbox bar!
    if rx >= 0.95 or ry >= 0.95 or abs(rx - ry) > 0.08:
        return rgb, (0, 0, w, h)

    crop_x2 = max(40, min(w, int(round(w * rx))))
    crop_y2 = max(40, min(h, int(round(h * ry))))
    return rgb.crop((0, 0, crop_x2, crop_y2)), (0, 0, crop_x2, crop_y2)


def _color_dist_inf(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> int:
    return max(abs(c1[0] - c2[0]), abs(c1[1] - c2[1]), abs(c1[2] - c2[2]))


def _is_cyan_grid_pixel(c: tuple[int, int, int]) -> bool:
    """Ignore optional --grid cyan overlay lines (0, 220, 255) & green labels (0, 255, 180)."""
    r, g, b = c
    return (r < 30 and g > 190 and b > 210) or (r < 30 and g > 220 and b > 140)


def inspect_preview_frame(
    img: Image.Image,
    *,
    viewport_y1: float = 0.11,
    viewport_y2: float = 0.76,
) -> dict[str, Any]:
    """Detect shrunk, letterboxed, pillarboxed, or blank IG Reel previews in ~4ms using pure PIL.

    Designed and calibrated directly against real iOS 26 Instagram Reels Preview captures
    (both the broken hyperframes 1/3-scale brown-matte shrink bug and healthy full 9:16 frames).
    """
    active_img, active_box = _trim_black_dpi_padding(img)
    aw, ah = active_img.size

    vy1 = max(0, int(round(ah * viewport_y1)))
    vy2 = min(ah, int(round(ah * viewport_y2)))
    if vy2 - vy1 < 40 or aw < 40:
        return {
            "ok": False,
            "shrunk": False,
            "kind": "invalid_frame",
            "reason": f"Preview capture too small ({aw}x{ah})",
            "active_crop": list(active_box),
        }

    vp = active_img.crop((0, vy1, aw, vy2))
    cw, ch = 120, 156
    # Use NEAREST so thin 1px overlay lines (if someone passes a --grid screenshot) never smear into surrounding pixels
    sm = vp.resize((cw, ch), Image.NEAREST)
    px = sm.load()

    # Sample 4 perimeter strips, skipping AssistiveTouch bubble (left upper-mid) and IG right icons (lower-right y>=56)
    strips: dict[str, list[tuple[int, int, int]]] = {"top": [], "bottom": [], "left": [], "right": []}
    for y in range(2, 22):
        for x in range(18, 102):
            c = px[x, y]
            if not _is_cyan_grid_pixel(c):
                strips["top"].append(c)
    for y in range(ch - 24, ch - 2):
        for x in range(18, 92):
            c = px[x, y]
            if not _is_cyan_grid_pixel(c):
                strips["bottom"].append(c)
    for y in range(50, ch - 18):
        for x in range(4, 22):
            c = px[x, y]
            if not _is_cyan_grid_pixel(c):
                strips["left"].append(c)
    for y in range(8, 56):
        for x in range(cw - 24, cw - 4):
            c = px[x, y]
            if not _is_cyan_grid_pixel(c):
                strips["right"].append(c)

    all_border = strips["top"] + strips["bottom"] + strips["left"] + strips["right"]
    if not all_border:
        return {
            "ok": False,
            "shrunk": False,
            "kind": "invalid_frame",
            "reason": "No border samples extracted",
            "active_crop": list(active_box),
        }

    border_rgb = (
        int(round(median(c[0] for c in all_border))),
        int(round(median(c[1] for c in all_border))),
        int(round(median(c[2] for c in all_border))),
    )

    # True solid matte borders stay within +/-12 RGB across H.264 AirPlay frames; real dark scenes vary much more
    matte_tol = 12
    side_uniformities: dict[str, float] = {}
    for side, samples in strips.items():
        if not samples:
            side_uniformities[side] = 0.0
            continue
        close = sum(1 for c in samples if _color_dist_inf(c, border_rgb) <= matte_tol)
        side_uniformities[side] = round(close / float(len(samples)), 3)

    overall_border_unif = round(
        sum(1 for c in all_border if _color_dist_inf(c, border_rgb) <= matte_tol) / float(len(all_border)),
        3,
    )

    # Measure foreground bounding box vs dominant border matte color
    # Exclude AssistiveTouch zone (x < 24, 16 <= y <= 52) and right IG action icons (x >= 96, y >= 54)
    col_fg = [0] * cw
    col_tot = [0] * cw
    row_fg = [0] * ch
    row_tot = [0] * ch
    total_fg = 0
    total_checked = 0

    for y in range(ch):
        for x in range(cw):
            if (x < 24 and 16 <= y <= 52) or (x >= 96 and y >= 54):
                continue
            c = px[x, y]
            if _is_cyan_grid_pixel(c):
                continue
            total_checked += 1
            col_tot[x] += 1
            row_tot[y] += 1
            if _color_dist_inf(c, border_rgb) > 22:
                total_fg += 1
                col_fg[x] += 1
                row_fg[y] += 1

    fg_area_ratio = round(total_fg / float(max(1, total_checked)), 3)
    active_cols = [x for x in range(cw) if col_tot[x] > 0 and (col_fg[x] / float(col_tot[x])) >= 0.14]
    active_rows = [y for y in range(ch) if row_tot[y] > 0 and (row_fg[y] / float(row_tot[y])) >= 0.14]

    if active_cols:
        content_w_ratio = round((active_cols[-1] - active_cols[0] + 1) / float(cw), 3)
    else:
        content_w_ratio = 0.0
    if active_rows:
        content_h_ratio = round((active_rows[-1] - active_rows[0] + 1) / float(ch), 3)
    else:
        content_h_ratio = 0.0

    # Also inspect center box variance so a solid blank/frozen frame is caught
    center_px = [
        px[x, y]
        for y in range(ch // 4, (3 * ch) // 4)
        for x in range(cw // 4, (3 * cw) // 4)
        if not _is_cyan_grid_pixel(px[x, y])
    ]
    center_med = (
        int(round(median(c[0] for c in center_px))),
        int(round(median(c[1] for c in center_px))),
        int(round(median(c[2] for c in center_px))),
    )
    center_var_ratio = round(
        sum(1 for c in center_px if _color_dist_inf(c, center_med) > 14) / float(max(1, len(center_px))),
        3,
    )

    sides_matching = sum(1 for v in side_uniformities.values() if v >= 0.78)
    top_u = side_uniformities["top"]
    bot_u = side_uniformities["bottom"]
    left_u = side_uniformities["left"]
    right_u = side_uniformities["right"]

    kind = "full_9x16"
    shrunk = False
    reason = "Full 9:16 edge-to-edge preview verified"

    if fg_area_ratio < 0.015 and center_var_ratio < 0.03:
        kind = "blank_frame"
        shrunk = True
        reason = f"Preview appears blank/solid uniform frame (border_rgb={border_rgb}, center_var={center_var_ratio})"
    elif sides_matching >= 3 and overall_border_unif >= 0.78 and (content_w_ratio < 0.76 or content_h_ratio < 0.76 or fg_area_ratio < 0.42):
        kind = "center_shrunk_matte"
        shrunk = True
        reason = (
            f"VIDEO SHRUNK INSIDE SOLID MATTE BORDER! "
            f"content={int(content_w_ratio*100)}%w x {int(content_h_ratio*100)}%h, "
            f"fg_area={int(fg_area_ratio*100)}%, border_uniformity={overall_border_unif:.2f} rgb={border_rgb}"
        )
    elif top_u >= 0.88 and bot_u >= 0.88 and content_h_ratio < 0.68:
        kind = "letterboxed_shrunk"
        shrunk = True
        reason = (
            f"VIDEO LETTERBOXED (solid top/bottom bars)! "
            f"content_h={int(content_h_ratio*100)}%, top={top_u:.2f}, bottom={bot_u:.2f}"
        )
    elif left_u >= 0.88 and right_u >= 0.88 and content_w_ratio < 0.68:
        kind = "pillarboxed_shrunk"
        shrunk = True
        reason = (
            f"VIDEO PILLARBOXED (solid left/right bars)! "
            f"content_w={int(content_w_ratio*100)}%, left={left_u:.2f}, right={right_u:.2f}"
        )

    return {
        "ok": not shrunk,
        "shrunk": shrunk,
        "kind": kind,
        "reason": reason,
        "active_crop": list(active_box),
        "border_rgb": list(border_rgb),
        "border_uniformity": overall_border_unif,
        "side_uniformities": side_uniformities,
        "content_width_ratio": content_w_ratio,
        "content_height_ratio": content_h_ratio,
        "fg_area_ratio": fg_area_ratio,
        "center_var_ratio": center_var_ratio,
    }


# --- 4. Account Identity Lock Assertion --------------------------------------

def _norm_handle(handle: str) -> str:
    h = (handle or "").strip().lower().lstrip("@")
    return re.sub(r"[^a-z0-9._]", "", h)


def _fold_ocr_handle(text: str) -> str:
    """Fold minor WinRT OCR confusions (1/l/I, 0/O, spaces around dots/underscores) for handle matching."""
    t = (text or "").strip().lower()
    t = re.sub(r"\s*([._])\s*", r"\1", t)
    t = re.sub(r"[^a-z0-9._]", "", t)
    return t


def assert_account_handle(
    ocr_result: dict[str, Any] | None,
    expected_handle: str,
    *,
    known_other_handles: list[str] | None = None,
) -> dict[str, Any]:
    """Verify the expected @account handle appears in OCR and no conflicting account is active."""
    exp = _norm_handle(expected_handle)
    if not exp:
        return {"ok": False, "error": "expected_handle is required"}
    if not isinstance(ocr_result, dict) or not ocr_result.get("ok"):
        return {"ok": False, "matched": False, "expected": exp, "error": "OCR unavailable"}

    lines = ocr_result.get("lines") or []
    others = [_norm_handle(h) for h in (known_other_handles or []) if _norm_handle(h) and _norm_handle(h) != exp]

    found_expected: list[dict[str, Any]] = []
    found_others: list[dict[str, Any]] = []

    for ln in lines:
        raw_txt = str(ln.get("text", ""))
        folded = _fold_ocr_handle(raw_txt)
        if not folded:
            continue
        if exp in folded:
            found_expected.append({"text": raw_txt, "cx": ln.get("cx"), "cy": ln.get("cy")})
        for oh in others:
            if oh in folded:
                found_others.append({"handle": oh, "text": raw_txt, "cx": ln.get("cx"), "cy": ln.get("cy")})

    if found_others and not found_expected:
        return {
            "ok": False,
            "matched": False,
            "wrong_account": True,
            "expected": exp,
            "detected_other": found_others[0]["handle"],
            "found_others": found_others,
            "error": f"WRONG ACCOUNT ACTIVE! Expected '@{exp}' but detected '@{found_others[0]['handle']}'",
        }

    if not found_expected:
        return {
            "ok": False,
            "matched": False,
            "wrong_account": False,
            "expected": exp,
            "found_others": found_others,
            "error": f"Expected account handle '@{exp}' not visible on screen",
        }

    return {
        "ok": True,
        "matched": True,
        "wrong_account": False,
        "expected": exp,
        "matches": found_expected,
        "warning_other_handles": found_others,
    }


# --- 5. Music Picker Verification & Karaoke Filter ---------------------------

DEFAULT_FORBIDDEN_MUSIC_WORDS = (
    "karaoke",
    "instrumental",
    "tribute",
    "music box",
    "lullaby",
    "8-bit",
    "ringtone",
    "cover version",
    "backing track",
    "piano version",
    "acoustic cover",
)


def inspect_music_candidates(
    ocr_result: dict[str, Any] | None,
    *,
    query: str = "",
    forbidden_words: list[str] | tuple[str, ...] | None = None,
    region_y: tuple[float, float] = (0.14, 0.88),
) -> dict[str, Any]:
    """Filter IG/TikTok audio picker OCR rows, rejecting Karaoke/Instrumental/Cover traps."""
    if not isinstance(ocr_result, dict) or not ocr_result.get("ok"):
        return {"ok": False, "error": "OCR unavailable", "safe_candidates": [], "rejected": []}

    banned = tuple(_normalize_space(w) for w in (forbidden_words or DEFAULT_FORBIDDEN_MUSIC_WORDS) if w)
    q_tokens = [t for t in re.findall(r"[a-z0-9]+", _normalize_space(query)) if len(t) >= 2]
    y1, y2 = region_y

    safe: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for ln in ocr_result.get("lines") or []:
        cy = float(ln.get("cy", 0.0))
        if cy < y1 or cy > y2:
            continue
        raw = str(ln.get("text", "")).strip()
        norm = _normalize_space(raw)
        if len(norm) < 2:
            continue

        hit_bad = [bw for bw in banned if bw in norm]
        if hit_bad:
            rejected.append({
                "text": raw,
                "cx": ln.get("cx"),
                "cy": ln.get("cy"),
                "rejected_reason": f"contains forbidden audio tag: {', '.join(hit_bad)}",
            })
            continue

        score = 0
        if q_tokens:
            hits = sum(1 for tok in q_tokens if tok in norm)
            if hits == 0:
                continue
            score = int(round(100 * hits / float(len(q_tokens))))
        safe.append({
            "text": raw,
            "cx": ln.get("cx"),
            "cy": ln.get("cy"),
            "score": score,
        })

    # Prefer higher query match score, then higher on screen (top results are official tracks)
    safe.sort(key=lambda item: (-item["score"], float(item.get("cy") or 1.0)))

    return {
        "ok": len(safe) > 0,
        "query": query,
        "safe_candidates": safe,
        "rejected": rejected,
        "best": safe[0] if safe else None,
        "error": None if safe else f"No safe non-karaoke audio candidate found for query={query!r}",
    }


# --- 6. TikTok US Environment, Geo-Leak & AI-Disclosure Inspector ------------

_TIKTOK_US_SIGNALS = (
    "shop",
    "for you",
    "following",
    "stem",
    "utah",
    "arizona",
    "phoenix",
    "salt lake",
    "california",
    "texas",
    "new york",
    "florida",
    "los angeles",
    "usd",
    "$",
)

_TIKTOK_VN_LEAK_SIGNALS = (
    "dành cho bạn",
    "danh cho ban",
    "đang follow",
    "dang follow",
    "hồ sơ",
    "ho so",
    "cửa hàng",
    "cua hang",
    "hộp thư",
    "hop thu",
    "khám phá",
    "kham pha",
    "₫",
    "vnd",
    "vietnam",
    "việt nam",
)

_TIKTOK_WARNING_SIGNALS = (
    "account warning",
    "not eligible for the for you feed",
    "community guidelines violation",
    "under review",
    "account suspended",
    "permanently banned",
    "temporarily blocked",
)

_TIKTOK_AI_SIGNALS = (
    "creator labeled as ai-generated",
    "ai-generated content",
    "labeled as ai-generated",
    "contains ai-generated",
)


def inspect_tiktok_environment(ocr_result: dict[str, Any] | None) -> dict[str, Any]:
    """Audit live TikTok screen via OCR for clean US locale, VN geo-leaks, restrictions, and AI label."""
    if not isinstance(ocr_result, dict) or not ocr_result.get("ok"):
        return {
            "ok": False,
            "clean_us": False,
            "us_signals": [],
            "vn_leaks": [],
            "warnings": [],
            "ai_labeled": False,
            "error": "OCR unavailable",
        }

    lines = ocr_result.get("lines") or []
    raw_texts = [str(ln.get("text", "")).strip() for ln in lines if ln.get("text")]
    joined_low = "\n".join(_normalize_space(t) for t in raw_texts)

    us_hits: list[str] = []
    for sig in _TIKTOK_US_SIGNALS:
        if sig == "$":
            if "$" in "\n".join(raw_texts):
                us_hits.append("$")
        elif sig in joined_low:
            us_hits.append(sig)

    vn_hits = [sig for sig in _TIKTOK_VN_LEAK_SIGNALS if sig in joined_low]
    warn_hits = [sig for sig in _TIKTOK_WARNING_SIGNALS if sig in joined_low]
    ai_labeled = any(sig in joined_low for sig in _TIKTOK_AI_SIGNALS)

    # Also check status bar VPN indicator when visible
    has_vpn_badge = "vpn" in joined_low
    has_no_sim = "no sim" in joined_low

    clean_us = len(vn_hits) == 0 and len(warn_hits) == 0 and (len(us_hits) > 0 or has_vpn_badge)
    ok = len(vn_hits) == 0 and len(warn_hits) == 0

    err = None
    if vn_hits:
        err = f"VN_LOCALE_LEAK detected on TikTok: {', '.join(vn_hits)}"
    elif warn_hits:
        err = f"TIKTOK_RESTRICTION_WARNING detected: {', '.join(warn_hits)}"

    return {
        "ok": ok,
        "clean_us": clean_us,
        "us_signals": us_hits,
        "vn_leaks": vn_hits,
        "warnings": warn_hits,
        "ai_labeled": ai_labeled,
        "has_vpn_badge": has_vpn_badge,
        "has_no_sim": has_no_sim,
        "error": err,
    }
