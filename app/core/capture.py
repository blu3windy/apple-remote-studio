"""Fast Win32 PrintWindow/DWM mirror capture with short RAM frame cache, anti-inertia settle, and image encoding."""

from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import hashlib
import io
import os
import threading
import time
from typing import Callable

from PIL import Image, ImageDraw, ImageGrab

PW_RENDERFULLCONTENT = 2
BI_RGB = 0
DIB_RGB_COLORS = 0


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.GetWindowDC.argtypes = [wt.HWND]
    _user32.GetWindowDC.restype = wt.HDC
    _user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    _user32.PrintWindow.restype = wt.BOOL

    _gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    _gdi32.CreateCompatibleDC.restype = wt.HDC
    _gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    _gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    _gdi32.SelectObject.restype = wt.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    _gdi32.DeleteObject.restype = wt.BOOL
    _gdi32.DeleteDC.argtypes = [wt.HDC]
    _gdi32.DeleteDC.restype = wt.BOOL
    _gdi32.GetDIBits.argtypes = [
        wt.HDC,
        wt.HBITMAP,
        wt.UINT,
        wt.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wt.UINT,
    ]
    _gdi32.GetDIBits.restype = ctypes.c_int
else:
    _user32 = None
    _gdi32 = None


_CACHE_LOCK = threading.Lock()
_CACHED_FRAME: tuple[int, tuple[int, int, int, int], float, Image.Image] | None = None
_FRAME_CACHE_TTL_SEC = 0.016  # 16ms (~1 60Hz frame): deduplicates concurrent MJPEG + OCR + watchdog captures


def _print_window_image(hwnd: int) -> tuple[Image.Image, tuple[int, int, int, int]] | None:
    if _user32 is None or _gdi32 is None:
        return None
    wr = wt.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(wr)):
        return None
    w = wr.right - wr.left
    h = wr.bottom - wr.top
    if w <= 0 or h <= 0:
        return None

    hwnd_dc = _user32.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = _gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = _gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old = _gdi32.SelectObject(mem_dc, bmp)
    try:
        ok = _user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            return None
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        lines = _gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if lines != h:
            return None
        img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
        return img, (wr.left, wr.top, wr.right, wr.bottom)
    finally:
        _gdi32.SelectObject(mem_dc, old)
        _gdi32.DeleteObject(bmp)
        _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(hwnd, hwnd_dc)


def _is_mostly_black(img: Image.Image) -> bool:
    small = img.resize((32, 32))
    extrema = small.getextrema()
    return all(hi <= 4 for _lo, hi in extrema)


def capture_ipad_image(
    hwnd: int,
    client_rect: tuple[int, int, int, int],
    video_rect: tuple[float, float, float, float] | None,
    *,
    allow_cache: bool = True,
) -> Image.Image | None:
    global _CACHED_FRAME
    vl, vt, vw, vh = video_rect if video_rect else client_rect
    il, it, iw, ih = int(round(vl)), int(round(vt)), int(round(vw)), int(round(vh))
    if iw <= 4 or ih <= 4:
        return None
    key_rect = (il, it, iw, ih)
    now = time.monotonic()
    if allow_cache:
        with _CACHE_LOCK:
            if (
                _CACHED_FRAME is not None
                and _CACHED_FRAME[0] == hwnd
                and _CACHED_FRAME[1] == key_rect
                and (now - _CACHED_FRAME[2]) <= _FRAME_CACHE_TTL_SEC
            ):
                return _CACHED_FRAME[3].copy()

    # 1. Prefer PrintWindow(PW_RENDERFULLCONTENT) so overlapping windows never obscure mirror
    pw = _print_window_image(hwnd)
    if pw is not None:
        full_img, (wl, wt_y, _wr, _wb) = pw
        cx1 = max(0, il - wl)
        cy1 = max(0, it - wt_y)
        cx2 = min(full_img.width, cx1 + iw)
        cy2 = min(full_img.height, cy1 + ih)
        if cx2 - cx1 > 4 and cy2 - cy1 > 4:
            cropped = full_img.crop((cx1, cy1, cx2, cy2))
            if not _is_mostly_black(cropped):
                with _CACHE_LOCK:
                    _CACHED_FRAME = (hwnd, key_rect, time.monotonic(), cropped)
                return cropped.copy()

    # 2. Fallback to DWM screen grab of the exact video bbox
    try:
        grabbed = ImageGrab.grab(bbox=(il, it, il + iw, it + ih), all_screens=True)
        if grabbed.width > 4 and grabbed.height > 4:
            rgb = grabbed.convert("RGB")
            with _CACHE_LOCK:
                _CACHED_FRAME = (hwnd, key_rect, time.monotonic(), rgb)
            return rgb.copy()
    except Exception:
        pass
    return None


