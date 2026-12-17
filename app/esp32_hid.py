"""Cross-platform ESP32-S3 USB-BLE HID Bridge driver (macOS / Windows / Linux).

Allows a Mac (where Apple blocks software BLE HID 0x1812) to control ANY iPhone or iPad
with the EXACT same hardware BLE HID stealth as Windows — no shared Apple ID, no Xcode,
no Developer Mode, unlimited devices — using an inexpensive ~$5 ESP32-S3 USB dongle.

Binary Serial Frame Protocol (115200 / 921600 baud USB CDC):
  [0xAA, 0x55, report_id (1B), payload_len (1B), payload (0..16B), crc8 (1B)]
"""

from __future__ import annotations

import struct
import threading
import time
from pathlib import Path
from typing import Any

FRAME_SOF = b"\xaa\x55"
ESPRESSIF_VID = 0x303A
COMMON_USB_UART_VIDS = {0x303A, 0x10C4, 0x1A86, 0x0403}


def crc8_maxim(data: bytes) -> int:
    """Compute Dallas/Maxim CRC-8 over framed bytes."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x01:
                crc = (crc >> 1) ^ 0x8C
            else:
                crc >>= 1
    return crc & 0xFF


def encode_hid_frame(report_id: int, payload: bytes) -> bytes:
    """Encode a HID report into a framed binary serial packet for ESP32-S3."""
    if not (1 <= report_id <= 255):
        raise ValueError(f"Invalid HID report_id: {report_id}")
    if len(payload) > 32:
        raise ValueError(f"HID payload too long: {len(payload)} > 32")
    body = bytes([report_id & 0xFF, len(payload) & 0xFF]) + bytes(payload)
    return FRAME_SOF + body + bytes([crc8_maxim(body)])


def decode_hid_frame(buf: bytes) -> tuple[int, bytes] | None:
    """Validate and decode a framed HID packet; returns (report_id, payload) or None."""
    if len(buf) < 5 or buf[:2] != FRAME_SOF:
        return None
    report_id = buf[2]
    plen = buf[3]
    if len(buf) != 5 + plen:
        return None
    body = buf[2 : 4 + plen]
    if crc8_maxim(body) != buf[4 + plen]:
        return None
    return report_id, bytes(buf[4 : 4 + plen])


def list_esp32_ports() -> list[dict[str, Any]]:
    """Scan available USB serial ports that look like an ESP32-S3 dongle."""
    out: list[dict[str, Any]] = []
    try:
        from serial.tools import list_ports  # type: ignore

        for p in list_ports.comports():
            vid = getattr(p, "vid", None)
            desc = str(getattr(p, "description", "") or "")
            dev = str(getattr(p, "device", "") or "")
            is_espressif = (vid == ESPRESSIF_VID) or ("esp32" in desc.lower()) or ("usbmodem" in dev.lower())
            is_candidate = is_espressif or (vid in COMMON_USB_UART_VIDS)
            if is_candidate:
                out.append(
                    {
                        "port": dev,
                        "description": desc,
                        "vid": f"0x{vid:04x}" if isinstance(vid, int) else "",
                        "pid": f"0x{p.pid:04x}" if isinstance(getattr(p, "pid", None), int) else "",
                        "preferred": bool(is_espressif),
                    }
                )
    except Exception:
        pass
    out.sort(key=lambda item: (not item["preferred"], item["port"]))
    return out


class Esp32HidBridge:
    """Drop-in HID peripheral bridge sending 5-report HID frames over USB CDC to ESP32-S3."""

    def __init__(self, port: str = "auto", baudrate: int = 115200) -> None:
        self.requested_port = (port or "auto").strip()
        self.baudrate = int(baudrate)
        self.active_port: str = ""
        self._ser = None
        self._lock = threading.Lock()
        self.notify_fails: int = 0

    def connect(self) -> tuple[bool, str]:
        with self._lock:
            self._close_locked()
            try:
                import serial  # type: ignore
            except Exception as exc:
                return False, f"pyserial not installed ({exc})"

            port = self.requested_port
            if not port or port.lower() == "auto":
                cands = list_esp32_ports()
                if not cands:
                    return False, "Không tìm thấy mạch USB ESP32-S3 (hãy cắm ESP32-S3 vào cổng USB Mac/PC)"
                port = cands[0]["port"]

            try:
                self._ser = serial.Serial(port, self.baudrate, timeout=0.5, write_timeout=0.5)
                self.active_port = port
                return True, f"ESP32-S3 BLE HID ready on {port}"
            except Exception as exc:
                self._ser = None
                self.active_port = ""
                return False, f"Cannot open ESP32 port {port}: {exc}"

    def _close_locked(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
        self.active_port = ""

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def is_ready(self) -> bool:
        with self._lock:
            return bool(self._ser is not None and getattr(self._ser, "is_open", False))

    def send(self, report_id: int, payload: bytes) -> bool:
        frame = encode_hid_frame(report_id, payload)
        with self._lock:
            if self._ser is None or not getattr(self._ser, "is_open", False):
                self.notify_fails += 1
                return False
            try:
                self._ser.write(frame)
                self._ser.flush()
                return True
            except Exception:
                self.notify_fails += 1
                return False

    # Same high-level report helpers as ble_hid_poc.HidPeripheral (Reports 1..5)
    def mouse_move_rel(self, dx: int, dy: int, buttons: int = 0, wheel: int = 0) -> bool:
        dx = max(-127, min(127, int(dx)))
        dy = max(-127, min(127, int(dy)))
        wheel = max(-127, min(127, int(wheel)))
        return self.send(1, struct.pack("<Bbbb", buttons & 0x07, dx, dy, wheel))

    def abs_mouse(self, u: float, v: float, buttons: int = 0) -> bool:
        x = max(0, min(32767, int(round(max(0.0, min(1.0, float(u))) * 32767))))
        y = max(0, min(32767, int(round(max(0.0, min(1.0, float(v))) * 32767))))
        return self.send(3, struct.pack("<BHH", buttons & 0x07, x, y))

    def abs_click(self, u: float, v: float, *, buttons: int = 1, hold_ms: int = 85) -> bool:
        ok1 = self.abs_mouse(u, v, buttons=0)
        time.sleep(0.015)
        ok2 = self.abs_mouse(u, v, buttons=buttons)
        time.sleep(max(0.03, hold_ms / 1000.0))
        ok3 = self.abs_mouse(u, v, buttons=0)
        return ok1 and ok2 and ok3

    def consumer_home(self) -> bool:
        ok1 = self.send(4, b"\x01")
        time.sleep(0.06)
        ok2 = self.send(4, b"\x00")
        return ok1 and ok2


def get_firmware_sketch_path() -> Path:
    return Path(__file__).resolve().parent.parent / "firmware" / "esp32_s3_hid" / "esp32_s3_hid.ino"
