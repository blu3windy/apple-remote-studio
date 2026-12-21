"""Cross-platform macOS Remote Engine (drop-in API-compatible with Windows RemoteEngine).

Supports 3 clean, high-trust control modes on macOS (zero WebDriverAgent / zero Xcode):
  1. 'mirroring'     (Default, free): Apple native iPhone Mirroring (macOS 15+) +
                     Humanized pointer curves/jitter + Apple Vision OCR + native clipboard paste.
  2. 'esp32_hid'     (Multi-device US farms): UxPlay / USB mirror + ~$5 ESP32-S3 USB-BLE HID dongle
                     (100% hardware BLE HID stealth, unlimited Apple IDs, no shared Apple ID).
  3. 'remote_client' (Zero local setup): Controls remote Windows/Mac Bridge nodes via Tailscale/LAN.
"""

from __future__ import annotations

import asyncio
import copy
import json
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from PIL import Image

import ocr_engine
import post_pack
import safety_guards
from ai_server import LocalAiServer
from config import APP_VERSION, AppConfig, DATA_DIR, DEVICE_PROFILES
from esp32_hid import Esp32HidBridge, list_esp32_ports
from macos_mirroring import (
    MacMirroringDriver,
    check_macos_permissions,
    open_macos_permission_pane,
)
from models import EngineStatus, detect_tailscale_ipv4

VALID_MACOS_MODES = ("mirroring", "esp32_hid", "remote_client")


def extract_macos_apple_usb_serials(profiler_json: str | dict | list | None = None) -> list[str]:
    """Extract unique connected Apple iPhone/iPad USB serial numbers from macOS system_profiler JSON."""
    data: Any = profiler_json
    if data is None:
        if sys.platform != "darwin":
            return []
        try:
            proc = subprocess.run(
                ["system_profiler", "SPUSBDataType", "-json"],
                capture_output=True,
                text=True,
                timeout=4.0,
            )
            if proc.returncode != 0:
                return []
            data = json.loads(proc.stdout or "{}")
        except Exception:
            return []
    elif isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []

    serials: list[str] = []
    seen: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        vid = str(node.get("vendor_id") or "").lower()
        name = str(node.get("_name") or "").lower()
        serial = str(node.get("serial_num") or "").strip().upper()
        if ("0x05ac" in vid or "apple" in vid) and any(k in name for k in ("iphone", "ipad", "ipod")):
            if serial and len(serial) >= 8 and serial not in seen:
                seen.add(serial)
                serials.append(serial)
        for child in node.get("_items") or []:
            _walk(child)
        for v in node.values():
            if isinstance(v, (list, dict)):
                _walk(v)

    _walk(data)
    return serials


