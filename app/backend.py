from __future__ import annotations

import asyncio
import collections
import ctypes
import datetime as dt
import hashlib
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from ai_server import LocalAiServer, capture_ipad_image
from config import AppConfig, BASE_DIR, DEVICE_PROFILES, format_bt_mac, infer_profile_and_scale, parse_bt_mac
from models import EngineStatus, detect_tailscale_ipv4
from ocr_engine import OcrEngine, detect_toggle_state, find_text_matches
from safety_guards import (
    assert_account_handle,
    check_danger_tap,
    detect_system_blocking_modal,
    inspect_music_candidates,
    inspect_preview_frame,
    inspect_tiktok_environment,
)

POC2_DIR = BASE_DIR / "IceScreenTouch" / "poc" / "poc2-ble-hid"
POC3_DIR = BASE_DIR / "IceScreenTouch" / "poc" / "poc3-integrated"

for _p in (str(POC2_DIR), str(POC3_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ble_hid_poc as hidmod  # noqa: E402
from geometry import next_rotation, rotate_unit, unit_to_axis, video_rect  # noqa: E402

if sys.platform == "win32":
    import mirror_touch as mt  # noqa: E402
    import winapi  # noqa: E402
    try:
        from winrt.windows.devices.bluetooth import BluetoothAdapter, BluetoothDevice, BluetoothLEDevice  # noqa: E402
        from winrt.windows.devices.enumeration import (  # noqa: E402
            DeviceInformation,
            DevicePairingKinds,
            DevicePairingResultStatus,
        )
    except Exception:
        BluetoothAdapter = BluetoothDevice = BluetoothLEDevice = None  # type: ignore[assignment]
        DeviceInformation = DevicePairingKinds = DevicePairingResultStatus = None  # type: ignore[assignment]
else:
    mt = None  # type: ignore[assignment]
    winapi = None  # type: ignore[assignment]
    BluetoothAdapter = BluetoothDevice = BluetoothLEDevice = None  # type: ignore[assignment]
    DeviceInformation = DevicePairingKinds = DevicePairingResultStatus = None  # type: ignore[assignment]


def detect_apple_usb_devices() -> list[str]:
    """Zero-overhead list of present Apple USB device instance IDs (VID_05AC) via cfgmgr32.dll."""
    try:
        cfg = ctypes.WinDLL("cfgmgr32")
        CM_GETIDLIST_FILTER_PRESENT = 0x00000100
        CM_GETIDLIST_FILTER_ENUMERATOR = 0x00000001
        flags = CM_GETIDLIST_FILTER_PRESENT | CM_GETIDLIST_FILTER_ENUMERATOR
        sz = ctypes.c_ulong(0)
        if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(sz), "USB", flags) != 0 or sz.value == 0:
            return []
        buf = ctypes.create_unicode_buffer(sz.value)
        if cfg.CM_Get_Device_ID_ListW("USB", buf, sz.value, flags) != 0:
            return []
        raw = ctypes.wstring_at(buf, sz.value)
        return [entry for entry in raw.split("\0") if entry and "VID_05AC" in entry.upper()]
    except Exception:
        return []


def detect_apple_usb_present() -> bool:
    """Zero-overhead check via cfgmgr32.dll for any connected Apple USB device (VID_05AC)."""
    return bool(detect_apple_usb_devices())


def extract_apple_usb_serials(usb_ids: list[str] | None = None) -> list[str]:
    """Extract unique physical Apple USB device serials (excludes composite &MI_ child interfaces)."""
    entries = detect_apple_usb_devices() if usb_ids is None else list(usb_ids)
    serials: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        parts = str(entry or "").split("\\")
        if len(parts) < 3:
            continue
        hw_part = parts[1].upper()
        if "VID_05AC" not in hw_part or "&MI_" in hw_part:
            continue
        ser = parts[2].strip().upper()
        if len(ser) < 8 or "&" in ser:
            continue
        if ser not in seen:
            seen.add(ser)
            serials.append(ser)
    return serials


def evaluate_usb_hotswap(
    *,
    now: float,
    current_serials: list[str],
    last_usb_serial: str,
    unplug_since: float | None,
    pending_serial: str,
    pending_since: float | None,
    unplug_grace_sec: float = 3.0,
    plug_debounce_sec: float = 1.0,
) -> dict:
    """Pure, unit-testable USB hot-swap state machine (debounced plug/swap & grace-period unplug).

    Wireless-only devices (where ``last_usb_serial`` is always empty) never trigger unplug events.
    """
    action: str | None = None
    old_serial = last_usb_serial
    new_serial = ""
    next_last = last_usb_serial
    next_unplug = unplug_since
    next_pending = pending_serial
    next_pending_since = pending_since

    if not current_serials:
        next_pending = ""
        next_pending_since = None
        if last_usb_serial:
            if unplug_since is None:
                next_unplug = now
            elif (now - unplug_since) >= unplug_grace_sec:
                action = "unplugged"
                next_last = ""
                next_unplug = None
        else:
            next_unplug = None
    else:
        next_unplug = None
        chosen = last_usb_serial if (last_usb_serial and last_usb_serial in current_serials) else current_serials[0]
        if chosen == last_usb_serial:
            next_pending = ""
            next_pending_since = None
        else:
            if pending_serial != chosen or pending_since is None:
                next_pending = chosen
                next_pending_since = now
            elif (now - pending_since) >= plug_debounce_sec:
                action = "plugged"
                new_serial = chosen
                next_last = chosen
                next_pending = ""
                next_pending_since = None

    return {
        "action": action,
        "old_serial": old_serial,
        "new_serial": new_serial,
        "next_last_usb_serial": next_last,
        "next_unplug_since": next_unplug,
        "next_pending_serial": next_pending,
        "next_pending_since": next_pending_since,
    }


def is_apple_bt_device(name: str, mac: str = "", saved_macs: set[str] | dict | None = None) -> bool:
    """Return True only for Apple devices or explicitly saved device MACs (excludes non-Apple peripherals like M62)."""
    nm = str(name or "").strip().lower()
    if any(k in nm for k in ("iphone", "ipad", "apple")):
        return True
    mac_norm = str(mac or "").strip().lower()
    if mac_norm and saved_macs and mac_norm in saved_macs:
        return True
    return False


def get_wifi_ssid() -> str:
    try:
        out = subprocess.check_output(
            ["netsh", "wlan", "show", "interfaces"],
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=2,
        )
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("SSID") and "BSSID" not in stripped and ":" in stripped:
                val = stripped.split(":", 1)[1].strip()
                if val:
                    return val
    except Exception:
        pass
    return ""


def get_lan_ipv4() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.3.1", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith(("127.", "169.254.", "100.")):
            return ip
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith(("127.", "169.254.", "100.")):
            return ip
    except Exception:
        pass
    return ""


def compute_frame_digest(img) -> str:
    """Fast (<0.5ms) perceptual/structural digest for detecting frozen AirPlay frames."""
    small = img.resize((64, 64)).convert("L")
    return hashlib.blake2b(small.tobytes(), digest_size=16).hexdigest()


def compute_frame_diff(img_a, img_b) -> float:
    """Fast (<0.5ms) mean absolute pixel difference on 64x64 grayscale frames, normalized to 0.0..1.0."""
    a = img_a.resize((64, 64)).convert("L").tobytes()
    b = img_b.resize((64, 64)).convert("L").tobytes()
    if len(a) != len(b) or not a:
        return 1.0
    total = sum(abs(x - y) for x, y in zip(a, b))
    return total / (len(a) * 255.0)


def wait_settled_frames(
    capture_fn,
    *,
    timeout: float = 3.5,
    stable_ms: int = 420,
    poll_ms: int = 110,
    max_diff: float = 0.004,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> dict:
    """Wait until consecutive mirror frames stop moving (anti-inertia engine for iOS/iPadOS scroll & transitions).

    Pure & unit-testable: accepts injectable ``capture_fn``, ``sleep_fn``, ``clock_fn``.
    Never hangs past ``timeout``; returns ``settled=False, timed_out=True`` if animation persists.
    """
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
        now = clock_fn()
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


def evaluate_airplay_health(
    *,
    mode: str,
    now: float,
    ux_up: bool,
    has_win: bool,
    ux_had_window: bool,
    ux_window_lost_ts: float | None,
    ux_zombie_since: float | None,
    ux_last_restart_ts: float,
    ux_ever_connected: bool,
    ux_has_active_rtsp: bool,
    ux_last_feedback_ts: float,
    ux_last_video_ts: float,
    ux_connection_lost_ts: float,
    ux_connection_lost_reason: str,
    ux_missed_feedback_sec: int,
    ux_last_error_ts: float,
    ux_last_error_line: str,
    reset_sec: int,
    last_frame_digest: str,
    last_visual_change_ts: float,
    last_capture_ts: float,
    last_input_ts: float,
    same_frame_streak: int,
    post_input_unchanged_inputs: int,
    first_unchanged_input_ts: float | None,
) -> dict:
    """Pure, unit-testable AirPlay stream health & watchdog state machine.

    Distinguishes static idle (zero inputs, live /feedback) from real freezes:
      1. Process crash (`not ux_up`)
      2. Fatal GStreamer / D3D11 error (whether window is open or closed)
      3. Lingering frozen window after RTSP disconnect / `lost connection with client` / `Open connections: 0`
      4. Dead /feedback heartbeat while mirror window stays open
      5. Silent visual/pipeline deadlock (bit-identical frames for >=65s across >=3 post-input gestures over >=35s)
      6. Window closed >10s or windowless zombie RTSP >15s
    """
    last_feedback_age = round(max(0.0, now - ux_last_feedback_ts), 1) if ux_last_feedback_ts > 0 else None
    last_stream_ts = max(ux_last_video_ts, ux_last_feedback_ts)
    last_frame_age = round(max(0.0, now - last_stream_ts), 1) if last_stream_ts > 0 else None
    last_visual_age = round(max(0.0, now - last_visual_change_ts), 1) if last_visual_change_ts > 0 else None

    result: dict = {
        "stream_healthy": False,
        "stream_state": "idle",
        "restart_reason": None,
        "wake_nudge_needed": False,
        "counts_as_freeze": False,
        "counts_as_d3d11_fault": False,
        "next_zombie_since": None,
        "last_frame_age_sec": last_frame_age,
        "last_feedback_age_sec": last_feedback_age,
        "last_visual_change_age_sec": last_visual_age,
        "same_frame_streak": same_frame_streak,
    }

    if mode != "remote":
        return result

    cooldown_ok = (now - ux_last_restart_ts) >= 10.0

    # 1. uxplay.exe exited unexpectedly
    if not ux_up:
        result["stream_state"] = "error"
        if cooldown_ok:
            result["restart_reason"] = "uxplay.exe tự thoát"
        return result

    # 2. Recent fatal GStreamer / D3D11 / decoder error (even while window stays stuck open)
    recent_err = ux_last_error_ts > 0 and (now - ux_last_error_ts) < 15.0
    if recent_err:
        result["stream_state"] = "error"
        if cooldown_ok and ((not has_win) or (now - ux_last_error_ts) >= 2.0):
            snippet = (ux_last_error_line or "GStreamer/D3D11 error").strip()[:80]
            result["restart_reason"] = f"lỗi pipeline GStreamer/D3D11 ({snippet})"
            result["counts_as_freeze"] = True
            result["counts_as_d3d11_fault"] = True
        return result

    if has_win:
        # 3. Lingering frozen window after UxPlay already dropped/lost client connection
        if ux_ever_connected and ux_connection_lost_ts > 0:
            lost_age = now - ux_connection_lost_ts
            if lost_age >= 4.0:
                result["stream_state"] = "disconnected"
                if cooldown_ok:
                    why = ux_connection_lost_reason or "RTSP closed"
                    result["restart_reason"] = (
                        f"cửa sổ AirPlay đứng hình sau khi mất kết nối ({why}, {lost_age:.0f}s) — reset sạch"
                    )
                    result["counts_as_freeze"] = True
                return result
            result["stream_state"] = "stalled"
            return result

        # 4. Feedback heartbeat stopped while window stays open (guards against UxPlay reset stall)
        fb_limit = max(float(reset_sec) + 6.0, 18.0)
        fb_dead = ux_ever_connected and (
            ux_missed_feedback_sec >= (reset_sec + 3)
            or (ux_last_feedback_ts > 0 and (now - ux_last_feedback_ts) >= fb_limit)
        )
        if fb_dead:
            result["stream_state"] = "frozen"
            if cooldown_ok:
                age_txt = f"{last_feedback_age:.0f}s" if last_feedback_age is not None else f"{ux_missed_feedback_sec}s"
                result["restart_reason"] = (
                    f"luồng AirPlay mất heartbeat /feedback ({age_txt}) trong khi cửa sổ vẫn đứng hình"
                )
                result["counts_as_freeze"] = True
            return result

        # 5. Silent visual/pipeline freeze (RTSP may still ping, but pixels never change after >=3 inputs)
        # Strict thresholds prevent false positives on static idle screens (0 inputs -> never triggers).
        silent_visual_freeze = (
            bool(last_frame_digest)
            and post_input_unchanged_inputs >= 3
            and first_unchanged_input_ts is not None
            and (now - first_unchanged_input_ts) >= 35.0
            and last_capture_ts >= last_input_ts
            and last_visual_change_ts > 0
            and (now - last_visual_change_ts) >= 65.0
        )
        if silent_visual_freeze:
            result["stream_state"] = "frozen"
            if cooldown_ok:
                result["restart_reason"] = (
                    f"phát hiện đứng hình im lặng ({post_input_unchanged_inputs} thao tác liên tiếp trong "
                    f"{int(now - last_visual_change_ts)}s không đổi khung hình)"
                )
                result["counts_as_freeze"] = True
                result["counts_as_d3d11_fault"] = True
            return result

        # Early stalled warning (honest telemetry without premature restart)
        stalled = (
            ux_missed_feedback_sec >= 5
            or (ux_last_feedback_ts > 0 and (now - ux_last_feedback_ts) >= 8.0)
            or (
                bool(last_frame_digest)
                and post_input_unchanged_inputs >= 2
                and first_unchanged_input_ts is not None
                and (now - first_unchanged_input_ts) >= 20.0
                and last_capture_ts >= last_input_ts
            )
        )
        if stalled:
            result["stream_state"] = "stalled"
            return result

        result["stream_healthy"] = True
        result["stream_state"] = "healthy"
        return result

    # 6. No visible mirror window
    result["stream_state"] = "disconnected" if ux_connection_lost_ts > 0 else "idle"
    if ux_had_window and ux_window_lost_ts is not None:
        if cooldown_ok and (now - ux_window_lost_ts) >= 10.0:
            result["restart_reason"] = "cửa sổ AirPlay đóng >10s, làm sạch phiên RTSP để nối lại không lỗi"
        return result

    if ux_has_active_rtsp:
        z_since = ux_zombie_since if ux_zombie_since is not None else now
        result["next_zombie_since"] = z_since
        elapsed = now - z_since
        # On a fresh AirPlay connection (before any window opened), give iOS up to 25s
        # and send a gentle BLE wake nudge at 6s so a locked/static screen emits an H.264 keyframe
        # instead of prematurely killing uxplay at 15s!
        zombie_limit = 25.0 if not ux_had_window else 15.0
        if (not ux_had_window) and 6.0 <= elapsed < (zombie_limit - 2.0):
            result["wake_nudge_needed"] = True
        if cooldown_ok and elapsed >= zombie_limit:
            result["restart_reason"] = (
                f"phát hiện phiên RTSP zombie / lỗi stream >{int(zombie_limit)}s khi không có cửa sổ"
            )
    return result


class RemoteEngine:
    """Thread-safe controller bridging the UI with WinRT BLE HID + UxPlay + Local/Tailscale API."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._logs: collections.deque[str] = collections.deque(maxlen=300)
        self._status = EngineStatus(
            mode="charging",
            pc_name=os.environ.get("COMPUTERNAME") or socket.gethostname(),
            wifi_ssid=get_wifi_ssid(),
            tailscale_ip=detect_tailscale_ipv4(),
            landscape_rot=config.landscape_rot,
        )

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._closing = False

        self._hid: hidmod.HidPeripheral | None = None
        self._hid_built = False
        self._ble_beacon = None
        self._ble_beacon_ip: str = ""
        self._ux: mt.UxPlayProcess | None = None
        self._hook: winapi.MouseHook | None = None
        self._bridge: mt.TouchBridge | None = None
        self._bridge_task: asyncio.Task | None = None
        self._monitor_task: asyncio.Task | None = None
        self._op_lock: asyncio.Lock | None = None
        self._input_lock: asyncio.Lock | None = None
        self._auto_mirror_lock: asyncio.Lock | None = None
        self._last_monitor_wall: float = time.time()
        self._last_monitor_mono: float = time.monotonic()

        # Relative mouse cursor tracking for iphone_mouse mode
        self._mouse_pos: tuple[float, float] | None = None
        self._mouse_last_ts: float = 0.0
        self._mouse_buttons_down: int = 0

        # AirPlay watchdog & freeze-detection state
        self._ux_had_window: bool = False
        self._ux_window_opened_ts: float = 0.0
        self._ux_window_lost_ts: float | None = None
        self._ux_zombie_since: float | None = None
        self._ux_wake_nudge_ts: float = 0.0
        self._auto_switched_model_key: str = ""

        # v5.5 USB hot-swap & per-client BLE isolation tracking
        init_serials = extract_apple_usb_serials()
        self._last_usb_serial: str = init_serials[0] if init_serials else ""
        self._usb_unplug_since: float | None = None
        self._usb_pending_serial: str = ""
        self._usb_pending_since: float | None = None
        if self._last_usb_serial and config.auto_usb_hotswap:
            matched_boot = config.find_saved_device(usb_serial=self._last_usb_serial)
            if matched_boot is not None:
                config.select_device(self._last_usb_serial)
        self._ux_last_restart_ts: float = 0.0
        self._ux_restarts: int = 0
        self._ux_freeze_count: int = 0
        self._ux_decoder_active: str = "avdec" if (config.airplay_decoder == "avdec" or not config.low_latency_gpu) else "d3d11"
        self._ux_d3d11_error_streak: int = 0
        self._ux_d3d11_freeze_times: collections.deque[float] = collections.deque(maxlen=10)
        self._ux_auto_fallback_avdec: bool = False
        self._embedded_mode: bool = bool(config.embed_screen)

        # Visual frame liveness tracking (used to catch silent d3d11 freezes after active inputs)
        self._last_frame_digest: str = ""
        self._last_visual_change_ts: float = 0.0
        self._last_capture_ts: float = 0.0
        self._same_frame_streak: int = 0
        self._last_input_ts: float = 0.0
        self._post_input_unchanged_inputs: int = 0
        self._first_unchanged_input_ts: float | None = None
        self._last_probe_capture_ts: float = 0.0

        self._last_activity = time.monotonic()
        self._last_gestures = 0
        self._last_window_seen = False
        self._ai_server = LocalAiServer(
            self,
            port=config.ai_port,
            allow_tailscale=config.allow_tailscale_api,
        )
        self._ai_api_up = False
        self._ocr = OcrEngine()
        self._last_ocr_result: dict | None = None
        self._last_ocr_ts: float = 0.0
        self._last_capture_size: str = ""

    def start_engine(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="ipad-remote-engine", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)
        self._ai_api_up = self._ai_server.start()
        if self._ai_api_up:
            bound = ", ".join(f"{h}:{self.config.ai_port}" for h in self._ai_server.bound_hosts)
            self._log(f"Cổng điều khiển API sẵn sàng tại {bound}.")
        else:
            self._log(f"Cảnh báo: Không mở được cổng API 127.0.0.1:{self.config.ai_port} (có thể cổng đang bận).")

    def _run_loop(self) -> None:
        winapi.enable_dpi_awareness()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._op_lock = asyncio.Lock()
        self._input_lock = asyncio.Lock()
        self._auto_mirror_lock = asyncio.Lock()
        self._ready.set()
        self._monitor_task = loop.create_task(self._background_monitor())
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def _log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}"
        with self._lock:
            self._logs.append(line)
        try:
            log_file = Path(__file__).resolve().parent / "ipad_remote.log"
            with log_file.open("a", encoding="utf-8", errors="replace") as f:
                f.write(f"{time.strftime('%Y-%m-%d')} {line}\n")
        except Exception:
            pass

    def _start_ble_beacon(self, ipv4_str: str, port: int = 7000) -> bool:
        """Broadcast Apple BLE AirPlay discovery beacon (0x004C) so iPhone/iPad finds AirPlay even under VPN/mDNS drops."""
        self._stop_ble_beacon()
        if not ipv4_str:
            return False
        try:
            import ipaddress
            import winrt.windows.devices.bluetooth.advertisement as ble_adv
            import winrt.windows.storage.streams as streams

            mfg_data = bytearray([0x09, 0x08, 0x13, 0x30])
            mfg_data.extend(bytearray(ipaddress.ip_address(ipv4_str).packed))
            mfg_data.extend(int(port).to_bytes(2, "big"))

            writer = streams.DataWriter()
            writer.write_bytes(mfg_data)

            mfg = ble_adv.BluetoothLEManufacturerData()
            mfg.company_id = 0x004C
            mfg.data = writer.detach_buffer()

            adv = ble_adv.BluetoothLEAdvertisement()
            adv.manufacturer_data.append(mfg)

            pub = ble_adv.BluetoothLEAdvertisementPublisher(adv)
            pub.start()
            self._ble_beacon = pub
            self._ble_beacon_ip = f"{ipv4_str}:{port}"
            self._log(f"Đã bật Apple BLE AirPlay Beacon ({ipv4_str}:{port}) chống mất kết nối mDNS/VPN.")
            return True
        except Exception as exc:
            self._log(f"Cảnh báo: Không bật được BLE AirPlay Beacon: {exc}")
            self._ble_beacon = None
            self._ble_beacon_ip = ""
            return False

    def _stop_ble_beacon(self) -> None:
        pub = self._ble_beacon
        self._ble_beacon = None
        self._ble_beacon_ip = ""
        if pub is not None:
            try:
                pub.stop()
            except Exception:
                pass

    def _is_ble_beacon_started(self) -> bool:
        pub = self._ble_beacon
        if pub is None:
            return False
        try:
            st = pub.status
            return int(st) == 2 or str(st).upper().endswith("STARTED")
        except Exception:
            return True

    def _ensure_ble_beacon_healthy(self) -> bool:
        """Ensure Apple BLE AirPlay discovery beacon is actively advertising the current LAN IPv4."""
        lan_ip = get_lan_ipv4()
        if not lan_ip:
            return False
        expected = f"{lan_ip}:7000"
        if self._ble_beacon is not None and self._ble_beacon_ip == expected and self._is_ble_beacon_started():
            return True
        self._log(f"Đang làm mới Apple BLE AirPlay Beacon ({expected})...")
        return self._start_ble_beacon(lan_ip, 7000)

    async def _wait_uxplay_ready(self, max_wait: float = 4.0) -> bool:
        """Wait until freshly-spawned uxplay.exe finishes binding port 7000 & registering mDNS."""
        ux = self._ux
        if not ux or not ux.alive():
            return False
        if getattr(ux, "ready_ts", 0.0) > 0:
            return True
        started = float(getattr(ux, "started_ts", 0.0) or 0.0)
        if started > 0 and (time.monotonic() - started) >= max_wait:
            return True
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if not ux.alive():
                return False
            if getattr(ux, "ready_ts", 0.0) > 0:
                await asyncio.sleep(0.25)
                return True
            await asyncio.sleep(0.2)
        return ux.alive()

    def _hid_reports_dict(self) -> dict[str, int]:
        if not self._hid:
            base = {"1": 0, "2": 0, "3": 0, "4": 0}
            if self.config.enable_hid_keyboard:
                base["5"] = 0
            return base
        reps = {
            "1": self._hid.subscribed(1),
            "2": self._hid.subscribed(2),
            "3": self._hid.subscribed(3),
            "4": self._hid.subscribed(4),
        }
        if self.config.enable_hid_keyboard or 5 in self._hid.report_chars:
            reps["5"] = self._hid.subscribed(5)
        return reps

    def _hid_subscribed_total(self) -> int:
        reps = self._hid_reports_dict()
        return max(reps.values(), default=0)

    def resolved_device_profile(self) -> str:
        prof = (self.config.device_profile or "auto").lower()
        if prof in ("iphone", "iphone_se", "ipad"):
            return prof
        model = (self._ux.model or "") if self._ux else ""
        ml = model.lower()
        if ml in ("iphone12,8", "iphone14,6", "iphone8,4", "iphone10,1", "iphone10,4"):
            return "iphone_se"
        if ml.startswith("iphone"):
            vsize = self._ux.video_size if self._ux else None
            if vsize and vsize[0] > 0 and vsize[1] > 0:
                ratio = min(vsize[0], vsize[1]) / max(vsize[0], vsize[1])
                if 0.53 <= ratio <= 0.60:
                    return "iphone_se"
            return "iphone"
        if ml.startswith("ipad"):
            return "ipad"
        vsize = self._ux.video_size if self._ux else None
        if vsize and vsize[0] > 0 and vsize[1] > 0:
            ratio = min(vsize[0], vsize[1]) / max(vsize[0], vsize[1])
            if ratio < 0.53:
                return "iphone"
            if ratio <= 0.60:
                return "iphone_se"
            return "ipad"
        nm = (self.config.ipad_name or "").lower()
        if "iphone" in nm:
            return "iphone_se" if "se" in nm else "iphone"
        return "ipad"

    def resolved_input_mode(self) -> str:
        """Pick active HID input path: 'touch' (ID 2), 'abs_mouse' (ID 3), or 'iphone_mouse' (ID 1)."""
        cfg_mode = (self.config.input_mode or "auto").lower()
        reps = self._hid_reports_dict()
        if cfg_mode == "touch":
            if reps["2"] > 0:
                return "touch"
            return "iphone_mouse" if reps["1"] > 0 else "touch"
        if cfg_mode == "abs_mouse":
            if reps["3"] > 0:
                return "abs_mouse"
            return "iphone_mouse" if reps["1"] > 0 else "abs_mouse"
        if cfg_mode == "iphone_mouse":
            return "iphone_mouse"

        # Auto mode:
        # - iPhone (iOS 26): prefer Absolute Pointer/Mouse (Report ID 3, pixel-exact 0..10000 via AssistiveTouch),
        #   fallback to Relative Mouse (Report ID 1) if Report ID 3 is not subscribed.
        # - iPad: prefer Digitizer Touch Screen (Report ID 2), fallback to abs_mouse / iphone_mouse.
        profile = self.resolved_device_profile()
        if profile.startswith("iphone"):
            if reps["3"] > 0:
                return "abs_mouse"
            if reps["1"] > 0:
                return "iphone_mouse"
            return "touch" if reps["2"] > 0 else "abs_mouse"
        if reps["2"] > 0:
            return "touch"
        if reps["3"] > 0:
            return "abs_mouse"
        if reps["1"] > 0:
            return "iphone_mouse"
        return "touch"

    def get_mirror_hwnd(self) -> int | None:
        ux = self._ux
        if not ux or not ux.alive():
            return None
        return ux.find_window()

    def set_embedded_mode(self, embedded: bool) -> None:
        self._embedded_mode = bool(embedded)
        if self._bridge is not None:
            self._bridge.embedded = self._embedded_mode

    def get_ai_logs_dict(self) -> dict:
        with self._lock:
            app_logs = list(self._logs)[-100:]
            ux = self._ux
        ux_tail = list(ux.tail)[-100:] if ux else []
        ux_alive = bool(ux.alive()) if ux else False
        ux_pid = ux.pid if ux else None
        sess_id = -1
        try:
            sid = ctypes.c_ulong(0)
            if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
                sess_id = int(sid.value)
        except Exception:
            pass
        st = self.get_status()
        return {
            "ok": True,
            "session_id": sess_id,
            "ble_beacon": self._ble_beacon_ip or None,
            "ble_beacon_ok": self._is_ble_beacon_started(),
            "api_hosts": list(self._ai_server.bound_hosts),
            "uxplay_alive": ux_alive,
            "uxplay_ready": bool(ux and getattr(ux, "ready_ts", 0.0) > 0),
            "uxplay_last_client_age_sec": (
                round(time.monotonic() - ux.last_client_ts, 1)
                if ux and getattr(ux, "last_client_ts", 0.0) > 0
                else None
            ),
            "uxplay_pid": ux_pid,
            "uxplay_decoder": self._ux_decoder_active,
            "uxplay_restarts": self._ux_restarts,
            "airplay_audio_off": bool(self.config.audio_off),
            "stream_healthy": st.stream_healthy,
            "stream_state": st.stream_state,
            "last_frame_age_sec": st.last_frame_age_sec,
            "last_feedback_age_sec": st.last_feedback_age_sec,
            "last_visual_change_age_sec": st.last_visual_change_age_sec,
            "same_frame_streak": st.same_frame_streak,
            "freeze_count": st.freeze_count,
            "ntp_timeout_count": int(ux.ntp_timeout_count) if ux else 0,
            "audio_teardown_count": int(ux.audio_teardown_count) if ux else 0,
            "audio_resend_errors": int(ux.audio_resend_errors) if ux else 0,
            "hid_reports": self._hid_reports_dict(),
            "hid_notify_status": dict(self._hid.last_notify_status) if self._hid else {},
            "hid_notify_fails": int(self._hid.notify_fail_count) if self._hid else 0,
            "hid_notify_timeouts": int(getattr(self._hid, "notify_timeout_count", 0)) if self._hid else 0,
            "input_mode_active": self.resolved_input_mode(),
            "app_logs": app_logs,
            "uxplay_tail": ux_tail,
        }

    def _set_banner(self, text: str, level: str = "info") -> None:
        with self._lock:
            self._status.banner_text = text
            self._status.banner_level = level

    def get_status(self) -> EngineStatus:
        with self._lock:
            snap = EngineStatus(
                **{k: getattr(self._status, k) for k in EngineStatus.__dataclass_fields__ if k not in ("logs", "hid_reports")}
            )
            snap.hid_reports = dict(self._status.hid_reports)
            snap.logs = list(self._logs)
            return snap

    def _submit(self, coro) -> None:
        if self._loop and not self._closing:
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    # --- Public actions called from UI thread --------------------------------

    def start_remote(self, auto_pair_if_needed: bool = True) -> None:
        self._submit(self._start_remote_async(auto_pair_if_needed=auto_pair_if_needed))

    def switch_to_charging(self, reason: str = "") -> None:
        self._submit(self._switch_to_charging_async(reason=reason))

    def pair_ipad(self, force_unpair: bool = False) -> None:
        self._submit(self._pair_ipad_async(force_unpair=force_unpair))

    def restart_airplay(
        self,
        reason: str = "Người dùng bấm reset AirPlay",
        decoder: str | None = None,
        audio_off: bool | None = None,
        save: bool = False,
    ) -> None:
        self._submit(self._restart_airplay_async(reason=reason, decoder=decoder, audio_off=audio_off, save=save))

    def restart_airplay_sync(
        self,
        reason: str = "API /restart_airplay",
        decoder: str | None = None,
        audio_off: bool | None = None,
        save: bool = False,
    ) -> tuple[bool, str]:
        return self._run_ai_coro(
            self._restart_airplay_async(reason=reason, decoder=decoder, audio_off=audio_off, save=save),
            timeout=10.0,
        )

    def cycle_rotation(self) -> int:
        new_rot = next_rotation(self.config.landscape_rot)
        self.config.landscape_rot = new_rot
        self.config.save()
        with self._lock:
            self._status.landscape_rot = new_rot
        self._submit(self._apply_rotation_async(new_rot))
        return new_rot

    def set_rotation(self, deg: int) -> None:
        if deg not in (0, 90, 180, 270):
            return
        self.config.landscape_rot = deg
        self.config.save()
        with self._lock:
            self._status.landscape_rot = deg
        self._submit(self._apply_rotation_async(deg))

    def send_home(self) -> None:
        self._submit(self._send_home_async())

    def trigger_auto_mirror(self) -> None:
        self._submit(self._auto_mirror_async())

    def wake_screen(self) -> None:
        self._submit(self._wake_screen_async())

    def save_snapshot(self) -> tuple[bool, str]:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return False, meta.get("error", "Chưa có cửa sổ màn hình AirPlay.")
        captures_dir = BASE_DIR / "captures"
        captures_dir.mkdir(parents=True, exist_ok=True)
        fname = f"apple_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        out = captures_dir / fname
        img.save(out, format="PNG")
        self._log(f"Đã lưu ảnh màn hình: {out}")
        return True, fname

    def upload_media_files(self, paths: list[Path], clear: bool = False, usb_push: bool = False) -> tuple[bool, dict]:
        inbox = self._ai_server.media_inbox
        uploaded = []
        for idx, p in enumerate(paths):
            res = inbox.save_upload(p.name, p.read_bytes(), clear=(clear and idx == 0))
            uploaded.append(res["filename"])
        manifest = inbox.manifest()
        usb_res = inbox.push_over_usb(filenames=uploaded) if usb_push else None
        self._log(f"[Media Inbox] Đã nạp {len(uploaded)} file ({manifest['manifest_url']})")
        return True, {"ok": True, "uploaded": uploaded, "manifest": manifest, "usb": usb_res}

    def focus_mirror_window(self) -> bool:
        ux = self._ux
        if not ux or not ux.alive():
            self._set_banner("Chưa thấy cửa sổ màn hình. Hãy chọn Phản chiếu màn hình trên thiết bị trước.", "warn")
            return False
        hwnd = ux.find_window()
        if not hwnd:
            self._set_banner("Chưa thấy cửa sổ màn hình. Hãy bật Phản chiếu màn hình trên thiết bị.", "warn")
            return False
        try:
            u = ctypes.windll.user32
            root = winapi.root_of(hwnd) or hwnd
            u.ShowWindow(root, 9)  # SW_RESTORE
            u.BringWindowToTop(root)
            u.SetForegroundWindow(root)
            self._log("Đã đưa cửa sổ màn hình lên trên cùng.")
            return True
        except Exception as exc:
            self._log(f"Không thể đưa cửa sổ lên trên: {exc}")
            return False

    def scan_bluetooth_devices(self, callback: Callable[[list[tuple[str, str, bool]]], None]) -> None:
        self._submit(self._scan_bluetooth_devices_async(callback))

    def apply_settings(self, restart_if_remote: bool = True) -> None:
        self.config.save()
        self._embedded_mode = bool(self.config.embed_screen)
        if self._bridge is not None:
            self._bridge.embedded = self._embedded_mode
        with self._lock:
            self._status.landscape_rot = self.config.landscape_rot
            is_remote = self._status.mode == "remote"
        if is_remote and restart_if_remote:
            self._submit(self._restart_remote_async())
        elif is_remote:
            self._submit(self._apply_rotation_async(self.config.landscape_rot))

    def configure_input_mode(self, body: dict) -> tuple[bool, dict]:
        if "input_mode" in body and body["input_mode"]:
            m = str(body["input_mode"]).lower().strip()
            if m not in ("auto", "touch", "abs_mouse", "iphone_mouse"):
                return False, {"error": "input_mode must be auto|touch|abs_mouse|iphone_mouse"}
            self.config.input_mode = m
        if "device_profile" in body and body["device_profile"]:
            p = str(body["device_profile"]).lower().strip()
            if p not in ("auto", "iphone", "iphone_se", "ipad"):
                return False, {"error": "device_profile must be auto|iphone|iphone_se|ipad"}
            self.config.device_profile = p
        if "mouse_range_x" in body:
            self.config.mouse_range_x = max(80.0, min(5000.0, float(body["mouse_range_x"])))
        if "mouse_range_y" in body:
            self.config.mouse_range_y = max(80.0, min(5000.0, float(body["mouse_range_y"])))
        if "mouse_step" in body:
            self.config.mouse_step = max(2, min(60, int(body["mouse_step"])))
        if "mouse_step_delay_ms" in body:
            self.config.mouse_step_delay_ms = max(2, min(30, int(body["mouse_step_delay_ms"])))
        if "abs_scale_x" in body:
            self.config.abs_scale_x = max(0.75, min(1.25, float(body["abs_scale_x"])))
        if "abs_scale_y" in body:
            self.config.abs_scale_y = max(0.75, min(1.25, float(body["abs_scale_y"])))
        if "iphone_home_mapped" in body:
            self.config.iphone_home_mapped = bool(body["iphone_home_mapped"])
        if "iphone_cc_mapped" in body:
            self.config.iphone_cc_mapped = bool(body["iphone_cc_mapped"])
        self.config.save()
        self._mouse_pos = None
        self._log(
            f"Cập nhật input_mode={self.config.input_mode} (active={self.resolved_input_mode()}), "
            f"profile={self.resolved_device_profile()}, range=({self.config.mouse_range_x:.1f}x{self.config.mouse_range_y:.1f}), "
            f"abs_scale=({self.config.abs_scale_x:.3f}x{self.config.abs_scale_y:.3f}), "
            f"home_mapped={self.config.iphone_home_mapped}, cc_mapped={self.config.iphone_cc_mapped}"
        )
        return True, {
            "input_mode_config": self.config.input_mode,
            "input_mode_active": self.resolved_input_mode(),
            "device_profile": self.resolved_device_profile(),
            "mouse_range_x": self.config.mouse_range_x,
            "mouse_range_y": self.config.mouse_range_y,
            "mouse_step": self.config.mouse_step,
            "mouse_step_delay_ms": self.config.mouse_step_delay_ms,
            "abs_scale_x": self.config.abs_scale_x,
            "abs_scale_y": self.config.abs_scale_y,
            "iphone_home_mapped": self.config.iphone_home_mapped,
            "iphone_cc_mapped": self.config.iphone_cc_mapped,
        }

    def _apply_hid_target_ble(self) -> None:
        if self._hid is not None and hasattr(self._hid, "set_target_ble_addr"):
            self._hid.set_target_ble_addr(self.config.ipad_ble_address or "")

    def _auto_learn_device_identifiers(self, usb_serials: list[str]) -> None:
        """Auto-associate 1-to-1 USB serial & BLE identity address with the active saved device (zero manual config)."""
        active = self.config.find_saved_device(
            mac=self.config.ipad_bt_address,
            ble_addr=self.config.ipad_ble_address,
            usb_serial=self.config.ipad_usb_serial,
            name=self.config.ipad_name,
        )
        if active is None:
            return
        changed = False
        if len(usb_serials) == 1:
            ser = usb_serials[0]
            owner = self.config.find_saved_device(usb_serial=ser)
            if owner is None and not active.get("usb_serial"):
                active["usb_serial"] = ser
                self.config.ipad_usb_serial = ser
                changed = True
                self._log(f"Tự động ghi nhớ USB Serial ({ser[-8:]}) cho '{active.get('name')}'.")
        if self._hid is not None and hasattr(self._hid, "subscribed_clients_info"):
            act_clients = [c for c in self._hid.subscribed_clients_info() if c.get("active") and c.get("ble_addr")]
            if len(act_clients) == 1:
                baddr = str(act_clients[0]["ble_addr"]).lower()
                owner_b = self.config.find_saved_device(ble_addr=baddr)
                if owner_b is None and not active.get("ble_addr"):
                    active["ble_addr"] = baddr
                    self.config.ipad_ble_address = baddr
                    self._apply_hid_target_ble()
                    changed = True
                    self._log(f"Tự động khóa địa chỉ BLE riêng ({baddr}) cho '{active.get('name')}'.")
        if changed:
            self.config.save()

    def select_device(self, target: str) -> tuple[bool, dict]:
        """Switch active device profile & lock exclusive BLE HID routing to that device (0 need to turn off other phones' BT)."""
        prev_mac = (self.config.ipad_bt_address or "").lower()
        prev_ble = (self.config.ipad_ble_address or "").lower()
        chosen = self.config.select_device(target)
        if not chosen:
            return False, {"error": f"Không tìm thấy thiết bị '{target}' trong danh sách đã lưu."}
        self._mouse_pos = None
        self._auto_switched_model_key = ""
        self._apply_hid_target_ble()
        prof = self.resolved_device_profile()
        inp = self.resolved_input_mode()
        with self._lock:
            self._status.device_profile = prof
            self._status.input_mode_active = inp
            is_remote = self._status.mode == "remote"
            had_win = self._status.airplay_window
        changed_dev = (
            (self.config.ipad_bt_address or "").lower() != prev_mac
            or (self.config.ipad_ble_address or "").lower() != prev_ble
        )
        ble_tag = f", ble={self.config.ipad_ble_address}" if self.config.ipad_ble_address else ""
        self._log(
            f"Đã chuyển thiết bị -> {self.config.ipad_name} ({self.config.ipad_bt_address}{ble_tag}) "
            f"[profile={prof}, input={inp}, screen={chosen.get('screen_size')}]"
        )
        if is_remote and had_win and changed_dev:
            self.restart_airplay(f"Đổi sang thiết bị '{self.config.ipad_name}'")
        self._refresh_helpful_banner()
        return True, {
            "device_name": self.config.ipad_name,
            "device_bt_address": self.config.ipad_bt_address,
            "device_ble_address": self.config.ipad_ble_address,
            "device_usb_serial": self.config.ipad_usb_serial,
            "device_profile": prof,
            "input_mode_config": self.config.input_mode,
            "input_mode_active": inp,
            "screen_size": chosen.get("screen_size"),
        }

    def upsert_device(self, payload: dict) -> tuple[bool, dict]:
        """Hot-register or update a device in saved_devices and switch to it in RAM without restarting Bridge/AirPlay."""
        body = dict(payload or {})
        ux = self._ux
        live_model = str(body.get("model") or (ux.model if ux and ux.model else "") or "").strip()
        live_vsize = str(body.get("screen_size") or "").strip()
        if not live_vsize and ux and ux.video_size:
            live_vsize = f"{ux.video_size[0]:.0f}x{ux.video_size[1]:.0f}"
        ios_major_raw = body.get("ios_major")
        ios_major = int(ios_major_raw) if ios_major_raw not in (None, "") else None
        abs_scale_raw = body.get("abs_scale")
        abs_scale = float(abs_scale_raw) if abs_scale_raw not in (None, "") else None
        select = bool(body.get("select", True))

        entry = self.config.upsert_device(
            name=str(body.get("name") or ""),
            mac=str(body.get("mac") or ""),
            ble_addr=str(body.get("ble_addr") or ""),
            usb_serial=str(body.get("usb_serial") or ""),
            profile=str(body.get("profile") or ""),
            input_mode=str(body.get("input_mode") or ""),
            abs_scale=abs_scale,
            screen_size=live_vsize,
            model=live_model,
            ios_major=ios_major,
            select=select,
        )
        if select:
            self._mouse_pos = None
            self._apply_hid_target_ble()
            prof = self.resolved_device_profile()
            inp = self.resolved_input_mode()
            with self._lock:
                self._status.device_profile = prof
                self._status.input_mode_active = inp
            self._log(
                f"Đăng ký & chuyển nóng thiết bị -> {entry['name']} ({entry.get('mac') or 'no-mac'}) "
                f"[profile={prof}, input={inp}, abs_scale={self.config.abs_scale_x:.2f}, ble={entry.get('ble_addr') or '-'}] (0 restart Bridge)"
            )
            self._refresh_helpful_banner()
        return True, {
            "device": entry,
            "device_name": self.config.ipad_name,
            "device_bt_address": self.config.ipad_bt_address,
            "device_ble_address": self.config.ipad_ble_address,
            "device_usb_serial": self.config.ipad_usb_serial,
            "device_profile": self.resolved_device_profile(),
            "input_mode_active": self.resolved_input_mode(),
            "abs_scale_x": self.config.abs_scale_x,
            "abs_scale_y": self.config.abs_scale_y,
            "saved_devices": list(self.config.saved_devices or []),
        }

    def _auto_align_profile_for_live_device(self, model: str, vsize: str) -> None:
        """Hot-align profile & abs_scale in RAM when a different Apple model connects over AirPlay (0 restart)."""
        key = f"{model}|{vsize}"
        if not model and not vsize:
            return
        if key == self._auto_switched_model_key:
            return
        inferred = infer_profile_and_scale(model=model, video_size=vsize)
        target_prof = inferred["profile"]
        cur_prof = self.resolved_device_profile()

        # Look for a saved device matching this model or screen size to preserve custom calibration
        matched_saved = None
        for d in (self.config.saved_devices or []):
            dm = str(d.get("model") or "").strip().lower()
            if model and dm and dm == model.lower():
                matched_saved = d
                break

        if matched_saved is not None:
            new_prof = str(matched_saved.get("profile") or target_prof)
            new_scale = float(matched_saved.get("abs_scale") or inferred["abs_scale"])
            new_inp = str(matched_saved.get("input_mode") or inferred["input_mode"])
            new_ble = str(matched_saved.get("ble_addr") or "").strip().lower()
            if new_prof != cur_prof or abs(self.config.abs_scale_x - new_scale) > 0.005 or (new_ble and new_ble != (self.config.ipad_ble_address or "").lower()):
                self.config.device_profile = new_prof
                self.config.input_mode = new_inp
                self.config.abs_scale_x = max(0.75, min(1.25, new_scale))
                self.config.abs_scale_y = max(0.75, min(1.25, new_scale))
                if new_ble:
                    self.config.ipad_ble_address = new_ble
                    self._apply_hid_target_ble()
                self._mouse_pos = None
                self._log(
                    f"Tự động khớp profile nóng theo máy đã lưu '{matched_saved.get('name')}' ({model}, {vsize}) "
                    f"-> profile={new_prof}, abs_scale={new_scale:.2f}, ble={new_ble or '-'} (0 cần restart Bridge)."
                )
        elif target_prof != cur_prof:
            self.config.device_profile = target_prof
            self.config.input_mode = inferred["input_mode"]
            self.config.abs_scale_x = float(inferred["abs_scale"])
            self.config.abs_scale_y = float(inferred["abs_scale"])
            self._mouse_pos = None
            self._log(
                f"Tự động khớp profile nóng ({inferred['reason']}) "
                f"-> profile={target_prof}, abs_scale={self.config.abs_scale_x:.2f} (0 cần restart Bridge)."
            )
        self._auto_switched_model_key = key

    async def _get_bt_diagnostics_async(self) -> dict:
        """Inspect live WinRT Classic + BLE Apple devices, USB VID_05AC presence, and BLE HID subscriber conflicts."""
        usb_ids = detect_apple_usb_devices()
        saved_macs = {str(d.get("mac", "")).lower(): str(d.get("name", "")) for d in (self.config.saved_devices or []) if d.get("mac")}
        classic_devs: list[dict] = []
        ble_devs: list[dict] = []
        connected_ble: list[dict] = []
        try:
            c_infos = await DeviceInformation.find_all_async_aqs_filter(BluetoothDevice.get_device_selector())
            for di in c_infos:
                try:
                    obj = await BluetoothDevice.from_id_async(di.id)
                    if not obj:
                        continue
                    nm = str(obj.name or "")
                    mac = format_bt_mac(int(obj.bluetooth_address))
                    st_name = obj.connection_status.name
                    if is_apple_bt_device(nm, mac, saved_macs):
                        classic_devs.append({
                            "name": nm,
                            "mac": mac,
                            "connected": st_name == "CONNECTED",
                            "status": st_name,
                        })
                except Exception:
                    pass
        except Exception:
            pass
        try:
            b_infos = await DeviceInformation.find_all_async_aqs_filter(BluetoothLEDevice.get_device_selector())
            for di in b_infos:
                try:
                    obj = await BluetoothLEDevice.from_id_async(di.id)
                    if not obj:
                        continue
                    nm = str(obj.name or "")
                    ble_addr = format_bt_mac(int(obj.bluetooth_address))
                    st_name = obj.connection_status.name
                    if is_apple_bt_device(nm, ble_addr, saved_macs):
                        rec = {
                            "name": nm,
                            "ble_addr": ble_addr,
                            "connected": st_name == "CONNECTED",
                            "status": st_name,
                        }
                        ble_devs.append(rec)
                        if rec["connected"]:
                            connected_ble.append(rec)
                except Exception:
                    pass
        except Exception:
            pass

        reps = self._hid_reports_dict()
        hid_sub = max(reps.values(), default=0)
        notify_timeouts = int(getattr(self._hid, "notify_timeout_count", 0)) if self._hid else 0
        ble_clients = self._hid.subscribed_clients_info() if (self._hid and hasattr(self._hid, "subscribed_clients_info")) else []
        target_ble = (self.config.ipad_ble_address or "").strip().lower()
        ble_isolated = bool(target_ble and any(c.get("is_target") and c.get("active") for c in ble_clients))
        usb_serials = extract_apple_usb_serials(usb_ids)
        new_classic_macs = [c for c in classic_devs if c["mac"].lower() not in saved_macs]
        conflicts: list[str] = []
        if hid_sub > 1 and not ble_isolated:
            conflicts.append(
                f"BLE HID đang có {hid_sub} subscriber cùng lúc (reports={reps}) — hãy chọn đúng thiết bị hoặc tắt Bluetooth máy cũ."
            )
        if len(connected_ble) > 1 and not ble_isolated:
            conflicts.append(
                f"Có {len(connected_ble)} thiết bị BLE Apple đang CONNECTED đồng thời (chưa khóa mục tiêu BLE riêng): "
                + ", ".join(f"{x['name']}({x['ble_addr']})" for x in connected_ble)
            )
        if notify_timeouts > 0 and not ble_isolated:
            conflicts.append(f"Ghi nhận {notify_timeouts} lần BLE notify timeout (dấu hiệu subscriber zombie).")

        return {
            "ok": True,
            "usb_apple_count": len(usb_serials) if usb_serials else len(usb_ids),
            "usb_serials": usb_serials,
            "usb_apple_devices": usb_ids,
            "hid_subscribed": hid_sub,
            "hid_reports": reps,
            "hid_notify_timeouts": notify_timeouts,
            "ble_target_addr": target_ble,
            "ble_isolated": ble_isolated,
            "ble_clients": ble_clients,
            "connected_ble": connected_ble,
            "ble_devices": ble_devs,
            "classic_devices": classic_devs,
            "unregistered_classic_devices": new_classic_macs,
            "active_config_device": {
                "name": self.config.ipad_name,
                "mac": self.config.ipad_bt_address,
                "ble_addr": target_ble,
                "usb_serial": self.config.ipad_usb_serial,
                "profile": self.resolved_device_profile(),
                "abs_scale": self.config.abs_scale_x,
            },
            "conflicts": conflicts,
            "has_conflict": bool(conflicts),
        }

    def get_bt_diagnostics_sync(self) -> dict:
        if not self._loop or self._closing:
            return {"ok": False, "error": "Engine loop is not running"}
        try:
            fut = asyncio.run_coroutine_threadsafe(self._get_bt_diagnostics_async(), self._loop)
            return fut.result(timeout=8.0)
        except Exception as exc:
            return {"ok": False, "error": f"BT diagnostics error: {exc}"}

    def shutdown(self) -> None:
        self._closing = True
        try:
            self._ocr.close()
        except Exception:
            pass
        self._ai_server.stop()
        if self._loop and self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(), self._loop)
            try:
                fut.result(timeout=4.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    # --- Local AI Control API helpers ----------------------------------------

    def _effective_rot(self) -> int:
        if self._bridge is not None:
            return self._bridge.current_rot()
        if self._ux and self._ux.video_size:
            w, h = self._ux.video_size
            return self.config.landscape_rot if w > h else 0
        return 0

    def _reset_visual_tracking(self) -> None:
        with self._lock:
            self._last_frame_digest = ""
            self._last_visual_change_ts = 0.0
            self._last_capture_ts = 0.0
            self._same_frame_streak = 0
            self._last_input_ts = 0.0
            self._post_input_unchanged_inputs = 0
            self._first_unchanged_input_ts = None

    def _record_input_activity(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        self._last_activity = ts
        with self._lock:
            self._last_input_ts = ts
            if self._last_frame_digest:
                self._post_input_unchanged_inputs += 1
                if self._first_unchanged_input_ts is None:
                    self._first_unchanged_input_ts = ts

    def _record_visual_frame(self, img, now: float | None = None) -> dict:
        ts = time.monotonic() if now is None else now
        digest = compute_frame_digest(img)
        with self._lock:
            self._last_capture_ts = ts
            if digest != self._last_frame_digest:
                self._last_frame_digest = digest
                self._last_visual_change_ts = ts
                self._same_frame_streak = 0
                self._post_input_unchanged_inputs = 0
                self._first_unchanged_input_ts = None
            else:
                self._same_frame_streak += 1
            return {
                "same_frame_streak": self._same_frame_streak,
                "last_visual_change_age_sec": round(max(0.0, ts - self._last_visual_change_ts), 1)
                if self._last_visual_change_ts > 0
                else None,
                "post_input_unchanged_gestures": self._post_input_unchanged_inputs,
            }

    def _preferred_auto_decoder(self) -> str:
        if not self.config.low_latency_gpu or self._ux_auto_fallback_avdec:
            return "avdec"
        return "d3d11"

    def _record_d3d11_freeze(self, now: float) -> bool:
        """Track D3D11 faults over a rolling 30-minute window; flip to avdec on >=2 hits in auto mode."""
        if self._ux_decoder_active != "d3d11" or (self.config.airplay_decoder or "auto").lower() != "auto":
            return False
        cutoff = now - 1800.0
        while self._ux_d3d11_freeze_times and self._ux_d3d11_freeze_times[0] < cutoff:
            self._ux_d3d11_freeze_times.popleft()
        self._ux_d3d11_freeze_times.append(now)
        self._ux_d3d11_error_streak = len(self._ux_d3d11_freeze_times)
        if len(self._ux_d3d11_freeze_times) >= 2:
            self._ux_auto_fallback_avdec = True
            return True
        return False

    def get_ai_status_dict(self) -> dict:
        st = self.get_status()
        vsize = self._ux.video_size if self._ux else None
        orientation = "unknown"
        if vsize:
            orientation = "landscape" if vsize[0] > vsize[1] else "portrait"
        ux = self._ux
        return {
            "ok": True,
            "role": "bridge",
            "ai_control_enabled": self.config.ai_control_enabled,
            "api_port": self.config.ai_port,
            "api_hosts": list(self._ai_server.bound_hosts),
            "tailscale_ip": st.tailscale_ip,
            "mode": st.mode,
            "device_name": self.config.ipad_name,
            "device_bt_address": self.config.ipad_bt_address,
            "device_ble_address": self.config.ipad_ble_address,
            "device_usb_serial": self.config.ipad_usb_serial,
            "auto_usb_hotswap": bool(self.config.auto_usb_hotswap),
            "usb_serials": extract_apple_usb_serials(),
            "ble_clients": self._hid.subscribed_clients_info() if (self._hid and hasattr(self._hid, "subscribed_clients_info")) else [],
            "ble_isolated": bool(
                self.config.ipad_ble_address
                and self._hid
                and hasattr(self._hid, "target_subscribed")
                and self._hid.target_subscribed()
            ),
            "device_profile": self.resolved_device_profile(),
            "device_coords": DEVICE_PROFILES.get(self.resolved_device_profile(), DEVICE_PROFILES["ipad"]),
            "saved_devices": list(self.config.saved_devices),
            "input_mode_config": self.config.input_mode,
            "input_mode_active": self.resolved_input_mode(),
            "mouse_range_x": self.config.mouse_range_x,
            "mouse_range_y": self.config.mouse_range_y,
            "abs_scale_x": self.config.abs_scale_x,
            "abs_scale_y": self.config.abs_scale_y,
            "iphone_home_mapped": self.config.iphone_home_mapped,
            "iphone_cc_mapped": self.config.iphone_cc_mapped,
            "hid_subscribed": st.hid_subscribed,
            "hid_reports": st.hid_reports,
            "hid_keyboard_enabled": bool(self.config.enable_hid_keyboard),
            "hid_keyboard_subscribed": int(self._hid.subscribed(5) if self._hid else 0),
            "media_port": self._ai_server.lan_media.active_port,
            "uxplay_up": st.uxplay_up,
            "uxplay_pid": st.uxplay_pid,
            "airplay_window": st.airplay_window,
            "airplay_decoder": st.airplay_decoder_active,
            "airplay_audio_off": bool(self.config.audio_off),
            "airplay_reset_sec": self.config.airplay_reset_sec,
            "airplay_restarts": st.airplay_restarts,
            "stream_healthy": st.stream_healthy,
            "stream_state": st.stream_state,
            "last_frame_age_sec": st.last_frame_age_sec,
            "last_feedback_age_sec": st.last_feedback_age_sec,
            "last_visual_change_age_sec": st.last_visual_change_age_sec,
            "same_frame_streak": st.same_frame_streak,
            "post_input_unchanged_gestures": self._post_input_unchanged_inputs,
            "freeze_count": st.freeze_count,
            "ntp_timeout_count": int(ux.ntp_timeout_count) if ux else 0,
            "ipad_model": st.ipad_model,
            "video_size": st.video_size,
            "capture_size": self._last_capture_size,
            "v4_guards": True,
            "v5_studio": True,
            "orientation": orientation,
            "landscape_rot": st.landscape_rot,
            "effective_rot": self._effective_rot(),
            "gestures": st.gestures,
        }

    def capture_ipad_screenshot(self):
        if self._status.mode != "remote" or not self._ux or not self._ux.alive():
            return None, {"error": "Remote mode is not active (AirPlay is off)"}
        hwnd = self._ux.find_window()
        if not hwnd:
            return None, {"error": "No visible mirror window (AirPlay not connected)"}
        # If the parent Bridge window (or standalone mirror window) is minimized, DWM stops
        # rendering D3D11 frames and PrintWindow returns pure black (~5.8KB). Restore quietly
        # with SW_SHOWNOACTIVATE so focus/mouse is never stolen from the user.
        try:
            u = ctypes.windll.user32
            root = winapi.root_of(hwnd) or hwnd
            if u.IsIconic(root):
                u.ShowWindow(root, 4)  # SW_SHOWNOACTIVATE
                time.sleep(0.22)
        except Exception:
            pass
        client = winapi.client_rect_screen(hwnd)
        if not client:
            return None, {"error": "Could not read mirror window geometry"}
        cl, ct, cw, ch = client
        vsize = self._ux.video_size
        if vsize:
            dx, dy, vw, vh = video_rect(cw, ch, vsize[0], vsize[1])
            vrect = (cl + dx, ct + dy, vw, vh)
        else:
            vrect = None
        img = capture_ipad_image(hwnd, client, vrect)
        if img is None:
            return None, {"error": "Failed to capture mirror window image"}
        self._last_capture_size = f"{img.width}x{img.height}"
        vis = self._record_visual_frame(img)
        st = self.get_status()
        if vsize:
            orientation = "landscape" if vsize[0] > vsize[1] else "portrait"
        else:
            orientation = "landscape" if img.width > img.height else "portrait"
        return img, {
            "orientation": orientation,
            "device_profile": self.resolved_device_profile(),
            "input_mode_active": self.resolved_input_mode(),
            "effective_rot": self._effective_rot(),
            "landscape_rot": self._status.landscape_rot,
            "hid_subscribed": self._hid_subscribed_total(),
            "hid_reports": self._hid_reports_dict(),
            "stream_healthy": st.stream_healthy,
            "stream_state": st.stream_state,
            "last_frame_age_sec": st.last_frame_age_sec,
            "freeze_count": st.freeze_count,
            **vis,
        }

    def _run_ai_coro(self, coro, timeout: float = 8.0) -> tuple[bool, str]:
        if not self._loop or self._closing:
            return False, "Engine loop is not running"
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return fut.result(timeout=timeout)
        except Exception as exc:
            return False, f"AI action error: {exc}"

    def ai_tap_sync(self, u: float, v: float, hold_ms: int = 85, count: int = 1) -> tuple[bool, str]:
        return self._run_ai_coro(self._ai_tap_async(u, v, hold_ms, count), timeout=max(8.0, count * hold_ms / 1000.0 + 5.0))

    def ai_swipe_sync(self, u1: float, v1: float, u2: float, v2: float, ms: int = 300) -> tuple[bool, str]:
        return self._run_ai_coro(self._ai_swipe_async(u1, v1, u2, v2, ms), timeout=max(8.0, ms / 1000.0 + 5.0))

    def ai_pinch_sync(self, cx: float, cy: float, r1: float, r2: float, ms: int = 350) -> tuple[bool, str]:
        return self._run_ai_coro(self._ai_pinch_async(cx, cy, r1, r2, ms), timeout=max(8.0, ms / 1000.0 + 5.0))

    def ai_scroll_sync(self, u: float = 0.5, v: float = 0.5, wheel: int = -4, steps: int = 6, delay_ms: int = 35) -> tuple[bool, str]:
        return self._run_ai_coro(
            self._ai_scroll_async(u, v, wheel, steps, delay_ms),
            timeout=max(8.0, steps * delay_ms / 1000.0 + 5.0),
        )

    def ai_button_sync(
        self,
        button: int = 2,
        u: float | None = None,
        v: float | None = None,
        report: str = "rel",
        hold_ms: int = 85,
    ) -> tuple[bool, str]:
        return self._run_ai_coro(
            self._ai_button_async(button, u, v, report, hold_ms),
            timeout=max(8.0, hold_ms / 1000.0 + 5.0),
        )

    def ai_home_sync(self, method: str = "auto") -> tuple[bool, str]:
        return self._run_ai_coro(self._ai_home_async(method=method), timeout=8.0)

    # --- v3 Anti-Inertia Settle, OCR, Smart Tap/Toggle/Scroll, Clipboard, HID Keyboard & Batch ---

    def ai_clipboard_set(self, text: str) -> dict:
        res = self._ai_server.media_inbox.set_clipboard(text)
        self._log(f"[Clipboard] Đã nạp {res['length']} ký tự UTF-8 ({res['lan_url']}).")
        return res

    def ai_clipboard_get(self) -> dict:
        return self._ai_server.media_inbox.get_clipboard()

    def ai_wait_settled_sync(
        self,
        *,
        timeout: float = 3.5,
        stable_ms: int = 420,
        poll_ms: int = 110,
        max_diff: float = 0.004,
    ) -> dict:
        return wait_settled_frames(
            self.capture_ipad_screenshot,
            timeout=timeout,
            stable_ms=stable_ms,
            poll_ms=poll_ms,
            max_diff=max_diff,
        )

    def ai_ocr_sync(self, *, fresh: bool = True) -> dict:
        now = time.monotonic()
        if not fresh and self._last_ocr_result is not None and (now - self._last_ocr_ts) < 1.5:
            return dict(self._last_ocr_result, cached=True)
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "error": meta.get("error", "No mirror window")}
        res = self._ocr.recognize(img)
        if res.get("ok"):
            self._last_ocr_result = res
            self._last_ocr_ts = time.monotonic()
        return res

    # --- v4 Hard Safety Guardrails (TCC Modal, Danger Zone, 9:16 Preview QA, Account Lock, Music Filter) ---

    def ai_guard_screen_sync(self, *, include_preview: bool = False, fresh: bool = True) -> dict:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "error": meta.get("error", "No mirror window")}
        if not fresh and self._last_ocr_result is not None and (time.monotonic() - self._last_ocr_ts) < 1.5:
            ocr = dict(self._last_ocr_result, cached=True)
        else:
            ocr = self._ocr.recognize(img)
            if ocr.get("ok"):
                self._last_ocr_result = ocr
                self._last_ocr_ts = time.monotonic()
        modal = detect_system_blocking_modal(ocr)
        out: dict = {
            "ok": not modal.get("blocked", False),
            "capture_size": f"{img.width}x{img.height}",
            "stream_healthy": meta.get("stream_healthy"),
            "stream_state": meta.get("stream_state"),
            "blocking_modal": modal,
            "ocr": ocr,
        }
        if include_preview:
            out["preview_qa"] = inspect_preview_frame(img)
            if out["preview_qa"].get("shrunk"):
                out["ok"] = False
        if modal.get("blocked"):
            out["error"] = f"BLOCKING_MODAL ({modal.get('kind')}): {modal.get('hint')}"
            self._log(f"[Guard] Phát hiện popup chặn hệ thống ({modal.get('kind')}): {modal.get('title')}")
        return out

    def ai_check_preview_sync(self, *, save_path: str | None = None) -> dict:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "shrunk": False, "error": meta.get("error", "No mirror window")}
        qa = inspect_preview_frame(img)
        qa["capture_size"] = f"{img.width}x{img.height}"
        qa["stream_healthy"] = meta.get("stream_healthy")
        if save_path:
            out_p = Path(save_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_p, format="PNG")
            qa["saved_path"] = str(out_p)
        if qa.get("shrunk"):
            self._log(f"[Guard] CẢNH BÁO PREVIEW LỖI ({qa.get('kind')}): {qa.get('reason')}")
        else:
            self._log(
                f"[Guard] Preview 9:16 OK ({qa.get('content_width_ratio')}w x {qa.get('content_height_ratio')}h, "
                f"border={qa.get('border_uniformity')})."
            )
        return qa

    def ai_assert_account_sync(
        self,
        expected_handle: str,
        *,
        known_other_handles: list[str] | None = None,
        fresh: bool = True,
    ) -> dict:
        ocr = self.ai_ocr_sync(fresh=fresh)
        if not ocr.get("ok"):
            return {"ok": False, "matched": False, "error": ocr.get("error", "OCR failed")}
        modal = detect_system_blocking_modal(ocr)
        if modal.get("blocked"):
            return {
                "ok": False,
                "matched": False,
                "blocking_modal": modal,
                "error": f"BLOCKING_MODAL ({modal.get('kind')}): {modal.get('hint')}",
            }
        res = assert_account_handle(ocr, expected_handle, known_other_handles=known_other_handles)
        if not res.get("ok"):
            self._log(f"[Guard] Xác minh kênh thất bại: {res.get('error')}")
        return res

    def ai_check_music_sync(
        self,
        *,
        query: str = "",
        forbidden_words: list[str] | None = None,
        fresh: bool = True,
    ) -> dict:
        ocr = self.ai_ocr_sync(fresh=fresh)
        if not ocr.get("ok"):
            return {"ok": False, "error": ocr.get("error", "OCR failed"), "safe_candidates": [], "rejected": []}
        return inspect_music_candidates(ocr, query=query, forbidden_words=forbidden_words)

    def ai_check_tiktok_env_sync(self, *, fresh: bool = True) -> dict:
        img, meta = self.capture_ipad_screenshot()
        if img is None:
            return {"ok": False, "error": meta.get("error", "No mirror window")}
        if not fresh and self._last_ocr_result is not None and (time.monotonic() - self._last_ocr_ts) < 1.5:
            ocr = dict(self._last_ocr_result, cached=True)
        else:
            ocr = self._ocr.recognize(img)
            if ocr.get("ok"):
                self._last_ocr_result = ocr
                self._last_ocr_ts = time.monotonic()
        modal = detect_system_blocking_modal(ocr)
        tt_env = inspect_tiktok_environment(ocr)
        ok = (not modal.get("blocked", False)) and bool(tt_env.get("ok"))
        err = None
        if modal.get("blocked"):
            err = f"BLOCKING_MODAL ({modal.get('kind')}): {modal.get('hint')}"
        elif not tt_env.get("ok"):
            err = tt_env.get("error")
        return {
            "ok": ok,
            "capture_size": f"{img.width}x{img.height}",
            "stream_state": meta.get("stream_state"),
            "blocking_modal": modal,
            "tiktok_env": tt_env,
            "error": err,
        }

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
        fresh_ocr: bool = False,
    ) -> dict:
        if not force:
            ocr = self.ai_ocr_sync(fresh=fresh_ocr)
            if ocr.get("ok"):
                if check_modal:
                    modal = detect_system_blocking_modal(ocr)
                    if modal.get("blocked"):
                        self._log(f"[Guard] Chặn tap ({u:.3f},{v:.3f}) vì popup hệ thống ({modal.get('kind')}).")
                        return {
                            "ok": False,
                            "blocked": True,
                            "block_type": "blocking_modal",
                            "blocking_modal": modal,
                            "error": f"BLOCKED_BY_SYSTEM_MODAL ({modal.get('kind')}): {modal.get('hint')}",
                        }
                danger = check_danger_tap(ocr, u, v, extra_danger_labels=extra_danger_labels)
                if danger.get("blocked"):
                    self._log(f"[Guard] Chặn tap nguy hiểm ({u:.3f},{v:.3f}) trúng '{danger.get('label')}'.")
                    return {
                        "ok": False,
                        "blocked": True,
                        "block_type": "danger_zone",
                        "danger": danger,
                        "error": f"BLOCKED_DANGER_TAP ({danger.get('label')}): {danger.get('reason')}",
                    }
        ok, msg = self.ai_tap_sync(u, v, hold_ms=hold_ms, count=count)
        return {"ok": ok, "blocked": False, "x": u, "y": v, "message": msg}

    def ai_wait_for_text_sync(
        self,
        text: str,
        *,
        timeout: float = 10.0,
        interval: float = 0.45,
        gone: bool = False,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
    ) -> dict:
        query = str(text or "").strip()
        if not query:
            return {"ok": False, "error": "text is required"}
        timeout_s = max(0.2, min(60.0, float(timeout)))
        poll_s = max(0.12, min(5.0, float(interval)))
        t0 = time.monotonic()
        deadline = t0 + timeout_s
        last_err = ""
        scans = 0

        while True:
            scans += 1
            ocr = self.ai_ocr_sync(fresh=True)
            if not ocr.get("ok"):
                last_err = str(ocr.get("error") or "OCR failed")
            else:
                matches = find_text_matches(
                    ocr,
                    query,
                    exact=exact,
                    case_sensitive=case_sensitive,
                    region=region,
                )
                elapsed = round(time.monotonic() - t0, 3)
                if gone and not matches:
                    return {
                        "ok": True,
                        "gone": True,
                        "text": query,
                        "elapsed_sec": elapsed,
                        "scans": scans,
                    }
                if (not gone) and matches:
                    return {
                        "ok": True,
                        "found": True,
                        "text": query,
                        "match": matches[0],
                        "matches": matches,
                        "elapsed_sec": elapsed,
                        "scans": scans,
                        "engine": ocr.get("engine"),
                    }
            rem = deadline - time.monotonic()
            if rem <= 0:
                return {
                    "ok": False,
                    "found": False if not gone else True,
                    "gone": False if gone else None,
                    "text": query,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                    "scans": scans,
                    "error": last_err or (f"Text {query!r} did not disappear within {timeout_s:.1f}s" if gone else f"Text {query!r} not found within {timeout_s:.1f}s"),
                }
            time.sleep(min(poll_s, rem))

    def ai_tap_text_sync(
        self,
        text: str,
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
    ) -> dict:
        query = str(text or "").strip()
        if not query:
            return {"ok": False, "error": "text is required"}
        idx = max(0, int(index))
        t0 = time.monotonic()
        wait_res = self.ai_wait_for_text_sync(
            query,
            timeout=timeout,
            interval=0.35,
            gone=False,
            exact=exact,
            case_sensitive=case_sensitive,
            region=region,
        )
        if not wait_res.get("ok"):
            return wait_res
        matches = wait_res.get("matches") or []
        if idx >= len(matches):
            return {
                "ok": False,
                "error": f"Only {len(matches)} match(es) for {query!r}, requested index={idx}",
                "matches": matches,
            }
        chosen = matches[idx]
        settle_info = None
        if settle:
            settle_info = self.ai_wait_settled_sync(timeout=1.6, stable_ms=260, poll_ms=90)
            # If frames were actively moving while settling, refresh OCR once so we tap the settled box
            if settle_info.get("ok") and int(settle_info.get("frames", 0)) > 4:
                ocr2 = self.ai_ocr_sync(fresh=True)
                if ocr2.get("ok"):
                    m2 = find_text_matches(ocr2, query, exact=exact, case_sensitive=case_sensitive, region=region)
                    if idx < len(m2):
                        chosen = m2[idx]
                        matches = m2

        tx = max(0.005, min(0.995, round(float(chosen["cx"]) + float(offset_x), 4)))
        ty = max(0.005, min(0.995, round(float(chosen["cy"]) + float(offset_y), 4)))
        ok, msg = self.ai_tap_sync(tx, ty, hold_ms=hold_ms, count=count)
        return {
            "ok": ok,
            "tapped": [tx, ty],
            "x": tx,
            "y": ty,
            "match": chosen,
            "matches_count": len(matches),
            "settled": settle_info,
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "message": msg,
        }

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
    ) -> dict:
        query = str(label or "").strip()
        if not query:
            return {"ok": False, "error": "label is required"}
        wanted: str | None = None
        if target_state is not None and str(target_state).strip() != "":
            wanted = str(target_state).strip().lower()
            if wanted in ("true", "1", "enable", "enabled"):
                wanted = "on"
            elif wanted in ("false", "0", "disable", "disabled"):
                wanted = "off"
            if wanted not in ("on", "off"):
                return {"ok": False, "error": f"target_state must be 'on', 'off', or null (got {target_state!r})"}

        t0 = time.monotonic()
        deadline = t0 + max(0.2, min(30.0, float(timeout)))
        chosen = None
        img = None
        last_err = ""

        while True:
            cap_img, meta = self.capture_ipad_screenshot()
            if cap_img is None:
                last_err = meta.get("error", "No mirror window")
            else:
                ocr = self._ocr.recognize(cap_img)
                if not ocr.get("ok"):
                    last_err = str(ocr.get("error") or "OCR failed")
                else:
                    matches = find_text_matches(ocr, query, exact=exact, case_sensitive=case_sensitive, region=region)
                    if matches:
                        chosen = matches[0]
                        img = cap_img
                        break
            rem = deadline - time.monotonic()
            if rem <= 0:
                return {"ok": False, "error": last_err or f"Toggle label {query!r} not found within {timeout:.1f}s"}
            time.sleep(min(0.35, rem))

        assert img is not None and chosen is not None
        det = detect_toggle_state(img, chosen, toggle_x=toggle_x)
        if not det.get("found"):
            return {"ok": False, "label": query, "match": chosen, "error": det.get("error", "Toggle pill not detected")}

        before = str(det["state"])
        tx = float(det["cx"])
        ty = float(det["cy"])

        if wanted is not None and before == wanted:
            self._log(f"[AI] Toggle '{query}' đã ở trạng thái {before.upper()} (không cần bấm).")
            return {
                "ok": True,
                "label": query,
                "before": before,
                "after": before,
                "tapped": False,
                "changed": False,
                "matched_target": True,
                "x": tx,
                "y": ty,
                "confidence": det.get("confidence"),
                "match": chosen,
                "metrics": det.get("metrics"),
            }

        ok, msg = self.ai_tap_sync(tx, ty, hold_ms=85, count=1)
        if not ok:
            return {"ok": False, "label": query, "before": before, "tapped": False, "x": tx, "y": ty, "error": msg}

        time.sleep(0.45)
        self.ai_wait_settled_sync(timeout=1.5, stable_ms=260, poll_ms=90)
        img2, _meta2 = self.capture_ipad_screenshot()
        det2 = detect_toggle_state(img2, chosen, toggle_x=tx) if img2 is not None else {"found": False, "state": "unknown"}
        after = str(det2.get("state", "unknown"))
        matched_target = True if wanted is None else (after == wanted)
        self._log(f"[AI] Toggle '{query}' ({tx:.3f},{ty:.3f}): {before} -> {after} (target={wanted or 'flip'})")
        return {
            "ok": True,
            "label": query,
            "before": before,
            "after": after,
            "tapped": True,
            "changed": after != before,
            "matched_target": matched_target,
            "x": tx,
            "y": ty,
            "match": chosen,
            "before_metrics": det.get("metrics"),
            "after_metrics": det2.get("metrics"),
            "message": msg,
        }

    def ai_scroll_to_text_sync(
        self,
        text: str,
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
    ) -> dict:
        query = str(text or "").strip()
        if not query:
            return {"ok": False, "error": "text is required"}
        n_max = max(0, min(25, int(max_swipes)))
        dist = max(0.08, min(0.65, float(swipe_distance)))
        dir_low = str(direction or "down").strip().lower()
        t0 = time.monotonic()

        if y_start is not None and y_end is not None:
            sx1, sy1, sx2, sy2 = float(x), float(y_start), float(x), float(y_end)
        elif dir_low == "down":
            # Scroll down page -> finger swipes UP
            sy1 = min(0.80, 0.50 + dist / 2.0)
            sy2 = max(0.20, 0.50 - dist / 2.0)
            sx1 = sx2 = max(0.10, min(0.90, float(x)))
        elif dir_low == "up":
            # Scroll up page -> finger swipes DOWN
            sy1 = max(0.20, 0.50 - dist / 2.0)
            sy2 = min(0.80, 0.50 + dist / 2.0)
            sx1 = sx2 = max(0.10, min(0.90, float(x)))
        elif dir_low == "right":
            # Reveal content to the right -> finger swipes LEFT
            sx1 = min(0.85, 0.50 + dist / 2.0)
            sx2 = max(0.15, 0.50 - dist / 2.0)
            sy1 = sy2 = 0.50
        elif dir_low == "left":
            sx1 = max(0.15, 0.50 - dist / 2.0)
            sx2 = min(0.85, 0.50 + dist / 2.0)
            sy1 = sy2 = 0.50
        else:
            return {"ok": False, "error": f"Invalid direction: {direction!r} (use down|up|left|right)"}

        for attempt in range(n_max + 1):
            ocr = self.ai_ocr_sync(fresh=True)
            if not ocr.get("ok"):
                return {"ok": False, "found": False, "swipes": attempt, "error": ocr.get("error", "OCR failed")}
            matches = find_text_matches(ocr, query, exact=exact, case_sensitive=case_sensitive, region=region)
            if matches:
                chosen = matches[0]
                tap_res = None
                if tap:
                    ok_t, msg_t = self.ai_tap_sync(chosen["cx"], chosen["cy"], hold_ms=85, count=1)
                    tap_res = {"ok": ok_t, "x": chosen["cx"], "y": chosen["cy"], "message": msg_t}
                return {
                    "ok": True,
                    "found": True,
                    "swipes": attempt,
                    "match": chosen,
                    "matches_count": len(matches),
                    "tapped": bool(tap),
                    "tap_result": tap_res,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                }
            if attempt >= n_max:
                break
            ok_s, msg_s = self.ai_swipe_sync(sx1, sy1, sx2, sy2, ms=ms)
            if not ok_s:
                return {"ok": False, "found": False, "swipes": attempt, "error": msg_s}
            self.ai_wait_settled_sync(timeout=settle_timeout, stable_ms=420, poll_ms=110)

        return {
            "ok": False,
            "found": False,
            "swipes": n_max,
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "error": f"Text {query!r} not found after {n_max} {dir_low} swipe(s)",
        }

    def ai_hid_type_sync(self, text: str, delay_ms: int = 25, press_enter: bool = False) -> dict:
        if not self._loop or self._closing:
            return {"ok": False, "error": "Engine loop is not running"}
        timeout_s = max(10.0, len(str(text or "")) * max(25, int(delay_ms)) * 2.5 / 1000.0 + 6.0)
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._ai_hid_type_async(text, delay_ms=delay_ms, press_enter=press_enter),
                self._loop,
            )
            return fut.result(timeout=timeout_s)
        except Exception as exc:
            return {"ok": False, "error": f"hid_type error: {exc}"}

    def ai_hid_hotkey_sync(self, modifiers, key: str = "", hold_ms: int = 45) -> dict:
        if not self._loop or self._closing:
            return {"ok": False, "error": "Engine loop is not running"}
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._ai_hid_hotkey_async(modifiers, key=key, hold_ms=hold_ms),
                self._loop,
            )
            return fut.result(timeout=8.0)
        except Exception as exc:
            return {"ok": False, "error": f"hid_hotkey error: {exc}"}

    async def _ai_hid_type_async(self, text: str, delay_ms: int = 25, press_enter: bool = False) -> dict:
        ok, err = self._check_hid_ready()
        if not ok:
            return {"ok": False, "error": err}
        assert self._hid is not None and self._input_lock is not None
        if not self.config.enable_hid_keyboard or 5 not in self._hid.report_chars or self._hid.subscribed(5) == 0:
            return {
                "ok": False,
                "hid_keyboard_ready": False,
                "error": (
                    "BLE HID Keyboard (Report ID 5) is not enabled/subscribed. "
                    "Use /clipboard + iOS Sync Clipboard Shortcut (zero re-pair, full emoji/UTF-8) "
                    "or set enable_hid_keyboard=true in config.json and re-pair Bluetooth."
                ),
            }
        async with self._input_lock:
            sent_ok, sent_count, skipped = await self._hid.keyboard_type(
                text, delay_ms=delay_ms, press_enter=press_enter
            )
        self._record_input_activity()
        self._log(f"[AI] HID Keyboard gõ {sent_count} phím (skipped={len(skipped)}, enter={press_enter}).")
        return {
            "ok": sent_ok,
            "keys_sent": sent_count,
            "skipped": skipped,
            "press_enter": bool(press_enter),
            "delay_ms": int(delay_ms),
        }

    async def _ai_hid_hotkey_async(self, modifiers, key: str = "", hold_ms: int = 45) -> dict:
        ok, err = self._check_hid_ready()
        if not ok:
            return {"ok": False, "error": err}
        assert self._hid is not None and self._input_lock is not None
        if not self.config.enable_hid_keyboard or 5 not in self._hid.report_chars or self._hid.subscribed(5) == 0:
            return {
                "ok": False,
                "hid_keyboard_ready": False,
                "error": (
                    "BLE HID Keyboard (Report ID 5) is not enabled/subscribed. "
                    "Set enable_hid_keyboard=true in config.json and re-pair Bluetooth."
                ),
            }
        try:
            mod_mask, keycode = hidmod.parse_hotkey(modifiers, key)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        async with self._input_lock:
            sent_ok = await self._hid.keyboard_press(mod_mask, keycode, hold_ms=hold_ms)
        self._record_input_activity()
        self._log(f"[AI] HID Hotkey mod=0x{mod_mask:02x} key=0x{keycode:02x}")
        return {"ok": sent_ok, "modifiers": mod_mask, "keycode": keycode}

    def ai_batch_sync(self, steps: list) -> dict:
        """Execute a smart server-side batch macro mixing touch, settle, OCR, toggle, scroll, clipboard, and HID keys."""
        if not isinstance(steps, list):
            return {"ok": False, "error": "steps must be a JSON array"}
        results: list[dict] = []
        t0 = time.monotonic()

        for idx, step in enumerate(steps):
            if isinstance(step, list):
                if not step:
                    return {"ok": False, "failed_step": idx, "error": "Empty step list", "results": results}
                op = str(step[0]).strip().lower()
                sargs = step[1:]
                kw: dict = {}
            elif isinstance(step, dict):
                op = str(step.get("op") or step.get("action") or "").strip().lower()
                sargs = []
                kw = step
            else:
                return {"ok": False, "failed_step": idx, "error": f"Invalid step #{idx}", "results": results}

            cont = bool(kw.get("continue_on_error", False))
            try:
                res = self._exec_batch_step(op, sargs, kw)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            entry = {"step": idx, "op": op, **res}
            results.append(entry)
            if not res.get("ok", True) and not cont:
                return {
                    "ok": False,
                    "executed": len(results),
                    "failed_step": idx,
                    "error": res.get("error") or res.get("message") or f"Step #{idx} ({op}) failed",
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                    "results": results,
                }

        return {
            "ok": True,
            "executed": len(results),
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "results": results,
        }

    def _exec_batch_step(self, op: str, sargs: list, kw: dict) -> dict:
        if op == "sleep":
            if sargs:
                sec = float(sargs[0])
            elif kw.get("ms") is not None and kw.get("sec") is None:
                sec = float(kw["ms"]) / 1000.0
            else:
                sec = float(kw.get("sec", 0.5))
            sec = max(0.0, min(60.0, sec))
            time.sleep(sec)
            return {"ok": True, "sec": round(sec, 4)}
        if op == "tap":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 85))
            count = int(sargs[3] if len(sargs) > 3 else kw.get("count", 1))
            if kw.get("safe_guard"):
                return self.ai_safe_tap_sync(
                    x,
                    y,
                    hold_ms=hold,
                    count=count,
                    force=bool(kw.get("force", False)),
                    check_modal=bool(kw.get("check_modal", True)),
                    extra_danger_labels=kw.get("danger_labels"),
                    fresh_ocr=bool(kw.get("fresh_ocr", False)),
                )
            ok, msg = self.ai_tap_sync(x, y, hold_ms=hold, count=count)
            return {"ok": ok, "message": msg}
        if op == "safe_tap":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 85))
            count = int(sargs[3] if len(sargs) > 3 else kw.get("count", 1))
            return self.ai_safe_tap_sync(
                x,
                y,
                hold_ms=hold,
                count=count,
                force=bool(kw.get("force", False)),
                check_modal=bool(kw.get("check_modal", True)),
                extra_danger_labels=kw.get("danger_labels"),
                fresh_ocr=bool(kw.get("fresh_ocr", True)),
            )
        if op == "check_preview":
            return self.ai_check_preview_sync(save_path=kw.get("out"))
        if op == "check_modal":
            return self.ai_guard_screen_sync(include_preview=False, fresh=bool(kw.get("fresh", True)))
        if op == "assert_account":
            exp = str(sargs[0] if sargs else kw.get("expected", kw.get("account", "")))
            return self.ai_assert_account_sync(
                exp,
                known_other_handles=kw.get("known_other_handles"),
                fresh=bool(kw.get("fresh", True)),
            )
        if op == "check_music":
            q = str(sargs[0] if sargs else kw.get("query", ""))
            return self.ai_check_music_sync(
                query=q,
                forbidden_words=kw.get("forbidden_words"),
                fresh=bool(kw.get("fresh", True)),
            )
        if op == "check_tiktok_env":
            return self.ai_check_tiktok_env_sync(fresh=bool(kw.get("fresh", True)))
        if op == "long_press":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 700))
            ok, msg = self.ai_tap_sync(x, y, hold_ms=hold, count=1)
            return {"ok": ok, "message": msg}
        if op == "swipe":
            if len(sargs) >= 4:
                x1, y1, x2, y2 = (float(sargs[i]) for i in range(4))
                ms = int(sargs[4]) if len(sargs) > 4 else int(kw.get("ms", 300))
            else:
                x1, y1, x2, y2 = float(kw["x1"]), float(kw["y1"]), float(kw["x2"]), float(kw["y2"])
                ms = int(kw.get("ms", 300))
            ok, msg = self.ai_swipe_sync(x1, y1, x2, y2, ms=ms)
            out: dict = {"ok": ok, "message": msg}
            if ok and kw.get("settle"):
                out["settled"] = self.ai_wait_settled_sync(timeout=float(kw.get("settle_timeout", 2.5)))
            return out
        if op == "scroll":
            wheel = int(sargs[0] if len(sargs) > 0 else kw["wheel"])
            steps = int(sargs[1] if len(sargs) > 1 else kw.get("steps", 6))
            ok, msg = self.ai_scroll_sync(
                float(kw.get("x", 0.5)),
                float(kw.get("y", 0.5)),
                wheel=wheel,
                steps=steps,
                delay_ms=int(kw.get("delay_ms", 35)),
            )
            return {"ok": ok, "message": msg}
        if op == "pinch":
            ok, msg = self.ai_pinch_sync(
                float(kw.get("cx", 0.5)),
                float(kw.get("cy", 0.5)),
                float(kw.get("r1", 0.12)),
                float(kw.get("r2", 0.35)),
                ms=int(kw.get("ms", 350)),
            )
            return {"ok": ok, "message": msg}
        if op == "button":
            btn = int(sargs[0] if len(sargs) > 0 else kw.get("button", 2))
            ok, msg = self.ai_button_sync(
                btn,
                u=float(kw["x"]) if kw.get("x") is not None else None,
                v=float(kw["y"]) if kw.get("y") is not None else None,
                report=str(kw.get("report", "abs")),
                hold_ms=int(kw.get("hold_ms", 85)),
            )
            return {"ok": ok, "message": msg}
        if op == "home":
            ok, msg = self.ai_home_sync(method=str(kw.get("method", "auto")))
            return {"ok": ok, "message": msg}
        if op == "wake":
            ok, msg = self._run_ai_coro(self._wake_screen_async())
            return {"ok": ok, "message": msg}
        if op == "unlock":
            pin = str(sargs[0] if sargs else kw.get("pin", ""))
            ok, msg = self._run_ai_coro(self._unlock_async(pin), timeout=15.0)
            return {"ok": ok, "message": msg}
        if op == "wait_settled":
            return self.ai_wait_settled_sync(
                timeout=float(sargs[0] if sargs else kw.get("timeout", 3.5)),
                stable_ms=int(kw.get("stable_ms", 420)),
                poll_ms=int(kw.get("poll_ms", 110)),
                max_diff=float(kw.get("max_diff", 0.004)),
            )
        if op == "ocr":
            return self.ai_ocr_sync(fresh=bool(kw.get("fresh", True)))
        if op == "tap_text":
            txt = str(sargs[0] if sargs else kw["text"])
            return self.ai_tap_text_sync(
                txt,
                index=int(kw.get("index", 0)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                timeout=float(kw.get("timeout", 5.0)),
                offset_x=float(kw.get("offset_x", 0.0)),
                offset_y=float(kw.get("offset_y", 0.0)),
                region=kw.get("region"),
                settle=bool(kw.get("settle", True)),
                hold_ms=int(kw.get("hold_ms", 85)),
                count=int(kw.get("count", 1)),
            )
        if op == "tap_toggle":
            lbl = str(sargs[0] if len(sargs) > 0 else kw["label"])
            tgt = sargs[1] if len(sargs) > 1 else kw.get("target_state", kw.get("state"))
            return self.ai_tap_toggle_sync(
                lbl,
                target_state=tgt,
                toggle_x=float(kw["toggle_x"]) if kw.get("toggle_x") is not None else None,
                timeout=float(kw.get("timeout", 5.0)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                region=kw.get("region"),
            )
        if op == "wait_for_text":
            txt = str(sargs[0] if sargs else kw["text"])
            return self.ai_wait_for_text_sync(
                txt,
                timeout=float(kw.get("timeout", 10.0)),
                interval=float(kw.get("interval", 0.45)),
                gone=bool(kw.get("gone", False)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                region=kw.get("region"),
            )
        if op == "scroll_to_text":
            txt = str(sargs[0] if sargs else kw["text"])
            return self.ai_scroll_to_text_sync(
                txt,
                direction=str(kw.get("direction", "down")),
                max_swipes=int(kw.get("max_swipes", 8)),
                swipe_distance=float(kw.get("swipe_distance", 0.28)),
                x=float(kw.get("x", 0.5)),
                y_start=float(kw["y_start"]) if kw.get("y_start") is not None else None,
                y_end=float(kw["y_end"]) if kw.get("y_end") is not None else None,
                tap=bool(kw.get("tap", False)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                region=kw.get("region"),
                settle_timeout=float(kw.get("settle_timeout", 2.5)),
                ms=int(kw.get("ms", 340)),
            )
        if op == "hid_type":
            txt = str(sargs[0] if sargs else kw["text"])
            return self.ai_hid_type_sync(
                txt,
                delay_ms=int(kw.get("delay_ms", 25)),
                press_enter=bool(kw.get("press_enter", kw.get("enter", False))),
            )
        if op == "hid_hotkey":
            if sargs:
                mods = sargs[0]
                key = str(sargs[1]) if len(sargs) > 1 else ""
            else:
                mods = kw.get("combo") or kw.get("modifiers") or ""
                key = str(kw.get("key", ""))
            return self.ai_hid_hotkey_sync(mods, key=key, hold_ms=int(kw.get("hold_ms", 45)))
        if op == "clipboard":
            txt = str(sargs[0] if sargs else kw.get("text", ""))
            return self.ai_clipboard_set(txt)
        if op == "screenshot":
            img, meta = self.capture_ipad_screenshot()
            if img is None:
                return {"ok": False, "error": meta.get("error", "No mirror window")}
            from ai_server import LAST_SCREEN_PATH

            out_path = Path(str(sargs[0] if sargs else kw.get("out", LAST_SCREEN_PATH)))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path, format="PNG")
            return {"ok": True, "path": str(out_path), "width": img.width, "height": img.height}
        return {"ok": False, "error": f"Unsupported batch op: {op!r}"}

    def _check_hid_ready(self) -> tuple[bool, str]:
        if self._status.mode != "remote":
            return False, "App is in Charging Mode (not Remote)"
        if not self._hid:
            return False, "Bluetooth HID service is not built"
        reps = self._hid_reports_dict()
        if reps["1"] == 0 and reps["2"] == 0 and reps["3"] == 0:
            return False, "Bluetooth HID is not subscribed by device (hid_subscribed=0)"
        return True, ""

    # --- Unified Pointer / Relative Mouse Helpers ----------------------------

    def _abs_unit_to_axis(self, u: float, v: float) -> tuple[int, int]:
        """Convert normalized screenshot (0..1) coords to Report ID 3 axis (0..10000),
        compensating for iOS 26 AssistiveTouch 'Perform Touch Gestures' inset scale on iPhone."""
        prof = self.resolved_device_profile()
        if prof.startswith("iphone"):
            default_s = 1.0 if prof == "iphone_se" else 0.93
            sx = max(0.75, min(1.25, float(self.config.abs_scale_x or default_s)))
            sy = max(0.75, min(1.25, float(self.config.abs_scale_y or default_s)))
            u = max(0.002, min(0.998, u / sx))
            v = max(0.002, min(0.998, v / sy))
        return unit_to_axis(u, v)

    def _mouse_range(self) -> tuple[float, float]:
        rx = float(self.config.mouse_range_x)
        ry = float(self.config.mouse_range_y)
        vsize = self._ux.video_size if self._ux else None
        if vsize and vsize[0] > vsize[1]:
            return ry, rx
        return rx, ry

    async def _mouse_move_to_unit(
        self,
        u: float,
        v: float,
        *,
        force_home: bool = False,
        buttons: int = 0,
        step_override: int | None = None,
        delay_override: float | None = None,
    ) -> None:
        assert self._hid is not None
        u = max(0.0, min(1.0, u))
        v = max(0.0, min(1.0, v))
        now = time.monotonic()
        if buttons == 0 and (force_home or self._mouse_pos is None or (now - self._mouse_last_ts) > 2.5):
            await self._hid.mouse_home()
            self._mouse_pos = (0.0, 0.0)
        cur_u, cur_v = self._mouse_pos if self._mouse_pos is not None else (0.0, 0.0)
        rx, ry = self._mouse_range()
        dx = (u - cur_u) * rx
        dy = (v - cur_v) * ry
        step = step_override if step_override is not None else int(self.config.mouse_step)
        delay = delay_override if delay_override is not None else (float(self.config.mouse_step_delay_ms) / 1000.0)
        await self._hid.mouse_move_linear(dx, dy, buttons=buttons, max_step=step, delay=delay)
        self._mouse_pos = (u, v)
        self._mouse_last_ts = time.monotonic()

    # --- TouchBridge delegate methods (for human mouse over embedded/mirror window) ---

    def bridge_is_ready(self) -> bool:
        return self._hid_subscribed_total() > 0

    async def bridge_pointer_move(
        self,
        u: float,
        v: float,
        nx: int,
        ny: int,
        *,
        rot: int = 0,
        pinch: bool = False,
        is_down: bool = False,
    ) -> None:
        if not self._hid:
            return
        mode = self.resolved_input_mode()
        if mode == "touch":
            if pinch:
                from geometry import mirror_point

                mx, my = mirror_point(nx, ny)
                await self._hid._touch([(0, nx, ny), (1, mx, my)])
            else:
                await self._hid.touch_down(nx, ny)
            return

        if mode == "abs_mouse":
            ax, ay = self._abs_unit_to_axis(u, v)
            if is_down:
                # For live interactive click/drag, use quick 35ms settle so dragging feels snappy
                await self._hid.abs_mouse_down(ax, ay, buttons=1, settle_s=0.035)
            else:
                await self._hid.abs_mouse_move(ax, ay, buttons=1)
            return

        # iphone_mouse (Report ID 1)
        if is_down:
            await self._mouse_move_to_unit(u, v, force_home=(self._mouse_pos is None), buttons=0)
            await asyncio.sleep(0.015)
            await self._hid.mouse_buttons(1)
            self._mouse_buttons_down = 1
        else:
            await self._mouse_move_to_unit(u, v, force_home=False, buttons=1, step_override=20, delay_override=0.004)

    async def bridge_pointer_up(self) -> None:
        if not self._hid:
            return
        mode = self.resolved_input_mode()
        if mode == "touch":
            await self._hid.touch_up()
        elif mode == "abs_mouse":
            await self._hid.abs_mouse_up()
        else:
            await self._hid.mouse_buttons(0)
            self._mouse_buttons_down = 0

    async def bridge_send_home(self) -> None:
        await self._send_home_async()

    # --- High-level AI actions (unified across touch / abs_mouse / iphone_mouse) ---

    async def _ai_tap_async(self, u: float, v: float, hold_ms: int, count: int) -> tuple[bool, str]:
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        assert self._hid is not None
        assert self._input_lock is not None
        u = max(0.002, min(0.998, u))
        v = max(0.002, min(0.998, v))
        hold_s = max(0.05, min(3.0, hold_ms / 1000.0))
        mode = self.resolved_input_mode()
        rot = self._effective_rot()

        async with self._input_lock:
            if mode == "iphone_mouse":
                await self._mouse_move_to_unit(u, v, force_home=True, buttons=0)
                await asyncio.sleep(0.03)
                for i in range(count):
                    await self._hid.mouse_click(buttons=1, hold_ms=int(hold_s * 1000))
                    if i + 1 < count:
                        await asyncio.sleep(0.08)
                detail = f"mode=iphone_mouse ({u:.3f},{v:.3f}) range=({self._mouse_range()[0]:.0f}x{self._mouse_range()[1]:.0f})"
            elif mode == "abs_mouse":
                nx, ny = self._abs_unit_to_axis(u, v)
                for i in range(count):
                    await self._hid.abs_mouse_tap(nx, ny, hold_ms=int(hold_s * 1000))
                    if i + 1 < count:
                        await asyncio.sleep(0.08)
                detail = f"mode=abs_mouse ({u:.3f},{v:.3f}) -> ({nx},{ny})"
            else:
                nx, ny = unit_to_axis(*rotate_unit(u, v, rot))
                for i in range(count):
                    await self._hid.touch_down(nx, ny)
                    await asyncio.sleep(hold_s)
                    await self._hid.touch_up()
                    if i + 1 < count:
                        await asyncio.sleep(0.08)
                detail = f"mode=touch ({u:.3f},{v:.3f}) -> ({nx},{ny}) rot={rot}°"

        self._record_input_activity()
        if self._bridge is not None:
            self._bridge.gestures += count
        self._log(f"[AI] Chạm {detail} x{count}")
        return True, f"Tapped {detail}"

    async def _ai_swipe_async(self, u1: float, v1: float, u2: float, v2: float, ms: int) -> tuple[bool, str]:
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        assert self._hid is not None
        assert self._input_lock is not None
        u1, v1 = max(0.002, min(0.998, u1)), max(0.002, min(0.998, v1))
        u2, v2 = max(0.002, min(0.998, u2)), max(0.002, min(0.998, v2))
        ms = max(80, min(2500, ms))
        steps = max(8, min(50, ms // 16))
        mode = self.resolved_input_mode()
        rot = self._effective_rot()

        async with self._input_lock:
            if mode == "iphone_mouse":
                await self._mouse_move_to_unit(u1, v1, force_home=True, buttons=0)
                await asyncio.sleep(0.03)
                await self._hid.mouse_buttons(1)
                await asyncio.sleep(0.04)
                rx, ry = self._mouse_range()
                total_dx = (u2 - u1) * rx
                total_dy = (v2 - v1) * ry
                dt = max(0.006, (ms / 1000.0) / steps)
                sent_x = 0
                sent_y = 0
                for i in range(1, steps + 1):
                    tx = int(round(total_dx * i / steps))
                    ty = int(round(total_dy * i / steps))
                    dx = tx - sent_x
                    dy = ty - sent_y
                    sent_x = tx
                    sent_y = ty
                    if dx or dy:
                        await self._hid.mouse_move_linear(dx, dy, buttons=1, max_step=int(self.config.mouse_step), delay=0.004)
                    await asyncio.sleep(dt)
                await asyncio.sleep(0.035)
                await self._hid.mouse_buttons(0)
                self._mouse_pos = (u2, v2)
                self._mouse_last_ts = time.monotonic()
                detail = f"mode=iphone_mouse ({u1:.2f},{v1:.2f}) -> ({u2:.2f},{v2:.2f}) {ms}ms"
            elif mode == "abs_mouse":
                x1, y1 = self._abs_unit_to_axis(u1, v1)
                x2, y2 = self._abs_unit_to_axis(u2, v2)
                await self._hid.abs_mouse_swipe(x1, y1, x2, y2, ms=ms, steps=steps)
                detail = f"mode=abs_mouse ({u1:.2f},{v1:.2f}) -> ({u2:.2f},{v2:.2f}) {ms}ms"
            else:
                x1, y1 = unit_to_axis(*rotate_unit(u1, v1, rot))
                x2, y2 = unit_to_axis(*rotate_unit(u2, v2, rot))
                await self._hid.swipe(x1, y1, x2, y2, ms=ms, steps=steps)
                detail = f"mode=touch ({u1:.2f},{v1:.2f}) -> ({u2:.2f},{v2:.2f}) {ms}ms rot={rot}°"

        self._record_input_activity()
        if self._bridge is not None:
            self._bridge.gestures += 1
        self._log(f"[AI] Vuốt {detail}")
        return True, f"Swiped {detail}"

    async def _ai_pinch_async(self, cx: float, cy: float, r1: float, r2: float, ms: int) -> tuple[bool, str]:
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        assert self._hid is not None
        if self._hid.subscribed(2) == 0:
            return False, "Pinch requires Report ID 2 (Touch Digitizer)"
        rot = self._effective_rot()
        ms = max(120, min(2000, ms))
        steps = max(10, min(40, ms // 18))
        dt = (ms / 1000.0) / steps
        for i in range(steps + 1):
            t = i / steps
            r = r1 + (r2 - r1) * t
            p1 = unit_to_axis(*rotate_unit(max(0.002, min(0.998, cx - r)), max(0.002, min(0.998, cy)), rot))
            p2 = unit_to_axis(*rotate_unit(max(0.002, min(0.998, cx + r)), max(0.002, min(0.998, cy)), rot))
            await self._hid._touch([(0, p1[0], p1[1]), (1, p2[0], p2[1])])
            await asyncio.sleep(dt)
        await self._hid.touch_up()
        self._record_input_activity()
        if self._bridge is not None:
            self._bridge.gestures += 1
        self._log(f"[AI] Zoom 2 ngón ({r1:.2f} -> {r2:.2f}) rot={rot}°")
        return True, f"Pinched {r1:.2f} -> {r2:.2f}"

    async def _ai_scroll_async(self, u: float, v: float, wheel: int, steps: int, delay_ms: int) -> tuple[bool, str]:
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        assert self._hid is not None
        assert self._input_lock is not None
        u = max(0.02, min(0.98, float(u)))
        v = max(0.02, min(0.98, float(v)))
        wheel = max(-127, min(127, int(wheel)))
        steps = max(1, min(40, int(steps)))
        delay_s = max(0.012, min(0.25, int(delay_ms) / 1000.0))
        mode = self.resolved_input_mode()
        if wheel == 0:
            return False, "wheel must be non-zero"

        if mode == "touch":
            # Translate wheel scroll to touch swipe on iPad
            dy_unit = max(-0.45, min(0.45, wheel * steps * 0.012))
            v1 = max(0.15, min(0.85, v))
            v2 = max(0.10, min(0.90, v1 + dy_unit))
            return await self._ai_swipe_async(u, v1, u, v2, ms=320)

        if self._hid.subscribed(1) == 0:
            return False, "Mouse wheel scroll requires Report ID 1 (Rel Mouse)"

        async with self._input_lock:
            # Position pointer over the target scroll view so iOS routes wheel events to it
            if mode == "abs_mouse" and self._hid.subscribed(3) > 0:
                nx, ny = unit_to_axis(u, v)
                await self._hid.abs_mouse_move(nx, ny, buttons=0)
                await asyncio.sleep(0.06)
            else:
                await self._mouse_move_to_unit(u, v, force_home=False, buttons=0)
                await asyncio.sleep(0.04)
            await self._hid.mouse_scroll(wheel=wheel, steps=steps, delay=delay_s)

        self._record_input_activity()
        if self._bridge is not None:
            self._bridge.gestures += 1
        detail = f"wheel={wheel} x{steps} at ({u:.2f},{v:.2f}) mode={mode}"
        self._log(f"[AI] Cuộn chuột {detail}")
        return True, f"Scrolled {detail}"

    async def _ai_button_async(
        self,
        button: int,
        u: float | None,
        v: float | None,
        report: str,
        hold_ms: int,
    ) -> tuple[bool, str]:
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        assert self._hid is not None
        assert self._input_lock is not None
        btn = int(button)
        mask_map = {1: 1, 2: 2, 3: 4}
        mask = mask_map.get(btn, btn if btn in (1, 2, 4) else 0)
        if mask == 0:
            return False, "button must be 1, 2, or 3"
        rep = (report or "rel").lower().strip()
        hold_ms = max(40, min(1500, int(hold_ms)))

        async with self._input_lock:
            if u is not None and v is not None and self._hid.subscribed(3) > 0:
                nx, ny = unit_to_axis(max(0.002, min(0.998, float(u))), max(0.002, min(0.998, float(v))))
                await self._hid.abs_mouse_move(nx, ny, buttons=0)
                await asyncio.sleep(0.08)
            if rep in ("rel", "both") and self._hid.subscribed(1) > 0:
                await self._hid.mouse_click(buttons=mask, hold_ms=hold_ms)
            if rep == "both":
                await asyncio.sleep(0.08)
            if rep in ("abs", "both") and self._hid.subscribed(3) > 0:
                ax, ay = self._hid._abs_pos
                await self._hid.abs_mouse_click(ax, ay, buttons=mask, hold_ms=hold_ms)

        self._record_input_activity()
        if self._bridge is not None:
            self._bridge.gestures += 1
        detail = f"button={btn} (mask={mask}) report={rep} hold={hold_ms}ms"
        self._log(f"[AI] Nhấn nút chuột {detail}")
        return True, f"Clicked {detail}"

    async def _ai_home_async(self, method: str = "auto") -> tuple[bool, str]:
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        await self._send_home_async(method=method)
        return True, f"Sent Home gesture (mode={self.resolved_input_mode()}, method={method})"

    async def _hid_test_async(self, body: dict) -> tuple[bool, str]:
        """Low-level BLE HID diagnostic endpoint for live testing Report IDs 1, 2, 3."""
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        assert self._hid is not None
        action = str(body.get("action", "")).lower()
        reps = self._hid_reports_dict()
        if action == "rel_home":
            await self._hid.mouse_home()
            self._mouse_pos = (0.0, 0.0)
            self._mouse_last_ts = time.monotonic()
            return True, f"rel_home done reps={reps}"
        if action == "rel_move":
            dx = float(body.get("dx", 50))
            dy = float(body.get("dy", 50))
            step = int(body.get("step", self.config.mouse_step))
            delay = float(body.get("delay_ms", self.config.mouse_step_delay_ms)) / 1000.0
            buttons = int(body.get("buttons", 0))
            await self._hid.mouse_move_linear(dx, dy, buttons=buttons, max_step=step, delay=delay)
            return True, f"rel_move dx={dx} dy={dy} step={step} reps={reps}"
        if action == "rel_click":
            buttons = int(body.get("buttons", 1))
            hold_ms = int(body.get("hold_ms", 80))
            await self._hid.mouse_click(buttons=buttons, hold_ms=hold_ms)
            return True, f"rel_click buttons={buttons} hold={hold_ms}ms reps={reps}"
        if action == "abs_move":
            x = int(body.get("x", 5000))
            y = int(body.get("y", 5000))
            await self._hid.abs_mouse_move(x, y, buttons=int(body.get("buttons", 0)))
            return True, f"abs_move ({x},{y}) reps={reps}"
        if action == "abs_tap":
            x = int(body.get("x", 5000))
            y = int(body.get("y", 5000))
            buttons = int(body.get("buttons", 1))
            await self._hid.abs_mouse_click(x, y, buttons=buttons, hold_ms=int(body.get("hold_ms", 85)))
            return True, f"abs_tap ({x},{y}) buttons={buttons} reps={reps}"
        if action == "touch_tap":
            x = int(body.get("x", 5000))
            y = int(body.get("y", 5000))
            await self._hid.tap(x, y, hold_ms=int(body.get("hold_ms", 85)))
            return True, f"touch_tap ({x},{y}) reps={reps}"
        if action == "consumer_home":
            sent = await self._hid.consumer_home()
            return sent, f"consumer_home sent={sent} reps={reps}"
        if action == "wheel":
            wheel = int(body.get("wheel", body.get("dy", -4)))
            steps = int(body.get("steps", 6))
            delay = float(body.get("delay_ms", 35)) / 1000.0
            await self._hid.mouse_scroll(wheel=wheel, steps=steps, delay=delay)
            return True, f"wheel={wheel} steps={steps} reps={reps}"
        return False, f"Unknown hid_test action: {action}"

    # --- Async internals -----------------------------------------------------

    async def _ensure_hid_built(self) -> bool:
        adapter = await BluetoothAdapter.get_default_async()
        ok = adapter is not None and bool(adapter.is_low_energy_supported) and bool(adapter.is_peripheral_role_supported)
        with self._lock:
            self._status.bt_adapter_ok = ok
        if not ok:
            self._log("LỖI: Card Bluetooth PC không bật hoặc không hỗ trợ BLE Peripheral.")
            self._set_banner("Bluetooth PC chưa bật hoặc không hỗ trợ chế độ chuột cảm ứng.", "error")
            return False
        if not self._hid_built or self._hid is None:
            kb_enabled = bool(self.config.enable_hid_keyboard)
            self._hid = hidmod.HidPeripheral(asyncio.get_running_loop(), enable_keyboard=kb_enabled)
            await self._hid.build()
            self._apply_hid_target_ble()
            self._hid_built = True
            kb_tag = ", ID5 Keyboard" if kb_enabled else ""
            ble_tag = f", khóa riêng BLE={self.config.ipad_ble_address}" if self.config.ipad_ble_address else ""
            self._log(f"Đã khởi tạo dịch vụ BLE HID (0x1812: ID1 Rel Mouse, ID2 Touch, ID3 Abs Mouse, ID4 AC Home{kb_tag}{ble_tag}).")
        else:
            self._apply_hid_target_ble()
        return True

    async def _check_bt_paired(self) -> bool:
        addr = parse_bt_mac(self.config.ipad_bt_address)
        if addr is None:
            return False
        try:
            dev = await BluetoothDevice.from_bluetooth_address_async(addr)
            if dev is not None:
                paired = bool(dev.device_information.pairing.is_paired)
                if (
                    dev.name
                    and not self.config.ipad_name
                    and dev.name.strip().lower() not in ("iphone", "ipad")
                    and not dev.name.startswith("Bluetooth ")
                ):
                    self.config.ipad_name = dev.name
                return paired
        except Exception:
            pass
        return False

    def _build_uxplay_args(self, decoder_override: str | None = None) -> tuple[list[str], str, str]:
        extra_args: list[str] = []
        lan_ip = get_lan_ipv4()
        if lan_ip:
            extra_args.extend(["-i", lan_ip])
        reset_sec = max(8, min(30, int(self.config.airplay_reset_sec or 12)))
        # Omit -nohold: iOS 26 sends two overlapping GET /info sockets ~36ms apart during AirPlay
        # discovery/handshake, and -nohold triggers 'video_reset: type = NoHold' aborting the stream.
        extra_args.extend(["-reset", str(reset_sec), "-nofreeze", "-p"])

        override_clean = (decoder_override or "").strip().lower()
        if override_clean == "d3d11":
            self._ux_auto_fallback_avdec = False
        dec = override_clean or (self.config.airplay_decoder or "auto").lower()
        if dec == "auto":
            dec = self._preferred_auto_decoder()
        if dec == "avdec":
            extra_args.append("-avdec")
        else:
            # Explicit d3d11download before UxPlay's built-in CPU videoscale prevents D3D11Memory <->
            # system-memory renegotiation stalls during IG Reel SPS/PPS & resolution transitions.
            extra_args.extend(["-vd", "d3d11h264dec compliance=flexible", "-vc", "d3d11convert ! d3d11download"])

        extra_args.extend(["-fps", str(self.config.fps)])
        if self.config.audio_off:
            extra_args.extend(["-as", "0"])
        return extra_args, lan_ip, dec

    def _spawn_uxplay_sync(self, decoder_override: str | None = None) -> tuple[bool, str]:
        exe = Path(self.config.uxplay_exe)
        if not exe.exists():
            return False, f"Không tìm thấy uxplay.exe tại: {exe}"

        if self._ux is not None:
            try:
                self._ux.stop()
            except Exception:
                pass
            self._ux = None

        # Ensure no orphan uxplay.exe is squatting on TCP/UDP port 7000
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "uxplay.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,
                timeout=3,
            )
            time.sleep(0.2)
        except Exception:
            pass

        extra_args, lan_ip, dec = self._build_uxplay_args(decoder_override=decoder_override)
        airplay_name = (self.config.airplay_name or "iPadMirror").strip()
        self._ux_decoder_active = dec
        self._ux = mt.UxPlayProcess(
            exe=exe,
            name=airplay_name,
            sink="d3d11videosink",
            extra=extra_args,
            log_path=Path(__file__).resolve().parent / "uxplay.log",
            verbose=False,
            debug_level=1,
        )
        self._ux.start()
        self._ux_had_window = False
        self._ux_window_opened_ts = 0.0
        self._ux_window_lost_ts = None
        self._ux_zombie_since = None
        self._ux_last_restart_ts = time.monotonic()
        self._reset_visual_tracking()

        if lan_ip:
            self._start_ble_beacon(lan_ip, 7000)

        msg = (
            f"Đã bật AirPlay '{airplay_name}' (PID {self._ux.pid}, {self.config.fps} FPS, "
            f"decoder={dec}, audio={'off' if self.config.audio_off else 'on'}, "
            f"-reset {self.config.airplay_reset_sec}, LAN={lan_ip or 'auto'})."
        )
        self._log(msg)
        return True, msg

    async def _restart_airplay_async(
        self,
        reason: str = "",
        decoder: str | None = None,
        audio_off: bool | None = None,
        save: bool = False,
    ) -> tuple[bool, str]:
        assert self._op_lock is not None
        async with self._op_lock:
            with self._lock:
                if self._status.mode != "remote":
                    return False, "Cannot restart AirPlay while not in remote mode"
            if audio_off is not None:
                self.config.audio_off = bool(audio_off)
            if decoder and str(decoder).lower() in ("auto", "d3d11", "avdec") and save:
                self.config.airplay_decoder = str(decoder).lower()
                self.config.low_latency_gpu = self.config.airplay_decoder != "avdec"
            if save:
                self.config.save()
            self._log(f"Đang khởi động lại UxPlay AirPlay ({reason or 'reset'}) — giữ nguyên kết nối Bluetooth...")
            ok, msg = self._spawn_uxplay_sync(decoder_override=decoder)
            if ok:
                self._ux_restarts += 1
                if self._bridge is not None and self._ux is not None:
                    self._bridge.find_window = self._ux.find_window
                    self._bridge.get_video_size = lambda: self._ux.video_size if self._ux else None
                with self._lock:
                    self._status.uxplay_up = True
                    self._status.uxplay_pid = self._ux.pid if self._ux else None
                    self._status.airplay_window = False
                    self._status.airplay_decoder_active = self._ux_decoder_active
                    self._status.airplay_restarts = self._ux_restarts
                    self._status.stream_healthy = False
                    self._status.stream_state = "idle"
                    self._status.same_frame_streak = 0
                    self._status.freeze_count = self._ux_freeze_count
                self._refresh_helpful_banner()
            return ok, msg

    async def _start_remote_async(self, auto_pair_if_needed: bool = True) -> None:
        assert self._op_lock is not None
        async with self._op_lock:
            with self._lock:
                if self._status.mode in ("remote", "starting"):
                    return
                self._status.mode = "starting"

            self._set_banner("Đang bật Bluetooth cảm ứng và bộ nhận màn hình AirPlay...", "info")
            self._log(f"Bắt đầu chế độ Điều khiển ({self.config.ipad_name}, profile={self.resolved_device_profile()})...")

            if not await self._ensure_hid_built():
                with self._lock:
                    self._status.mode = "charging"
                return

            # Start BLE advertising (with retry in case previous GATT radio slot is still releasing,
            # or iPhone already re-subscribed immediately!)
            try:
                assert self._hid is not None
                adv_ok = False
                states: list[str] = []
                for attempt in range(1, 4):
                    try:
                        await self._hid.start()
                    except Exception:
                        pass
                    await asyncio.sleep(0.45 * attempt)
                    states = [s for _, s in self._hid.status()]
                    adv_ok = all(s == "2" or s.upper().endswith("STARTED") for s in states)
                    if adv_ok or self._hid_subscribed_total() > 0:
                        adv_ok = True
                        break
                with self._lock:
                    self._status.hid_advertising = adv_ok
                if not adv_ok:
                    self._log(f"Cảnh báo trạng thái phát Bluetooth: {states}")
                    self._set_banner("Không phát được Bluetooth HID (có thể đang mở 1 app điều khiển khác).", "error")
                    with self._lock:
                        self._status.mode = "charging"
                    return
                self._log(f"Bluetooth LE HID sẵn sàng (reports={self._hid_reports_dict()}).")
            except Exception as exc:
                self._log(f"Lỗi khởi động BLE HID: {exc}")
                self._set_banner(f"Lỗi Bluetooth HID: {exc}", "error")
                with self._lock:
                    self._status.mode = "charging"
                return

            try:
                winapi.set_timer_resolution(1)
                ok, err = self._spawn_uxplay_sync()
                if not ok:
                    self._log(err)
                    self._set_banner(err, "error")
                    await self._stop_remote_components()
                    with self._lock:
                        self._status.mode = "charging"
                    return

                loop = asyncio.get_running_loop()
                events: asyncio.Queue = asyncio.Queue()
                self._hook = winapi.MouseHook(
                    lambda kind, x, y, ctrl: loop.call_soon_threadsafe(
                        events.put_nowait, (kind, x, y, ctrl, time.monotonic())
                    )
                )
                self._hook.start()

                self._bridge = mt.TouchBridge(
                    self._hid,
                    self._ux.find_window,
                    lambda: self._ux.video_size if self._ux else None,
                    events,
                    verbose=False,
                    follow=self.config.auto_resize_window,
                    embedded=self._embedded_mode,
                    pointer_delegate=self,
                )
                self._bridge.landscape_rot = self.config.landscape_rot
                self._bridge_task = loop.create_task(self._bridge.run())
                self._last_activity = time.monotonic()
                self._last_gestures = 0
                self._last_window_seen = False

                with self._lock:
                    self._status.mode = "remote"
                    self._status.uxplay_up = True
                    self._status.uxplay_pid = self._ux.pid if self._ux else None
                    self._status.airplay_decoder_active = self._ux_decoder_active
                    self._status.landscape_rot = self.config.landscape_rot

            except Exception as exc:
                self._log(f"Lỗi khởi động UxPlay/MouseHook: {exc}")
                self._set_banner(f"Lỗi bật AirPlay: {exc}", "error")
                await self._stop_remote_components()
                with self._lock:
                    self._status.mode = "charging"
                return

        paired = await self._check_bt_paired()
        with self._lock:
            self._status.bt_paired = paired
        if auto_pair_if_needed and not paired and parse_bt_mac(self.config.ipad_bt_address) is not None:
            self._log(f"{self.config.ipad_name} chưa ghép đôi Bluetooth — tự động gửi lệnh ghép đôi...")
            await self._pair_ipad_async(force_unpair=False)
        else:
            self._refresh_helpful_banner()

        if self.config.auto_mirror_on_connect and self._status.mode == "remote":
            prof_spec = DEVICE_PROFILES.get(self.resolved_device_profile(), DEVICE_PROFILES["ipad"])
            if prof_spec.get("auto_mirror_safe", False):
                await self._auto_mirror_async(wait_for_bt=True)
            else:
                self._log(
                    f"Bỏ qua tự bật chiếu lúc khởi động cho profile '{self.resolved_device_profile()}' "
                    "(tránh bấm nhầm trên iPhone; chọn Phản chiếu màn hình hoặc bấm Auto Mirror thủ công)."
                )

    async def _stop_remote_components(self) -> None:
        if self._bridge_task is not None:
            self._bridge_task.cancel()
            try:
                await self._bridge_task
            except (asyncio.CancelledError, Exception):
                pass
            self._bridge_task = None
        self._bridge = None

        if self._hook is not None:
            try:
                self._hook.stop()
            except Exception:
                pass
            self._hook = None

        self._stop_ble_beacon()

        if self._ux is not None:
            try:
                self._ux.stop()
            except Exception:
                pass
            self._ux = None

        # Ensure no orphan uxplay.exe is squatting on TCP/UDP port 7000
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "uxplay.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,
                timeout=3,
            )
            time.sleep(0.2)
        except Exception:
            pass

        if self._hid is not None:
            for p in self._hid.providers:
                try:
                    p.stop_advertising()
                except Exception:
                    pass

        try:
            winapi.reset_timer_resolution(1)
        except Exception:
            pass

        self._mouse_pos = None
        self._ux_had_window = False
        self._ux_window_opened_ts = 0.0
        self._ux_window_lost_ts = None
        self._ux_zombie_since = None
        self._reset_visual_tracking()

        with self._lock:
            self._status.hid_advertising = False
            self._status.uxplay_up = False
            self._status.uxplay_pid = None
            self._status.airplay_window = False
            self._status.stream_healthy = False
            self._status.stream_state = "idle"
            self._status.last_frame_age_sec = None
            self._status.last_feedback_age_sec = None
            self._status.last_visual_change_age_sec = None
            self._status.same_frame_streak = 0
            self._status.video_size = ""
            self._status.ipad_model = ""
            self._status.idle_remaining_sec = None

    async def _switch_to_charging_async(self, reason: str = "") -> None:
        assert self._op_lock is not None
        async with self._op_lock:
            with self._lock:
                self._status.mode = "stopping"
            self._log(reason or "Đang chuyển sang Chế độ Chỉ Sạc (tắt AirPlay & chuột cảm ứng)...")
            await self._stop_remote_components()
            with self._lock:
                self._status.mode = "charging"
            msg = reason if reason else "Đang ở Chế độ Chỉ Sạc — Đã tắt chiếu màn hình & chuột, thiết bị sạc yên tĩnh."
            self._set_banner(msg, "info")
            self._log("Đã chuyển sang Chế độ Chỉ Sạc.")

    async def _restart_remote_async(self) -> None:
        await self._switch_to_charging_async("Áp dụng cài đặt mới...")
        await asyncio.sleep(0.3)
        await self._start_remote_async(auto_pair_if_needed=False)

    async def _apply_rotation_async(self, deg: int) -> None:
        if self._bridge is not None:
            self._bridge.set_landscape_rotation(deg)
            self._log(f"Đã đổi hướng chạm màn hình ngang sang {deg}°.")

    async def _send_home_async(self, method: str = "auto") -> None:
        ok, err = self._check_hid_ready()
        if not ok:
            self._set_banner(f"Bluetooth cảm ứng chưa sẵn sàng: {err}", "warn")
            return
        try:
            assert self._hid is not None
            mode = self.resolved_input_mode()
            profile = self.resolved_device_profile()
            spec = DEVICE_PROFILES.get(profile, DEVICE_PROFILES["ipad"])
            m = (method or "auto").lower().strip()

            if m == "swipe" or (m == "auto" and mode == "touch"):
                x1, y1, x2, y2, ms = spec["home_swipe"]
                await self._ai_swipe_async(x1, y1, x2, y2, ms=ms)
                self._log(f"Đã gửi thao tác Về màn hình chính (Home swipe, mode={mode}).")
                return

            if m == "button2" or (m == "auto" and profile.startswith("iphone") and self.config.iphone_home_mapped):
                mask = int(spec.get("home_button_mask", 2))
                # On iPhone iOS 26 abs_mouse, AssistiveTouch binds Button 2 on Report ID 3 first
                if mode == "abs_mouse" and self._hid.subscribed(3) > 0:
                    ax, ay = self._hid._abs_pos
                    await self._hid.abs_mouse_click(ax, ay, buttons=mask, hold_ms=95)
                    self._record_input_activity()
                    self._log(f"Đã gửi nút chuột Home (Button 2 / Report ID 3 mask={mask}) cho {profile}.")
                    return
                if self._hid.subscribed(1) > 0:
                    await self._hid.mouse_click(buttons=mask, hold_ms=95)
                    self._record_input_activity()
                    self._log(f"Đã gửi nút chuột Home (Button 2 / Report ID 1 mask={mask}) cho {profile}.")
                    return
                if self._hid.subscribed(3) > 0:
                    ax, ay = self._hid._abs_pos
                    await self._hid.abs_mouse_click(ax, ay, buttons=mask, hold_ms=95)
                    self._record_input_activity()
                    self._log(f"Đã gửi nút chuột Home (Button 2 / Report ID 3 mask={mask}) cho {profile}.")
                    return

            if m in ("ac_home", "auto") and await self._hid.consumer_home():
                self._record_input_activity()
                self._log("Đã gửi phím Home cứng BLE HID (Consumer AC Home, Report ID 4).")
                if m == "ac_home":
                    return
                # On iOS 26 without AssistiveTouch Button 2 mapped, also try bottom-edge home swipe
                # (works cleanly once Perform Touch Gestures is enabled).
                if profile.startswith("iphone") and not self.config.iphone_home_mapped:
                    await asyncio.sleep(0.12)
                    x1, y1, x2, y2, ms = spec["home_swipe"]
                    await self._ai_swipe_async(x1, y1, x2, y2, ms=ms)
                return

            x1, y1, x2, y2, ms = spec["home_swipe"]
            await self._ai_swipe_async(x1, y1, x2, y2, ms=ms)
            self._log(f"Đã gửi thao tác Về màn hình chính (Home swipe, mode={mode}).")
        except Exception as exc:
            self._log(f"Lỗi gửi Home: {exc}")

    async def _wake_screen_async(self) -> tuple[bool, str]:
        if not self._hid or self._hid_subscribed_total() == 0:
            return False, "BLE HID not subscribed"
        try:
            used_home = False
            if self._hid.subscribed(4) > 0:
                used_home = await self._hid.consumer_home()
                await asyncio.sleep(0.25)
            if self._hid.subscribed(1) > 0:
                await self._hid.mouse_move(20, 0)
                await asyncio.sleep(0.08)
                await self._hid.mouse_move(-20, 0)
                await asyncio.sleep(0.15)
                await self._hid.mouse_move(10, 0)
                await asyncio.sleep(0.08)
                await self._hid.mouse_move(-10, 0)
                self._mouse_pos = None
            self._log(f"Đã gửi tín hiệu đánh thức màn hình {self.config.ipad_name} (ac_home={used_home}).")
            return True, f"Sent BLE wake (ac_home={used_home})"
        except Exception as exc:
            self._log(f"Lỗi đánh thức màn hình: {exc}")
            return False, str(exc)

    async def _unlock_async(self, pin: str) -> tuple[bool, str]:
        """Wake locked iPhone via Consumer AC Home, open passcode keypad, and tap digits."""
        ok, err = self._check_hid_ready()
        if not ok:
            return False, err
        digits = "".join(ch for ch in str(pin or "") if ch.isdigit())
        if not digits:
            return False, "PIN must contain digits"
        # Standard iPhone portrait passcode keypad normalized coordinates (3x4 grid)
        keypad = {
            "1": (0.21, 0.44), "2": (0.50, 0.44), "3": (0.79, 0.44),
            "4": (0.21, 0.56), "5": (0.50, 0.56), "6": (0.79, 0.56),
            "7": (0.21, 0.68), "8": (0.50, 0.68), "9": (0.79, 0.68),
            "0": (0.50, 0.80),
        }
        assert self._hid is not None
        # 1st wake brings up Lock Screen; wait 1.4s, then Home opens Passcode keypad;
        # wait full 2.6s for FaceID/Passcode slide-up animation before tapping digits!
        await self._wake_screen_async()
        await asyncio.sleep(1.4)
        await self._send_home_async(method="auto")
        await asyncio.sleep(2.6)
        for ch in digits:
            u, v = keypad[ch]
            await self._ai_tap_async(u, v, hold_ms=110, count=1)
            await asyncio.sleep(0.70)
        await asyncio.sleep(1.2)
        self._log(f"Đã gửi chuỗi mở khóa {len(digits)} số (chậm an toàn) cho {self.config.ipad_name}.")
        return True, f"Sent unlock sequence ({len(digits)} digits)"

    async def _auto_mirror_async(self, wait_for_bt: bool = False) -> tuple[bool, str]:
        """Wake/unlock iPhone or iPad via BLE HID, then run self-healing Control Center AirPlay macro."""
        if self._auto_mirror_lock is None:
            self._auto_mirror_lock = asyncio.Lock()

        # If bridge just entered mode=remote and is still in "starting" (BLE GATT / uxplay boot ~1.5-2.5s),
        # wait cleanly instead of failing immediately with HTTP 409 "Not in remote mode".
        if self._status.mode == "starting":
            for _ in range(25):
                if self._status.mode != "starting":
                    break
                await asyncio.sleep(0.35)

        async with self._auto_mirror_lock:
            return await self._auto_mirror_locked_async(wait_for_bt=wait_for_bt)

    async def _auto_mirror_locked_async(self, wait_for_bt: bool = False) -> tuple[bool, str]:
        if self._status.mode == "starting":
            for _ in range(25):
                if self._status.mode != "starting":
                    break
                await asyncio.sleep(0.35)

        if self._status.mode != "remote":
            self._set_banner("Hãy bấm 'Kết nối nhanh' trước khi tự động bật chiếu màn hình.", "warn")
            return False, "Not in remote mode"

        if self._ux and self._ux.find_window():
            self._log("Màn hình đang chiếu sẵn rồi.")
            return True, "Already mirroring"

        if wait_for_bt:
            self._set_banner(f"Đang chờ Bluetooth kết nối {self.config.ipad_name}...", "info")
            for _ in range(16):
                if self._status.mode != "remote":
                    return False, "Cancelled"
                if self._hid and self._hid_subscribed_total() > 0:
                    break
                await asyncio.sleep(0.5)

        if not self._hid or self._hid_subscribed_total() == 0:
            self._set_banner(
                f"Bluetooth cảm ứng chưa nối với {self.config.ipad_name}. Hãy mở sáng máy hoặc bấm 'Ghép đôi Bluetooth'.",
                "warn",
            )
            return False, "BLE HID not subscribed"

        if self._ux and self._ux.find_window():
            return True, "Already mirroring"

        # Ensure uxplay.exe has finished binding TCP 7000 & mDNS and BLE AirPlay beacon is active
        await self._wait_uxplay_ready(max_wait=4.0)
        self._ensure_ble_beacon_healthy()

        profile = self.resolved_device_profile()
        airplay_name = self.config.airplay_name
        self._log(f"Đang đánh thức {self.config.ipad_name} ({profile}) & tự bật chiếu '{airplay_name}' (mode={self.resolved_input_mode()})...")
        self._set_banner(f"Đang đánh thức {self.config.ipad_name} và tự bấm '{airplay_name}'...", "info")

        try:
            spec = DEVICE_PROFILES.get(profile, DEVICE_PROFILES["ipad"])
            if profile.startswith("iphone"):
                await self._wake_screen_async()
                await asyncio.sleep(1.2)
                if self._ux and self._ux.find_window():
                    return True, "Already mirroring"

                # iPhone (SE 2 / 11 Pro, iOS 26) self-healing auto-mirror macro using uxplay probe radar:
                # 0. Dismiss any centered AirPlay error alert ("Unable to Connect" OK around y=0.555)
                #    and unlock Home-button Lock Screen ("Press home to open") on SE 2.
                if profile == "iphone_se" and self.resolved_input_mode() == "abs_mouse" and self._hid.subscribed(3) > 0:
                    await self._ai_tap_async(0.50, 0.555, hold_ms=85, count=1)
                    await asyncio.sleep(0.35)
                    home_mask = int(spec.get("home_button_mask", 2))
                    await self._hid.abs_mouse_move(5000, 5000, buttons=0)
                    await asyncio.sleep(0.18)
                    await self._hid.abs_mouse_click(5000, 5000, buttons=home_mask, hold_ms=95)
                    await asyncio.sleep(0.75)

                cc_mask = int(spec.get("cc_button_mask", 4))
                mx, my = spec["mirror_btn"]

                async def _open_cc_and_tap_mirror() -> bool:
                    """Toggle Control Center (Button 3) -> tap Screen Mirroring -> verify uxplay saw GET /info."""
                    pre_ts = self._ux.last_line_ts if self._ux else 0.0
                    pre_cli = getattr(self._ux, "last_client_ts", 0.0) if self._ux else 0.0
                    if self.resolved_input_mode() == "abs_mouse" and self._hid.subscribed(3) > 0:
                        ax, ay = self._hid._abs_pos
                        wx = ax - 40 if ax >= 40 else ax + 40
                        await self._hid.abs_mouse_move(wx, ay, buttons=0)
                        await asyncio.sleep(0.18)
                        await self._hid.abs_mouse_click(ax, ay, buttons=cc_mask, hold_ms=110)
                    elif self._hid.subscribed(1) > 0:
                        await self._hid.mouse_click(buttons=cc_mask, hold_ms=110)
                    await asyncio.sleep(0.95)
                    await self._ai_tap_async(mx, my, hold_ms=95, count=1)
                    for _ in range(6):
                        await asyncio.sleep(0.45)
                        if self._ux and self._ux.find_window():
                            return True
                        if self._ux and (getattr(self._ux, "last_client_ts", 0.0) > pre_cli or self._ux.last_line_ts > pre_ts):
                            await asyncio.sleep(0.6)
                            return True
                    return False

                # 1-2. Open Control Center & Screen Mirroring; if 0 uxplay probe arrived (CC toggled closed!),
                #      automatically toggle Button 3 once more to self-heal!
                probed = await _open_cc_and_tap_mirror()
                if not probed and not (self._ux and self._ux.find_window()):
                    self._log("Chưa thấy gói dò AirPlay (Control Center có thể vừa bị đóng ngược) — tự bấm lại Button 3...")
                    await _open_cc_and_tap_mirror()

                # 3. Tap Row 1 (safe 0.495 when LG TV present); wait quickly (2.5s) if silent, longer (6s) if RTSP started
                connected = bool(self._ux and self._ux.find_window())
                if not connected:
                    r1x, r1y = spec["mirror_row1"]
                    pre_r1 = self._ux.last_line_ts if self._ux else 0.0
                    await self._ai_tap_async(r1x, r1y, hold_ms=95, count=1)
                    for step_i in range(12):
                        await asyncio.sleep(0.5)
                        if self._ux and self._ux.find_window():
                            connected = True
                            break
                        if step_i >= 4 and self._ux and self._ux.last_line_ts <= pre_r1 and not self._ux.has_active_rtsp:
                            break

                if not connected and not (self._ux and self._ux.has_active_rtsp):
                    r2x, r2y = spec["mirror_row2"]
                    self._log(f"iPhone Hàng 1 chưa nối — thử dự phòng Hàng 2 ({r2x:.2f}, {r2y:.2f})...")
                    await self._ai_tap_async(r2x, r2y, hold_ms=95, count=1)
                    for _ in range(12):
                        await asyncio.sleep(0.5)
                        if self._ux and self._ux.find_window():
                            connected = True
                            break

                # 4. Dismiss Screen Mirroring card + Control Center cleanly (2 taps at empty bottom area)
                dx, dy = spec["dismiss_tap"]
                await self._ai_tap_async(dx, dy, hold_ms=85, count=1)
                await asyncio.sleep(0.50)
                await self._ai_tap_async(dx, dy, hold_ms=85, count=1)
                await asyncio.sleep(0.45)
            else:
                # iPad (2) (810x1080, Touch Digitizer Report ID 2) self-healing auto-mirror macro:
                # Root-cause fixes:
                # 1. Never fire blind neutral_tap before CC (avoids tapping app UI underneath) and never
                #    pull up Lock Screen Notification Center before connecting.
                # 2. Wait for uxplay.ready_ts + verify BLE AirPlay Beacon before swiping CC.
                # 3. Use uxplay client-probe radar (last_client_ts / GET /info) to confirm Screen Mirroring
                #    opened in ~1s (well inside 10s Lock Screen timeout!) and self-heal if CC was already open
                #    or overnight Wi-Fi needed extra wake time.
                # 4. Detect windowless RTSP zombie and auto-restart uxplay + retry once automatically.
                # 5. Post-connect Lock Screen OCR guard: detect "Press home to open" OR Lock Screen
                #    "Notification Center", locate AssistiveTouch dot, and OCR-tap "Home" (proven live
                #    to unlock Home-button iPad 7,2 where AC Home & Cmd+H do not unlock!).
                hx1, hy1, hx2, hy2, hms = spec["home_swipe"]
                sx1, sy1, sx2, sy2, sms = spec["cc_swipe"]
                mx, my = spec["mirror_btn"]
                r1x, r1y = spec["mirror_row1"]
                r2x, r2y = spec["mirror_row2"]
                dx, dy = spec["dismiss_tap"]

                def _ux_client_ts() -> float:
                    if not self._ux:
                        return 0.0
                    cli = float(getattr(self._ux, "last_client_ts", 0.0) or 0.0)
                    return cli if cli > 0 else 0.0

                def _find_assistivetouch_dot(img) -> tuple[float, float]:
                    """Locate the floating white AssistiveTouch dot on the right/left edge of an iPad screenshot."""
                    try:
                        gray = img.convert("L")
                        w, h = gray.size
                        best_score = -1.0
                        best_uv = (0.960, 0.598)
                        win_r = max(4, int(w * 0.015))
                        ring_r = max(10, int(w * 0.032))
                        for edge_u in (0.960, 0.040):
                            cx = int(w * edge_u)
                            for y_pct in range(18, 84, 2):
                                cy = int(h * (y_pct / 100.0))
                                core = gray.crop((max(0, cx - win_r), max(0, cy - win_r), min(w, cx + win_r), min(h, cy + win_r)))
                                c_pix = core.tobytes()
                                if not c_pix:
                                    continue
                                core_mean = sum(c_pix) / len(c_pix)
                                if core_mean < 165:
                                    continue
                                ring = gray.crop((max(0, cx - ring_r), max(0, cy - ring_r), min(w, cx + ring_r), min(h, cy + ring_r)))
                                r_pix = ring.tobytes()
                                if not r_pix:
                                    continue
                                ring_mean = sum(r_pix) / len(r_pix)
                                # Bright white circle inside darker semi-transparent square housing
                                contrast = core_mean - ring_mean
                                if contrast > 25 and core_mean + contrast > best_score:
                                    best_score = core_mean + contrast
                                    best_uv = (edge_u, y_pct / 100.0)
                        return best_uv
                    except Exception:
                        return (0.960, 0.598)

                async def _ipad_dismiss_overlay() -> None:
                    if self._hid and 5 in self._hid.report_chars and self._hid.subscribed(5) > 0:
                        try:
                            await self._hid.keyboard_press(0, 0x29, hold_ms=40)  # Esc
                            await asyncio.sleep(0.25)
                        except Exception:
                            pass
                    await self._ai_tap_async(dx, dy, hold_ms=80, count=1)
                    await asyncio.sleep(0.35)

                async def _ipad_open_cc_and_probe(wait_probe_s: float = 4.2) -> bool:
                    pre_cli = _ux_client_ts()
                    await self._ai_swipe_async(sx1, sy1, sx2, sy2, ms=sms)
                    await asyncio.sleep(0.90)
                    await self._ai_tap_async(mx, my, hold_ms=95, count=1)
                    steps = max(4, int(wait_probe_s / 0.35))
                    for _ in range(steps):
                        await asyncio.sleep(0.35)
                        if self._ux and self._ux.find_window():
                            return True
                        if _ux_client_ts() > pre_cli:
                            # iPad hit GET /info?txtAirPlay&txtRAOP -> give UI 0.85s to paint iPadMirror row
                            await asyncio.sleep(0.85)
                            return True
                    return False

                async def _ipad_attempt_mirror(extra_wake_s: float = 1.15) -> tuple[bool, bool]:
                    """Run one complete iPad wake -> CC -> probe -> Row1/Row2 -> dismiss pass.

                    Returns (connected, saw_rtsp_zombie).
                    """
                    await self._wake_screen_async()
                    await asyncio.sleep(extra_wake_s)
                    if self._ux and self._ux.find_window():
                        return True, False

                    probed = await _ipad_open_cc_and_probe(wait_probe_s=4.2)
                    if not probed and not (self._ux and self._ux.find_window()):
                        self._log(
                            "iPad chưa gửi gói dò AirPlay (có thể Control Center đã mở sẵn, màn hình vừa tắt, "
                            "hoặc Wi-Fi mới thức) — tự dọn overlay, đánh thức & thử lại..."
                        )
                        await _ipad_dismiss_overlay()
                        await self._wake_screen_async()
                        await asyncio.sleep(1.8)
                        self._ensure_ble_beacon_healthy()
                        probed = await _ipad_open_cc_and_probe(wait_probe_s=5.0)

                    connected = bool(self._ux and self._ux.find_window())
                    if not connected:
                        pre_r1 = _ux_client_ts()
                        await self._ai_tap_async(r1x, r1y, hold_ms=95, count=1)
                        for step_i in range(14):
                            await asyncio.sleep(0.45)
                            if self._ux and self._ux.find_window():
                                connected = True
                                break
                            if (
                                step_i >= 5
                                and _ux_client_ts() <= pre_r1
                                and not (self._ux and self._ux.has_active_rtsp)
                            ):
                                break

                    if not connected and not (self._ux and self._ux.has_active_rtsp):
                        self._log(f"iPad Hàng 1 chưa thấy phản hồi — bấm lại Hàng 1 ({r1x:.2f}, {r1y:.2f})...")
                        await self._ai_tap_async(r1x, r1y, hold_ms=95, count=1)
                        for _ in range(9):
                            await asyncio.sleep(0.45)
                            if self._ux and self._ux.find_window():
                                connected = True
                                break

                    if not connected and not (self._ux and self._ux.has_active_rtsp):
                        self._log(f"iPad Hàng 1 chưa nối — thử dự phòng Hàng 2 ({r2x:.2f}, {r2y:.3f})...")
                        await self._ai_tap_async(r2x, r2y, hold_ms=95, count=1)
                        for _ in range(8):
                            await asyncio.sleep(0.45)
                            if self._ux and self._ux.find_window():
                                connected = True
                                break

                    if connected:
                        await asyncio.sleep(0.45)
                    for _ in range(2):
                        await self._ai_tap_async(dx, dy, hold_ms=80, count=1)
                        await asyncio.sleep(0.55)

                    # Confirm window is up and stable (catches 1s Lock Screen flash & RTSP zombie)
                    stable = False
                    for _ in range(8):
                        if self._ux and self._ux.find_window():
                            await asyncio.sleep(0.75)
                            if self._ux and self._ux.find_window():
                                stable = True
                                break
                        await asyncio.sleep(0.45)

                    if stable:
                        return True, False
                    saw_zombie = bool(self._ux and self._ux.has_active_rtsp)
                    return False, saw_zombie

                ok_ipad, rtsp_zombie = await _ipad_attempt_mirror(extra_wake_s=1.15)

                if not ok_ipad and rtsp_zombie:
                    self._log(
                        "Phát hiện phiên RTSP treo không lên cửa sổ (RTSP zombie) trong auto_mirror — "
                        "tự reset UxPlay & nối lại 1 lần..."
                    )
                    await self._restart_airplay_async(reason="auto_mirror RTSP zombie self-heal")
                    await self._wait_uxplay_ready(max_wait=4.0)
                    ok_ipad, _ = await _ipad_attempt_mirror(extra_wake_s=1.4)

                # Post-connect Overlay & Lock Screen guard:
                # 1. If Control Center / Screen Mirroring card is still open, dismiss it cleanly first.
                # 2. If iPad connected on Lock Screen ("Press home to open" or Lock Screen "Notification Center"),
                #    unlock via AssistiveTouch -> Home so 10s Lock Screen auto-sleep never drops AirPlay again!
                if ok_ipad and self._ux and self._ux.find_window():
                    try:
                        await asyncio.sleep(0.90)
                        ocr_res = await asyncio.to_thread(self.ai_ocr_sync, fresh=True)
                        for _ in range(2):
                            if not ocr_res.get("ok"):
                                break
                            joined = " ".join(str(ln.get("text", "")) for ln in ocr_res.get("lines", [])).lower()
                            if any(tok in joined for tok in ("screen mirroring", "stop mirroring", "not playing")):
                                await self._ai_tap_async(dx, dy, hold_ms=80, count=1)
                                await asyncio.sleep(0.80)
                                ocr_res = await asyncio.to_thread(self.ai_ocr_sync, fresh=True)
                            else:
                                break
                        # If fade animation was still settling (<= 2 lines and no Lock Screen phrase yet), sample once more
                        if ocr_res.get("ok") and len(ocr_res.get("lines", [])) <= 2:
                            j0 = " ".join(str(ln.get("text", "")) for ln in ocr_res.get("lines", [])).lower()
                            if "press home" not in j0 and "home to open" not in j0 and "swipe up to open" not in j0:
                                await asyncio.sleep(0.75)
                                ocr_res = await asyncio.to_thread(self.ai_ocr_sync, fresh=True)
                        if ocr_res.get("ok"):
                            lines_list = ocr_res.get("lines", [])
                            joined = " ".join(str(ln.get("text", "")) for ln in lines_list).lower()
                            weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
                            has_top_weekday = any(
                                float(ln.get("cy", 1.0)) < 0.16 and any(d in str(ln.get("text", "")).lower() for d in weekdays)
                                for ln in lines_list
                            )
                            on_lock = (
                                "press home" in joined
                                or "home to open" in joined
                                or "swipe up to open" in joined
                                or (has_top_weekday and (len(lines_list) <= 8 or "notification center" in joined))
                            )
                            if on_lock:
                                self._log("Phát hiện iPad đang ở màn hình khóa sau khi nối AirPlay — tự mở khóa qua AssistiveTouch → Home...")
                                if self._hid and 5 in self._hid.report_chars and self._hid.subscribed(5) > 0:
                                    try:
                                        # Cmd+H refreshes Lock Screen & dismisses Lock Screen Notification Center so AssistiveTouch accepts taps
                                        await self._hid.keyboard_press(0x08, 0x0B, hold_ms=55)
                                        await asyncio.sleep(0.85)
                                    except Exception:
                                        pass
                                img, _meta = await asyncio.to_thread(self.capture_ipad_screenshot)
                                at_u, at_v = _find_assistivetouch_dot(img) if img is not None else (0.960, 0.598)
                                await self._ai_tap_async(at_u, at_v, hold_ms=90, count=1)
                                await asyncio.sleep(0.75)
                                menu_ocr = await asyncio.to_thread(self.ai_ocr_sync, fresh=True)
                                home_u, home_v = 0.500, 0.675
                                if menu_ocr.get("ok"):
                                    hmatches = find_text_matches(menu_ocr, "Home", exact=True)
                                    if hmatches:
                                        home_u = float(hmatches[0]["cx"])
                                        home_v = max(0.45, float(hmatches[0]["cy"]) - 0.025)
                                await self._ai_tap_async(home_u, home_v, hold_ms=90, count=1)
                                await asyncio.sleep(1.0)
                    except Exception:
                        pass

            self._last_activity = time.monotonic()

            for _ in range(8):
                if self._ux and self._ux.find_window():
                    self._log(f"Tự động bật chiếu '{airplay_name}' ({profile}) THÀNH CÔNG!")
                    self._refresh_helpful_banner()
                    return True, "Auto-mirror connected"
                await asyncio.sleep(0.45)

            self._log(f"Đã chạy macro tự bấm '{airplay_name}' ({profile}) nhưng chưa thấy cửa sổ lên.")
            self._set_banner(
                f"Đã tự bấm chọn '{airplay_name}' — nếu chưa thấy lên, hãy mở khóa {self.config.ipad_name} rồi bấm lại.",
                "warn",
            )
            return False, "Macro sent, waiting for mirror window"
        except Exception as exc:
            self._log(f"Lỗi tự động bật chiếu màn hình: {exc}")
            return False, str(exc)

    async def _pair_ipad_async(self, force_unpair: bool = False) -> None:
        with self._lock:
            if self._status.bt_pairing_busy:
                return
            self._status.bt_pairing_busy = True
            self._status.bt_pairing_pin = ""

        try:
            addr = parse_bt_mac(self.config.ipad_bt_address)
            if addr is None:
                self._set_banner("Chưa có địa chỉ Bluetooth thiết bị. Vào tab Cài đặt → Quét thiết bị.", "warn")
                return

            if await self._ensure_hid_built() and self._hid is not None:
                try:
                    await self._hid.start()
                except Exception:
                    pass

            dev = await BluetoothDevice.from_bluetooth_address_async(addr)
            if dev is None:
                self._log(f"Không tìm thấy thiết bị Bluetooth {self.config.ipad_bt_address}.")
                self._set_banner(f"Không thấy {self.config.ipad_name} trên Bluetooth. Hãy mở Cài đặt → Bluetooth trên máy.", "warn")
                return

            di = dev.device_information
            hid_sub_now = self._hid_subscribed_total()
            if di.pairing.is_paired and hid_sub_now > 0 and not force_unpair:
                self._log(f"{dev.name} đang kết nối Bluetooth HID bình thường (reports={self._hid_reports_dict()}).")
                with self._lock:
                    self._status.bt_paired = True
                self._set_banner(
                    f"Bluetooth cảm ứng đang kết nối sẵn với {dev.name}! Chọn Phản chiếu màn hình → '{self.config.airplay_name}'.",
                    "ok",
                )
                return

            if di.pairing.is_paired and (force_unpair or hid_sub_now == 0):
                self._log("Đang làm mới ghép đôi cũ trên Windows để gửi yêu cầu kết nối mới...")
                self._set_banner("Đang làm mới kết nối Bluetooth cũ trên PC, đợi 2 giây...", "info")
                await di.pairing.unpair_async()
                await asyncio.sleep(1.2)
                dev = await BluetoothDevice.from_bluetooth_address_async(addr)
                if dev is None:
                    self._set_banner("Đã xóa ghép đôi cũ. Mở Cài đặt → Bluetooth trên iPhone/iPad rồi bấm Ghép đôi lại.", "warn")
                    return
                di = dev.device_information

            self._set_banner(
                f"Đang gửi yêu cầu ghép đôi sang {dev.name}... Bấm 'Ghép đôi (Pair)' trên máy (PC tự bấm Yes)!",
                "warn",
            )
            self._log(f"Gửi lệnh ghép đôi tự động (auto-Yes) tới {dev.name} ({self.config.ipad_bt_address})...")

            custom = di.pairing.custom
            kinds = (
                DevicePairingKinds.CONFIRM_PIN_MATCH
                | DevicePairingKinds.CONFIRM_ONLY
                | DevicePairingKinds.DISPLAY_PIN
            )

            def on_req(_sender, args):
                pin = str(args.pin or "")
                with self._lock:
                    self._status.bt_pairing_pin = pin
                if pin:
                    self._log(f"Nhận mã xác nhận {pin} -> Đã tự động bấm YES phía PC!")
                    self._set_banner(
                        f"Mã xác nhận: {pin} (PC đã tự đồng ý) — Bấm 'Ghép đôi (Pair)' trên {dev.name} ngay!",
                        "warn",
                    )
                else:
                    self._log("Đã tự động bấm YES phía PC!")
                args.accept()

            token = custom.add_pairing_requested(on_req)
            try:
                status = DevicePairingResultStatus.FAILED
                for attempt in range(1, 3):
                    res = await custom.pair_async(kinds)
                    status = res.status
                    self._log(f"Kết quả ghép đôi lần {attempt}: {status}")
                    if status in (DevicePairingResultStatus.PAIRED, DevicePairingResultStatus.ALREADY_PAIRED):
                        break
                    if attempt == 1:
                        await asyncio.sleep(1.5)
            finally:
                custom.remove_pairing_requested(token)

            if status in (DevicePairingResultStatus.PAIRED, DevicePairingResultStatus.ALREADY_PAIRED):
                with self._lock:
                    self._status.bt_paired = True
                if dev.name and not dev.name.startswith("Bluetooth "):
                    self.config.ipad_name = dev.name
                    self.config.save()
                self._log("GHÉP ĐÔI BLUETOOTH THÀNH CÔNG!")
                self._set_banner(
                    f"Ghép đôi Bluetooth thành công! Chọn Phản chiếu màn hình → '{self.config.airplay_name}'.",
                    "ok",
                )
            else:
                self._set_banner(
                    f"{dev.name} chưa kịp bấm Ghép đôi. Mở sáng Cài đặt → Bluetooth trên máy rồi bấm lại.",
                    "warn",
                )
        except Exception as exc:
            self._log(f"Lỗi ghép đôi Bluetooth: {exc}")
            self._set_banner(f"Lỗi ghép đôi Bluetooth: {exc}", "error")
        finally:
            with self._lock:
                self._status.bt_pairing_busy = False
                self._status.bt_pairing_pin = ""

    async def _scan_bluetooth_devices_async(self, callback: Callable[[list[tuple[str, str, bool]]], None]) -> None:
        self._log("Đang quét các thiết bị Bluetooth gần PC (mất khoảng 5-10 giây)...")
        results: dict[str, tuple[str, str, bool]] = {}
        try:
            for is_paired in (True, False):
                sel = BluetoothDevice.get_device_selector_from_pairing_state(is_paired)
                devs = await asyncio.wait_for(
                    DeviceInformation.find_all_async_aqs_filter(sel),
                    timeout=12.0,
                )
                for d in devs:
                    mac = ""
                    if "-" in d.id:
                        tail = d.id.rsplit("-", 1)[-1]
                        if parse_bt_mac(tail) is not None:
                            mac = format_bt_mac(parse_bt_mac(tail))  # type: ignore[arg-type]
                    if not mac:
                        continue
                    name = (d.name or "").strip() or f"Thiết bị ({mac})"
                    if mac not in results or is_paired:
                        results[mac] = (name, mac, is_paired)
        except asyncio.TimeoutError:
            self._log("Quét Bluetooth kết thúc (hết thời gian chờ).")
        except Exception as exc:
            self._log(f"Lỗi quét Bluetooth: {exc}")

        ordered = sorted(
            results.values(),
            key=lambda x: (0 if "iphone" in x[0].lower() or "ipad" in x[0].lower() else 1, 0 if x[2] else 1, x[0].lower()),
        )
        self._log(f"Tìm thấy {len(ordered)} thiết bị Bluetooth.")
        callback(ordered)

    def _refresh_helpful_banner(self) -> None:
        with self._lock:
            st = self._status
            if st.bt_pairing_busy:
                return
            dev_name = self.config.ipad_name or "iPhone/iPad"
            if st.mode == "charging":
                if st.usb_plugged:
                    st.banner_text = f"Đang ở Chế độ Chỉ Sạc — {dev_name} đang cắm cáp. Bấm 'Kết nối nhanh' khi cần điều khiển."
                else:
                    st.banner_text = "Đang ở Chế độ Chỉ Sạc — Bấm 'Kết nối nhanh' khi cần điều khiển iPhone/iPad."
                st.banner_level = "info"
                return
            if st.mode != "remote":
                return
            if st.hid_subscribed > 0 and st.airplay_window:
                st.banner_text = (
                    f"ĐÃ SẴN SÀNG ({dev_name} • {st.input_mode_active})! "
                    "Click/kéo trực tiếp trên màn hình. (H = Home, R = Xoay)"
                )
                st.banner_level = "ok"
            elif st.hid_subscribed > 0 and not st.airplay_window:
                st.banner_text = f"Bluetooth ĐÃ KẾT NỐI ({st.input_mode_active})! Chọn Phản chiếu màn hình → '{self.config.airplay_name}'."
                st.banner_level = "ok"
            elif st.airplay_window and st.hid_subscribed == 0:
                st.banner_text = f"Màn hình đã chiếu, nhưng Bluetooth chưa nối! Bấm 'Ghép đôi' hoặc chạm '{st.pc_name}' trên {dev_name}."
                st.banner_level = "warn"
            else:
                st.banner_text = (
                    f"Đang chờ {dev_name}... Chọn Phản chiếu màn hình → '{self.config.airplay_name}' "
                    f"(Wi-Fi: {st.wifi_ssid or 'cùng mạng với PC'})."
                )
                st.banner_level = "info"

    async def _background_monitor(self) -> None:
        tick = 0
        while not self._closing:
            try:
                usb_ids = detect_apple_usb_devices()
                usb_serials = extract_apple_usb_serials(usb_ids)
                usb_ok = bool(usb_ids)
                now = time.monotonic()

                # v5.5 Auto USB Hot-Swap (unplug -> cleanly drop old AirPlay/charging; plug -> switch profile + lock BLE + wake Remote)
                if self.config.auto_usb_hotswap:
                    hs = evaluate_usb_hotswap(
                        now=now,
                        current_serials=usb_serials,
                        last_usb_serial=self._last_usb_serial,
                        unplug_since=self._usb_unplug_since,
                        pending_serial=self._usb_pending_serial,
                        pending_since=self._usb_pending_since,
                    )
                    self._last_usb_serial = hs["next_last_usb_serial"]
                    self._usb_unplug_since = hs["next_unplug_since"]
                    self._usb_pending_serial = hs["next_pending_serial"]
                    self._usb_pending_since = hs["next_pending_since"]

                    if hs["action"] == "unplugged":
                        with self._lock:
                            m_now = self._status.mode
                        if m_now == "remote":
                            self._log("🔌 Phát hiện rút cáp iPhone (>3s) — tự ngắt AirPlay cũ & chuyển chế độ chờ sạch.")
                            await self._switch_to_charging_async("Đã rút cáp thiết bị — tự ngắt chiếu sạch, cắm máy khác là tự nhận ngay.")
                    elif hs["action"] == "plugged":
                        new_ser = hs["new_serial"]
                        matched = self.config.find_saved_device(usb_serial=new_ser)
                        if matched is not None:
                            self.config.select_device(new_ser)
                            self._mouse_pos = None
                            self._auto_switched_model_key = ""
                            self._apply_hid_target_ble()
                            self._log(
                                f"🔌 Tự nhận cắm cáp '{self.config.ipad_name}' (USB={new_ser[-8:]}, profile={self.resolved_device_profile()}, "
                                f"BLE khóa riêng={self.config.ipad_ble_address or 'auto'}) — 0 cần tắt Bluetooth máy cũ!"
                            )
                            with self._lock:
                                m_now = self._status.mode
                                win_now = self._status.airplay_window
                            if m_now != "remote":
                                await self._start_remote_async(auto_pair_if_needed=False)
                            elif win_now:
                                await self._restart_airplay_async(f"Đổi cáp sang {self.config.ipad_name}")
                        else:
                            if self.config.ipad_ble_address:
                                self.config.ipad_ble_address = ""
                                self._apply_hid_target_ble()
                            self._log(f"🔌 Phát hiện thiết bị Apple mới cắm cáp (USB={new_ser[-8:]}) — tự bật Remote sẵn sàng cài máy!")
                            with self._lock:
                                m_now = self._status.mode
                            if m_now != "remote":
                                await self._start_remote_async(auto_pair_if_needed=False)

                if tick % 5 == 2:
                    self._auto_learn_device_identifiers(usb_serials)
                bt_ok = self._status.bt_adapter_ok
                bt_paired = self._status.bt_paired
                ts_ip = self._status.tailscale_ip
                if tick % 5 == 0:
                    try:
                        adapter = await BluetoothAdapter.get_default_async()
                        bt_ok = adapter is not None and bool(adapter.is_low_energy_supported) and bool(adapter.is_peripheral_role_supported)
                    except Exception:
                        bt_ok = False
                    bt_paired = await self._check_bt_paired()
                if tick % 30 == 0:
                    ts_ip = detect_tailscale_ipv4() or ts_ip

                reps = self._hid_reports_dict()
                hid_sub = max(reps.values(), default=0)
                ux = self._ux
                ux_up = bool(ux and ux.alive())
                ux_pid = ux.pid if ux_up and ux else None
                has_win = bool(self._bridge and self._bridge.window)
                gestures = self._bridge.gestures if self._bridge else 0
                rot = self._bridge.landscape_rot if self._bridge else self.config.landscape_rot
                model = (ux.model or "") if ux else ""
                vsize = ""
                if ux and ux.video_size:
                    vsize = f"{ux.video_size[0]:.0f}x{ux.video_size[1]:.0f}"
                profile = self.resolved_device_profile()
                active_input = self.resolved_input_mode()

                wall_now = time.time()
                sleep_gap = (wall_now - self._last_monitor_wall) - (now - self._last_monitor_mono)
                self._last_monitor_wall = wall_now
                self._last_monitor_mono = now
                pc_resumed_from_sleep = sleep_gap > 25.0

                if gestures != self._last_gestures:
                    self._last_gestures = gestures
                    self._last_activity = now
                if has_win and not self._last_window_seen:
                    self._last_activity = now
                    self._ux_had_window = True
                    self._ux_window_opened_ts = now
                    self._ux_window_lost_ts = None
                    self._ux_zombie_since = None
                    self._ux_wake_nudge_ts = 0.0
                    self._reset_visual_tracking()
                    self._auto_align_profile_for_live_device(model, vsize)
                    profile = self.resolved_device_profile()
                    active_input = self.resolved_input_mode()
                    self._log(f"Màn hình {model or self.config.ipad_name} đã hiện trên PC ({vsize or 'AirPlay'}, profile={profile}, input={active_input}).")
                elif not has_win and self._last_window_seen:
                    self._ux_window_lost_ts = now
                    self._reset_visual_tracking()
                    self._log("Cửa sổ màn hình AirPlay vừa đóng (có thể thiết bị khóa màn hình hoặc ngắt chiếu).")
                self._last_window_seen = has_win

                with self._lock:
                    cur_mode = self._status.mode

                # Non-invasive visual probe when >=2 inputs occurred with unchanged frame & no recent /screenshot
                if (
                    cur_mode == "remote"
                    and has_win
                    and ux is not None
                    and self._post_input_unchanged_inputs >= 2
                    and (now - self._last_capture_ts) >= 10.0
                    and (now - self._last_probe_capture_ts) >= 10.0
                ):
                    self._last_probe_capture_ts = now
                    try:
                        hwnd = ux.find_window()
                        root = (winapi.root_of(hwnd) or hwnd) if hwnd else None
                        if hwnd and root and not ctypes.windll.user32.IsIconic(root):
                            client = winapi.client_rect_screen(hwnd)
                            if client:
                                cl, ct, cw, ch = client
                                vsz = ux.video_size
                                if vsz:
                                    dx, dy, vw, vh = video_rect(cw, ch, vsz[0], vsz[1])
                                    vrect = (cl + dx, ct + dy, vw, vh)
                                else:
                                    vrect = None
                                probe_img = capture_ipad_image(hwnd, client, vrect)
                                if probe_img is not None:
                                    self._record_visual_frame(probe_img, now=now)
                    except Exception:
                        pass

                # AirPlay Watchdog & Health Evaluator (detects lingering frozen windows, silent d3d11 freezes,
                # GStreamer errors, dead /feedback heartbeats, and zombie windowless RTSP sessions)
                health = evaluate_airplay_health(
                    mode=cur_mode,
                    now=now,
                    ux_up=ux_up,
                    has_win=has_win,
                    ux_had_window=self._ux_had_window,
                    ux_window_lost_ts=self._ux_window_lost_ts,
                    ux_zombie_since=self._ux_zombie_since,
                    ux_last_restart_ts=self._ux_last_restart_ts,
                    ux_ever_connected=bool(ux.ever_connected) if ux else False,
                    ux_has_active_rtsp=bool(ux.has_active_rtsp) if ux else False,
                    ux_last_feedback_ts=float(ux.last_feedback_ts) if ux else 0.0,
                    ux_last_video_ts=float(ux.last_video_ts) if ux else 0.0,
                    ux_connection_lost_ts=float(ux.connection_lost_ts) if ux else 0.0,
                    ux_connection_lost_reason=str(ux.connection_lost_reason) if ux else "",
                    ux_missed_feedback_sec=int(ux.missed_feedback_sec) if ux else 0,
                    ux_last_error_ts=float(ux.last_error_ts) if ux else 0.0,
                    ux_last_error_line=str(ux.last_error_line) if ux else "",
                    reset_sec=int(self.config.airplay_reset_sec or 12),
                    last_frame_digest=self._last_frame_digest,
                    last_visual_change_ts=self._last_visual_change_ts,
                    last_capture_ts=self._last_capture_ts,
                    last_input_ts=self._last_input_ts,
                    same_frame_streak=self._same_frame_streak,
                    post_input_unchanged_inputs=self._post_input_unchanged_inputs,
                    first_unchanged_input_ts=self._first_unchanged_input_ts,
                )
                self._ux_zombie_since = health["next_zombie_since"]
                watchdog_restart_reason: str | None = health["restart_reason"]
                watchdog_decoder: str | None = None
                if watchdog_restart_reason:
                    if health["counts_as_freeze"]:
                        self._ux_freeze_count += 1
                    if health["counts_as_d3d11_fault"] and self._record_d3d11_freeze(now):
                        watchdog_decoder = "avdec"
                        watchdog_restart_reason += " (tự động chuyển sang decoder avdec ổn định sau 2 lần treo D3D11)"

                idle_rem: int | None = None
                trigger_idle_charge = False
                with self._lock:
                    cur_mode = self._status.mode
                    if cur_mode == "remote" and self.config.idle_charge_minutes > 0:
                        limit_sec = self.config.idle_charge_minutes * 60
                        rem = int(max(0, limit_sec - (now - self._last_activity)))
                        idle_rem = rem
                        if rem <= 0:
                            trigger_idle_charge = True

                    self._status.usb_plugged = usb_ok
                    self._status.bt_adapter_ok = bt_ok
                    self._status.bt_paired = bt_paired
                    self._status.tailscale_ip = ts_ip
                    self._status.hid_subscribed = hid_sub
                    self._status.hid_reports = reps
                    self._status.device_profile = profile
                    self._status.input_mode_active = active_input
                    self._status.uxplay_up = ux_up
                    self._status.uxplay_pid = ux_pid
                    self._status.airplay_window = has_win
                    self._status.airplay_decoder_active = self._ux_decoder_active
                    self._status.airplay_restarts = self._ux_restarts
                    self._status.stream_healthy = bool(health["stream_healthy"])
                    self._status.stream_state = str(health["stream_state"])
                    self._status.last_frame_age_sec = health["last_frame_age_sec"]
                    self._status.last_feedback_age_sec = health["last_feedback_age_sec"]
                    self._status.last_visual_change_age_sec = health["last_visual_change_age_sec"]
                    self._status.same_frame_streak = int(health["same_frame_streak"])
                    self._status.freeze_count = self._ux_freeze_count
                    self._status.gestures = gestures
                    self._status.landscape_rot = rot
                    self._status.ipad_model = model
                    self._status.video_size = vsize
                    self._status.idle_remaining_sec = idle_rem

                self._refresh_helpful_banner()

                if pc_resumed_from_sleep and cur_mode == "remote":
                    self._log(f"Phát hiện PC vừa tỉnh dậy sau Sleep (~{sleep_gap:.0f}s) — làm mới BLE AirPlay Beacon & UxPlay...")
                    self._ensure_ble_beacon_healthy()
                    if not has_win and not watchdog_restart_reason:
                        watchdog_restart_reason = f"PC vừa tỉnh dậy sau Sleep (~{sleep_gap:.0f}s) — làm mới mDNS/AirPlay socket"
                elif cur_mode == "remote" and tick > 0 and tick % 15 == 0:
                    self._ensure_ble_beacon_healthy()

                if watchdog_restart_reason and not trigger_idle_charge:
                    await self._restart_airplay_async(reason=watchdog_restart_reason, decoder=watchdog_decoder)
                elif (
                    health.get("wake_nudge_needed")
                    and cur_mode == "remote"
                    and hid_sub > 0
                    and (now - self._ux_wake_nudge_ts) >= 12.0
                ):
                    self._ux_wake_nudge_ts = now
                    self._log("AirPlay đã nối RTSP nhưng chưa đẩy khung hình >6s — gửi BLE wake đánh thức máy đẩy frame...")
                    await self._wake_screen_async()
                elif trigger_idle_charge:
                    await self._switch_to_charging_async(
                        f"Đã tự động chuyển về Chế độ Chỉ Sạc sau {self.config.idle_charge_minutes} phút không thao tác."
                    )

                tick += 1
            except Exception as exc:
                self._log(f"Monitor warning: {exc}")
            await asyncio.sleep(1.0)

    async def _shutdown_async(self) -> None:
        if self._monitor_task:
            self._monitor_task.cancel()
        await self._stop_remote_components()
