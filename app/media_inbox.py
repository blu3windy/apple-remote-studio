from __future__ import annotations

import base64
import hashlib
import html
import json
import mimetypes
import re
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DROP_DIR = BASE_DIR / "drop"
INBOX_STATE_PATH = DROP_DIR / "_inbox_state.json"
LATEST_MARKER = DROP_DIR / "_latest.txt"
CLIPBOARD_PATH = DROP_DIR / "_clipboard.txt"
CLIPBOARD_META_PATH = DROP_DIR / "_clipboard_meta.json"

EXTRA_MIME = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
}

# Candidate iOS app bundle IDs whose Files/Documents folders are writable over USB AFC HouseArrest
# and visible in iOS Files -> On My iPhone (works 100% over USB even when full-tunnel VPN blocks LAN!).
USB_TARGET_BUNDLES = [
    ("org.videolan.vlc-ios", "VLC"),
    ("com.google.chrome.ios", "Chrome"),
    ("com.readdle.ReaddleDocsIPad", "Documents"),
    ("com.apple.Pages", "Pages"),
]


def guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXTRA_MIME:
        return EXTRA_MIME[ext]
    mt, _ = mimetypes.guess_type(str(path))
    return mt or "application/octet-stream"


def get_lan_ipv4() -> str:
    for target in (("192.168.3.1", 80), ("192.168.1.1", 80), ("8.8.8.8", 80)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(target)
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith(("127.", "169.254.", "100.")):
                return ip
        except Exception:
            pass
    return "127.0.0.1"


def sanitize_filename(raw_name: str, fallback_ext: str = ".bin") -> str:
    base = Path(raw_name or "media").name
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip("._")
    if not clean:
        clean = f"media_{int(time.time())}{fallback_ext}"
    return clean


def safe_drop_file(name: str) -> Path | None:
    clean = urllib.parse.unquote(name or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean.startswith("_"):
        return None
    p = (DROP_DIR / clean).resolve()
    try:
        p.relative_to(DROP_DIR.resolve())
    except ValueError:
        return None
    return p if p.is_file() else None


class MediaInbox:
    """Thread-safe staging inbox in drop/ shared by Bridge HTTP API, LAN Shortcut server, and USB AFC."""

    def __init__(self, drop_dir: Path = DROP_DIR, default_lan_port: int = 18766) -> None:
        self.drop_dir = drop_dir
        self.drop_dir.mkdir(parents=True, exist_ok=True)
        self.lan_port = default_lan_port
        self._lock = threading.Lock()
        self._state = self._load_state()
        self._clipboard_text: str = ""
        self._clipboard_updated_at: float | None = None
        self._load_clipboard_locked()

    def _clipboard_file(self) -> Path:
        return self.drop_dir / "_clipboard.txt"

    def _clipboard_meta_file(self) -> Path:
        return self.drop_dir / "_clipboard_meta.json"

    def _load_clipboard_locked(self) -> None:
        cfile = self._clipboard_file()
        mfile = self._clipboard_meta_file()
        if cfile.is_file():
            try:
                self._clipboard_text = cfile.read_text(encoding="utf-8")
                self._clipboard_updated_at = cfile.stat().st_mtime
            except Exception:
                pass
        if mfile.is_file():
            try:
                meta = json.loads(mfile.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and meta.get("updated_at"):
                    self._clipboard_updated_at = float(meta["updated_at"])
            except Exception:
                pass

    def set_clipboard(self, text: str) -> dict:
        """Stage arbitrary UTF-8 text (emojis, Vietnamese, URLs, captions) for <0.3s iOS Shortcut paste."""
        val = str(text if text is not None else "")
        now = time.time()
        raw = val.encode("utf-8")
        sha = hashlib.sha256(raw).hexdigest()[:12]
        with self._lock:
            self.drop_dir.mkdir(parents=True, exist_ok=True)
            self._clipboard_file().write_bytes(raw)
            self._clipboard_text = val
            self._clipboard_updated_at = now
            meta = {
                "updated_at": now,
                "length": len(val),
                "bytes": len(raw),
                "sha256_short": sha,
            }
            try:
                self._clipboard_meta_file().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        lan_ip = get_lan_ipv4()
        base = f"http://{lan_ip}:{self.lan_port}"
        return {
            "ok": True,
            "length": len(val),
            "bytes": len(raw),
            "sha256_short": sha,
            "updated_at": now,
            "lan_url": f"{base}/clipboard",
            "shortcut_url": f"{base}/clipboard/shortcut",
            "preview": val[:120],
        }

    def get_clipboard(self) -> dict:
        """Return currently staged UTF-8 clipboard text & metadata (reloading if updated externally)."""
        with self._lock:
            cfile = self._clipboard_file()
            if cfile.is_file():
                try:
                    mtime = cfile.stat().st_mtime
                    if self._clipboard_updated_at is None or mtime > self._clipboard_updated_at + 0.001:
                        self._clipboard_text = cfile.read_text(encoding="utf-8")
                        self._clipboard_updated_at = mtime
                except Exception:
                    pass
            val = self._clipboard_text
            updated_at = self._clipboard_updated_at
        raw = val.encode("utf-8")
        lan_ip = get_lan_ipv4()
        base = f"http://{lan_ip}:{self.lan_port}"
        return {
            "ok": True,
            "text": val,
            "length": len(val),
            "bytes": len(raw),
            "sha256_short": hashlib.sha256(raw).hexdigest()[:12],
            "updated_at": updated_at,
            "lan_url": f"{base}/clipboard",
            "shortcut_url": f"{base}/clipboard/shortcut",
        }

    def _load_state(self) -> dict:
        if INBOX_STATE_PATH.is_file():
            try:
                data = json.loads(INBOX_STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("synced_names", [])
                    data.setdefault("last_ack_at", None)
                    data.setdefault("last_ack_count", 0)
                    data.setdefault("batch_id", str(int(time.time())))
                    return data
            except Exception:
                pass
        return {
            "batch_id": str(int(time.time())),
            "synced_names": [],
            "last_ack_at": None,
            "last_ack_count": 0,
        }

    def _save_state(self) -> None:
        try:
            self.drop_dir.mkdir(parents=True, exist_ok=True)
            INBOX_STATE_PATH.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def list_files(self) -> list[Path]:
        self.drop_dir.mkdir(parents=True, exist_ok=True)
        files = [
            p
            for p in self.drop_dir.iterdir()
            if p.is_file() and not p.name.startswith("_") and not p.name.startswith(".") and p.suffix.lower() != ".html"
        ]
        # Deterministic natural sort by name (e.g. 01_..., 02_...) so story slides stay in exact order
        files.sort(key=lambda p: (p.name.lower(), p.stat().st_mtime))
        return files

    def save_upload(self, filename: str, raw_bytes: bytes, clear: bool = False) -> dict:
        with self._lock:
            if clear:
                self._clear_locked()
            safe = sanitize_filename(filename)
            out = self.drop_dir / safe
            out.write_bytes(raw_bytes)
            LATEST_MARKER.write_text(safe, encoding="utf-8")
            synced = set(self._state.get("synced_names") or [])
            synced.discard(safe)
            self._state["synced_names"] = sorted(synced)
            self._state["batch_id"] = str(int(time.time() * 1000))
            self._save_state()
            return {
                "ok": True,
                "filename": safe,
                "size": len(raw_bytes),
                "mime": guess_mime(out),
                "sha256_short": hashlib.sha256(raw_bytes).hexdigest()[:12],
                "path": str(out),
            }

    def save_upload_b64(self, filename: str, data_b64: str, clear: bool = False) -> dict:
        raw = base64.b64decode(data_b64)
        return self.save_upload(filename, raw, clear=clear)

    def _clear_locked(self) -> int:
        removed = 0
        for p in self.list_files():
            try:
                p.unlink()
                removed += 1
            except Exception:
                pass
        self._state["synced_names"] = []
        self._state["batch_id"] = str(int(time.time() * 1000))
        self._save_state()
        return removed

    def clear(self) -> dict:
        with self._lock:
            removed = self._clear_locked()
        return {"ok": True, "removed": removed}

    def ack(self, clear_after: bool = False) -> dict:
        with self._lock:
            files = self.list_files()
            names = [p.name for p in files]
            self._state["synced_names"] = names
            self._state["last_ack_at"] = time.time()
            self._state["last_ack_count"] = len(names)
            removed = 0
            if clear_after:
                removed = self._clear_locked()
            else:
                self._save_state()
        return {
            "ok": True,
            "acked_count": len(names),
            "acked_files": names,
            "cleared": removed,
        }

    def manifest(self, only_pending: bool = False, host_override: str | None = None) -> dict:
        lan_ip = host_override or get_lan_ipv4()
        base = f"http://{lan_ip}:{self.lan_port}"
        with self._lock:
            synced = set(self._state.get("synced_names") or [])
            batch_id = self._state.get("batch_id", "")
            last_ack_at = self._state.get("last_ack_at")
            last_ack_count = int(self._state.get("last_ack_count", 0))
            files = self.list_files()

        entries = []
        urls = []
        for p in files:
            is_synced = p.name in synced
            if only_pending and is_synced:
                continue
            qname = urllib.parse.quote(p.name)
            url = f"{base}/files/{qname}"
            urls.append(url)
            entries.append(
                {
                    "filename": p.name,
                    "size": p.stat().st_size,
                    "mime": guess_mime(p),
                    "url": url,
                    "synced": is_synced,
                }
            )
        pending_count = sum(1 for p in files if p.name not in synced)
        return {
            "ok": True,
            "batch_id": batch_id,
            "lan_ip": lan_ip,
            "media_port": self.lan_port,
            "count": len(entries),
            "total_count": len(files),
            "pending_count": pending_count,
            "urls": urls,
            "urls_text": "\n".join(urls),
            "files": entries,
            "manifest_url": f"{base}/media/manifest.json",
            "pending_manifest_url": f"{base}/media/manifest.json?pending=1",
            "ack_url": f"{base}/media/ack",
            "shortcut_page_url": f"{base}/media/shortcut",
            "clipboard_url": f"{base}/clipboard",
            "clipboard_shortcut_url": f"{base}/clipboard/shortcut",
            "last_ack_at": last_ack_at,
            "last_ack_count": last_ack_count,
            "usb_afc_available": check_usb_afc_available(),
        }

    def push_over_usb(self, filenames: list[str] | None = None, bundle_id: str = "") -> dict:
        """Push staged files directly over USB cable (AFC HouseArrest) — 100% immune to any iPhone VPN.

        Compatible with both legacy synchronous pymobiledevice3 (4.x/5.x) and modern async pymobiledevice3 (6.x+).
        """
        import asyncio
        import inspect

        try:
            from pymobiledevice3.lockdown import create_using_usbmux  # type: ignore
            from pymobiledevice3.services.house_arrest import HouseArrestService  # type: ignore
            from pymobiledevice3.usbmux import list_devices  # type: ignore
        except Exception as exc:
            return {
                "ok": False,
                "error": (
                    f"Chưa cài pymobiledevice3 cho đẩy qua dây USB ({exc}). "
                    "Chạy: pip install pymobiledevice3 — hoặc dùng Shortcut 'Sync Media' qua LAN (đã sẵn sàng)."
                ),
            }

        files = self.list_files()
        if filenames:
            wanted = {Path(f).name for f in filenames}
            files = [p for p in files if p.name in wanted]
        if not files:
            return {"ok": False, "error": "Không có file nào trong Media Inbox để đẩy qua USB."}

        async def _maybe_await(val):
            return (await val) if inspect.isawaitable(val) else val

        async def _run_usb_push() -> dict:
            try:
                devs = await _maybe_await(list_devices())
            except Exception as exc:
                msg = str(exc)
                if "usbmuxd" in msg.lower() or "1225" in msg or "refused" in msg.lower():
                    return {
                        "ok": False,
                        "error": (
                            "Chưa bật dịch vụ Apple Mobile Device (usbmuxd) trên PC Windows này. "
                            "Cài app 'Apple Devices' (Microsoft Store) hoặc iTunes để dùng đẩy USB — "
                            "hoặc dùng Shortcut 'Sync Media' qua LAN (đã sẵn sàng)."
                        ),
                    }
                return {"ok": False, "error": f"Lỗi quét USB usbmuxd: {exc}"}

            if not devs:
                return {"ok": False, "error": "Không thấy iPhone/iPad nào cắm cáp USB trên máy Bridge này."}

            try:
                lockdown = await _maybe_await(create_using_usbmux(serial=devs[0].serial))
            except Exception as exc:
                return {"ok": False, "error": f"Không mở được kết nối USB lockdown (hãy bấm Trust trên iPhone): {exc}"}

            bundles = [(bundle_id, bundle_id)] if bundle_id else list(USB_TARGET_BUNDLES)
            last_err = ""
            for bid, app_label in bundles:
                try:
                    if hasattr(HouseArrestService, "create"):
                        afc = await _maybe_await(
                            HouseArrestService.create(lockdown=lockdown, bundle_id=bid, documents_only=True)
                        )
                    else:
                        afc = HouseArrestService(lockdown=lockdown, bundle_id=bid, documents_only=True)
                    target_dir = "/Documents/AppleRemoteInbox"
                    try:
                        await _maybe_await(afc.makedirs(target_dir))
                    except Exception:
                        pass
                    pushed = []
                    for p in files:
                        remote_path = f"{target_dir}/{p.name}"
                        await _maybe_await(afc.set_file_contents(remote_path, p.read_bytes()))
                        pushed.append(p.name)
                    return {
                        "ok": True,
                        "transport": "usb_afc",
                        "device_serial": devs[0].serial,
                        "bundle_id": bid,
                        "app_folder": f"On My iPhone/{app_label}/AppleRemoteInbox",
                        "pushed_count": len(pushed),
                        "pushed_files": pushed,
                    }
                except Exception as exc:
                    last_err = f"{bid}: {exc}"
                    continue

            return {
                "ok": False,
                "error": (
                    f"Không ghi được vào app Files qua USB ({last_err}). "
                    "Hãy cài app VLC hoặc Chrome trên iPhone, hoặc dùng Shortcut 'Sync Media' qua LAN."
                ),
            }

        return asyncio.run(_run_usb_push())


def check_usb_afc_available() -> bool:
    try:
        import pymobiledevice3  # noqa: F401  # type: ignore
        return True
    except Exception:
        return False


def render_clipboard_shortcut_html(manifest_data: dict, clip_info: dict | None = None) -> bytes:
    lan_ip = manifest_data["lan_ip"]
    port = manifest_data["media_port"]
    clip_url = f"http://{lan_ip}:{port}/clipboard"
    preview = html.escape((clip_info or {}).get("text", "")[:240] or "(Chưa nạp văn bản)")
    length = int((clip_info or {}).get("length", 0))
    doc = f"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Apple Remote · Sync Clipboard</title>
<style>
body{{font-family:-apple-system,sans-serif;background:#0b0e14;color:#f1f5f9;margin:0;padding:16px;line-height:1.5}}
h1{{font-size:20px;margin:0 0 10px;color:#38bdf8}}
.box{{background:#121722;border:1px solid #1e293b;border-radius:14px;padding:14px;margin-bottom:12px}}
code{{display:block;background:#05070c;border:1px solid #26324a;border-radius:8px;padding:8px 10px;margin:6px 0;color:#4ade80;word-break:break-all;font-size:13px}}
pre{{background:#05070c;border:1px solid #26324a;border-radius:8px;padding:10px;white-space:pre-wrap;word-break:break-word;font-size:13px;color:#e2e8f0}}
</style></head><body>
<h1>Apple Remote · Sync Clipboard (&lt;0.3s Emoji &amp; Tiếng Việt)</h1>
<div class="box">
  <b>Tạo 1 lần Shortcut 2 khối "Sync Clipboard" trên iPhone/iPad:</b>
  <ol style="padding-left:18px;margin:8px 0">
    <li><b>Get Contents of URL</b>:<code>{html.escape(clip_url)}</code></li>
    <li><b>Copy to Clipboard</b> → <i>Contents of URL</i></li>
  </ol>
  <div style="font-size:12px;color:#94a3b8">Ghim Shortcut ra Home Screen hoặc chạy 1 chạm trước khi bấm <b>Paste</b> — hỗ trợ 100% UTF-8, Emoji 🏀🙄🎄, Tiếng Việt &amp; xuống dòng!</div>
</div>
<div class="box">
  <b>Nội dung đang chờ trong Clipboard ({length} ký tự):</b>
  <pre>{preview}</pre>
</div>
</body></html>"""
    return doc.encode("utf-8")


def render_shortcut_guide_html(manifest_data: dict) -> bytes:
    lan_ip = manifest_data["lan_ip"]
    port = manifest_data["media_port"]
    pending_url = f"http://{lan_ip}:{port}/media/manifest.json?pending=1"
    all_url = f"http://{lan_ip}:{port}/media/manifest.json"
    ack_url = f"http://{lan_ip}:{port}/media/ack"
    clip_url = f"http://{lan_ip}:{port}/clipboard"
    files = manifest_data.get("files") or []
    cards = "\n".join(
        f"<div class='card'><div class='n'>{html.escape(f['filename'])}</div>"
        f"<div class='m'>{f['size']/1024:.1f} KB · {html.escape(f['mime'])}{' · SYNCED' if f['synced'] else ' · NEW'}</div>"
        f"<a class='btn' href='{html.escape(f['url'])}'>Mở / Lưu</a></div>"
        for f in files
    ) or "<p style='color:#94a3b8'>Hàng đợi đang trống.</p>"

    doc = f"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Apple Remote · Media &amp; Clipboard Shortcuts</title>
<style>
body{{font-family:-apple-system,sans-serif;background:#0b0e14;color:#f1f5f9;margin:0;padding:16px;line-height:1.5}}
h1{{font-size:20px;margin:0 0 10px;color:#38bdf8}}
h2{{font-size:15px;margin:16px 0 8px;color:#7dd3fc}}
.box{{background:#121722;border:1px solid #1e293b;border-radius:14px;padding:14px;margin-bottom:12px}}
.warn{{background:#1e1b0f;border:1px solid #854d0e;border-radius:10px;padding:10px;margin-top:8px;font-size:12px;color:#fde68a}}
code{{display:block;background:#05070c;border:1px solid #26324a;border-radius:8px;padding:8px 10px;margin:6px 0;color:#4ade80;word-break:break-all;font-size:13px}}
.card{{background:#181f2e;border:1px solid #26324a;border-radius:12px;padding:12px;margin:8px 0;display:flex;justify-content:space-between;align-items:center;gap:10px}}
.n{{font-weight:700;font-size:14px;word-break:break-all}}
.m{{font-size:12px;color:#94a3b8}}
.btn{{background:#0284c7;color:#fff;text-decoration:none;padding:8px 14px;border-radius:9px;font-weight:700;font-size:13px;white-space:nowrap}}
</style></head><body>
<h1>Apple Remote · Media Inbox ({len(files)} file)</h1>
<div class="box">
  <h2>1. Shortcut 4 khối "Sync Media" (lưu ĐỦ MỌI file vào Photos)</h2>
  <ol style="padding-left:18px;margin:6px 0">
    <li><b>Get Contents of URL</b>:<code>{html.escape(all_url)}</code></li>
    <li><b>Get Dictionary Value</b> → Key: <code>urls</code> (hoặc dùng <code>{html.escape(pending_url)}</code> nếu chỉ lấy file mới)</li>
    <li><b>Repeat with Each</b> (<i>Dictionary Value</i>):<br/>
        • <b>Get Contents of URL</b> (<i>Repeat Item</i>)<br/>
        • <b>Save to Photo Album</b> → <i>Recents</i></li>
    <li><i>(Tùy chọn)</i> <b>Get Contents of URL</b>:<code>{html.escape(ack_url)}</code></li>
  </ol>
  <div class="warn"><b>Lưu ý quan trọng iPadOS 17:</b> BẮT BUỘC dùng khối <b>Repeat with Each</b> quanh <i>Get Contents of URL</i> + <i>Save to Photo Album</i>. Nếu nối thẳng danh sách URL mà không có vòng lặp, iPadOS chỉ lưu 1 file đầu tiên!</div>
</div>
<div class="box">
  <h2>2. Shortcut 2 khối "Sync Clipboard" (&lt;0.3s Emoji 🏀🙄 &amp; Tiếng Việt)</h2>
  <ol style="padding-left:18px;margin:6px 0">
    <li><b>Get Contents of URL</b>:<code>{html.escape(clip_url)}</code></li>
    <li><b>Copy to Clipboard</b> → <i>Contents of URL</i></li>
  </ol>
</div>
<h2>Danh sách file hiện có trong Inbox</h2>
{cards}
</body></html>"""
    return doc.encode("utf-8")


class _StrictThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


class LanMediaServer:
    """Lightweight LAN HTTP server for iPhone/iPad Shortcuts & Phone Home-Screen Mini App PWA
    (zero remote-control HID/PC endpoints exposed on LAN)."""

    def __init__(
        self,
        inbox: MediaInbox,
        preferred_ports: tuple[int, ...] = (18766, 18769, 18770),
        studio_hub=None,
    ) -> None:
        self.inbox = inbox
        self.preferred_ports = preferred_ports
        self.studio_hub = studio_hub
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.active_port: int = preferred_ports[0]
        self.owned_by_bridge: bool = False

    def start(self) -> int:
        if self._server is not None:
            return self.active_port

        inbox = self.inbox
        server_ref = self

        class MediaHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                return

            def _send_bytes(self, code: int, ctype: str, body: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _send_json(self, code: int, obj: dict) -> None:
                self._send_bytes(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

            def _stream_file(self, path: Path, as_attachment: bool = False) -> None:
                size = path.stat().st_size
                mime = guess_mime(path)
                disp = "attachment" if as_attachment else "inline"
                safe_ascii = path.name.encode("ascii", "ignore").decode("ascii") or "media"
                quoted = urllib.parse.quote(path.name)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(size))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Disposition", f'{disp}; filename="{safe_ascii}"; filename*=UTF-8\'\'{quoted}')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command == "HEAD":
                    return
                with path.open("rb") as f:
                    while True:
                        chunk = f.read(262144)
                        if not chunk:
                            break
                        self.wfile.write(chunk)

            def do_HEAD(self) -> None:
                self.do_GET()

            def _read_json_body(self) -> dict:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 131072))
                return json.loads(raw.decode("utf-8"))

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                hub = server_ref.studio_hub
                if parsed.path in ("/media/ack", "/ack"):
                    qs = urllib.parse.parse_qs(parsed.query)
                    clear_after = qs.get("clear", ["0"])[0] in ("1", "true", "yes")
                    res = inbox.ack(clear_after=clear_after)
                    if hub is not None:
                        hub.auto_record_event("media_ack")
                    self._send_json(200, res)
                    return
                if hub is not None and parsed.path == "/hub/api/queue/active":
                    try:
                        b = self._read_json_body()
                        res = hub.queue.set_active_pack(str(b.get("id", "")))
                        self._send_json(200 if res.get("ok") else 404, res)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if hub is not None and parsed.path == "/hub/api/pack_progress":
                    try:
                        b = self._read_json_body()
                        pid = b.get("pack_id") or b.get("id")
                        updates = dict(b.get("updates") if isinstance(b.get("updates"), dict) else b)
                        # Phone LAN security boundary: never allow reading arbitrary PC file paths
                        updates.pop("preview_image_path", None)
                        updates.pop("preview_image", None)
                        res = hub.queue.update_pack_progress(
                            pid,
                            updates,
                            auto_checklist=bool(b.get("auto_checklist", True)),
                            min_stage_only=bool(b.get("min_stage_only", False)),
                        )
                        self._send_json(200 if res.get("ok") else 404, res)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if hub is not None and parsed.path == "/hub/api/device_setup_toggle":
                    try:
                        from post_pack import update_device_setup

                        b = self._read_json_body()
                        node_id = str(b.get("node") or hub.current_node_id())
                        upd_map = dict(b.get("items") or {})
                        if b.get("item_id"):
                            upd_map[str(b["item_id"])] = bool(b.get("done", True))
                        res = update_device_setup(
                            node_id,
                            upd_map,
                            profile_hint=str(b.get("profile") or ""),
                            path=hub.device_setup_path,
                        )
                        self._send_json(200, {"ok": True, "device_setup": res})
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if hub is not None and parsed.path == "/hub/api/bio_check":
                    try:
                        b = self._read_json_body()
                        res = hub.check_bio_link(str(b.get("handle") or ""))
                        self._send_json(200 if res.get("ok") else 409, res)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if hub is not None and parsed.path == "/hub/api/checklist_toggle":
                    try:
                        b = self._read_json_body()
                        res = hub.queue.toggle_checklist(str(b.get("pack_id", "")), str(b.get("item_id", "")), b.get("done"))
                        self._send_json(200 if res.get("ok") else 404, res)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if hub is not None and parsed.path == "/hub/api/account_toggle":
                    try:
                        from post_pack import update_account_record

                        b = self._read_json_body()
                        rec = update_account_record(str(b.get("handle", "")), dict(b.get("updates") or {}), path=hub.registry_path)
                        self._send_json(200, {"ok": True, "record": rec})
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                route = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                hub = server_ref.studio_hub

                # Phone Home-Screen Mini App PWA routes
                if hub is not None and route in ("/app", "/app/"):
                    self._send_bytes(200, "text/html; charset=utf-8", hub.render_app_html(client_mode="phone"))
                    return
                if route == "/app/manifest.webmanifest":
                    from studio_hub import render_pwa_manifest

                    self._send_bytes(200, "application/manifest+json; charset=utf-8", render_pwa_manifest())
                    return
                if route in ("/app/icon-180.png", "/app/icon-192.png", "/app/icon-512.png"):
                    from studio_hub import generate_pwa_icon_png

                    sz = 512 if "512" in route else (192 if "192" in route else 180)
                    self._send_bytes(200, "image/png", generate_pwa_icon_png(sz))
                    return
                if route == "/app/apple-remote-studio.mobileconfig":
                    from studio_hub import render_ios_mobileconfig

                    app_url = f"http://{get_lan_ipv4()}:{inbox.lan_port}/app"
                    body = render_ios_mobileconfig(app_url)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-apple-aspen-config")
                    self.send_header("Content-Disposition", 'attachment; filename="apple-remote-studio.mobileconfig"')
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(body)
                    return
                if hub is not None and route == "/hub/api/phone_state":
                    self._send_json(200, hub.get_phone_state())
                    return
                if hub is not None and route.startswith("/hub/api/preview/"):
                    fname = route[len("/hub/api/preview/"):]
                    raw_img = hub.read_preview_file(fname)
                    if not raw_img:
                        self._send_json(404, {"ok": False, "error": "Preview image not found"})
                        return
                    self._send_bytes(200, "image/jpeg", raw_img)
                    return

                if route == "/health":
                    files = inbox.list_files()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "service": "apple-remote-media-inbox",
                            "port": inbox.lan_port,
                            "lan_ip": get_lan_ipv4(),
                            "files_count": len(files),
                            "latest": files[-1].name if files else None,
                        },
                    )
                    return

                if route in ("/media/manifest.json", "/manifest.json"):
                    only_pending = qs.get("pending", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(200, inbox.manifest(only_pending=only_pending))
                    return

                if route in ("/media/ack", "/ack"):
                    clear_after = qs.get("clear", ["0"])[0] in ("1", "true", "yes")
                    res = inbox.ack(clear_after=clear_after)
                    if hub is not None:
                        hub.auto_record_event("media_ack")
                    self._send_json(200, res)
                    return

                if route in ("/", "/media/shortcut", "/shortcut"):
                    self._send_bytes(200, "text/html; charset=utf-8", render_shortcut_guide_html(inbox.manifest()))
                    return

                if route in ("/clipboard", "/media/clipboard"):
                    clip = inbox.get_clipboard()
                    if qs.get("json", ["0"])[0] in ("1", "true", "yes"):
                        self._send_json(200, clip)
                    else:
                        self._send_bytes(200, "text/plain; charset=utf-8", clip["text"].encode("utf-8"))
                    return

                if route in ("/clipboard/shortcut", "/media/clipboard/shortcut"):
                    self._send_bytes(
                        200,
                        "text/html; charset=utf-8",
                        render_clipboard_shortcut_html(inbox.manifest(), inbox.get_clipboard()),
                    )
                    return

                if route == "/latest":
                    files = inbox.list_files()
                    if not files:
                        self._send_json(404, {"ok": False, "error": "Inbox empty"})
                        return
                    self._stream_file(files[-1], as_attachment=False)
                    return

                if route.startswith("/files/") or route.startswith("/media/files/"):
                    name = route.split("/files/", 1)[1]
                    target = safe_drop_file(name)
                    if not target:
                        self._send_json(404, {"ok": False, "error": "File not found"})
                        return
                    self._stream_file(target, as_attachment=("dl" in qs))
                    return

                self._send_json(404, {"ok": False, "error": "Not found"})

        for port in self.preferred_ports:
            if _port_in_use(port):
                continue
            try:
                srv = _StrictThreadingHTTPServer(("0.0.0.0", port), MediaHandler)
                srv.daemon_threads = True
                self._server = srv
                self.active_port = port
                self.inbox.lan_port = port
                self.owned_by_bridge = True
                self._thread = threading.Thread(target=srv.serve_forever, name=f"lan-media-{port}", daemon=True)
                self._thread.start()
                return port
            except OSError:
                continue

        # External media_drop_server.py is already serving preferred_ports[0]
        self.active_port = self.preferred_ports[0]
        self.inbox.lan_port = self.active_port
        self.owned_by_bridge = False
        return self.active_port

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
            self._thread = None
            self.owned_by_bridge = False
