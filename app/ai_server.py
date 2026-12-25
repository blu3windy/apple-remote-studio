from __future__ import annotations

import ctypes
import io
import json
import os
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver


class _FastThreadingHTTPServer(ThreadingHTTPServer):
    """Avoid blocking reverse-DNS socket.getfqdn() stalls when binding Tailscale/loopback IPs."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageDraw, ImageGrab

from config import APP_DIR, DATA_DIR
import updater

from media_inbox import (
    LanMediaServer,
    MediaInbox,
    get_lan_ipv4,
    guess_mime,
    render_clipboard_shortcut_html,
    render_shortcut_guide_html,
    safe_drop_file,
)
from models import detect_tailscale_ipv4
from studio_hub import (
    StudioHub,
    browse_local_file,
    generate_pwa_icon_png,
    install_windows_desktop_mini_app,
    render_ios_mobileconfig,
    render_pwa_manifest,
)

if TYPE_CHECKING:
    from backend import RemoteEngine

LAST_SCREEN_PATH = DATA_DIR / "last_screen.png"
LAST_GRID_PATH = DATA_DIR / "last_screen_grid.png"

PW_RENDERFULLCONTENT = 2
BI_RGB = 0
DIB_RGB_COLORS = 0

if sys.platform == "win32":
    from ctypes import wintypes as wt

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


def _print_window_image(hwnd: int) -> tuple[Image.Image, tuple[int, int, int, int]] | None:
    if sys.platform != "win32" or _user32 is None or _gdi32 is None:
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
) -> Image.Image | None:
    vl, vt, vw, vh = video_rect if video_rect else client_rect
    il, it, iw, ih = int(round(vl)), int(round(vt)), int(round(vw)), int(round(vh))
    if iw <= 4 or ih <= 4:
        return None

    # 1. Prefer PrintWindow(PW_RENDERFULLCONTENT) so overlapping windows don't obscure mirror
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
                return cropped

    # 2. Fallback to DWM screen grab of the exact video bbox
    try:
        grabbed = ImageGrab.grab(bbox=(il, it, il + iw, it + ih), all_screens=True)
        if grabbed.width > 4 and grabbed.height > 4:
            return grabbed.convert("RGB")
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


class LocalAiServer:
    """HTTP control API bound to 127.0.0.1 (and optionally local Tailscale IPv4)."""

    def __init__(self, engine: "RemoteEngine", port: int = 18765, allow_tailscale: bool = True) -> None:
        self.engine = engine
        self.port = port
        self.allow_tailscale = allow_tailscale
        self._servers: list[ThreadingHTTPServer] = []
        self._threads: list[threading.Thread] = []
        self.bound_hosts: list[str] = []
        self._bind_lock = threading.Lock()
        self._ts_stop = threading.Event()
        self._ts_watch_thread: threading.Thread | None = None
        self.media_inbox = MediaInbox()
        self.studio_hub = StudioHub(engine, self.media_inbox)
        self.lan_media = LanMediaServer(self.media_inbox, studio_hub=self.studio_hub)

    def start(self) -> bool:
        if self._servers:
            return True
        self.lan_media.start()
        engine = self.engine
        media_inbox = self.media_inbox
        studio_hub = self.studio_hub

        ts_stop_evt = self._ts_stop

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                pass

            def _send_json(self, code: int, payload: dict) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _read_json(self) -> dict:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 524288))
                return json.loads(raw.decode("utf-8"))

            def _check_enabled(self) -> bool:
                if not engine.config.ai_control_enabled:
                    self._send_json(403, {"ok": False, "error": "AI control is disabled in Apple Remote app"})
                    return False
                return True

            def _send_bytes(self, code: int, ctype: str, data: bytes, extra_headers: dict | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _attach_observe(self, payload: dict, body: dict) -> dict:
                if body.get("observe") and payload.get("ok"):
                    payload["settled"] = engine.ai_wait_settled_sync(
                        timeout=float(body.get("settle_timeout", 2.0)),
                        stable_ms=int(body.get("stable_ms", 280)),
                        poll_ms=int(body.get("poll_ms", 90)),
                        max_diff=float(body.get("max_diff", 0.005)),
                    )
                    payload["ocr"] = engine.ai_ocr_sync(fresh=True)
                return payload

            def _is_loopback_client(self) -> bool:
                host = str((self.client_address or ("",))[0])
                return host in ("127.0.0.1", "::1", "localhost")

            def do_DELETE(self) -> None:
                try:
                    parsed = urlparse(self.path)
                    if parsed.path.startswith("/hub/api/queue/"):
                        pid = parsed.path[len("/hub/api/queue/"):].strip("/")
                        res = studio_hub.queue.delete_pack(pid)
                        self._send_json(200 if res.get("ok") else 404, res)
                        return
                    self._send_json(404, {"ok": False, "error": "Unknown DELETE endpoint"})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": f"DELETE error: {exc}"})

            def do_GET(self) -> None:
                try:
                    self._handle_get()
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": f"GET error: {exc}"})

            def _handle_get(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)

                # v5 Apple Remote Studio Mini App (PC Command Center & PWA Assets)
                if parsed.path in ("/", "/app", "/app/"):
                    mode_hint = qs.get("mode", ["pc"])[0].lower()
                    self._send_bytes(200, "text/html; charset=utf-8", studio_hub.render_app_html(client_mode=("phone" if mode_hint == "phone" else "pc")))
                    return
                if parsed.path == "/app/manifest.webmanifest":
                    self._send_bytes(200, "application/manifest+json; charset=utf-8", render_pwa_manifest())
                    return
                if parsed.path in ("/app/icon-180.png", "/app/icon-192.png", "/app/icon-512.png"):
                    sz = 512 if "512" in parsed.path else (192 if "192" in parsed.path else 180)
                    self._send_bytes(200, "image/png", generate_pwa_icon_png(sz))
                    return
                if parsed.path == "/app/apple-remote-studio.mobileconfig":
                    app_url = f"http://{get_lan_ipv4()}:{media_inbox.lan_port}/app"
                    self._send_bytes(
                        200,
                        "application/x-apple-aspen-config",
                        render_ios_mobileconfig(app_url),
                        {"Content-Disposition": 'attachment; filename="apple-remote-studio.mobileconfig"'},
                    )
                    return
                if parsed.path == "/hub/api/state":
                    self._send_json(200, studio_hub.get_pc_state())
                    return
                if parsed.path == "/hub/api/phone_state":
                    self._send_json(200, studio_hub.get_phone_state())
                    return
                if parsed.path == "/hub/api/fleet":
                    self._send_json(200, studio_hub.probe_fleet())
                    return
                if parsed.path == "/hub/api/onboard_status":
                    nid = qs.get("node", [""])[0]
                    self._send_json(200, studio_hub.get_onboard_status(nid or None))
                    return
                if parsed.path == "/hub/api/shortcut_links":
                    self._send_json(200, studio_hub.get_shortcut_links())
                    return
                if parsed.path == "/hub/api/update/check":
                    repo = getattr(engine.config, "github_repo", "")
                    self._send_json(200, updater.check_for_updates(repo=repo))
                    return
                if parsed.path.startswith("/hub/api/preview/"):
                    fname = parsed.path[len("/hub/api/preview/"):]
                    raw_img = studio_hub.read_preview_file(fname)
                    if not raw_img:
                        self._send_json(404, {"ok": False, "error": "Preview image not found"})
                        return
                    self._send_bytes(200, "image/jpeg", raw_img)
                    return
                if parsed.path == "/guard/tiktok_env":
                    if not self._check_enabled():
                        return
                    fresh = qs.get("fresh", ["1"])[0] not in ("0", "false", "no")
                    res = engine.ai_check_tiktok_env_sync(fresh=fresh)
                    if res.get("ok"):
                        studio_hub.auto_record_event("tiktok_env_ok")
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/status":
                    self._send_json(200, engine.get_ai_status_dict())
                    return

                if parsed.path == "/diagnostics/bt":
                    self._send_json(200, engine.get_bt_diagnostics_sync())
                    return

                if parsed.path == "/logs":
                    self._send_json(200, engine.get_ai_logs_dict())
                    return

                if parsed.path in ("/media/status", "/media/manifest.json"):
                    only_pending = qs.get("pending", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(200, media_inbox.manifest(only_pending=only_pending))
                    return

                if parsed.path == "/media/ack":
                    clear_after = qs.get("clear", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(200, media_inbox.ack(clear_after=clear_after))
                    return

                if parsed.path == "/media/shortcut":
                    page = render_shortcut_guide_html(media_inbox.manifest())
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(page)
                    return

                if parsed.path == "/clipboard":
                    clip = engine.ai_clipboard_get()
                    if qs.get("json", ["0"])[0] in ("1", "true", "yes"):
                        self._send_json(200, clip)
                    else:
                        raw_txt = clip["text"].encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(raw_txt)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(raw_txt)
                    return

                if parsed.path == "/clipboard/shortcut":
                    page = render_clipboard_shortcut_html(media_inbox.manifest(), engine.ai_clipboard_get())
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(page)
                    return

                if parsed.path == "/ocr":
                    if not self._check_enabled():
                        return
                    fresh = qs.get("fresh", ["1"])[0] not in ("0", "false", "no")
                    res = engine.ai_ocr_sync(fresh=fresh)
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/guard/screen":
                    if not self._check_enabled():
                        return
                    fresh = qs.get("fresh", ["1"])[0] not in ("0", "false", "no")
                    inc_prev = qs.get("preview", ["0"])[0] in ("1", "true", "yes")
                    res = engine.ai_guard_screen_sync(include_preview=inc_prev, fresh=fresh)
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path.startswith("/media/files/"):
                    target = safe_drop_file(parsed.path[len("/media/files/"):])
                    if not target:
                        self._send_json(404, {"ok": False, "error": "File not found"})
                        return
                    raw = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", guess_mime(target))
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                if parsed.path in ("/stream.mjpeg", "/stream"):
                    if not self._check_enabled():
                        return
                    fps = max(1.0, min(30.0, float(qs.get("fps", ["12"])[0] or "12")))
                    quality = max(35, min(92, int(qs.get("q", ["74"])[0] or "74")))
                    use_grid = qs.get("grid", ["0"])[0] in ("1", "true", "yes")
                    interval = 1.0 / fps
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    try:
                        while not ts_stop_evt.is_set():
                            t0 = time.monotonic()
                            img, _meta = engine.capture_ipad_screenshot()
                            if img is not None:
                                out_img = draw_grid_overlay(img) if use_grid else img
                                buf_j = io.BytesIO()
                                out_img.convert("RGB").save(buf_j, format="JPEG", quality=quality)
                                jpg = buf_j.getvalue()
                                hdr = (
                                    b"--frame\r\n"
                                    b"Content-Type: image/jpeg\r\n"
                                    + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                                )
                                self.wfile.write(hdr)
                                self.wfile.write(jpg)
                                self.wfile.write(b"\r\n")
                                self.wfile.flush()
                            rem = interval - (time.monotonic() - t0)
                            if rem > 0.004:
                                time.sleep(rem)
                            elif img is None:
                                time.sleep(0.25)
                    except (BrokenPipeError, ConnectionError, OSError):
                        pass
                    return

                if parsed.path == "/screenshot":
                    if not self._check_enabled():
                        return
                    img, meta = engine.capture_ipad_screenshot()
                    if img is None:
                        self._send_json(409, {"ok": False, "error": meta.get("error", "No mirror window")})
                        return
                    fmt = qs.get("fmt", ["png"])[0].lower()
                    quality = max(30, min(95, int(qs.get("q", ["78"])[0] or "78")))
                    save_disk = qs.get("nosave", ["0"])[0] not in ("1", "true", "yes")
                    if save_disk:
                        img.save(LAST_SCREEN_PATH, format="PNG")
                    grid_img = None
                    grid_path = None
                    if qs.get("grid", ["0"])[0] in ("1", "true", "yes"):
                        grid_img = draw_grid_overlay(img)
                        if save_disk:
                            grid_img.save(LAST_GRID_PATH, format="PNG")
                        grid_path = str(LAST_GRID_PATH)
                    if qs.get("json", ["0"])[0] in ("1", "true", "yes"):
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "path": str(LAST_SCREEN_PATH),
                                "grid_path": grid_path,
                                "width": img.width,
                                "height": img.height,
                                **meta,
                            },
                        )
                        return
                    out_img = grid_img if grid_img is not None else img
                    buf = io.BytesIO()
                    if fmt in ("jpg", "jpeg"):
                        out_img.convert("RGB").save(buf, format="JPEG", quality=quality)
                        ctype = "image/jpeg"
                    else:
                        out_img.save(buf, format="PNG")
                        ctype = "image/png"
                    raw = buf.getvalue()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Stream-Healthy", "1" if meta.get("stream_healthy") else "0")
                    self.send_header("X-Stream-State", str(meta.get("stream_state") or "unknown"))
                    self.send_header("X-Same-Frame-Streak", str(meta.get("same_frame_streak", 0)))
                    if meta.get("last_visual_change_age_sec") is not None:
                        self.send_header("X-Last-Visual-Change-Age", str(meta["last_visual_change_age_sec"]))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                self._send_json(404, {"ok": False, "error": "Unknown endpoint"})

            def do_POST(self) -> None:
                try:
                    self._handle_post()
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": f"POST error: {exc}"})

            def _handle_post(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if not self._check_enabled():
                    return

                # Raw binary or JSON upload for Media Inbox (supports large photos/videos up to 250 MB)
                if parsed.path == "/media/upload":
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length <= 0 or length > 260 * 1024 * 1024:
                        self._send_json(400, {"ok": False, "error": f"Invalid upload size ({length} bytes, max 250MB)"})
                        return
                    raw_body = self.rfile.read(length)
                    clear_flag = qs.get("clear", ["0"])[0] in ("1", "true", "yes")
                    if "application/json" in ctype:
                        try:
                            j = json.loads(raw_body.decode("utf-8"))
                            res = media_inbox.save_upload_b64(
                                str(j.get("filename") or "media.bin"),
                                str(j.get("data_b64") or ""),
                                clear=bool(j.get("clear", clear_flag)),
                            )
                        except Exception as exc:
                            self._send_json(400, {"ok": False, "error": f"Upload JSON error: {exc}"})
                            return
                    else:
                        fname = self.headers.get("X-Filename") or qs.get("filename", ["media.bin"])[0]
                        res = media_inbox.save_upload(fname, raw_body, clear=clear_flag)
                    # Optional server-side iOS-safe video preflight & auto-transcode (?ios_safe=1)
                    if qs.get("ios_safe", ["0"])[0] in ("1", "true", "yes") and res.get("ok"):
                        try:
                            from video_preflight import VIDEO_EXTENSIONS, ensure_ios_safe_video

                            up_path = Path(str(res.get("path", "")))
                            if up_path.is_file() and up_path.suffix.lower() in VIDEO_EXTENSIONS:
                                pf = ensure_ios_safe_video(up_path, output_dir=up_path.parent)
                                res["preflight"] = {
                                    "ok": pf.get("ok"),
                                    "transcoded": pf.get("transcoded", False),
                                    "before_issues": pf.get("before_issues", []),
                                    "elapsed_sec": pf.get("elapsed_sec"),
                                    "error": pf.get("error"),
                                }
                                if pf.get("ok") and pf.get("transcoded") and pf.get("path"):
                                    safe_p = Path(pf["path"])
                                    if safe_p.is_file() and safe_p.resolve() != up_path.resolve():
                                        up_path.write_bytes(safe_p.read_bytes())
                                        try:
                                            safe_p.unlink()
                                        except OSError:
                                            pass
                                        res["size"] = up_path.stat().st_size
                                        engine._log(
                                            f"[Preflight] Tự động chuyển {res['filename']} sang chuẩn iOS-safe "
                                            f"({res['size']/1024/1024:.1f} MB, {pf.get('elapsed_sec')}s)."
                                        )
                        except Exception as pf_exc:
                            res["preflight"] = {"ok": False, "error": f"Server preflight error: {pf_exc}"}
                    engine._log(f"[Media Inbox] Đã nhận {res['filename']} ({res['size']/1024:.1f} KB)")
                    studio_hub.auto_record_event("media_upload", res)
                    self._send_json(200, {**res, "manifest": media_inbox.manifest()})
                    return

                try:
                    body = self._read_json()
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return

                if parsed.path == "/media/clear":
                    res = media_inbox.clear()
                    engine._log(f"[Media Inbox] Đã xóa {res['removed']} file trong hàng đợi.")
                    self._send_json(200, res)
                    return

                if parsed.path == "/media/ack":
                    res = media_inbox.ack(clear_after=bool(body.get("clear", False)))
                    studio_hub.auto_record_event("media_ack")
                    engine._log(f"[Media Inbox] iPhone/iPad xác nhận đã lưu {res['acked_count']} file vào Photos.")
                    self._send_json(200, res)
                    return

                if parsed.path == "/media/usb_push":
                    res = media_inbox.push_over_usb(
                        filenames=body.get("files"),
                        bundle_id=str(body.get("bundle_id", "")),
                    )
                    engine._log(f"[Media USB] {res.get('app_folder') or res.get('error')}")
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/tap":
                    x = float(body.get("x", 0.5))
                    y = float(body.get("y", 0.5))
                    hold_ms = int(body.get("hold_ms", 85))
                    count = max(1, min(3, int(body.get("count", 1))))
                    if body.get("safe_guard"):
                        res = engine.ai_safe_tap_sync(
                            x,
                            y,
                            hold_ms=hold_ms,
                            count=count,
                            force=bool(body.get("force", False)),
                            check_modal=bool(body.get("check_modal", True)),
                            extra_danger_labels=body.get("danger_labels"),
                            fresh_ocr=bool(body.get("fresh_ocr", False)),
                        )
                        self._send_json(200 if res.get("ok") else 409, res)
                        return
                    ok, msg = engine.ai_tap_sync(x, y, hold_ms=hold_ms, count=count)
                    self._send_json(200 if ok else 409, self._attach_observe({"ok": ok, "message": msg}, body))
                    return

                if parsed.path == "/safe_tap":
                    x = float(body.get("x", 0.5))
                    y = float(body.get("y", 0.5))
                    hold_ms = int(body.get("hold_ms", 85))
                    count = max(1, min(3, int(body.get("count", 1))))
                    res = engine.ai_safe_tap_sync(
                        x,
                        y,
                        hold_ms=hold_ms,
                        count=count,
                        force=bool(body.get("force", False)),
                        check_modal=bool(body.get("check_modal", True)),
                        extra_danger_labels=body.get("danger_labels"),
                        fresh_ocr=bool(body.get("fresh_ocr", True)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/guard/check_preview":
                    res = engine.ai_check_preview_sync(save_path=body.get("out"))
                    if res.get("ok"):
                        img_src = body.get("out") or (str(LAST_SCREEN_PATH) if LAST_SCREEN_PATH.is_file() else None)
                        studio_hub.auto_record_event("preview_ok", {"pack_id": body.get("pack_id"), "image": img_src})
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/guard/assert_account":
                    exp = str(body.get("expected") or body.get("account") or "").strip()
                    res = engine.ai_assert_account_sync(
                        exp,
                        known_other_handles=body.get("known_other_handles"),
                        fresh=bool(body.get("fresh", True)),
                    )
                    if res.get("ok"):
                        studio_hub.auto_record_event("account_ok", {"pack_id": body.get("pack_id")})
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/guard/ensure_awake":
                    if hasattr(engine, "ai_ensure_awake_sync"):
                        res = engine.ai_ensure_awake_sync()
                        self._send_json(200 if res.get("ok") else 409, res)
                    else:
                        self._send_json(200, {"ok": True, "reconnected": False, "state": "native"})
                    return

                if parsed.path == "/open_app":
                    app_name = str(body.get("name") or body.get("app") or "").strip()
                    if hasattr(engine, "ai_open_app_sync"):
                        res = engine.ai_open_app_sync(app_name, wait_sec=float(body.get("wait_sec", 2.0)))
                        self._send_json(200 if res.get("ok") else 409, self._attach_observe(res, body))
                    else:
                        self._send_json(400, {"ok": False, "error": "open_app is only supported on macOS iPhone Mirroring"})
                    return

                if parsed.path == "/guard/check_music":
                    res = engine.ai_check_music_sync(
                        query=str(body.get("query", "")),
                        forbidden_words=body.get("forbidden_words"),
                        fresh=bool(body.get("fresh", True)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                # v5 Apple Remote Studio Hub API endpoints
                if parsed.path == "/hub/api/queue":
                    res = studio_hub.queue.upsert_pack(body)
                    self._send_json(200 if res.get("ok") else 400, res)
                    return
                if parsed.path == "/hub/api/queue/active":
                    res = studio_hub.queue.set_active_pack(str(body.get("id", "")))
                    self._send_json(200 if res.get("ok") else 404, res)
                    return
                if parsed.path == "/hub/api/pack_progress":
                    pid = body.get("pack_id") or body.get("id")
                    updates = dict(body.get("updates") if isinstance(body.get("updates"), dict) else body)
                    prev_path = updates.pop("preview_image_path", None)
                    if prev_path and Path(str(prev_path)).is_file():
                        fname = studio_hub.save_preview_proof(pid, str(prev_path))
                        if fname:
                            updates["preview_image"] = fname
                    res = studio_hub.queue.update_pack_progress(
                        pid,
                        updates,
                        auto_checklist=bool(body.get("auto_checklist", True)),
                        min_stage_only=bool(body.get("min_stage_only", False)),
                    )
                    self._send_json(200 if res.get("ok") else 404, res)
                    return
                if parsed.path == "/hub/api/device_setup_toggle":
                    from post_pack import update_device_setup

                    node_id = str(body.get("node") or studio_hub.current_node_id())
                    upd_map = dict(body.get("items") or {})
                    if body.get("item_id"):
                        upd_map[str(body["item_id"])] = bool(body.get("done", True))
                    res = update_device_setup(
                        node_id,
                        upd_map,
                        profile_hint=str(body.get("profile") or ""),
                        path=studio_hub.device_setup_path,
                    )
                    self._send_json(200, {"ok": True, "device_setup": res})
                    return
                if parsed.path == "/hub/api/bio_check":
                    res = studio_hub.check_bio_link(str(body.get("handle") or ""))
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/checklist_toggle":
                    res = studio_hub.queue.toggle_checklist(
                        str(body.get("pack_id", "")),
                        str(body.get("item_id", "")),
                        body.get("done"),
                    )
                    self._send_json(200 if res.get("ok") else 404, res)
                    return
                if parsed.path == "/hub/api/account_toggle":
                    from post_pack import update_account_record

                    rec = update_account_record(
                        str(body.get("handle", "")),
                        dict(body.get("updates") or {}),
                        path=studio_hub.registry_path,
                    )
                    self._send_json(200, {"ok": True, "record": rec})
                    return
                if parsed.path == "/hub/api/lint":
                    res = studio_hub.lint_pack_payload(
                        dict(body.get("pack") or body),
                        fix_video=bool(body.get("fix_video", False)),
                    )
                    self._send_json(200, res)
                    return
                if parsed.path == "/hub/api/preflight_video":
                    res = studio_hub.preflight_video_path(
                        str(body.get("path", "")),
                        fix=bool(body.get("fix", False)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/stage_pack":
                    res = studio_hub.stage_pack_to_node(
                        str(body.get("pack_id", "")),
                        target_node=body.get("target_node"),
                        target_platform=body.get("target_platform"),
                        fix_video=bool(body.get("fix_video", True)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/live_audit":
                    res = studio_hub.live_audit_device(
                        body.get("node"),
                        account=str(body.get("account") or ""),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/onboard_preflight":
                    res = studio_hub.run_onboard_preflight_node(body.get("node"))
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/onboard_start":
                    res = studio_hub.start_onboard_job(body)
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/onboard_stop":
                    res = studio_hub.stop_onboard_job()
                    self._send_json(200, res)
                    return
                if parsed.path == "/hub/api/shortcut_links":
                    res = studio_hub.update_shortcut_links(body)
                    self._send_json(200, res)
                    return
                if parsed.path == "/hub/api/update/apply":
                    if not self._is_loopback_client():
                        self._send_json(403, {"ok": False, "error": "update/apply is restricted to local loopback"})
                        return
                    repo = getattr(engine.config, "github_repo", "")
                    res = updater.apply_update(repo=repo)
                    self._send_json(200 if res.get("ok") else 500, res)
                    if res.get("ok") and res.get("restart_required") and os.environ.get("APPLE_REMOTE_RUN_DIR"):
                        run_entry = Path(os.environ["APPLE_REMOTE_RUN_DIR"]) / "app" / "macos_headless.py"
                        if run_entry.is_file():
                            def _self_reexec() -> None:
                                import time as _t
                                _t.sleep(0.9)
                                try:
                                    engine.shutdown()
                                except Exception:
                                    pass
                                os.execv(sys.executable, [sys.executable, "-X", "utf8", str(run_entry)])
                            threading.Thread(target=_self_reexec, daemon=True).start()
                    return
                if parsed.path == "/hub/api/macos/mode":
                    if body.get("restart_server"):
                        if not self._is_loopback_client():
                            self._send_json(403, {"ok": False, "error": "restart_server is restricted to local loopback"})
                            return
                        if sys.platform != "darwin":
                            self._send_json(400, {"ok": False, "error": "restart_server is macOS-only"})
                            return
                        self._send_json(200, {"ok": True, "restarting": True, "message": "Đang khởi động lại Apple Remote để nhận quyền macOS mới..."})

                        def _mac_restart() -> None:
                            import subprocess as _sp
                            import time as _t

                            _t.sleep(0.6)
                            app_bundle = Path("/Applications/Apple Remote.app")
                            run_dir = os.environ.get("APPLE_REMOTE_RUN_DIR", "")
                            run_entry = Path(run_dir) / "app" / "macos_headless.py" if run_dir else (APP_DIR / "macos_headless.py")
                            try:
                                engine.shutdown()
                            except Exception:
                                pass
                            if app_bundle.is_dir():
                                try:
                                    _sp.Popen(
                                        ["/bin/sh", "-c", 'sleep 0.6; APPLE_REMOTE_NO_OPEN=1 open -a "/Applications/Apple Remote.app"'],
                                        start_new_session=True,
                                    )
                                    os._exit(0)
                                except Exception:
                                    pass
                            if run_entry.is_file():
                                os.execv(sys.executable, [sys.executable, "-X", "utf8", str(run_entry)])

                        threading.Thread(target=_mac_restart, daemon=True).start()
                        return
                    if body.get("open_permission"):
                        ok_p = False
                        if hasattr(engine, "open_permission_settings"):
                            ok_p = bool(engine.open_permission_settings(str(body["open_permission"])))
                        self._send_json(200, {"ok": ok_p})
                        return
                    if hasattr(engine, "set_macos_control_mode"):
                        res = engine.set_macos_control_mode(
                            str(body.get("mode") or "mirroring"),
                            esp32_port=body.get("esp32_port"),
                            humanize=body.get("humanize"),
                        )
                        self._send_json(200 if res.get("ok") else 400, res)
                    else:
                        self._send_json(400, {"ok": False, "error": "macOS control mode only applies on macOS"})
                    return
                if parsed.path == "/hub/api/device_action":
                    res = studio_hub.run_device_action(
                        body.get("node"),
                        str(body.get("action") or ""),
                        body.get("payload"),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return
                if parsed.path == "/hub/api/browse_file":
                    if not self._is_loopback_client():
                        self._send_json(403, {"ok": False, "error": "browse_file is restricted to local PC loopback"})
                        return
                    res = browse_local_file(str(body.get("kind") or "video"))
                    self._send_json(200, res)
                    return
                if parsed.path == "/hub/api/install_desktop_shortcut":
                    if not self._is_loopback_client():
                        self._send_json(403, {"ok": False, "error": "install_desktop_shortcut is restricted to local PC loopback"})
                        return
                    app_url = f"http://127.0.0.1:{engine.config.ai_port}/app"
                    res = install_windows_desktop_mini_app(app_url)
                    self._send_json(200 if res.get("ok") else 500, res)
                    return

                if parsed.path == "/long_press":
                    x = float(body.get("x", 0.5))
                    y = float(body.get("y", 0.5))
                    hold_ms = int(body.get("hold_ms", 700))
                    ok, msg = engine.ai_tap_sync(x, y, hold_ms=hold_ms, count=1)
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/swipe":
                    x1 = float(body.get("x1", 0.5))
                    y1 = float(body.get("y1", 0.75))
                    x2 = float(body.get("x2", 0.5))
                    y2 = float(body.get("y2", 0.25))
                    ms = int(body.get("ms", 300))
                    ok, msg = engine.ai_swipe_sync(x1, y1, x2, y2, ms=ms)
                    payload: dict = {"ok": ok, "message": msg}
                    if ok and body.get("settle") and not body.get("observe"):
                        payload["settled"] = engine.ai_wait_settled_sync(
                            timeout=float(body.get("settle_timeout", 2.5)),
                            stable_ms=int(body.get("stable_ms", 420)),
                            poll_ms=int(body.get("poll_ms", 110)),
                            max_diff=float(body.get("max_diff", 0.004)),
                        )
                    self._send_json(200 if ok else 409, self._attach_observe(payload, body))
                    return

                if parsed.path == "/wait_settled":
                    res = engine.ai_wait_settled_sync(
                        timeout=float(body.get("timeout", 3.5)),
                        stable_ms=int(body.get("stable_ms", 420)),
                        poll_ms=int(body.get("poll_ms", 110)),
                        max_diff=float(body.get("max_diff", 0.004)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/clipboard":
                    res = engine.ai_clipboard_set(str(body.get("text", "")))
                    self._send_json(200, res)
                    return

                if parsed.path == "/hid_type":
                    kw_ht = {
                        "delay_ms": int(body.get("delay_ms", 25)),
                        "press_enter": bool(body.get("press_enter", body.get("enter", False))),
                    }
                    if "method" in body and hasattr(engine, "_mirror"):
                        kw_ht["method"] = str(body.get("method") or "auto")
                    res = engine.ai_hid_type_sync(str(body.get("text", "")), **kw_ht)
                    self._send_json(200 if res.get("ok") else 409, self._attach_observe(res, body))
                    return

                if parsed.path == "/hid_hotkey":
                    res = engine.ai_hid_hotkey_sync(
                        body.get("modifiers") if "modifiers" in body else body.get("combo", ""),
                        key=str(body.get("key", "")),
                        hold_ms=int(body.get("hold_ms", 45)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/tap_text":
                    res = engine.ai_tap_text_sync(
                        str(body.get("text") or body.get("query") or ""),
                        index=int(body.get("index", 0)),
                        exact=bool(body.get("exact", False)),
                        case_sensitive=bool(body.get("case_sensitive", False)),
                        timeout=float(body.get("timeout", 5.0)),
                        offset_x=float(body.get("offset_x", 0.0)),
                        offset_y=float(body.get("offset_y", 0.0)),
                        region=body.get("region"),
                        settle=bool(body.get("settle", True)),
                        hold_ms=int(body.get("hold_ms", 85)),
                        count=int(body.get("count", 1)),
                    )
                    self._send_json(200 if res.get("ok") else 409, self._attach_observe(res, body))
                    return

                if parsed.path == "/tap_toggle":
                    res = engine.ai_tap_toggle_sync(
                        str(body.get("label") or body.get("text") or body.get("query") or ""),
                        target_state=body.get("target_state", body.get("state")),
                        toggle_x=float(body["toggle_x"]) if body.get("toggle_x") is not None else None,
                        timeout=float(body.get("timeout", 5.0)),
                        exact=bool(body.get("exact", False)),
                        case_sensitive=bool(body.get("case_sensitive", False)),
                        region=body.get("region"),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/wait_for_text":
                    res = engine.ai_wait_for_text_sync(
                        str(body.get("text", "")),
                        timeout=float(body.get("timeout", 10.0)),
                        interval=float(body.get("interval", 0.45)),
                        gone=bool(body.get("gone", False)),
                        exact=bool(body.get("exact", False)),
                        case_sensitive=bool(body.get("case_sensitive", False)),
                        region=body.get("region"),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/scroll_to_text":
                    res = engine.ai_scroll_to_text_sync(
                        str(body.get("text") or body.get("query") or ""),
                        direction=str(body.get("direction", "down")),
                        max_swipes=int(body.get("max_swipes", 8)),
                        swipe_distance=float(body.get("swipe_distance", 0.28)),
                        x=float(body.get("x", 0.5)),
                        y_start=float(body["y_start"]) if body.get("y_start") is not None else None,
                        y_end=float(body["y_end"]) if body.get("y_end") is not None else None,
                        tap=bool(body.get("tap", False)),
                        exact=bool(body.get("exact", False)),
                        case_sensitive=bool(body.get("case_sensitive", False)),
                        region=body.get("region"),
                        settle_timeout=float(body.get("settle_timeout", 2.5)),
                        ms=int(body.get("ms", 340)),
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/batch":
                    steps = body if isinstance(body, list) else (body.get("steps") if isinstance(body, dict) else None)
                    res = engine.ai_batch_sync(steps)
                    self._send_json(200 if res.get("ok") else 409, res)
                    return

                if parsed.path == "/pinch":
                    cx = float(body.get("cx", 0.5))
                    cy = float(body.get("cy", 0.5))
                    r1 = float(body.get("r1", 0.12))
                    r2 = float(body.get("r2", 0.35))
                    ms = int(body.get("ms", 350))
                    ok, msg = engine.ai_pinch_sync(cx, cy, r1, r2, ms=ms)
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/scroll":
                    x = float(body.get("x", 0.5))
                    y = float(body.get("y", 0.5))
                    wheel = int(body.get("wheel", body.get("dy", -4)))
                    steps = int(body.get("steps", 6))
                    delay_ms = int(body.get("delay_ms", 35))
                    ok, msg = engine.ai_scroll_sync(x, y, wheel=wheel, steps=steps, delay_ms=delay_ms)
                    self._send_json(200 if ok else 409, self._attach_observe({"ok": ok, "message": msg}, body))
                    return

                if parsed.path == "/button":
                    btn = int(body.get("button", 2))
                    x = float(body["x"]) if "x" in body and body["x"] is not None else None
                    y = float(body["y"]) if "y" in body and body["y"] is not None else None
                    report = str(body.get("report", "rel"))
                    hold_ms = int(body.get("hold_ms", 85))
                    ok, msg = engine.ai_button_sync(btn, u=x, v=y, report=report, hold_ms=hold_ms)
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/home":
                    method = str(body.get("method", "auto"))
                    ok, msg = engine.ai_home_sync(method=method)
                    self._send_json(200 if ok else 409, self._attach_observe({"ok": ok, "message": msg}, body))
                    return

                if parsed.path == "/wake":
                    ok, msg = engine._run_ai_coro(engine._wake_screen_async())
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/unlock":
                    pin = str(body.get("pin", ""))
                    ok, msg = engine._run_ai_coro(engine._unlock_async(pin), timeout=15.0)
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/auto_mirror":
                    ok, msg = engine._run_ai_coro(engine._auto_mirror_async(wait_for_bt=False), timeout=55.0)
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/restart_airplay":
                    decoder = body.get("decoder")
                    audio_off = body.get("audio_off") if "audio_off" in body else None
                    save = bool(body.get("save", False))
                    reason = str(body.get("reason", "API /restart_airplay"))
                    ok, msg = engine.restart_airplay_sync(
                        reason=reason,
                        decoder=decoder,
                        audio_off=audio_off,
                        save=save,
                    )
                    self._send_json(
                        200 if ok else 409,
                        {
                            "ok": ok,
                            "message": msg,
                            "uxplay_pid": engine._ux.pid if engine._ux else None,
                            "airplay_decoder": engine._ux_decoder_active,
                            "airplay_audio_off": bool(engine.config.audio_off),
                        },
                    )
                    return

                if parsed.path == "/input_mode":
                    ok, info = engine.configure_input_mode(body)
                    self._send_json(200 if ok else 400, {"ok": ok, **info})
                    return

                if parsed.path == "/device":
                    target = str(body.get("device") or body.get("profile") or body.get("name") or "").strip()
                    ok, info = engine.select_device(target)
                    self._send_json(200 if ok else 400, {"ok": ok, **info})
                    return

                if parsed.path == "/devices/upsert":
                    ok, info = engine.upsert_device(body)
                    self._send_json(200 if ok else 400, {"ok": ok, **info})
                    return

                if parsed.path == "/hid_test":
                    ok, msg = engine._run_ai_coro(engine._hid_test_async(body), timeout=10.0)
                    self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
                    return

                if parsed.path == "/rotate":
                    if "deg" in body:
                        deg = int(body["deg"])
                        engine.set_rotation(deg)
                    else:
                        deg = engine.cycle_rotation()
                    self._send_json(200, {"ok": True, "landscape_rot": deg})
                    return

                if parsed.path == "/mode":
                    mode = str(body.get("mode", "")).lower()
                    if mode == "charging":
                        engine.switch_to_charging("AI đã chuyển về Chế độ Chỉ Sạc.")
                        self._send_json(200, {"ok": True, "mode": "charging"})
                    elif mode == "remote":
                        engine.start_remote(auto_pair_if_needed=False)
                        self._send_json(200, {"ok": True, "mode": "remote"})
                    else:
                        self._send_json(400, {"ok": False, "error": "mode must be 'remote' or 'charging'"})
                    return

                self._send_json(404, {"ok": False, "error": "Unknown endpoint"})

        def _bind_host(host: str) -> bool:
            with self._bind_lock:
                if host in self.bound_hosts:
                    return True
                try:
                    srv = _FastThreadingHTTPServer((host, self.port), Handler)
                    srv.daemon_threads = True
                    th = threading.Thread(target=srv.serve_forever, name=f"ipad-ai-api-{host}", daemon=True)
                    th.start()
                    self._servers.append(srv)
                    self._threads.append(th)
                    self.bound_hosts.append(host)
                    return True
                except OSError:
                    return False

        if not _bind_host("127.0.0.1"):
            self.stop()
            return False

        if self.allow_tailscale:
            ts_ip = detect_tailscale_ipv4()
            if ts_ip and _bind_host(ts_ip):
                try:
                    engine._status.tailscale_ip = ts_ip
                except Exception:
                    pass
            self._ts_stop.clear()

            def _watch_tailscale_bind() -> None:
                while not self._ts_stop.is_set():
                    has_ts = any(h != "127.0.0.1" for h in self.bound_hosts)
                    if self._ts_stop.wait(15.0 if has_ts else 3.0):
                        break
                    if not self.allow_tailscale or not self._servers:
                        break
                    cand = detect_tailscale_ipv4()
                    if cand and cand not in self.bound_hosts:
                        if _bind_host(cand):
                            try:
                                engine._status.tailscale_ip = cand
                                engine._log(f"Đã tự gắn thêm cổng API Tailscale tại {cand}:{self.port}.")
                            except Exception:
                                pass

            self._ts_watch_thread = threading.Thread(
                target=_watch_tailscale_bind,
                name="ipad-ai-api-ts-watch",
                daemon=True,
            )
            self._ts_watch_thread.start()

        return len(self._servers) > 0

    def stop(self) -> None:
        self._ts_stop.set()
        self.lan_media.stop()
        with self._bind_lock:
            srvs = list(self._servers)
            self._servers.clear()
            self._threads.clear()
            self.bound_hosts.clear()
        for srv in srvs:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
