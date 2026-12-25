from __future__ import annotations

import collections
import datetime as dt
import io
import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image

from config import AppConfig, BASE_DIR, normalize_app_role
from core.http_pool import HTTP_POOL, iter_mjpeg_frames
from models import EngineStatus, can_run_bridge, detect_tailscale_ipv4


def _tcp_open(host: str, port: int, timeout: float = 0.45) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_json(method: str, url: str, body: dict | None = None, timeout: float = 4.0) -> dict:
    return HTTP_POOL.request_json(method, url, body=body, timeout=timeout)


def _http_bytes(url: str, timeout: float = 2.5) -> bytes | None:
    return HTTP_POOL.get_bytes(url, timeout=timeout)


class TunnelManager:
    """Keeps optional SSH port-forward 127.0.0.1:<port> -> <ssh_host>:127.0.0.1:<port> alive."""

    def __init__(self, ssh_host: str, local_port: int = 18765) -> None:
        self.ssh_host = (ssh_host or "").strip()
        self.local_port = local_port
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.last_error = ""
        self.managed_by_app = False

    def update_target(self, ssh_host: str, local_port: int) -> None:
        ssh_host = (ssh_host or "").strip()
        if ssh_host != self.ssh_host or local_port != self.local_port:
            self.stop()
            self.ssh_host = ssh_host
            self.local_port = local_port

    def is_up(self) -> bool:
        return _tcp_open("127.0.0.1", self.local_port, timeout=0.4)

    def stop(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None

    def reconnect_now(self) -> bool:
        self.stop()
        return self.ensure_tunnel()

    def ensure_tunnel(self) -> bool:
        if self.is_up():
            self.last_error = ""
            return True
        if not self.ssh_host:
            self.last_error = "Chưa cấu hình SSH Tunnel host"
            return False
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self.is_up()
            cmd = [
                "ssh",
                "-N",
                "-L",
                f"127.0.0.1:{self.local_port}:127.0.0.1:{self.local_port}",
                "-o",
                "BatchMode=yes",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ConnectTimeout=5",
                self.ssh_host,
            ]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=flags,
                )
                self.managed_by_app = True
            except Exception as exc:
                self.last_error = f"Không khởi chạy được ssh: {exc}"
                return False

        for _ in range(16):
            if self.is_up():
                self.last_error = ""
                return True
            with self._lock:
                if self._proc is not None and self._proc.poll() is not None:
                    err = ""
                    try:
                        err = (self._proc.stderr.read() or b"").decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                    self.last_error = err or f"ssh thoát (mã {self._proc.returncode})"
                    self._proc = None
                    return False
            time.sleep(0.25)
        return self.is_up()


def detect_app_role(config: AppConfig, override: str | None = None) -> str:
    """Resolve whether this PC runs as 'bridge' (near iPhone/iPad) or 'use' (remote viewer/controller)."""
    role = normalize_app_role(override if override else config.app_role)
    bridge_ready, _reason = can_run_bridge(config)

    if role == "bridge":
        return "bridge" if bridge_ready else "use"
    if role == "use":
        return "use"

    # Auto mode:
    if not bridge_ready:
        return "use"

    ts_ip = detect_tailscale_ipv4()
    bridge_host = (urlparse(config.remote_bridge_url or "").hostname or "").strip().lower()

    # If this PC IS the configured Bridge Tailscale IP (or localhost) and has UxPlay + WinRT -> Bridge!
    if bridge_host in ("", "127.0.0.1", "localhost", ts_ip.lower()):
        return "bridge"

    # If a remote Bridge on another PC is already reachable -> Use!
    if config.remote_bridge_url:
        probe = _http_json("GET", config.remote_bridge_url.rstrip("/") + "/status", timeout=1.2)
        if probe.get("ok"):
            return "use"

    return "bridge"


