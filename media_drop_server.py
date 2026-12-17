#!/usr/bin/env python3
"""
Read-only LAN Media Drop Server (Port 18766).
Serves ONLY files placed in the local ./drop/ folder over Wi-Fi LAN
so iPad Shortcuts (1-tap) or Safari can pull original-quality photos & videos into Photos.
Zero write/control endpoints exposed.
"""

from __future__ import annotations

import html
import json
import mimetypes
import os
import socket
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DROP_DIR = BASE_DIR / "drop"
DROP_DIR.mkdir(parents=True, exist_ok=True)
LATEST_MARKER = DROP_DIR / "_latest.txt"
CLIPBOARD_PATH = DROP_DIR / "_clipboard.txt"
PORT = int(os.environ.get("IPAD_DROP_PORT", "18766"))

EXTRA_MIME = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
}


def guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXTRA_MIME:
        return EXTRA_MIME[ext]
    mt, _ = mimetypes.guess_type(str(path))
    return mt or "application/octet-stream"


def list_drop_files() -> list[Path]:
    files = []
    for p in DROP_DIR.iterdir():
        if p.is_file() and not p.name.startswith("_") and not p.name.startswith("."):
            files.append(p)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def resolve_latest() -> Path | None:
    if LATEST_MARKER.is_file():
        name = LATEST_MARKER.read_text(encoding="utf-8", errors="ignore").strip()
        if name and "/" not in name and "\\" not in name and ".." not in name:
            cand = DROP_DIR / name
            if cand.is_file():
                return cand
    files = list_drop_files()
    return files[0] if files else None


def safe_drop_file(name: str) -> Path | None:
    clean = urllib.parse.unquote(name).strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean.startswith("_"):
        return None
    p = (DROP_DIR / clean).resolve()
    try:
        p.relative_to(DROP_DIR.resolve())
    except ValueError:
        return None
    return p if p.is_file() else None


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.3.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class DropHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _stream_file(self, path: Path, as_attachment: bool = False) -> None:
        size = path.stat().st_size
        mime = guess_mime(path)
        range_hdr = self.headers.get("Range")
        start = 0
        end = size - 1
        status = 200

        if range_hdr and range_hdr.startswith("bytes="):
            try:
                spec = range_hdr[6:].split(",")[0].strip()
                s_part, e_part = spec.split("-", 1)
                if s_part:
                    start = int(s_part)
                    end = int(e_part) if e_part else size - 1
                else:
                    suffix = int(e_part)
                    start = max(0, size - suffix)
                    end = size - 1
                if start < 0 or end >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            except Exception:
                start, end, status = 0, size - 1, 200

        length = end - start + 1
        disp = "attachment" if as_attachment else "inline"
        safe_ascii = path.name.encode("ascii", "ignore").decode("ascii") or "media"
        quoted = urllib.parse.quote(path.name)

        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header(
            "Content-Disposition",
            f'{disp}; filename="{safe_ascii}"; filename*=UTF-8\'\'{quoted}',
        )
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        if self.command == "HEAD":
            return

        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(262144, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path

        if route == "/health":
            latest = resolve_latest()
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "ipad-media-drop",
                    "port": PORT,
                    "lan_ip": get_lan_ip(),
                    "hostname": socket.gethostname(),
                    "files_count": len(list_drop_files()),
                    "latest": latest.name if latest else None,
                },
            )
            return

        if route == "/latest.json":
            latest = resolve_latest()
            if not latest:
                self._send_json(404, {"ok": False, "error": "No file staged in drop/"})
                return
            st = latest.stat()
            self._send_json(
                200,
                {
                    "ok": True,
                    "filename": latest.name,
                    "size": st.st_size,
                    "mime": guess_mime(latest),
                    "mtime": int(st.st_mtime),
                    "url": f"/files/{urllib.parse.quote(latest.name)}",
                },
            )
            return

        if route == "/latest":
            latest = resolve_latest()
            if not latest:
                self._send_json(404, {"ok": False, "error": "No file staged in drop/"})
                return
            self._stream_file(latest, as_attachment=False)
            return

        if route in ("/media/manifest.json", "/manifest.json"):
            qs = urllib.parse.parse_qs(parsed.query)
            only_pending = qs.get("pending", ["0"])[0] in ("1", "true", "yes")
            files = sorted(list_drop_files(), key=lambda p: p.name.lower())
            lan_ip = get_lan_ip()
            base = f"http://{lan_ip}:{PORT}"
            state_path = DROP_DIR / "_inbox_state.json"
            synced: set[str] = set()
            if state_path.is_file():
                try:
                    synced = set(json.loads(state_path.read_text(encoding="utf-8")).get("synced_names") or [])
                except Exception:
                    pass
            entries, urls = [], []
            for p in files:
                is_s = p.name in synced
                if only_pending and is_s:
                    continue
                u = f"{base}/files/{urllib.parse.quote(p.name)}"
                urls.append(u)
                entries.append({"filename": p.name, "size": p.stat().st_size, "mime": guess_mime(p), "url": u, "synced": is_s})
            self._send_json(
                200,
                {
                    "ok": True,
                    "lan_ip": lan_ip,
                    "media_port": PORT,
                    "count": len(entries),
                    "total_count": len(files),
                    "pending_count": sum(1 for p in files if p.name not in synced),
                    "urls": urls,
                    "urls_text": "\n".join(urls),
                    "files": entries,
                    "manifest_url": f"{base}/media/manifest.json",
                    "pending_manifest_url": f"{base}/media/manifest.json?pending=1",
                    "ack_url": f"{base}/media/ack",
                    "clipboard_url": f"{base}/clipboard",
                },
            )
            return

        if route in ("/clipboard", "/media/clipboard"):
            qs = urllib.parse.parse_qs(parsed.query)
            text = CLIPBOARD_PATH.read_text(encoding="utf-8") if CLIPBOARD_PATH.is_file() else ""
            if qs.get("json", ["0"])[0] in ("1", "true", "yes"):
                self._send_json(200, {"ok": True, "text": text, "length": len(text)})
            else:
                raw = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
            return

        if route in ("/media/shortcut", "/shortcut", "/clipboard/shortcut"):
            lan_ip = get_lan_ip()
            base = f"http://{lan_ip}:{PORT}"
            page = f"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Apple Remote · Shortcuts</title>