def draw_grid_overlay(img: Image.Image) -> Image.Image:
    out = img.copy()
    draw = ImageDraw.Draw(out)
    w, h = out.size
    for i in range(1, 10):
        f = i / 10.0
        x = int(w * f)
        y = int(h * f)
        draw.line([(x, 0), (x, h)], fill=(0, 220, 255), width=1)
        draw.line([(0, y), (w, y)], fill=(0, 220, 255), width=1)
        draw.rectangle([(x + 2, 2), (x + 30, 18)], fill=(0, 0, 0))
        draw.text((x + 4, 3), f"{f:.1f}", fill=(0, 255, 180))
        draw.rectangle([(2, y + 2), (30, y + 18)], fill=(0, 0, 0))
        draw.text((4, y + 3), f"{f:.1f}", fill=(0, 255, 180))
    return out


def encode_image_bytes(img: Image.Image, fmt: str = "jpg", quality: int = 80) -> tuple[bytes, str]:
    buf = io.BytesIO()
    f = (fmt or "png").strip().lower()
    if f in ("jpg", "jpeg"):
        q = max(30, min(95, int(quality or 80)))
        img.convert("RGB").save(buf, format="JPEG", quality=q)
        return buf.getvalue(), "image/jpeg"
    img.save(buf, format="PNG")
    return buf.getvalue(), "image/png"


def compute_frame_digest(img: Image.Image) -> str:
    """Fast (<0.5ms) perceptual/structural digest for detecting frozen AirPlay frames."""
    small = img.resize((64, 64)).convert("L")
    return hashlib.blake2b(small.tobytes(), digest_size=16).hexdigest()


def compute_frame_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    """Fast (<0.5ms) mean absolute pixel difference on 64x64 grayscale frames, normalized to 0.0..1.0."""
    a = img_a.resize((64, 64)).convert("L").tobytes()
    b = img_b.resize((64, 64)).convert("L").tobytes()
    if len(a) != len(b) or not a:
        return 1.0
    total = sum(abs(x - y) for x, y in zip(a, b))
    return total / (len(a) * 255.0)


def wait_settled_frames(
    capture_fn: Callable,
    *,
    timeout: float = 3.5,
    stable_ms: int = 420,
    poll_ms: int = 110,
    max_diff: float = 0.004,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> dict:
    """Wait until consecutive mirror frames stop moving (anti-inertia engine for iOS/iPadOS scroll & transitions)."""
    timeout_s = max(0.1, min(30.0, float(timeout)))
    stable_s = max(0.05, min(10.0, float(stable_ms) / 1000.0))
    poll_s = max(0.03, min(1.0, float(poll_ms) / 1000.0))
    diff_thresh = max(0.0001, min(0.25, float(max_diff)))

    t0 = clock_fn()
    deadline = t0 + timeout_s
    prev_img = None
    prev_ts = t0
    stable_since: float | None = None
    frames = 0
    last_diff: float | None = None

    while True:
        img, meta = capture_fn()
        if img is None:
            return {
                "ok": False,
                "settled": False,
                "timed_out": False,
                "elapsed_ms": int(round(max(0.0, clock_fn() - t0) * 1000)),
                "frames": frames,
                "last_diff": last_diff,
                "error": (meta or {}).get("error", "No mirror window"),
            }
        frames += 1
        cap_ts = clock_fn()

        if prev_img is not None:
            diff = compute_frame_diff(prev_img, img)
            last_diff = round(diff, 6)
            if diff <= diff_thresh:
                if stable_since is None:
                    stable_since = prev_ts
                if (cap_ts - stable_since) >= stable_s:
                    return {
                        "ok": True,
                        "settled": True,
                        "timed_out": False,
                        "elapsed_ms": int(round(max(0.0, cap_ts - t0) * 1000)),
                        "frames": frames,
                        "last_diff": last_diff,
                    }
            else:
                stable_since = None

        prev_img = img
        prev_ts = cap_ts
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            return {
                "ok": True,
                "settled": False,
                "timed_out": True,
                "elapsed_ms": int(round(max(0.0, clock_fn() - t0) * 1000)),
                "frames": frames,
                "last_diff": last_diff,
            }
        sleep_fn(min(poll_s, remaining))