class MacRemoteEngine:
    """Thread-safe macOS controller exposing the exact HTTP & GUI contract of RemoteEngine."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._logs: deque[str] = deque(maxlen=250)
        self._ocr = ocr_engine.OcrEngine()
        self._last_ocr: dict[str, Any] | None = None
        self._last_frame: Image.Image | None = None
        self._last_frame_ts: float = 0.0
        self._clipboard_text: str = ""
        self._gestures: int = 0
        self._running: bool = False
        self._ux = None
        self._ux_decoder_active: str = "macos_native"
        self._cached_usb_serials: list[str] = []
        self._cached_usb_ts: float = 0.0
        self._mirror_setup_dialog: bool = False

        mode_cfg = (getattr(config, "macos_control_mode", "mirroring") or "mirroring").strip().lower()
        if mode_cfg not in VALID_MACOS_MODES:
            mode_cfg = "mirroring"
        self.config.macos_control_mode = mode_cfg

        self._mirror = MacMirroringDriver(humanize=bool(getattr(config, "humanize_input", True)))
        self._esp32 = Esp32HidBridge(port=getattr(config, "esp32_serial_port", "auto"))

        self._status = EngineStatus(
            mode="charging",
            pc_name=socket.gethostname(),
            tailscale_ip=detect_tailscale_ipv4() or "",
            device_profile=config.device_profile or "iphone",
            input_mode_active=f"macos_{mode_cfg}",
            airplay_decoder_active="macos_native",
            banner_text="macOS Apple Remote sẵn sàng — chọn iPhone Mirroring (0đ) hoặc USB ESP32-S3.",
            banner_level="info",
        )
        self._ai_server: LocalAiServer | None = None

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._lock:
            self._logs.append(line)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start_engine(self) -> None:
        self._running = True
        if self.config.ai_control_enabled:
            self._ai_server = LocalAiServer(
                self,  # type: ignore[arg-type]
                port=self.config.ai_port,
                allow_tailscale=self.config.allow_tailscale_api,
            )
            if self._ai_server.start():
                hosts = ", ".join(f"{h}:{self.config.ai_port}" for h in self._ai_server.bound_hosts)
                self._log(f"macOS Studio API sẵn sàng tại {hosts}.")
        if self.config.auto_connect_on_launch:
            self.start_remote()

    def shutdown(self) -> None:
        self._running = False
        self._esp32.close()
        if self._ai_server is not None:
            try:
                self._ai_server.stop()
            except Exception:
                pass
            self._ai_server = None
        try:
            self._ocr.close()
        except Exception:
            pass

    def start_remote(self, auto_pair_if_needed: bool = False) -> None:
        self._status.mode = "remote"
        c_mode = self.config.macos_control_mode
        self._status.input_mode_active = f"macos_{c_mode}"
        if c_mode == "mirroring":
            self._mirror.humanize = bool(getattr(self.config, "humanize_input", True))
            win = self._mirror.find_window()
            if win:
                self._status.airplay_window = True
                self._status.uxplay_up = True
                self._status.stream_healthy = True
                self._status.stream_state = "healthy"
                self._status.hid_subscribed = 1
                self._status.banner_text = "Đang kết nối Apple iPhone Mirroring (Humanized Input ON)."
                self._status.banner_level = "ok"
                self._log(self._status.banner_text)
            else:
                self._status.airplay_window = False
                self._status.uxplay_up = False
                self._status.stream_healthy = False
                self._status.stream_state = "idle"
                self._status.hid_subscribed = 0
                self._status.banner_text = "Hãy mở app 'iPhone Mirroring' trên macOS (hoặc bấm Reset để tự mở)."
                self._status.banner_level = "warn"
                self._log(self._status.banner_text)
        elif c_mode == "esp32_hid":
            ok, msg = self._esp32.connect()
            self._status.hid_subscribed = 1 if ok else 0
            self._status.banner_text = msg
            self._status.banner_level = "ok" if ok else "warn"
            self._log(msg)
        else:
            self._status.stream_state = "remote_client"
            self._status.banner_text = f"Chế độ điều khiển từ xa ({self.config.remote_bridge_url})."
            self._status.banner_level = "info"
            self._log(self._status.banner_text)

    def switch_to_charging(self, reason: str = "") -> None:
        self._status.mode = "charging"
        self._status.stream_healthy = False
        self._status.stream_state = "idle"
        self._status.airplay_window = False
        self._status.banner_text = reason or "Đã chuyển sang chế độ nghỉ sạc / tạm dừng điều khiển."
        self._status.banner_level = "info"
        self._esp32.close()
        self._log(self._status.banner_text)

    def set_macos_control_mode(
        self,
        mode: str,
        *,
        esp32_port: str | None = None,
        humanize: bool | None = None,
    ) -> dict[str, Any]:
        m = (mode or "mirroring").strip().lower()
        if m not in VALID_MACOS_MODES:
            return {"ok": False, "error": f"Unsupported macOS mode '{mode}'. Use {VALID_MACOS_MODES}."}
        self.config.macos_control_mode = m
        if esp32_port is not None:
            self.config.esp32_serial_port = esp32_port.strip() or "auto"
            self._esp32.requested_port = self.config.esp32_serial_port
        if humanize is not None:
            self.config.humanize_input = bool(humanize)
            self._mirror.humanize = bool(humanize)
        self.config.save()
        if self._status.mode == "remote":
            self.start_remote()
        return {
            "ok": True,
            "macos_control_mode": self.config.macos_control_mode,
            "esp32_serial_port": self.config.esp32_serial_port,
            "humanize_input": self.config.humanize_input,
        }

    # ------------------------------------------------------------------
    # Status & Diagnostics
    # ------------------------------------------------------------------

    def get_status(self) -> EngineStatus:
        c_mode = self.config.macos_control_mode
        if self._status.mode == "remote" and c_mode == "mirroring":
            win = self._mirror.find_window()
            self._status.airplay_window = bool(win)
            self._status.uxplay_up = bool(win)
            self._status.hid_subscribed = 1 if win else 0
            self._status.stream_healthy = bool(win)
            self._status.stream_state = "healthy" if win else "idle"
            if win:
                c = win["content"]
                self._status.video_size = f"{int(c['w'])}x{int(c['h'])}"
                self._mirror_setup_dialog = bool(win.get("setup_dialog"))
                if self._mirror_setup_dialog:
                    self._status.banner_text = (
                        f"iPhone Mirroring đang ở màn hình thiết lập / xác thực ({self._status.video_size}) — "
                        "hãy hoàn tất kết nối iPhone trên màn hình Mac."
                    )
                    self._status.banner_level = "warn"
                else:
                    self._status.banner_text = f"iPhone Mirroring sẵn sàng ({self._status.video_size}) · Humanized ON"
                    self._status.banner_level = "ok"
            else:
                self._mirror_setup_dialog = False
        elif c_mode == "esp32_hid":
            self._status.hid_subscribed = 1 if self._esp32.is_ready() else 0
        self._status.gestures = self._gestures
        self._status.hid_reports = {
            "1": self._status.hid_subscribed,
            "2": self._status.hid_subscribed,
            "3": self._status.hid_subscribed,
            "4": self._status.hid_subscribed,
        }
        with self._lock:
            self._status.logs = list(self._logs)[-50:]
        return copy.copy(self._status)

    def get_ai_status_dict(self) -> dict[str, Any]:
        st = self.get_status()
        perms = check_macos_permissions()
        media_port = 18766
        api_hosts = list(self._ai_server.bound_hosts) if self._ai_server else ["127.0.0.1"]
        if self._ai_server is not None and self._ai_server.lan_media is not None:
            media_port = (
                getattr(self._ai_server.lan_media, "bound_port", 0)
                or getattr(self._ai_server.media_inbox, "lan_port", 0)
                or 18766
            )
        return {
            "ok": True,
            "version": APP_VERSION,
            "platform": sys.platform,
            "role": "bridge",
            "ai_control_enabled": self.config.ai_control_enabled,
            "api_port": self.config.ai_port,
            "api_hosts": api_hosts,
            "tailscale_ip": st.tailscale_ip,
            "mode": st.mode,
            "macos_control_mode": self.config.macos_control_mode,
            "humanize_input": bool(self.config.humanize_input),
            "macos_permissions": perms,
            "mirroring_setup_dialog": bool(self._mirror_setup_dialog),
            "banner_text": st.banner_text,
            "banner_level": st.banner_level,
            "esp32_port": self._esp32.active_port or self.config.esp32_serial_port,
            "esp32_ready": self._esp32.is_ready(),
            "esp32_ports": list_esp32_ports(),
            "device_name": self.config.ipad_name,
            "device_bt_address": self.config.ipad_bt_address,
            "device_ble_address": self.config.ipad_ble_address,
            "device_usb_serial": self.config.ipad_usb_serial,
            "auto_usb_hotswap": bool(self.config.auto_usb_hotswap),
            "usb_serials": self._get_cached_usb_serials(),
            "ble_isolated": bool(self.config.macos_control_mode in ("mirroring", "esp32_hid")),
            "device_profile": self.config.device_profile,
            "device_coords": DEVICE_PROFILES.get(self.config.device_profile, DEVICE_PROFILES["iphone"]),
            "saved_devices": list(self.config.saved_devices),
            "input_mode_config": self.config.input_mode,
            "input_mode_active": st.input_mode_active,
            "abs_scale_x": self.config.abs_scale_x,
            "abs_scale_y": self.config.abs_scale_y,
            "hid_subscribed": st.hid_subscribed,
            "hid_reports": dict(st.hid_reports),
            "media_port": media_port,
            "uxplay_up": bool(st.uxplay_up),
            "airplay_window": bool(st.airplay_window),
            "stream_healthy": bool(st.stream_healthy),
            "stream_state": st.stream_state,
            "video_size": st.video_size,
            "capture_size": f"{self._last_frame.width}x{self._last_frame.height}" if self._last_frame else st.video_size,
            "capture_method": getattr(self._mirror, "_last_capture_method", ""),
            "ipad_model": st.ipad_model,
            "v4_guards": True,
            "v5_studio": True,
            "v6_macos": True,
            "gestures": self._gestures,
        }

    def get_ai_logs_dict(self, tail: int = 40) -> dict[str, Any]:
        with self._lock:
            logs = list(self._logs)[-max(1, int(tail)) :]
        return {
            "ok": True,
            "platform": sys.platform,
            "macos_control_mode": self.config.macos_control_mode,
            "stream_healthy": self._status.stream_healthy,
            "stream_state": self._status.stream_state,
            "hid_notify_fails": self._esp32.notify_fails,
            "hid_notify_timeouts": 0,
            "app_logs": logs,
            "uxplay_tail": [],
        }

    def _get_cached_usb_serials(self, ttl_sec: float = 8.0) -> list[str]:
        now = time.monotonic()
        if (now - self._cached_usb_ts) >= ttl_sec:
            self._cached_usb_serials = extract_macos_apple_usb_serials()
            self._cached_usb_ts = now
        return list(self._cached_usb_serials)

    def get_bt_diagnostics_sync(self) -> dict[str, Any]:
        serials = extract_macos_apple_usb_serials()
        perms = check_macos_permissions()
        esp_ports = list_esp32_ports()
        conflicts: list[str] = []
        if self.config.macos_control_mode == "mirroring" and sys.platform == "darwin" and not perms.get("ready"):
            conflicts.append(perms.get("hint", "Thiếu quyền macOS Accessibility / Screen Recording"))
        if self.config.macos_control_mode == "esp32_hid" and not esp_ports:
            conflicts.append("Chưa cắm mạch USB ESP32-S3 BLE HID")
        return {
            "ok": True,
            "platform": sys.platform,
            "macos_control_mode": self.config.macos_control_mode,
            "macos_permissions": perms,
            "usb_apple_count": len(serials),
            "usb_serials": serials,
            "hid_subscribed": self.get_status().hid_subscribed,
            "esp32_ports": esp_ports,
            "ble_isolated": True,
            "conflicts": conflicts,
            "has_conflict": bool(conflicts),
        }

    # ------------------------------------------------------------------
    # Capture & OCR
    # ------------------------------------------------------------------

    def capture_ipad_screenshot(self) -> tuple[Image.Image | None, dict[str, Any]]:
        if self.config.macos_control_mode == "mirroring":
            img, meta = self._mirror.capture_image()
            if img is not None:
                self._last_frame = img
                self._last_frame_ts = time.monotonic()
                meta["stream_healthy"] = True
                meta["stream_state"] = "healthy"
            else:
                meta["stream_healthy"] = False
                meta["stream_state"] = "idle"
            return img, meta
        return self._last_frame, {
            "ok": self._last_frame is not None,
            "stream_healthy": self._last_frame is not None,
            "stream_state": "healthy" if self._last_frame is not None else "idle",
        }

    def get_latest_frame(self) -> Image.Image | None:
        img, _ = self.capture_ipad_screenshot()
        return img

    def save_snapshot(self, path: Path | None = None) -> tuple[bool, str]:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return False, str(meta.get("error") or "No frame")
        out = path or (DATA_DIR / f"snapshot_{int(time.time())}.png")
        img.save(out)
        return True, str(out)

    def ai_ocr_sync(self, *, fresh: bool = True, use_cached: bool = False) -> dict[str, Any]:
        if (use_cached or not fresh) and self._last_ocr is not None:
            return dict(self._last_ocr)
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "error": meta.get("error", "No screenshot available")}
        res = self._ocr.recognize(img)
        if res.get("ok"):
            self._last_ocr = res
        return res

    # ------------------------------------------------------------------
    # Input Gestures (Mirroring Humanized + ESP32 HID)
    # ------------------------------------------------------------------

    def ai_tap_sync(self, u: float, v: float, hold_ms: int = 85, count: int = 1) -> tuple[bool, str]:
        self._gestures += 1
        if self.config.macos_control_mode == "esp32_hid":
            ok = True
            for _ in range(max(1, int(count))):
                ok = ok and self._esp32.abs_click(u, v, buttons=1, hold_ms=hold_ms)
            return ok, f"ESP32 tapped ({u:.3f}, {v:.3f})"
        return self._mirror.tap(u, v, hold_ms=hold_ms, count=count)

    def remote_tap(self, u: float, v: float, hold_ms: int = 85, count: int = 1) -> None:
        threading.Thread(target=self.ai_tap_sync, args=(u, v, hold_ms, count), daemon=True).start()

    def remote_long_press(self, u: float, v: float, hold_ms: int = 650) -> None:
        threading.Thread(target=self.ai_tap_sync, args=(u, v, hold_ms, 1), daemon=True).start()

    def remote_swipe(self, u1: float, v1: float, u2: float, v2: float, ms: int = 320) -> None:
        threading.Thread(target=self.ai_swipe_sync, args=(u1, v1, u2, v2, ms), daemon=True).start()

    def remote_pinch(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def ai_safe_tap_sync(
        self,
        u: float,
        v: float,
        *,
        hold_ms: int = 85,
        count: int = 1,
        force: bool = False,
        check_modal: bool = True,
        extra_danger_labels: list[str] | None = None,
        fresh_ocr: bool | None = None,
        fresh: bool = True,
        use_cached_ocr: bool = False,
    ) -> dict[str, Any]:
        want_fresh = (bool(fresh_ocr) if fresh_ocr is not None else bool(fresh)) and (not use_cached_ocr)
        if not force:
            ocr = self.ai_ocr_sync(fresh=want_fresh)
            if ocr.get("ok"):
                if check_modal:
                    modal = safety_guards.detect_system_blocking_modal(ocr)
                    if modal.get("blocked"):
                        return {
                            "ok": False,
                            "blocked": True,
                            "reason": "system_modal",
                            "modal": modal,
                            "blocking_modal": modal,
                        }
                dz = safety_guards.check_danger_tap(ocr, u, v, extra_danger_labels=extra_danger_labels)
                if dz.get("blocked"):
                    return {"ok": False, "blocked": True, "reason": "danger_zone", "danger": dz}
        ok, msg = self.ai_tap_sync(u, v, hold_ms=hold_ms, count=count)
        return {"ok": ok, "blocked": False, "message": msg}

    def ai_swipe_sync(
        self,
        u1: float,
        v1: float,
        u2: float,
        v2: float,
        ms: int = 320,
        duration_ms: int | None = None,
        settle: bool = False,
    ) -> tuple[bool, str]:
        dur = int(duration_ms if duration_ms is not None else ms)
        self._gestures += 1
        if self.config.macos_control_mode == "esp32_hid":
            steps = max(8, int(dur / 18))
            self._esp32.abs_mouse(u1, v1, buttons=0)
            time.sleep(0.02)
            self._esp32.abs_mouse(u1, v1, buttons=1)
            for i in range(1, steps + 1):
                t = i / float(steps)
                self._esp32.abs_mouse(u1 + (u2 - u1) * t, v1 + (v2 - v1) * t, buttons=1)
                time.sleep(max(0.008, (dur / 1000.0) / steps))
            self._esp32.abs_mouse(u2, v2, buttons=0)
            ok, msg = True, f"ESP32 swiped ({u1:.2f},{v1:.2f})->({u2:.2f},{v2:.2f})"
        else:
            ok, msg = self._mirror.swipe(u1, v1, u2, v2, duration_ms=dur)
        if settle and ok:
            time.sleep(0.45)
        return ok, msg

    def ai_scroll_sync(
        self,
        x: float = 0.5,
        y: float = 0.5,
        *,
        wheel: int = -4,
        steps: int = 6,
        delay_ms: int = 35,
        delta: int | None = None,
        u: float | None = None,
        v: float | None = None,
    ) -> tuple[bool, str]:
        eff_u = float(x if u is None else u)
        eff_v = float(y if v is None else v)
        eff_delta = int(wheel if delta is None else delta)
        self._gestures += 1
        if self.config.macos_control_mode == "esp32_hid":
            ok = True
            for _ in range(max(1, int(steps))):
                ok = ok and self._esp32.mouse_move_rel(0, 0, wheel=eff_delta)
                time.sleep(max(0.01, float(delay_ms) / 1000.0))
            return ok, f"ESP32 scrolled {eff_delta} x{steps}"
        return self._mirror.scroll(eff_delta, u=eff_u, v=eff_v, steps=steps)

    def ai_home_sync(self, method: str = "auto") -> tuple[bool, str]:
        self._gestures += 1
        if self.config.macos_control_mode == "esp32_hid":
            ok = self._esp32.abs_click(0.5, 0.5, buttons=2, hold_ms=80)
            return ok, "ESP32 Home (Button 2)"
        return self._mirror.home()

    def ai_button_sync(
        self,
        button: int = 1,
        u: float | None = None,
        v: float | None = None,
        *,
        report: str = "rel",
        hold_ms: int = 85,
    ) -> tuple[bool, str]:
        tu = 0.5 if u is None else float(u)
        tv = 0.5 if v is None else float(v)
        if self.config.macos_control_mode == "esp32_hid":
            ok = self._esp32.abs_click(tu, tv, buttons=int(button), hold_ms=hold_ms)
            return ok, f"ESP32 button mask={button} report={report}"
        if int(button) == 2:
            return self._mirror.home()
        return self._mirror.tap(tu, tv, hold_ms=hold_ms)

    def ai_pinch_sync(self, *_args: Any, **_kwargs: Any) -> tuple[bool, str]:
        return False, "Pinch gesture not supported in macOS Mirroring mode"

    def ai_clipboard_set(self, text: str) -> dict[str, Any]:
        self._clipboard_text = str(text or "")
        if self._ai_server is not None and self._ai_server.media_inbox is not None:
            try:
                self._ai_server.media_inbox.set_clipboard(self._clipboard_text)
            except Exception:
                pass
        if sys.platform == "darwin":
            self._mirror.set_clipboard_native(self._clipboard_text)
        return {"ok": True, "length": len(self._clipboard_text), "text": self._clipboard_text}

    def ai_clipboard_get(self) -> dict[str, Any]:
        if self._ai_server is not None and self._ai_server.media_inbox is not None:
            try:
                clip = self._ai_server.media_inbox.get_clipboard()
                if clip.get("text"):
                    self._clipboard_text = str(clip["text"])
            except Exception:
                pass
        return {"ok": True, "text": self._clipboard_text, "length": len(self._clipboard_text)}

    def ai_hid_type_sync(
        self,
        text: str,
        delay_ms: int = 18,
        press_enter: bool = False,
        method: str = "auto",
    ) -> dict[str, Any]:
        txt = str(text or "")
        if self.config.macos_control_mode == "mirroring":
            m = (method or "auto").strip().lower()
            is_short_ascii = (len(txt) <= 45) and ("\n" not in txt) and all(32 <= ord(c) <= 126 for c in txt)
            if m == "keys" or (m == "auto" and is_short_ascii and txt):
                ok, msg = self._mirror.type_text(txt, delay_ms=delay_ms, press_enter=bool(press_enter))
                return {"ok": ok, "message": msg, "method": "macos_keys", "length": len(txt)}
            ok, msg = self._mirror.paste_text(txt, press_enter=bool(press_enter))
            return {"ok": ok, "message": msg, "method": "macos_clipboard", "length": len(txt)}
        return {"ok": False, "error": "Direct keyboard input requires iPhone Mirroring or ESP32 Keyboard report"}

    def ai_open_app_sync(self, name: str, *, wait_sec: float = 2.0) -> dict[str, Any]:
        if self.config.macos_control_mode != "mirroring":
            return {"ok": False, "error": "Direct open_app is supported in macOS iPhone Mirroring mode"}
        ok, msg = self._mirror.open_app(name)
        if not ok:
            return {"ok": False, "error": msg}
        settled = self.ai_wait_settled_sync(timeout=max(0.8, float(wait_sec)), stable_ms=300, poll_ms=100)
        return {"ok": True, "message": msg, "settled": settled}

    def ai_ensure_awake_sync(self) -> dict[str, Any]:
        """Auto-detect & click Reconnect/Resume if iPhone Mirroring timed out or paused."""
        if self.config.macos_control_mode != "mirroring":
            return {"ok": True, "reconnected": False, "state": self.config.macos_control_mode}
        win = self._mirror.find_window(use_cache=False)
        if not win:
            ok, msg = self._mirror.launch_app()
            return {"ok": ok, "reconnected": ok, "action": "launched_app", "message": msg}
        ocr = self.ai_ocr_sync(fresh=True)
        if not ocr.get("ok"):
            return {"ok": False, "reconnected": False, "error": ocr.get("error", "OCR failed")}
        joined = " ".join(str(ln.get("text") or "").lower() for ln in (ocr.get("lines") or []))
        pause_markers = ("hết thời gian", "kết nối đã tạm dừng", "timed out", "connection paused", "không thể kết nối", "đã kết thúc do việc")
        # Always tap visible Reconnect/Resume button first when present (even after iPhone was previously unlocked)
        for btn in ("Kết nối", "Tiếp tục", "Reconnect", "Resume", "Try Again", "Thử lại"):
            hit = self._pick_match(ocr, btn, exact=True)
            if hit and any(m in joined for m in pause_markers):
                ok_t, msg_t = self.ai_tap_sync(float(hit["cx"]), float(hit["cy"]))
                return {"ok": ok_t, "reconnected": ok_t, "action": f"tapped:{btn}", "message": msg_t}
        if "đang được sử dụng" in joined or "in use" in joined:
            return {"ok": False, "reconnected": False, "state": "iphone_in_use", "error": "iPhone đang sáng màn hình — hãy khóa màn hình iPhone để Mirroring tự nối."}
        if any(m in joined for m in pause_markers):
            return {"ok": False, "reconnected": False, "state": "paused_no_button", "error": "Phát hiện màn hình tạm dừng nhưng không thấy nút Kết nối/Tiếp tục"}
        return {"ok": True, "reconnected": False, "state": "awake"}

    def ai_hid_hotkey_sync(
        self,
        modifiers: list[str] | str,
        key: str = "",
        hold_ms: int = 45,
    ) -> dict[str, Any]:
        tokens: list[str] = []
        if isinstance(modifiers, list):
            tokens.extend(str(k).strip().lower() for k in modifiers if str(k).strip())
        elif isinstance(modifiers, str):
            tokens.extend(t.strip().lower() for t in modifiers.replace(",", "+").split("+") if t.strip())
        if key:
            tokens.append(str(key).strip().lower())

        has_cmd = any(t in ("cmd", "command", "gui", "super", "meta") for t in tokens)
        non_mod = [t for t in tokens if t not in ("cmd", "command", "gui", "super", "meta", "ctrl", "control", "alt", "option", "shift")]
        target = non_mod[-1] if non_mod else ""

        mac_keys = {
            "a": 0, "c": 8, "v": 9, "x": 7, "z": 6,
            "1": 18, "2": 19, "3": 20, "h": 4,
            "enter": 36, "return": 36, "backspace": 51, "delete": 51, "esc": 53, "escape": 53, "tab": 48, "space": 49,
        }
        if target in mac_keys:
            kc = mac_keys[target]
            if has_cmd:
                ok, msg = self._mirror._send_cmd_key(kc, hold_ms=hold_ms)
            else:
                ok, msg = self._mirror._send_key(kc, flags=0, hold_ms=hold_ms)
            return {"ok": ok, "message": msg, "tokens": tokens}
        return {"ok": False, "error": f"Hotkey {tokens} not mapped on macOS"}

    # ------------------------------------------------------------------
    # High-level OCR / Guard / Batch helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _pick_match(
        ocr: dict[str, Any],
        query: str,
        *,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
        index: int = 0,
    ) -> dict[str, Any] | None:
        matches = ocr_engine.find_text_matches(
            ocr,
            query,
            exact=exact,
            case_sensitive=case_sensitive,
            region=region,
        )
        if not matches:
            return None
        idx = max(0, min(len(matches) - 1, int(index)))
        return matches[idx]

    def ai_tap_text_sync(
        self,
        query: str,
        *,
        index: int = 0,
        exact: bool = False,
        case_sensitive: bool = False,
        timeout: float = 5.0,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        region: list[float] | None = None,
        settle: bool = True,
        hold_ms: int = 85,
        count: int = 1,
        occurrence: int | None = None,
        dx: float | None = None,
        dy: float | None = None,
        fresh: bool = True,
        use_cached: bool = False,
    ) -> dict[str, Any]:
        eff_idx = int(index if occurrence is None else occurrence)
        eff_dx = float(offset_x if dx is None else dx)
        eff_dy = float(offset_y if dy is None else dy)
        deadline = time.monotonic() + max(0.2, float(timeout))
        hit = None
        last_err = "OCR failed"
        while True:
            ocr = self.ai_ocr_sync(fresh=fresh and not use_cached)
            if ocr.get("ok"):
                hit = self._pick_match(
                    ocr,
                    query,
                    exact=exact,
                    case_sensitive=case_sensitive,
                    region=region,
                    index=eff_idx,
                )
                if hit:
                    break
                last_err = f"Text '{query}' not found"
            else:
                last_err = str(ocr.get("error") or "OCR failed")
            if time.monotonic() >= deadline:
                return {"ok": False, "error": last_err}
            time.sleep(0.35)
        tx = max(0.0, min(1.0, float(hit["cx"]) + eff_dx))
        ty = max(0.0, min(1.0, float(hit["cy"]) + eff_dy))
        ok, msg = self.ai_tap_sync(tx, ty, hold_ms=hold_ms, count=count)
        if settle and ok:
            time.sleep(0.25)
        return {"ok": ok, "message": msg, "match": hit, "tapped": [tx, ty]}

    def ai_tap_toggle_sync(
        self,
        label: str,
        *,
        target_state: str | None = None,
        toggle_x: float | None = None,
        timeout: float = 5.0,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
        desired: str | None = None,
        retries: int = 2,
    ) -> dict[str, Any]:
        want = str(target_state if target_state is not None else (desired or "toggle")).lower().strip()
        deadline = time.monotonic() + max(0.3, float(timeout))
        img = None
        hit = None
        last_err = f"Toggle label '{label}' not found"
        while True:
            img, meta = self.capture_ipad_screenshot()
            if img is None:
                last_err = str(meta.get("error") or "No screenshot")
            else:
                ocr = self._ocr.recognize(img)
                if ocr.get("ok"):
                    hit = self._pick_match(
                        ocr,
                        label,
                        exact=exact,
                        case_sensitive=case_sensitive,
                        region=region,
                    )
                    if hit:
                        break
                    last_err = f"Toggle label '{label}' not found"
                else:
                    last_err = str(ocr.get("error") or "OCR failed")
            if time.monotonic() >= deadline:
                return {"ok": False, "error": last_err}
            time.sleep(0.35)
        assert img is not None and hit is not None
        state_info = ocr_engine.detect_toggle_state(img, hit, toggle_x=toggle_x)
        cur = state_info.get("state", "unknown")
        if want in ("on", "off") and cur == want:
            return {"ok": True, "changed": False, "state": cur, "match": hit}
        tx = float(toggle_x if toggle_x is not None else state_info.get("tap_x", state_info.get("cx", 0.85)))
        ty = float(state_info.get("tap_y", state_info.get("cy", hit["cy"])))
        self.ai_tap_sync(tx, ty)
        return {"ok": True, "changed": True, "before": cur, "tapped": [tx, ty], "match": hit}

    def ai_wait_for_text_sync(
        self,
        query: str,
        *,
        timeout: float = 10.0,
        interval: float = 0.45,
        gone: bool = False,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.3, float(timeout))
        while True:
            ocr = self.ai_ocr_sync(fresh=True)
            if ocr.get("ok"):
                hit = self._pick_match(
                    ocr,
                    query,
                    exact=exact,
                    case_sensitive=case_sensitive,
                    region=region,
                )
                if gone and not hit:
                    return {"ok": True, "found": False, "gone": True}
                if (not gone) and hit:
                    return {"ok": True, "found": True, "match": hit}
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.15, float(interval)))
        return {
            "ok": False,
            "found": bool(gone),
            "error": f"Timeout waiting for '{query}' ({'gone' if gone else 'appear'})",
        }

    def ai_scroll_to_text_sync(
        self,
        query: str,
        *,
        direction: str = "down",
        max_swipes: int = 8,
        swipe_distance: float = 0.28,
        x: float = 0.5,
        y_start: float | None = None,
        y_end: float | None = None,
        tap: bool = False,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
        settle_timeout: float = 2.5,
        ms: int = 340,
    ) -> dict[str, Any]:
        dist = max(0.10, min(0.65, float(swipe_distance)))
        for attempt in range(max(1, int(max_swipes)) + 1):
            ocr = self.ai_ocr_sync(fresh=True)
            if ocr.get("ok"):
                hit = self._pick_match(
                    ocr,
                    query,
                    exact=exact,
                    case_sensitive=case_sensitive,
                    region=region,
                )
                if hit:
                    if tap:
                        self.ai_tap_sync(float(hit["cx"]), float(hit["cy"]))
                    return {"ok": True, "found": True, "swipes": attempt, "tapped": bool(tap), "match": hit}
            if attempt < max_swipes:
                d = (direction or "down").lower()
                if d == "up":
                    sy = 0.30 if y_start is None else float(y_start)
                    ey = min(0.88, sy + dist) if y_end is None else float(y_end)
                    self.ai_swipe_sync(x, sy, x, ey, ms=ms, settle=True)
                elif d == "left":
                    self.ai_swipe_sync(0.80, 0.50, max(0.12, 0.80 - dist), 0.50, ms=ms, settle=True)
                elif d == "right":
                    self.ai_swipe_sync(0.20, 0.50, min(0.88, 0.20 + dist), 0.50, ms=ms, settle=True)
                else:
                    sy = 0.72 if y_start is None else float(y_start)
                    ey = max(0.15, sy - dist) if y_end is None else float(y_end)
                    self.ai_swipe_sync(x, sy, x, ey, ms=ms, settle=True)
                self.ai_wait_settled_sync(timeout=settle_timeout, stable_ms=300)
        return {"ok": False, "found": False, "error": f"'{query}' not found after {max_swipes} swipes"}

    def ai_wait_settled_sync(
        self,
        timeout: float = 3.5,
        stable_ms: int = 420,
        poll_ms: int = 110,
        max_diff: float = 0.004,
    ) -> dict[str, Any]:
        """Real pixel-diff anti-inertia settle loop (identical semantics to Windows RemoteEngine)."""
        t0 = time.monotonic()
        max_t = max(0.15, float(timeout))
        need_stable = max(0.08, float(stable_ms) / 1000.0)
        poll_s = max(0.05, float(poll_ms) / 1000.0)
        thresh = max(0.0005, float(max_diff))

        prev_img, _ = self.capture_ipad_screenshot()
        if prev_img is None:
            time.sleep(min(max_t, need_stable))
            return {"ok": True, "settled": True, "samples": 0, "elapsed_ms": int((time.monotonic() - t0) * 1000), "fallback": True}

        stable_since: float | None = None
        last_diff = 1.0
        samples = 1
        while (time.monotonic() - t0) < max_t:
            time.sleep(poll_s)
            cur_img, _ = self.capture_ipad_screenshot()
            if cur_img is None:
                continue
            samples += 1
            last_diff = ocr_engine.compute_frame_diff(prev_img, cur_img)
            prev_img = cur_img
            now = time.monotonic()
            if last_diff <= thresh:
                if stable_since is None:
                    stable_since = now - poll_s
                if (now - stable_since) >= need_stable:
                    return {
                        "ok": True,
                        "settled": True,
                        "samples": samples,
                        "last_diff": round(last_diff, 5),
                        "elapsed_ms": int(round((now - t0) * 1000)),
                    }
            else:
                stable_since = None

        return {
            "ok": True,
            "settled": False,
            "samples": samples,
            "last_diff": round(last_diff, 5),
            "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
        }

    def ai_batch_sync(self, steps: list[dict[str, Any]] | None) -> dict[str, Any]:
        if not isinstance(steps, list):
            return {"ok": False, "error": "steps must be a JSON array"}
        t0 = time.monotonic()
        results: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            act = str(step.get("action") or step.get("op") or "").strip().lower()
            if act == "sleep":
                sec = float(step.get("sec", 0.0))
                if "ms" in step:
                    sec = float(step["ms"]) / 1000.0
                time.sleep(max(0.0, sec))
                results.append({"step": idx, "op": "sleep", "ok": True, "sec": round(sec, 4)})
            elif act == "tap":
                ok, msg = self.ai_tap_sync(float(step["x"]), float(step["y"]), hold_ms=int(step.get("hold_ms", 85)), count=int(step.get("count", 1)))
                results.append({"step": idx, "op": "tap", "ok": ok, "message": msg})
            elif act == "safe_tap":
                r = self.ai_safe_tap_sync(float(step["x"]), float(step["y"]), hold_ms=int(step.get("hold_ms", 85)), force=bool(step.get("force", False)))
                results.append({"step": idx, "op": "safe_tap", **r})
            elif act == "swipe":
                ok, msg = self.ai_swipe_sync(
                    float(step["x1"]),
                    float(step["y1"]),
                    float(step["x2"]),
                    float(step["y2"]),
                    ms=int(step.get("ms", step.get("duration_ms", 320))),
                )
                results.append({"step": idx, "op": "swipe", "ok": ok, "message": msg})
            elif act == "scroll":
                ok, msg = self.ai_scroll_sync(
                    float(step.get("x", 0.5)),
                    float(step.get("y", 0.5)),
                    wheel=int(step.get("wheel", step.get("dy", -4))),
                    steps=int(step.get("steps", 6)),
                )
                results.append({"step": idx, "op": "scroll", "ok": ok, "message": msg})
            elif act == "button":
                ok, msg = self.ai_button_sync(
                    int(step.get("button", step.get("mask", 2))),
                    u=step.get("x"),
                    v=step.get("y"),
                    hold_ms=int(step.get("hold_ms", 85)),
                )
                results.append({"step": idx, "op": "button", "ok": ok, "message": msg})
            elif act == "home":
                ok, msg = self.ai_home_sync()
                results.append({"step": idx, "op": "home", "ok": ok, "message": msg})
            elif act == "wait_settled":
                r = self.ai_wait_settled_sync(timeout=float(step.get("timeout", 3.0)), stable_ms=int(step.get("stable_ms", 400)))
                results.append({"step": idx, "op": "wait_settled", **r})
            elif act == "tap_text":
                r = self.ai_tap_text_sync(str(step.get("text", "")), exact=bool(step.get("exact", False)), timeout=float(step.get("timeout", 5.0)))
                results.append({"step": idx, "op": "tap_text", **r})
            elif act == "tap_toggle":
                r = self.ai_tap_toggle_sync(str(step.get("label", step.get("text", ""))), target_state=step.get("state", step.get("target_state")))
                results.append({"step": idx, "op": "tap_toggle", **r})
            elif act == "wait_for_text":
                r = self.ai_wait_for_text_sync(str(step.get("text", "")), timeout=float(step.get("timeout", 8.0)), gone=bool(step.get("gone", False)))
                results.append({"step": idx, "op": "wait_for_text", **r})
            elif act == "clipboard":
                r = self.ai_clipboard_set(str(step.get("text", "")))
                results.append({"step": idx, "op": "clipboard", **r})
            elif act == "hid_type":
                r = self.ai_hid_type_sync(str(step.get("text", "")), press_enter=bool(step.get("press_enter", step.get("enter", False))))
                results.append({"step": idx, "op": "hid_type", **r})
            elif act == "hid_hotkey":
                r = self.ai_hid_hotkey_sync(step.get("combo", step.get("modifiers", "")), key=str(step.get("key", "")))
                results.append({"step": idx, "op": "hid_hotkey", **r})
            else:
                results.append({"step": idx, "op": act, "ok": False, "error": f"Unknown batch action '{act}'"})
        return {
            "ok": all(r.get("ok") for r in results),
            "executed": len(results),
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "results": results,
        }

    def ai_guard_screen_sync(
        self,
        *,
        include_preview: bool = False,
        check_preview: bool = False,
        fresh: bool = True,
    ) -> dict[str, Any]:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "error": meta.get("error", "No screenshot")}
        ocr = self._ocr.recognize(img) if (fresh or self._last_ocr is None) else dict(self._last_ocr)
        if ocr.get("ok"):
            self._last_ocr = ocr
        modal = safety_guards.detect_system_blocking_modal(ocr)
        preview = safety_guards.inspect_preview_frame(img) if (include_preview or check_preview) else None
        return {
            "ok": (not modal.get("blocked")) and (preview is None or bool(preview.get("ok"))),
            "capture_size": f"{img.width}x{img.height}",
            "stream_state": self._status.stream_state,
            "modal": modal,
            "blocking_modal": modal,
            "preview": preview,
            "preview_qa": preview,
            "ocr": ocr,
        }

    def ai_check_preview_sync(self, save_path: str | None = None, save_out: str | None = None) -> dict[str, Any]:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "shrunk": True, "error": meta.get("error", "No screenshot")}
        out = save_path or save_out
        if out:
            img.save(out)
        res = safety_guards.inspect_preview_frame(img)
        return {"ok": bool(res.get("ok")), "preview": res, **res}

    def ai_assert_account_sync(
        self,
        expected_handle: str,
        *,
        known_other_handles: list[str] | None = None,
        fresh: bool = True,
    ) -> dict[str, Any]:
        ocr = self.ai_ocr_sync(fresh=fresh)
        if known_other_handles is None:
            reg = post_pack.load_account_registry()
            known_other_handles = [h for h in reg.keys() if post_pack.norm_handle(h) != post_pack.norm_handle(expected_handle)]
        return safety_guards.assert_account_handle(ocr, expected_handle, known_other_handles=known_other_handles)

    def ai_check_music_sync(
        self,
        query: str = "",
        *,
        forbidden_words: list[str] | None = None,
        fresh: bool = True,
    ) -> dict[str, Any]:
        ocr = self.ai_ocr_sync(fresh=fresh)
        return safety_guards.inspect_music_candidates(ocr, query=query, forbidden_words=forbidden_words)

    def ai_check_tiktok_env_sync(self, expected_handle: str = "", *, fresh: bool = True) -> dict[str, Any]:
        ocr = self.ai_ocr_sync(fresh=fresh)
        env = safety_guards.inspect_tiktok_environment(ocr)
        out: dict[str, Any] = {"ok": bool(env.get("ok")), "tiktok_env": env, "ocr": ocr}
        if expected_handle:
            out["account"] = safety_guards.assert_account_handle(ocr, expected_handle)
        return out

    # ------------------------------------------------------------------
    # Device Config & Compatibility Hooks
    # ------------------------------------------------------------------

    def select_device(self, key: str) -> tuple[bool, dict[str, Any]]:
        entry = self.config.select_device(key)
        if not entry:
            return False, {"error": f"Device '{key}' not found"}
        self.config.save()
        self._status.device_profile = self.config.device_profile
        return True, {
            "device_name": self.config.ipad_name,
            "device_profile": self.config.device_profile,
            "input_mode_config": self.config.input_mode,
            "input_mode_active": self._status.input_mode_active,
        }

    def upsert_device(self, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        entry = self.config.upsert_device(
            name=str(payload.get("name") or ""),
            mac=str(payload.get("mac") or ""),
            ble_addr=str(payload.get("ble_addr") or ""),
            usb_serial=str(payload.get("usb_serial") or ""),
            profile=str(payload.get("profile") or ""),
            input_mode=str(payload.get("input_mode") or ""),
            abs_scale=payload.get("abs_scale"),
            screen_size=str(payload.get("screen_size") or ""),
            model=str(payload.get("model") or ""),
            select=bool(payload.get("select", True)),
        )
        self.config.save()
        return True, {"device": entry}

    def configure_input_mode(self, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if "macos_control_mode" in payload:
            res = self.set_macos_control_mode(
                str(payload["macos_control_mode"]),
                esp32_port=payload.get("esp32_serial_port"),
                humanize=payload.get("humanize_input"),
            )
            return bool(res.get("ok")), res
        return True, {"macos_control_mode": self.config.macos_control_mode}

    def restart_airplay(self, reason: str = "") -> None:
        self._log(reason or "Đang mở / làm mới kết nối macOS...")
        self.restart_airplay_sync(reason=reason)

    def restart_airplay_sync(self, **_kwargs: Any) -> tuple[bool, str]:
        if self.config.macos_control_mode == "mirroring":
            if self._mirror.find_window(use_cache=False):
                aw = self.ai_ensure_awake_sync()
                if aw.get("reconnected"):
                    return True, str(aw.get("message") or "Reconnected iPhone Mirroring")
            return self._mirror.launch_app()
        if self.config.macos_control_mode == "esp32_hid":
            return self._esp32.connect()
        return True, "macOS mirror refresh triggered"

    def trigger_auto_mirror(self) -> None:
        if self.config.macos_control_mode == "mirroring":
            self._mirror.launch_app()

    def apply_settings(self, config: AppConfig) -> None:
        self.config = config
        self._mirror.humanize = bool(getattr(config, "humanize_input", True))
        config.save()

    def set_rotation(self, deg: int) -> int:
        self.config.landscape_rot = int(deg) % 360
        return self.config.landscape_rot

    def cycle_rotation(self) -> int:
        return self.set_rotation((self.config.landscape_rot + 90) % 360)

    def set_embedded_mode(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def get_mirror_hwnd(self) -> int:
        return 0

    def wake_screen(self) -> None:
        if self.config.macos_control_mode == "mirroring":
            self._mirror.launch_app()

    def send_home(self) -> None:
        self.ai_home_sync()

    def scan_bluetooth_devices(self, callback=None) -> None:
        if callback:
            callback([])

    def pair_ipad(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def open_permission_settings(self, kind: str = "accessibility") -> bool:
        return open_macos_permission_pane(kind)

    # Async compatibility shims expected by ai_server.py
    def _run_ai_coro(self, coro, timeout: float = 20.0):
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout))

    async def _auto_mirror_async(self, wait_for_bt: bool = False) -> tuple[bool, str]:
        if self.config.macos_control_mode == "mirroring":
            return self._mirror.launch_app()
        return True, "Ready"

    async def _wake_screen_async(self) -> tuple[bool, str]:
        if self.config.macos_control_mode == "mirroring":
            return self._mirror.launch_app()
        return self.ai_home_sync()

    async def _unlock_async(self, pin: str = "") -> tuple[bool, str]:
        return True, "iPhone Mirroring handles unlock natively via Mac Touch ID / password."

    async def _hid_test_async(self, body: dict[str, Any] | None = None) -> tuple[bool, str]:
        return True, f"macOS mode={self.config.macos_control_mode} ready={self.get_status().hid_subscribed}"