class RemoteClientEngine:
    """Unified 'Use' mode backend connecting to a remote Bridge PC via Tailscale Direct or SSH Tunnel."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.role = "use"
        self._lock = threading.Lock()
        self._closing = False
        self._logs: collections.deque[str] = collections.deque(maxlen=300)
        self._tunnel = TunnelManager(config.ssh_tunnel_host, config.tunnel_local_port)
        self._active_base_url: str = (config.remote_bridge_url or f"http://127.0.0.1:{config.tunnel_local_port}").rstrip("/")
        self._target_fps: float = float(config.use_target_fps if config.use_target_fps is not None else 12.0)
        self._frame_times: collections.deque[float] = collections.deque(maxlen=40)
        self._last_tunnel_try: float = 0.0
        self._status = EngineStatus(
            mode="charging",
            pc_name=os.environ.get("COMPUTERNAME") or socket.gethostname(),
            tailscale_ip=detect_tailscale_ipv4(),
            landscape_rot=config.landscape_rot,
            connection_via="Connecting...",
            banner_text=f"Chế độ Use — Đang kết nối tới Bridge ({self._active_base_url})...",
            banner_level="info",
        )
        self._latest_frame: Image.Image | None = None
        self._latest_frame_seq: int = 0
        self._bridge_reachable: bool = False
        self._poll_thread: threading.Thread | None = None
        self._stream_thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        with self._lock:
            return self._active_base_url

    @property
    def target_fps(self) -> float:
        with self._lock:
            return self._target_fps

    def set_target_fps(self, fps: float) -> None:
        fps = max(0.0, min(30.0, float(fps)))
        with self._lock:
            self._target_fps = fps
        self.config.use_target_fps = fps
        self.config.save()
        self._log(f"Đổi tốc độ khung hình Use: {'Pause' if fps <= 0 else f'{fps:g} FPS'}")

    def _log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(f"[{stamp}] [Use] {msg}")

    def start_engine(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._closing = False
        self._poll_thread = threading.Thread(target=self._poll_loop, name="use-mode-poll", daemon=True)
        self._stream_thread = threading.Thread(target=self._stream_loop, name="use-mode-stream", daemon=True)
        self._poll_thread.start()
        self._stream_thread.start()
        self._log(f"Khởi động chế độ Use (Direct: {self.config.remote_bridge_url} | SSH: {self.config.ssh_tunnel_host})")

    def shutdown(self) -> None:
        self._closing = True
        self._tunnel.stop()

    def get_mirror_hwnd(self) -> int | None:
        return None  # Use mode renders frames on interactive Canvas

    def set_embedded_mode(self, _embedded: bool) -> None:
        pass

    def get_latest_frame(self) -> tuple[int, Image.Image | None]:
        with self._lock:
            return self._latest_frame_seq, self._latest_frame

    def get_status(self) -> EngineStatus:
        with self._lock:
            snap = EngineStatus(
                **{k: getattr(self._status, k) for k in EngineStatus.__dataclass_fields__ if k not in ("logs", "hid_reports")}
            )
            snap.hid_reports = dict(self._status.hid_reports)
            snap.logs = list(self._logs)
            return snap

    def _probe_bridge(self) -> tuple[dict | None, str, str]:
        """Try Direct Tailscale first, then existing local tunnel, then auto-managed SSH tunnel."""
        direct_url = (self.config.remote_bridge_url or "").strip().rstrip("/")
        local_url = f"http://127.0.0.1:{self.config.tunnel_local_port}"

        # 1. If we already had a working URL, probe it first for lowest latency
        cur = self.base_url
        if cur:
            res = _http_json("GET", f"{cur}/status", timeout=2.0)
            if res.get("ok"):
                via = "SSH Tunnel" if cur == local_url and direct_url != local_url else "Direct Tailscale"
                return res, cur, via

        # 2. Try Direct Tailscale URL
        if direct_url and direct_url != cur:
            res = _http_json("GET", f"{direct_url}/status", timeout=1.8)
            if res.get("ok"):
                return res, direct_url, "Direct Tailscale"

        # 3. Try existing local SSH tunnel (e.g. opened by Mo_iPad_Tunnel.bat or previous run)
        if local_url != cur and self._tunnel.is_up():
            res = _http_json("GET", f"{local_url}/status", timeout=1.8)
            if res.get("ok"):
                return res, local_url, "SSH Tunnel"

        # 4. Auto-start SSH tunnel if configured (rate-limited every 6s)
        now = time.monotonic()
        if self.config.ssh_tunnel_host and (now - self._last_tunnel_try) >= 6.0:
            self._last_tunnel_try = now
            if self._tunnel.ensure_tunnel():
                res = _http_json("GET", f"{local_url}/status", timeout=2.5)
                if res.get("ok"):
                    self._log(f"Đã tự nối SSH Tunnel qua '{self.config.ssh_tunnel_host}' -> {local_url}")
                    return res, local_url, "SSH Tunnel"

        err_hint = self._tunnel.last_error or "Không kết nối được Bridge"
        return {"ok": False, "error": err_hint}, direct_url or local_url, "Offline"

    def _poll_loop(self) -> None:
        tick = 0
        while not self._closing:
            res, chosen_url, via = self._probe_bridge()
            if res and res.get("ok"):
                with self._lock:
                    self._active_base_url = chosen_url
                self._bridge_reachable = True
                if tick % 4 == 0:
                    logs_res = _http_json("GET", f"{chosen_url}/logs", timeout=2.5)
                    remote_logs = logs_res.get("app_logs") if logs_res.get("ok") else None
                else:
                    remote_logs = None

                with self._lock:
                    st = self._status
                    st.connection_via = via
                    st.mode = str(res.get("mode", "charging"))
                    st.hid_subscribed = int(res.get("hid_subscribed", 0))
                    st.hid_reports = dict(res.get("hid_reports", {"1": 0, "2": 0, "3": 0, "4": 0}))
                    st.device_profile = str(res.get("device_profile", "iphone"))
                    st.input_mode_active = str(res.get("input_mode_active", "abs_mouse"))
                    st.uxplay_up = bool(res.get("uxplay_up", False))
                    st.uxplay_pid = res.get("uxplay_pid")
                    st.airplay_window = bool(res.get("airplay_window", False))
                    st.airplay_decoder_active = str(res.get("airplay_decoder", "d3d11"))
                    st.airplay_restarts = int(res.get("airplay_restarts", 0))
                    st.stream_healthy = bool(res.get("stream_healthy", st.airplay_window))
                    st.stream_state = str(res.get("stream_state", "healthy" if st.airplay_window else "idle"))
                    st.last_frame_age_sec = res.get("last_frame_age_sec")
                    st.last_feedback_age_sec = res.get("last_feedback_age_sec")
                    st.last_visual_change_age_sec = res.get("last_visual_change_age_sec")
                    st.same_frame_streak = int(res.get("same_frame_streak", 0))
                    st.freeze_count = int(res.get("freeze_count", 0))
                    st.ipad_model = str(res.get("ipad_model", ""))
                    st.video_size = str(res.get("video_size", ""))
                    st.landscape_rot = int(res.get("landscape_rot", 90))
                    st.gestures = int(res.get("gestures", 0))
                    st.bt_adapter_ok = True
                    st.bt_paired = st.hid_subscribed > 0
                    dev_name = str(res.get("device_name", self.config.ipad_name or "iPhone"))
                    if dev_name:
                        self.config.ipad_name = dev_name
                    if st.airplay_window and st.hid_subscribed > 0:
                        st.banner_text = (
                            f"ĐÃ KẾT NỐI ({dev_name} • {st.input_mode_active} • {via})! "
                            "Click/kéo/cuộn trực tiếp trên màn hình."
                        )
                        st.banner_level = "ok"
                    elif st.mode == "remote":
                        st.banner_text = f"Bridge đã sẵn sàng ({via}), chờ AirPlay '{self.config.airplay_name}'. Bấm Auto Mirror hoặc phản chiếu."
                        st.banner_level = "warn"
                    else:
                        st.banner_text = f"Bridge đang ở Chế độ Chỉ Sạc ({via}). Bấm 'Remote' để bật điều khiển."
                        st.banner_level = "info"
                    if remote_logs:
                        # Keep recent remote logs plus recent local [Use] entries
                        local_only = [ln for ln in self._logs if "[Use]" in ln][-25:]
                        self._logs.clear()
                        for line in remote_logs[-95:]:
                            self._logs.append(line)
                        for line in local_only:
                            if line not in self._logs:
                                self._logs.append(line)
            else:
                self._bridge_reachable = False
                err = (res or {}).get("error", "Không kết nối được Bridge")
                with self._lock:
                    self._status.connection_via = "Offline"
                    self._status.airplay_window = False
                    self._status.uxplay_up = False
                    self._status.hid_subscribed = 0
                    self._status.stream_fps = 0.0
                    self._status.banner_text = f"Mất kết nối Bridge ({self.config.remote_bridge_url}): {err}"
                    self._status.banner_level = "error"
            tick += 1
            time.sleep(0.9)

    def _ingest_jpeg_frame(self, raw: bytes, latency_ms: int) -> None:
        try:
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            now = time.monotonic()
            with self._lock:
                self._latest_frame = img
                self._latest_frame_seq += 1
                self._frame_times.append(now)
                while self._frame_times and (now - self._frame_times[0]) > 3.0:
                    self._frame_times.popleft()
                self._status.stream_fps = round(len(self._frame_times) / 3.0, 1)
                self._status.stream_latency_ms = max(1, int(latency_ms))
        except Exception:
            pass

    def _stream_loop(self) -> None:
        while not self._closing:
            with self._lock:
                can_pull = self._bridge_reachable and self._status.airplay_window
                fps = self._target_fps
                url = self._active_base_url
            if not can_pull or fps <= 0:
                time.sleep(0.25)
                continue

            # 1. Primary: Persistent single-socket MJPEG stream (12-25 FPS smooth, 0 TCP handshakes)
            mjpeg_ok = False
            t_prev = time.monotonic()
            try:
                stream_url = f"{url}/stream.mjpeg?fps={fps:g}&q=74"
                for jpg in iter_mjpeg_frames(stream_url, timeout=4.5):
                    mjpeg_ok = True
                    now = time.monotonic()
                    self._ingest_jpeg_frame(jpg, int(round((now - t_prev) * 1000)))
                    t_prev = now
                    with self._lock:
                        still_ok = (
                            not self._closing
                            and self._bridge_reachable
                            and self._status.airplay_window
                            and self._target_fps == fps
                            and self._active_base_url == url
                        )
                    if not still_ok:
                        break
            except Exception:
                pass
            if mjpeg_ok:
                continue

            # 2. Fallback: HTTP/1.1 Keep-Alive frame fetch (for older Bridge versions)
            t0 = time.monotonic()
            raw = _http_bytes(f"{url}/screenshot?fmt=jpg&q=78&nosave=1", timeout=2.5)
            elapsed = time.monotonic() - t0
            if raw:
                self._ingest_jpeg_frame(raw, int(round(elapsed * 1000)))
                min_gap = 0.02 if fps >= 15 else max(0.03, (1.0 / fps) - elapsed)
                time.sleep(min_gap)
            else:
                time.sleep(0.25)

    def _fire(self, method: str, path: str, body: dict | None = None, timeout: float = 12.0, label: str = "") -> None:
        def run() -> None:
            t0 = time.monotonic()
            res = _http_json(method, f"{self.base_url}{path}", body=body, timeout=timeout)
            ms = int(round((time.monotonic() - t0) * 1000))
            msg = res.get("message") or res.get("error") or ("OK" if res.get("ok") else str(res))
            tag = label or f"{method} {path}"
            self._log(f"{tag} -> {msg} ({ms}ms)")

        threading.Thread(target=run, daemon=True).start()

    # Unified action methods matching RemoteEngine
    def start_remote(self, auto_pair_if_needed: bool = True) -> None:
        self._fire("POST", "/mode", {"mode": "remote"}, label="Mode -> Remote")

    def switch_to_charging(self, reason: str = "") -> None:
        self._fire("POST", "/mode", {"mode": "charging"}, label="Mode -> Charging")

    def pair_ipad(self, force_unpair: bool = False) -> None:
        self._log("Ghép đôi Bluetooth cần thực hiện trực tiếp trên máy Bridge cạnh thiết bị.")

    def restart_airplay(self, reason: str = "Use reset AirPlay", decoder: str | None = None) -> None:
        body: dict[str, object] = {"reason": reason}
        if decoder:
            body["decoder"] = decoder
        self._fire("POST", "/restart_airplay", body, label="Reset AirPlay")

    def cycle_rotation(self) -> int:
        self._fire("POST", "/rotate", {}, label="Rotate 90°")
        return self.config.landscape_rot

    def send_home(self) -> None:
        self._fire("POST", "/home", {}, label="Home")

    def trigger_auto_mirror(self) -> None:
        self._fire("POST", "/auto_mirror", {}, timeout=30.0, label="Auto Mirror")

    def wake_screen(self) -> None:
        self._fire("POST", "/wake", {}, label="Wake")

    def reconnect_tunnel(self) -> None:
        def run() -> None:
            self._log(f"Đang nối lại kết nối Bridge ({self.config.remote_bridge_url} / SSH '{self.config.ssh_tunnel_host}')...")
            self._tunnel.update_target(self.config.ssh_tunnel_host, self.config.tunnel_local_port)
            ok = self._tunnel.reconnect_now()
            if ok:
                self._log(f"SSH Tunnel UP trên 127.0.0.1:{self.config.tunnel_local_port}")
            else:
                self._log(f"Re-tunnel: {self._tunnel.last_error or 'dùng Direct Tailscale nếu mở'}")

        threading.Thread(target=run, daemon=True).start()

    def save_snapshot(self) -> tuple[bool, str]:
        raw = _http_bytes(f"{self.base_url}/screenshot?fmt=png&nosave=1", timeout=10.0)
        if not raw:
            return False, "Không chụp được ảnh từ Bridge (chưa có màn hình AirPlay)."
        captures_dir = BASE_DIR / "captures"
        captures_dir.mkdir(parents=True, exist_ok=True)
        fname = f"apple_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        out = captures_dir / fname
        out.write_bytes(raw)
        self._log(f"Đã lưu ảnh màn hình: {out}")
        return True, fname

    def focus_mirror_window(self) -> bool:
        return True

    def scan_bluetooth_devices(self, callback) -> None:
        callback([])

    def apply_settings(self, restart_if_remote: bool = True) -> None:
        self.config.save()
        self._tunnel.update_target(self.config.ssh_tunnel_host, self.config.tunnel_local_port)
        self._fire(
            "POST",
            "/input_mode",
            {
                "input_mode": self.config.input_mode,
                "device_profile": self.config.device_profile,
            },
            label="Apply Input Mode",
        )

    def select_device(self, target: str) -> tuple[bool, dict]:
        chosen = self.config.select_device(target)
        self._fire("POST", "/device", {"device": target}, label=f"Device -> {target}")
        if chosen:
            return True, chosen
        return True, {"device": target}

    def switch_target_node(self, bridge_url: str, ssh_host: str = "", tunnel_port: int = 18765, name: str = "") -> None:
        """Hot-switch this Use engine to control another Bridge node in the Mesh without restarting the app."""
        clean_url = (bridge_url or "").strip().rstrip("/")
        self.config.remote_bridge_url = clean_url
        self.config.ssh_tunnel_host = (ssh_host or "").strip()
        self.config.tunnel_local_port = int(tunnel_port or 18765)
        if name:
            self.config.ipad_name = name
        self.config.save()
        self._tunnel.update_target(self.config.ssh_tunnel_host, self.config.tunnel_local_port)
        with self._lock:
            self._active_base_url = clean_url
            self._latest_frame = None
            self._latest_frame_seq += 1
            self._status.airplay_window = False
            self._status.connection_via = "Switching..."
            self._status.banner_text = f"Đang chuyển sang node {name or clean_url}..."
            self._status.banner_level = "info"
        self._log(f"Chuyển đích điều khiển Use -> {name or clean_url} ({clean_url})")

    def upload_media_files(self, paths: list[Path], clear: bool = False, usb_push: bool = False) -> tuple[bool, dict]:
        uploaded = []
        last_manifest = None
        for idx, p in enumerate(paths):
            raw = p.read_bytes()
            q = "?clear=1" if (clear and idx == 0) else ""
            req = urllib.request.Request(
                f"{self.base_url}/media/upload{q}",
                data=raw,
                headers={"Content-Type": "application/octet-stream", "X-Filename": p.name},
                method="POST",
            )
            try:
                with _OPENER.open(req, timeout=60.0) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    if not res.get("ok"):
                        return False, res
                    uploaded.append(res.get("filename", p.name))
                    last_manifest = res.get("manifest")
            except Exception as exc:
                return False, {"ok": False, "error": str(exc)}
        usb_res = None
        if usb_push:
            usb_res = _http_json("POST", f"{self.base_url}/media/usb_push", {"files": uploaded}, timeout=60.0)
        self._log(f"Đã đẩy {len(uploaded)} file lên Media Inbox của {self.base_url}")
        return True, {"ok": True, "uploaded": uploaded, "manifest": last_manifest, "usb": usb_res}

    # Remote pointer actions called by interactive Canvas in Use mode
    def remote_tap(self, u: float, v: float, hold_ms: int = 85, count: int = 1) -> None:
        lbl = f"{'DoubleTap' if count == 2 else 'Tap'} ({u:.2f},{v:.2f})"
        self._fire("POST", "/tap", {"x": round(u, 4), "y": round(v, 4), "hold_ms": hold_ms, "count": count}, label=lbl)

    def remote_long_press(self, u: float, v: float, hold_ms: int = 700) -> None:
        self._fire(
            "POST",
            "/long_press",
            {"x": round(u, 4), "y": round(v, 4), "hold_ms": hold_ms},
            label=f"LongPress ({u:.2f},{v:.2f})",
        )

    def remote_swipe(
        self,
        u1: float,
        v1: float,
        u2: float,
        v2: float,
        ms: int = 300,
        *,
        settle: bool = False,
        settle_timeout: float = 2.5,
    ) -> None:
        body: dict = {"x1": round(u1, 4), "y1": round(v1, 4), "x2": round(u2, 4), "y2": round(v2, 4), "ms": ms}
        if settle:
            body["settle"] = True
            body["settle_timeout"] = settle_timeout
        self._fire(
            "POST",
            "/swipe",
            body,
            timeout=max(12.0, settle_timeout + 6.0),
            label=f"Swipe ({u1:.2f},{v1:.2f}->{u2:.2f},{v2:.2f})",
        )

    def remote_pinch(self, cx: float, cy: float, r1: float, r2: float, ms: int = 320) -> None:
        self._fire(
            "POST",
            "/pinch",
            {"cx": round(cx, 4), "cy": round(cy, 4), "r1": round(r1, 4), "r2": round(r2, 4), "ms": ms},
            label="Pinch Zoom",
        )

    # v3 synchronous Bridge RPC helpers (OCR, Settle, Smart Tap/Toggle/Scroll, Clipboard, HID Keyboard, Batch)

    def remote_ocr(self, fresh: bool = True, timeout: float = 15.0) -> dict:
        q = "1" if fresh else "0"
        return _http_json("GET", f"{self.base_url}/ocr?fresh={q}", timeout=timeout)

    def remote_wait_settled(
        self,
        *,
        timeout: float = 3.5,
        stable_ms: int = 420,
        poll_ms: int = 110,
        max_diff: float = 0.004,
    ) -> dict:
        return _http_json(
            "POST",
            f"{self.base_url}/wait_settled",
            {"timeout": timeout, "stable_ms": stable_ms, "poll_ms": poll_ms, "max_diff": max_diff},
            timeout=max(10.0, timeout + 5.0),
        )

    def remote_tap_text(self, text: str, **kwargs) -> dict:
        body = {"text": text, **kwargs}
        t = float(kwargs.get("timeout", 5.0))
        return _http_json("POST", f"{self.base_url}/tap_text", body, timeout=max(12.0, t + 6.0))

    def remote_tap_toggle(self, label: str, target_state: str | None = None, **kwargs) -> dict:
        body = {"label": label, "target_state": target_state, **kwargs}
        t = float(kwargs.get("timeout", 5.0))
        return _http_json("POST", f"{self.base_url}/tap_toggle", body, timeout=max(15.0, t + 8.0))

    def remote_wait_for_text(self, text: str, **kwargs) -> dict:
        body = {"text": text, **kwargs}
        t = float(kwargs.get("timeout", 10.0))
        return _http_json("POST", f"{self.base_url}/wait_for_text", body, timeout=max(15.0, t + 6.0))

    def remote_scroll_to_text(self, text: str, **kwargs) -> dict:
        body = {"text": text, **kwargs}
        swipes = int(kwargs.get("max_swipes", 8))
        return _http_json("POST", f"{self.base_url}/scroll_to_text", body, timeout=max(25.0, swipes * 4.5 + 8.0))

    def remote_clipboard_set(self, text: str, timeout: float = 8.0) -> dict:
        return _http_json("POST", f"{self.base_url}/clipboard", {"text": text}, timeout=timeout)

    def remote_clipboard_get(self, timeout: float = 8.0) -> dict:
        return _http_json("GET", f"{self.base_url}/clipboard?json=1", timeout=timeout)

    def remote_hid_type(self, text: str, delay_ms: int = 25, press_enter: bool = False) -> dict:
        est = max(12.0, len(text) * max(25, delay_ms) * 2.5 / 1000.0 + 6.0)
        return _http_json(
            "POST",
            f"{self.base_url}/hid_type",
            {"text": text, "delay_ms": delay_ms, "press_enter": press_enter},
            timeout=est,
        )

    def remote_hid_hotkey(self, modifiers, key: str = "", hold_ms: int = 45) -> dict:
        return _http_json(
            "POST",
            f"{self.base_url}/hid_hotkey",
            {"modifiers": modifiers, "key": key, "hold_ms": hold_ms},
            timeout=10.0,
        )

    def remote_batch(self, steps: list, timeout: float = 60.0) -> dict:
        return _http_json("POST", f"{self.base_url}/batch", {"steps": steps}, timeout=timeout)
