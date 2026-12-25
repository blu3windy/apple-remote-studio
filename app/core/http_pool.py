"""Zero-dependency HTTP/1.1 Keep-Alive connection pool and persistent MJPEG stream reader.

Eliminates per-request TCP handshake overhead across Tailscale/LAN (always bypasses system proxies).
"""

from __future__ import annotations

import http.client
import json
import threading
from typing import Iterator
from urllib.parse import urlparse


class KeepAlivePool:
    """Thread-local HTTP/1.1 Keep-Alive pool with automatic 1-shot reconnect on stale sockets."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _conns(self) -> dict[tuple[str, str, int, float], http.client.HTTPConnection]:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        return conns

    def _get_conn(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        key = (scheme, host, port, round(float(timeout), 1))
        conns = self._conns()
        conn = conns.get(key)
        if conn is not None:
            return conn
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=timeout)
        conns[key] = conn
        return conn

    def _drop_conn(self, scheme: str, host: str, port: int, timeout: float) -> None:
        key = (scheme, host, port, round(float(timeout), 1))
        conn = self._conns().pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def request_raw(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = {"Connection": "keep-alive", "Accept": "*/*"}
        if headers:
            req_headers.update(headers)
        if body is not None and "Content-Length" not in req_headers:
            req_headers["Content-Length"] = str(len(body))

        last_exc: Exception | None = None
        for attempt in range(2):
            conn = self._get_conn(scheme, host, port, timeout)
            try:
                conn.request(method.upper(), path, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                ctype = resp_hdrs.get("content-type", "")
                if resp_hdrs.get("connection", "").lower() == "close":
                    self._drop_conn(scheme, host, port, timeout)
                return resp.status, ctype, raw, resp_hdrs
            except (http.client.HTTPException, OSError, ConnectionError) as exc:
                last_exc = exc
                self._drop_conn(scheme, host, port, timeout)
                if attempt == 1:
                    raise
        assert last_exc is not None
        raise last_exc

    def request_json(
        self,
        method: str,
        url: str,
        body: dict | list | None = None,
        *,
        timeout: float = 6.0,
    ) -> dict:
        raw_body = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if raw_body is not None else None
        try:
            code, _ctype, raw, _hdrs = self.request_raw(
                method,
                url,
                body=raw_body,
                headers=hdrs,
                timeout=timeout,
            )
            if not raw:
                return {"ok": 200 <= code < 300, "status": code}
            return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_bytes(self, url: str, *, timeout: float = 3.0) -> bytes | None:
        try:
            code, _ctype, raw, _hdrs = self.request_raw("GET", url, timeout=timeout)
            if code == 200:
                return raw
        except Exception:
            pass
        return None


HTTP_POOL = KeepAlivePool()


def iter_mjpeg_frames(url: str, *, timeout: float = 6.0) -> Iterator[bytes]:
    """Yield raw JPEG frames from a persistent ``multipart/x-mixed-replace`` HTTP stream."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/stream.mjpeg"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "multipart/x-mixed-replace", "Connection": "keep-alive"})
        resp = conn.getresponse()
        if resp.status != 200:
            return
        ctype = resp.getheader("Content-Type") or ""
        if "multipart" not in ctype.lower():
            return
        while True:
            line = resp.fp.readline(1024)
            if not line:
                break
            s = line.strip()
            if not s or not s.startswith(b"--"):
                continue
            content_len = 0
            while True:
                hline = resp.fp.readline(1024)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                low = hline.lower()
                if low.startswith(b"content-length:"):
                    try:
                        content_len = int(hline.split(b":", 1)[1].strip())
                    except ValueError:
                        content_len = 0
            if content_len <= 0 or content_len > 15 * 1024 * 1024:
                break
            jpg = resp.fp.read(content_len)
            if len(jpg) != content_len:
                break
            # Consume trailing CRLF after frame body
            resp.fp.readline(16)
            yield jpg
    finally:
        try:
            conn.close()
        except Exception:
            pass