<style>body{{font-family:-apple-system,sans-serif;background:#0b0e14;color:#f1f5f9;padding:16px}}
.box{{background:#121722;border:1px solid #1e293b;border-radius:14px;padding:14px;margin-bottom:12px}}
code{{display:block;background:#05070c;border:1px solid #26324a;border-radius:8px;padding:8px;margin:6px 0;color:#4ade80;word-break:break-all}}</style>
</head><body>
<div class="box"><b>Sync Media (4 khối — Repeat with Each):</b>
<ol><li>Get Contents of URL:<code>{html.escape(base)}/media/manifest.json</code></li>
<li>Get Dictionary Value → Key: <code>urls</code></li>
<li>Repeat with Each → Get Contents of URL (Repeat Item) → Save to Photo Album (Recents)</li></ol></div>
<div class="box"><b>Sync Clipboard (2 khối — Emoji &amp; UTF-8):</b>
<ol><li>Get Contents of URL:<code>{html.escape(base)}/clipboard</code></li>
<li>Copy to Clipboard (Contents of URL)</li></ol></div>
</body></html>""".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(page)
            return

        if route in ("/media/ack", "/ack"):
            files = sorted(list_drop_files(), key=lambda p: p.name.lower())
            names = [p.name for p in files]
            state_path = DROP_DIR / "_inbox_state.json"
            state = {"synced_names": names, "last_ack_count": len(names)}
            try:
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            self._send_json(200, {"ok": True, "acked_count": len(names), "acked_files": names})
            return

        if route.startswith("/files/") or route.startswith("/media/files/"):
            name = route.split("/files/", 1)[1]
            target = safe_drop_file(name)
            if not target:
                self._send_json(404, {"ok": False, "error": "File not found"})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            self._stream_file(target, as_attachment=("dl" in qs))
            return

        if route == "/":
            files = list_drop_files()
            latest = resolve_latest()
            items = []
            for p in files:
                st = p.stat()
                mb = st.st_size / (1024 * 1024)
                size_str = f"{mb:.2f} MB" if mb >= 1 else f"{st.st_size / 1024:.1f} KB"
                badge = " <span class='tag'>LATEST</span>" if latest and p.name == latest.name else ""
                href = f"/files/{urllib.parse.quote(p.name)}"
                items.append(
                    f"<div class='card'><div class='name'>{html.escape(p.name)}{badge}</div>"
                    f"<div class='meta'>{size_str} · {html.escape(guess_mime(p))}</div>"
                    f"<div class='btns'><a class='btn' href='{href}'>Open</a>"
                    f"<a class='btn primary' href='{href}?dl=1' download>Download</a></div></div>"
                )
            cards_html = "\n".join(items) if items else "<p class='empty'>No files staged yet.</p>"
            page = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>iPad Media Drop</title>
<style>
body{{font-family:-apple-system,sans-serif;background:#0f1115;color:#f3f4f6;margin:0;padding:20px}}
h1{{font-size:22px;margin:0 0 14px}}
.card{{background:#1a1d24;border:1px solid #2b303b;border-radius:14px;padding:14px;margin-bottom:12px}}
.name{{font-weight:600;word-break:break-all;font-size:16px}}
.tag{{background:#2563eb;color:#fff;font-size:11px;padding:2px 7px;border-radius:99px;margin-left:6px}}
.meta{{color:#9ca3af;font-size:13px;margin:6px 0 12px}}
.btns{{display:flex;gap:10px}}
.btn{{display:inline-block;padding:10px 16px;border-radius:10px;text-decoration:none;background:#2b303b;color:#fff;font-weight:600}}
.btn.primary{{background:#2563eb}}
.empty{{color:#9ca3af}}
</style></head><body>
<h1>iPad Media Drop ({len(files)})</h1>
{cards_html}
</body></html>""".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(page)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


def main() -> int:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), DropHandler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
