# Copyright (c) 2026 Shin-plaster
# SPDX-License-Identifier: MIT

"""PoC 2: Windows PC as a BLE HID peripheral that injects input into an iPhone.

The PC advertises HID-over-GATT (service 0x1812) with two input reports:
  * Report ID 1: relative mouse   (works with iOS AssistiveTouch)
  * Report ID 2: absolute 2-finger touch digitizer (0..10000 per axis)

Goal of the PoC: find out which of the two paths iOS actually accepts.
Run `python ble_hid_poc.py --help` for usage.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
import uuid

try:
    from winrt.windows.devices.bluetooth import BluetoothAdapter
    from winrt.windows.devices.bluetooth.genericattributeprofile import (
        GattCharacteristicProperties,
        GattLocalCharacteristic,
        GattLocalCharacteristicParameters,
        GattLocalDescriptorParameters,
        GattProtectionLevel,
        GattServiceProvider,
        GattServiceProviderAdvertisingParameters,
        GattServiceProviderAdvertisementStatus,
        GattSessionStatus,
        GattWriteOption,
    )
    from winrt.windows.storage.streams import DataReader, DataWriter
except Exception:
    BluetoothAdapter = None  # type: ignore[assignment]
    GattCharacteristicProperties = None  # type: ignore[assignment]
    GattLocalCharacteristic = None  # type: ignore[assignment]
    GattLocalCharacteristicParameters = None  # type: ignore[assignment]
    GattLocalDescriptorParameters = None  # type: ignore[assignment]
    GattProtectionLevel = None  # type: ignore[assignment]
    GattServiceProvider = None  # type: ignore[assignment]
    GattServiceProviderAdvertisingParameters = None  # type: ignore[assignment]
    GattServiceProviderAdvertisementStatus = None  # type: ignore[assignment]
    GattSessionStatus = None  # type: ignore[assignment]
    GattWriteOption = None  # type: ignore[assignment]
    DataReader = None  # type: ignore[assignment]
    DataWriter = None  # type: ignore[assignment]

from probe_server import ProbeServer

# ---------------------------------------------------------------------------
# GATT UUIDs
# ---------------------------------------------------------------------------


def u16(short: int) -> uuid.UUID:
    return uuid.UUID(f"0000{short:04x}-0000-1000-8000-00805f9b34fb")


SVC_HID = u16(0x1812)
SVC_BATTERY = u16(0x180F)
SVC_DEVINFO = u16(0x180A)

CHR_HID_INFO = u16(0x2A4A)
CHR_REPORT_MAP = u16(0x2A4B)
CHR_HID_CONTROL_POINT = u16(0x2A4C)
CHR_REPORT = u16(0x2A4D)
CHR_PROTOCOL_MODE = u16(0x2A4E)
CHR_BATTERY_LEVEL = u16(0x2A19)
CHR_MANUFACTURER = u16(0x2A29)
CHR_PNP_ID = u16(0x2A50)
DSC_REPORT_REFERENCE = u16(0x2908)

# ---------------------------------------------------------------------------
# HID report descriptor
# ---------------------------------------------------------------------------

AXIS_MAX = 10000  # logical range of the absolute touch axes (0x2710)
MAX_CONTACTS = 2

# Report ID 1: relative mouse (3 buttons + X/Y/wheel as int8).
MOUSE_DESC = bytes(
    [
        0x05, 0x01,        # Usage Page (Generic Desktop)
        0x09, 0x02,        # Usage (Mouse)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x01,        #   Report ID (1)
        0x09, 0x01,        #   Usage (Pointer)
        0xA1, 0x00,        #   Collection (Physical)
        0x05, 0x09,        #     Usage Page (Button)
        0x19, 0x01,        #     Usage Minimum (1)
        0x29, 0x03,        #     Usage Maximum (3)
        0x15, 0x00,        #     Logical Minimum (0)
        0x25, 0x01,        #     Logical Maximum (1)
        0x95, 0x03,        #     Report Count (3)
        0x75, 0x01,        #     Report Size (1)
        0x81, 0x02,        #     Input (Data,Var,Abs)
        0x95, 0x01,        #     Report Count (1)
        0x75, 0x05,        #     Report Size (5)
        0x81, 0x03,        #     Input (Const,Var,Abs) - padding
        0x05, 0x01,        #     Usage Page (Generic Desktop)
        0x09, 0x30,        #     Usage (X)
        0x09, 0x31,        #     Usage (Y)
        0x09, 0x38,        #     Usage (Wheel)
        0x15, 0x81,        #     Logical Minimum (-127)
        0x25, 0x7F,        #     Logical Maximum (127)
        0x75, 0x08,        #     Report Size (8)
        0x95, 0x03,        #     Report Count (3)
        0x81, 0x06,        #     Input (Data,Var,Rel)
        0xC0,              #   End Collection
        0xC0,              # End Collection
    ]
)


def _finger_desc() -> bytes:
    lo, hi = AXIS_MAX & 0xFF, (AXIS_MAX >> 8) & 0xFF
    return bytes(
        [
            0x05, 0x0D,        #   Usage Page (Digitizer)
            0x09, 0x22,        #   Usage (Finger)
            0xA1, 0x02,        #   Collection (Logical)
            0x09, 0x42,        #     Usage (Tip Switch)
            0x15, 0x00,        #     Logical Minimum (0)
            0x25, 0x01,        #     Logical Maximum (1)
            0x75, 0x01,        #     Report Size (1)
            0x95, 0x01,        #     Report Count (1)
            0x81, 0x02,        #     Input (Data,Var,Abs)
            0x75, 0x07,        #     Report Size (7)
            0x95, 0x01,        #     Report Count (1)
            0x81, 0x03,        #     Input (Const) - padding
            0x09, 0x51,        #     Usage (Contact Identifier)
            0x75, 0x08,        #     Report Size (8)
            0x95, 0x01,        #     Report Count (1)
            0x15, 0x00,        #     Logical Minimum (0)
            0x26, 0xFF, 0x00,  #     Logical Maximum (255)
            0x81, 0x02,        #     Input (Data,Var,Abs)
            0x05, 0x01,        #     Usage Page (Generic Desktop)
            0x09, 0x30,        #     Usage (X)
            0x15, 0x00,        #     Logical Minimum (0)
            0x26, lo, hi,      #     Logical Maximum (AXIS_MAX)
            0x75, 0x10,        #     Report Size (16)
            0x95, 0x01,        #     Report Count (1)
            0x81, 0x02,        #     Input (Data,Var,Abs)
            0x09, 0x31,        #     Usage (Y)
            0x81, 0x02,        #     Input (Data,Var,Abs)
            0xC0,              #   End Collection
        ]
    )


# Report ID 2: absolute touch screen, MAX_CONTACTS fingers + contact count.
TOUCH_DESC = (
    bytes(
        [
            0x05, 0x0D,        # Usage Page (Digitizer)
            0x09, 0x04,        # Usage (Touch Screen)
            0xA1, 0x01,        # Collection (Application)
            0x85, 0x02,        #   Report ID (2)
        ]
    )
    + _finger_desc() * MAX_CONTACTS
    + bytes(
        [
            0x05, 0x0D,        #   Usage Page (Digitizer)
            0x09, 0x54,        #   Usage (Contact Count)
            0x15, 0x00,        #   Logical Minimum (0)
            0x25, MAX_CONTACTS,  # Logical Maximum
            0x75, 0x08,        #   Report Size (8)
            0x95, 0x01,        #   Report Count (1)
            0x81, 0x02,        #   Input (Data,Var,Abs)
            0xC0,              # End Collection
        ]
    )
)

# Report ID 3: absolute mouse/pointer (3 buttons + uint16 X/Y 0..AXIS_MAX).
def _abs_mouse_desc() -> bytes:
    lo, hi = AXIS_MAX & 0xFF, (AXIS_MAX >> 8) & 0xFF
    return bytes(
        [
            0x05, 0x01,        # Usage Page (Generic Desktop)
            0x09, 0x02,        # Usage (Mouse)
            0xA1, 0x01,        # Collection (Application)
            0x85, 0x03,        #   Report ID (3)
            0x09, 0x01,        #   Usage (Pointer)
            0xA1, 0x00,        #   Collection (Physical)
            0x05, 0x09,        #     Usage Page (Button)
            0x19, 0x01,        #     Usage Minimum (1)
            0x29, 0x03,        #     Usage Maximum (3)
            0x15, 0x00,        #     Logical Minimum (0)
            0x25, 0x01,        #     Logical Maximum (1)
            0x95, 0x03,        #     Report Count (3)
            0x75, 0x01,        #     Report Size (1)
            0x81, 0x02,        #     Input (Data,Var,Abs)
            0x95, 0x01,        #     Report Count (1)
            0x75, 0x05,        #     Report Size (5)
            0x81, 0x03,        #     Input (Const,Var,Abs) - padding
            0x05, 0x01,        #     Usage Page (Generic Desktop)
            0x09, 0x30,        #     Usage (X)
            0x09, 0x31,        #     Usage (Y)
            0x15, 0x00,        #     Logical Minimum (0)
            0x26, lo, hi,      #     Logical Maximum (AXIS_MAX)
            0x35, 0x00,        #     Physical Minimum (0)
            0x46, lo, hi,      #     Physical Maximum (AXIS_MAX)
            0x75, 0x10,        #     Report Size (16)
            0x95, 0x02,        #     Report Count (2)
            0x81, 0x02,        #     Input (Data,Var,Abs)
            0xC0,              #   End Collection
            0xC0,              # End Collection
        ]
    )


ABS_MOUSE_DESC = _abs_mouse_desc()

# Report ID 4: Consumer Control (AC Home 0x0223 -> instant reliable iOS Home button).
CONSUMER_DESC = bytes(
    [
        0x05, 0x0C,        # Usage Page (Consumer)
        0x09, 0x01,        # Usage (Consumer Control)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x04,        #   Report ID (4)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x01,        #   Logical Maximum (1)
        0x75, 0x01,        #   Report Size (1)
        0x95, 0x01,        #   Report Count (1)
        0x0A, 0x23, 0x02,  #   Usage (AC Home)
        0x81, 0x02,        #   Input (Data,Var,Abs)
        0x75, 0x07,        #   Report Size (7)
        0x95, 0x01,        #   Report Count (1)
        0x81, 0x03,        #   Input (Const) - padding
        0xC0,              # End Collection
    ]
)

REPORT_MAP = MOUSE_DESC + TOUCH_DESC + ABS_MOUSE_DESC + CONSUMER_DESC

# Optional Report ID 5: Standard USB HID Boot Keyboard (8-byte report: modifiers, reserved, 6 keycodes).
# Strictly opt-in (enable_keyboard=True) so existing paired iOS/iPadOS devices keep their exact GATT
# Report Map without needing to unpair/re-pair.
KEYBOARD_DESC = bytes(
    [
        0x05, 0x01,        # Usage Page (Generic Desktop)
        0x09, 0x06,        # Usage (Keyboard)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x05,        #   Report ID (5)
        0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
        0x19, 0xE0,        #   Usage Minimum (Left Control)
        0x29, 0xE7,        #   Usage Maximum (Right GUI)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x01,        #   Logical Maximum (1)
        0x75, 0x01,        #   Report Size (1)
        0x95, 0x08,        #   Report Count (8)
        0x81, 0x02,        #   Input (Data,Var,Abs) - Modifier byte
        0x95, 0x01,        #   Report Count (1)
        0x75, 0x08,        #   Report Size (8)
        0x81, 0x01,        #   Input (Const) - Reserved byte
        0x95, 0x06,        #   Report Count (6)
        0x75, 0x08,        #   Report Size (8)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x65,        #   Logical Maximum (101)
        0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
        0x19, 0x00,        #   Usage Minimum (0)
        0x29, 0x65,        #   Usage Maximum (101)
        0x81, 0x00,        #   Input (Data,Array) - 6 keycode slots
        0xC0,              # End Collection
    ]
)

REPORT_MAP_WITH_KEYBOARD = REPORT_MAP + KEYBOARD_DESC

# USB HID Keyboard Modifier bitmasks (Usage Page 0x07, 0xE0..0xE7)
MOD_NONE = 0x00
MOD_LCTRL = 0x01
MOD_LSHIFT = 0x02
MOD_LALT = 0x04
MOD_LGUI = 0x08  # Command key on iOS/iPadOS/macOS
MOD_RCTRL = 0x10
MOD_RSHIFT = 0x20
MOD_RALT = 0x40
MOD_RGUI = 0x80

MODIFIER_NAMES: dict[str, int] = {
    "ctrl": MOD_LCTRL,
    "control": MOD_LCTRL,
    "lctrl": MOD_LCTRL,
    "shift": MOD_LSHIFT,
    "lshift": MOD_LSHIFT,
    "alt": MOD_LALT,
    "opt": MOD_LALT,
    "option": MOD_LALT,
    "lalt": MOD_LALT,
    "cmd": MOD_LGUI,
    "command": MOD_LGUI,
    "gui": MOD_LGUI,
    "meta": MOD_LGUI,
    "super": MOD_LGUI,
    "win": MOD_LGUI,
    "lgui": MOD_LGUI,
    "rctrl": MOD_RCTRL,
    "rshift": MOD_RSHIFT,
    "ralt": MOD_RALT,
    "rgui": MOD_RGUI,
}

# Named USB HID Keyboard Usage IDs (Usage Page 0x07)
NAMED_KEYS: dict[str, int] = {
    **{chr(ord("a") + i): 0x04 + i for i in range(26)},
    "1": 0x1E, "2": 0x1F, "3": 0x20, "4": 0x21, "5": 0x22,
    "6": 0x23, "7": 0x24, "8": 0x25, "9": 0x26, "0": 0x27,
    "enter": 0x28, "return": 0x28, "ret": 0x28,
    "esc": 0x29, "escape": 0x29,
    "backspace": 0x2A, "bs": 0x2A, "bksp": 0x2A,
    "tab": 0x2B,
    "space": 0x2C, "spacebar": 0x2C,
    "minus": 0x2D, "equal": 0x2E, "equals": 0x2E,
    "lbracket": 0x2F, "rbracket": 0x30, "backslash": 0x31,
    "semicolon": 0x33, "quote": 0x34, "grave": 0x35,
    "comma": 0x36, "period": 0x37, "dot": 0x37, "slash": 0x38,
    "capslock": 0x39,
    "f1": 0x3A, "f2": 0x3B, "f3": 0x3C, "f4": 0x3D, "f5": 0x3E, "f6": 0x3F,
    "f7": 0x40, "f8": 0x41, "f9": 0x42, "f10": 0x43, "f11": 0x44, "f12": 0x45,
    "home": 0x4A, "pageup": 0x4B, "delete": 0x4C, "del": 0x4C, "end": 0x4D, "pagedown": 0x4E,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
}

# Complete US QWERTY printable ASCII -> (modifier_mask, hid_keycode) table
ASCII_TO_HID: dict[str, tuple[int, int]] = {
    **{chr(ord("a") + i): (MOD_NONE, 0x04 + i) for i in range(26)},
    **{chr(ord("A") + i): (MOD_LSHIFT, 0x04 + i) for i in range(26)},
    "1": (MOD_NONE, 0x1E), "!": (MOD_LSHIFT, 0x1E),
    "2": (MOD_NONE, 0x1F), "@": (MOD_LSHIFT, 0x1F),
    "3": (MOD_NONE, 0x20), "#": (MOD_LSHIFT, 0x20),
    "4": (MOD_NONE, 0x21), "$": (MOD_LSHIFT, 0x21),
    "5": (MOD_NONE, 0x22), "%": (MOD_LSHIFT, 0x22),
    "6": (MOD_NONE, 0x23), "^": (MOD_LSHIFT, 0x23),
    "7": (MOD_NONE, 0x24), "&": (MOD_LSHIFT, 0x24),
    "8": (MOD_NONE, 0x25), "*": (MOD_LSHIFT, 0x25),
    "9": (MOD_NONE, 0x26), "(": (MOD_LSHIFT, 0x26),
    "0": (MOD_NONE, 0x27), ")": (MOD_LSHIFT, 0x27),
    "\n": (MOD_NONE, 0x28),
    "\r": (MOD_NONE, 0x28),
    "\t": (MOD_NONE, 0x2B),
    " ": (MOD_NONE, 0x2C),
    "-": (MOD_NONE, 0x2D), "_": (MOD_LSHIFT, 0x2D),
    "=": (MOD_NONE, 0x2E), "+": (MOD_LSHIFT, 0x2E),
    "[": (MOD_NONE, 0x2F), "{": (MOD_LSHIFT, 0x2F),
    "]": (MOD_NONE, 0x30), "}": (MOD_LSHIFT, 0x30),
    "\\": (MOD_NONE, 0x31), "|": (MOD_LSHIFT, 0x31),
    ";": (MOD_NONE, 0x33), ":": (MOD_LSHIFT, 0x33),
    "'": (MOD_NONE, 0x34), '"': (MOD_LSHIFT, 0x34),
    "`": (MOD_NONE, 0x35), "~": (MOD_LSHIFT, 0x35),
    ",": (MOD_NONE, 0x36), "<": (MOD_LSHIFT, 0x36),
    ".": (MOD_NONE, 0x37), ">": (MOD_LSHIFT, 0x37),
    "/": (MOD_NONE, 0x38), "?": (MOD_LSHIFT, 0x38),
}


def keyboard_report(modifiers: int = 0, keycodes: list[int] | tuple[int, ...] = ()) -> bytes:
    """Build an 8-byte standard USB HID Keyboard input report (Report ID 5)."""
    keys = [int(k) & 0xFF for k in keycodes[:6]]
    while len(keys) < 6:
        keys.append(0)
    return bytes([int(modifiers) & 0xFF, 0x00, *keys])


def encode_ascii_key(ch: str) -> tuple[int, int] | None:
    """Encode a single US QWERTY ASCII character into (modifiers, hid_keycode), or None if unsupported."""
    return ASCII_TO_HID.get(ch)


def is_hid_typeable_ascii(text: str) -> bool:
    """Return True if every character in text can be typed directly via US QWERTY BLE HID Keyboard."""
    return all(ch in ASCII_TO_HID for ch in text)


def parse_hotkey(modifiers: int | str | list[str] | tuple[str, ...] | None, key: str = "") -> tuple[int, int]:
    """Parse either (modifiers, key) or a single combo string like 'cmd+v', 'cmd+shift+z', 'enter'."""
    mod_mask = 0
    resolved_key = (key or "").strip()

    if isinstance(modifiers, int):
        mod_mask = modifiers & 0xFF
    elif isinstance(modifiers, str):
        parts = [p.strip().lower() for p in modifiers.replace("-", "+").split("+") if p.strip()]
        if not resolved_key and parts:
            # Allow passing full combo string as first argument, e.g. parse_hotkey("cmd+v")
            for idx, part in enumerate(parts):
                if part in MODIFIER_NAMES and (idx < len(parts) - 1 or part not in NAMED_KEYS):
                    mod_mask |= MODIFIER_NAMES[part]
                elif not resolved_key:
                    resolved_key = part
                else:
                    raise ValueError(f"Unknown modifier or extra key in hotkey: {part!r}")
        else:
            for part in parts:
                if part not in MODIFIER_NAMES:
                    raise ValueError(f"Unknown modifier: {part!r}")
                mod_mask |= MODIFIER_NAMES[part]
    elif isinstance(modifiers, (list, tuple)):
        for item in modifiers:
            part = str(item).strip().lower()
            if not part:
                continue
            if part not in MODIFIER_NAMES:
                raise ValueError(f"Unknown modifier: {part!r}")
            mod_mask |= MODIFIER_NAMES[part]

    k_low = resolved_key.lower()
    if not k_low:
        raise ValueError("Hotkey requires a key name (e.g. 'v', 'a', 'enter', 'backspace')")
    if k_low in NAMED_KEYS:
        return mod_mask, NAMED_KEYS[k_low]
    if len(resolved_key) == 1 and resolved_key in ASCII_TO_HID:
        extra_mod, code = ASCII_TO_HID[resolved_key]
        return (mod_mask | extra_mod), code
    raise ValueError(f"Unsupported HID hotkey key: {resolved_key!r}")


def mouse_report(dx: int = 0, dy: int = 0, wheel: int = 0, buttons: int = 0) -> bytes:
    def s8(v: int) -> int:
        return max(-127, min(127, int(v))) & 0xFF

    return bytes([buttons & 0x07, s8(dx), s8(dy), s8(wheel)])


def abs_mouse_report(x: int = 0, y: int = 0, buttons: int = 0) -> bytes:
    cx = max(0, min(AXIS_MAX, int(x)))
    cy = max(0, min(AXIS_MAX, int(y)))
    return bytes([buttons & 0x07]) + cx.to_bytes(2, "little") + cy.to_bytes(2, "little")


def touch_report(contacts: list[tuple]) -> bytes:
    """contacts: list of (contact_id, x, y[, tip]); tip defaults to True (finger down).

    A lift must be reported as tip=False at the LAST position. Sending (0, 0) for a released
    finger makes iOS see the finger jump to the top-left corner before it is lifted.
    """
    out = bytearray()
    for i in range(MAX_CONTACTS):
        if i < len(contacts):
            cid, x, y = contacts[i][:3]
            tip = contacts[i][3] if len(contacts[i]) > 3 else True
            x = max(0, min(AXIS_MAX, x))
            y = max(0, min(AXIS_MAX, y))
            out += bytes([0x01 if tip else 0x00, cid & 0xFF]) + x.to_bytes(2, "little") + y.to_bytes(2, "little")
        else:
            out += bytes([0x00, 0x00, 0, 0, 0, 0])
    out.append(len(contacts))
    return bytes(out)


# ---------------------------------------------------------------------------
# WinRT helpers
# ---------------------------------------------------------------------------


def to_buffer(data: bytes):
    writer = DataWriter()
    writer.write_bytes(data)
    return writer.detach_buffer()


def from_buffer(buf) -> bytes:
    reader = DataReader.from_buffer(buf)
    out = bytearray(buf.length)
    reader.read_bytes(out)
    return bytes(out)


_BLE_MAC_RE = re.compile(r"([0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5})")


def extract_ble_addr_from_device_id(device_id: str) -> str:
    """Extract the remote BLE MAC from a WinRT device_id like 'BluetoothLE#BluetoothLE<pc>-<phone>'."""
    matches = _BLE_MAC_RE.findall(str(device_id or ""))
    if matches:
        return matches[-1].replace("-", ":").lower()
    return ""


def get_subscribed_client_ble_addr(client) -> str:
    try:
        sess = getattr(client, "session", None)
        dev_id = getattr(sess, "device_id", None)
        raw_id = getattr(dev_id, "id", "") if dev_id is not None else ""
        return extract_ble_addr_from_device_id(str(raw_id))
    except Exception:
        return ""


def is_subscribed_client_active(client) -> bool:
    try:
        sess = getattr(client, "session", None)
        if sess is None:
            return True
        st = getattr(sess, "session_status", None)
        if st is None:
            return True
        name = getattr(st, "name", "")
        if name:
            return name.upper() == "ACTIVE"
        return int(st) == int(GattSessionStatus.ACTIVE)
    except Exception:
        return True


def select_target_subscribed_clients(clients: list, target_ble_addr: str = "") -> tuple[list, bool]:
    """Select which subscribed BLE GATT clients should receive an HID report.

    Returns ``(selected_clients, strictly_isolated)``.
    - Closed/zombie sessions are always dropped when any active session exists (or always filtered).
    - When ``target_ble_addr`` is set, ONLY the client matching that BLE address is returned;
      if only other devices are connected, returns ``([], True)`` so no ghost clicks leak to them!
    """
    active = [c for c in clients if is_subscribed_client_active(c)]
    target = extract_ble_addr_from_device_id(target_ble_addr) or str(target_ble_addr or "").strip().lower()
    if target:
        for c in active:
            if get_subscribed_client_ble_addr(c) == target:
                return ([c], True)
        # Check if any active client has an unknown/empty ID (e.g. legacy mock); never leak to a known different device
        unknowns = [c for c in active if not get_subscribed_client_ble_addr(c)]
        if unknowns and len(unknowns) == len(active):
            return (unknowns, False)
        return ([], True)
    return (active, False)


class HidPeripheral:
    """Publishes a HID-over-GATT service and sends input reports by notification."""

    def __init__(self, loop: asyncio.AbstractEventLoop, name: str = "iScrMirror PoC", *, enable_keyboard: bool = False) -> None:
        self.loop = loop
        self.name = name
        self.enable_keyboard = bool(enable_keyboard)
        self.providers: list[GattServiceProvider] = []
        self.report_chars: dict[int, GattLocalCharacteristic] = {}
        self.last_report: dict[int, bytes] = {
            1: mouse_report(),
            2: touch_report([]),
            3: abs_mouse_report(),
            4: bytes([0x00]),
        }
        if self.enable_keyboard:
            self.last_report[5] = keyboard_report()
        self.protocol_mode = 1  # Report protocol
        self.contacts: list[tuple[int, int, int]] = []  # fingers currently down
        self._abs_pos: tuple[int, int] = (5000, 5000)
        self._abs_last_t: float = 0.0
        self.last_notify_status: dict[int, int] = {}
        self.notify_fail_count: int = 0
        self.notify_timeout_count: int = 0
        self.target_ble_addr: str = ""
        self.last_routed_ble_addr: str = ""

    # -- construction -------------------------------------------------------

    async def _provider(self, svc: uuid.UUID) -> GattServiceProvider:
        result = await GattServiceProvider.create_async(svc)
        if int(result.error) != 0:  # BluetoothError.SUCCESS == 0
            raise RuntimeError(f"create service {svc}: BluetoothError={result.error}")
        self.providers.append(result.service_provider)
        return result.service_provider

    @staticmethod
    async def _static_char(provider, chr_uuid, props, value: bytes, encrypted: bool = False):
        params = GattLocalCharacteristicParameters()
        params.characteristic_properties = props
        params.static_value = to_buffer(value)
        if encrypted:
            params.read_protection_level = GattProtectionLevel.ENCRYPTION_REQUIRED
        result = await provider.service.create_characteristic_async(chr_uuid, params)
        if int(result.error) != 0:
            raise RuntimeError(f"create characteristic {chr_uuid}: BluetoothError={result.error}")
        return result.characteristic

    async def build(self) -> None:
        # Device Information: manufacturer + PnP ID (vendor source 2 = USB-IF, Apple-agnostic).
        # Windows reserves 0x180A (DisabledByPolicy), so this is best-effort only.
        try:
            di = await self._provider(SVC_DEVINFO)
            await self._static_char(di, CHR_MANUFACTURER, GattCharacteristicProperties.READ, b"iScrMirror")
            pnp = bytes([0x02, 0x6D, 0x04, 0x01, 0x00, 0x01, 0x00])
            await self._static_char(di, CHR_PNP_ID, GattCharacteristicProperties.READ, pnp)
        except RuntimeError as exc:
            print("note: Device Information service skipped:", exc)

        # Battery: required by the HOGP spec for most hosts (best-effort as well).
        try:
            bat = await self._provider(SVC_BATTERY)
            await self._static_char(bat, CHR_BATTERY_LEVEL, GattCharacteristicProperties.READ, bytes([100]))
        except RuntimeError as exc:
            print("note: Battery service skipped:", exc)

        # HID service.
        hid = await self._provider(SVC_HID)
        enc = True
        # HID Information: bcdHID 1.11, country 0, flags = normally connectable.
        await self._static_char(
            hid, CHR_HID_INFO, GattCharacteristicProperties.READ, bytes([0x11, 0x01, 0x00, 0x02]), enc
        )
        report_map_bytes = REPORT_MAP_WITH_KEYBOARD if self.enable_keyboard else REPORT_MAP
        await self._static_char(
            hid, CHR_REPORT_MAP, GattCharacteristicProperties.READ, report_map_bytes, enc
        )

        # HID Control Point (write without response).
        cp_params = GattLocalCharacteristicParameters()
        cp_params.characteristic_properties = GattCharacteristicProperties.WRITE_WITHOUT_RESPONSE
        cp_params.write_protection_level = GattProtectionLevel.ENCRYPTION_REQUIRED
        cp = await hid.service.create_characteristic_async(CHR_HID_CONTROL_POINT, cp_params)
        self._check(cp, "control point")

        # Protocol Mode (read / write without response).
        pm_params = GattLocalCharacteristicParameters()
        pm_params.characteristic_properties = (
            GattCharacteristicProperties.READ | GattCharacteristicProperties.WRITE_WITHOUT_RESPONSE
        )
        pm_params.read_protection_level = GattProtectionLevel.ENCRYPTION_REQUIRED
        pm_params.write_protection_level = GattProtectionLevel.ENCRYPTION_REQUIRED
        pm = await hid.service.create_characteristic_async(CHR_PROTOCOL_MODE, pm_params)
        self._check(pm, "protocol mode")
        pm.characteristic.add_read_requested(self._make_read_handler(lambda: bytes([self.protocol_mode])))
        pm.characteristic.add_write_requested(self._write_handler)

        # One input Report characteristic per report ID, each with a Report Reference descriptor.
        report_ids = (1, 2, 3, 4, 5) if self.enable_keyboard else (1, 2, 3, 4)
        for report_id in report_ids:
            params = GattLocalCharacteristicParameters()
            params.characteristic_properties = (
                GattCharacteristicProperties.READ | GattCharacteristicProperties.NOTIFY
            )
            params.read_protection_level = GattProtectionLevel.ENCRYPTION_REQUIRED
            res = await hid.service.create_characteristic_async(CHR_REPORT, params)
            self._check(res, f"report {report_id}")
            ch = res.characteristic
            ch.add_read_requested(
                self._make_read_handler(lambda rid=report_id: self.last_report[rid])
            )
            dparams = GattLocalDescriptorParameters()
            dparams.static_value = to_buffer(bytes([report_id, 0x01]))  # (ID, Input)
            dparams.read_protection_level = GattProtectionLevel.ENCRYPTION_REQUIRED
            dres = await ch.create_descriptor_async(DSC_REPORT_REFERENCE, dparams)
            self._check(dres, f"report reference {report_id}")
            self.report_chars[report_id] = ch

    @staticmethod
    def _check(result, what: str) -> None:
        if int(result.error) != 0:
            raise RuntimeError(f"{what}: BluetoothError={result.error}")

    # -- request handlers ---------------------------------------------------

    def _make_read_handler(self, getter):
        def handler(_sender, args):
            deferral = args.get_deferral()

            async def respond():
                try:
                    req = await args.get_request_async()
                    req.respond_with_value(to_buffer(getter()))
                finally:
                    deferral.complete()

            asyncio.run_coroutine_threadsafe(respond(), self.loop)

        return handler

    def _write_handler(self, _sender, args):
        deferral = args.get_deferral()

        async def respond():
            try:
                req = await args.get_request_async()
                data = from_buffer(req.value)
                if data:
                    self.protocol_mode = data[0]
                if req.option == GattWriteOption.WRITE_WITH_RESPONSE:
                    req.respond()
            finally:
                deferral.complete()

        asyncio.run_coroutine_threadsafe(respond(), self.loop)

    # -- advertising --------------------------------------------------------

    async def start(self) -> None:
        for p in self.providers:
            adv = GattServiceProviderAdvertisingParameters()
            adv.is_connectable = True
            adv.is_discoverable = True
            if hasattr(p, "start_advertising_with_parameters"):
                p.start_advertising_with_parameters(adv)
            else:
                p.start_advertising(adv)

    def status(self) -> list[tuple[str, str]]:
        out = []
        for p in self.providers:
            out.append((str(p.service.uuid), str(p.advertisement_status)))
        return out

    def set_target_ble_addr(self, addr: str) -> None:
        self.target_ble_addr = extract_ble_addr_from_device_id(addr) or str(addr or "").strip().lower()

    def subscribed_clients_info(self, report_id: int = 1) -> list[dict]:
        ch = self.report_chars.get(report_id) or next(iter(self.report_chars.values()), None)
        if ch is None:
            return []
        target = (self.target_ble_addr or "").strip().lower()
        out: list[dict] = []
        seen: set[str] = set()
        for c in list(ch.subscribed_clients):
            addr = get_subscribed_client_ble_addr(c)
            active = is_subscribed_client_active(c)
            dev_id = ""
            try:
                dev_id = str(getattr(getattr(getattr(c, "session", None), "device_id", None), "id", "") or "")
            except Exception:
                pass
            key = addr or dev_id or str(id(c))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "ble_addr": addr,
                "active": active,
                "is_target": bool(target and addr == target),
                "device_id": dev_id,
            })
        return out

    def target_subscribed(self, report_id: int = 1) -> bool:
        ch = self.report_chars.get(report_id)
        if ch is None:
            return False
        selected, _ = select_target_subscribed_clients(list(ch.subscribed_clients), self.target_ble_addr)
        return len(selected) > 0

    def subscribed(self, report_id: int) -> int:
        ch = self.report_chars.get(report_id)
        if ch is None:
            return 0
        clients = list(ch.subscribed_clients)
        if not clients:
            return 0
        selected, isolated = select_target_subscribed_clients(clients, self.target_ble_addr)
        if isolated:
            return len(selected)
        return len([c for c in clients if is_subscribed_client_active(c)])

    def subscribed_any(self) -> int:
        return max((self.subscribed(rid) for rid in self.report_chars), default=0)

    def subscribed_map(self) -> dict[int, int]:
        return {rid: self.subscribed(rid) for rid in sorted(self.report_chars)}

    # -- sending ------------------------------------------------------------

    async def send(self, report_id: int, payload: bytes) -> int:
        self.last_report[report_id] = payload
        ch = self.report_chars[report_id]
        clients = list(ch.subscribed_clients)
        if not clients:
            return 0
        selected, isolated = select_target_subscribed_clients(clients, self.target_ble_addr)
        if not selected:
            return 0

        ok_count = 0
        use_per_client = hasattr(ch, "notify_value_for_subscribed_client_async") and (
            isolated or len(selected) < len(clients) or len(selected) == 1
        )
        if use_per_client:
            for client in selected:
                try:
                    res = await asyncio.wait_for(
                        ch.notify_value_for_subscribed_client_async(to_buffer(payload), client),
                        timeout=1.5,
                    )
                except asyncio.TimeoutError:
                    self.notify_fail_count += 1
                    self.notify_timeout_count += 1
                    continue
                items = [res] if hasattr(res, "status") else list(res)
                for item in items:
                    st = int(getattr(item, "status", 0))
                    self.last_notify_status[report_id] = st
                    if st == 0:
                        ok_count += 1
                        self.last_routed_ble_addr = get_subscribed_client_ble_addr(client) or self.last_routed_ble_addr
                    else:
                        self.notify_fail_count += 1
            return ok_count

        try:
            res = await asyncio.wait_for(ch.notify_value_async(to_buffer(payload)), timeout=1.5)
        except asyncio.TimeoutError:
            self.notify_fail_count += 1
            self.notify_timeout_count += 1
            return 0
        items = [res] if hasattr(res, "status") else list(res)
        for item in items:
            st = int(getattr(item, "status", 0))
            self.last_notify_status[report_id] = st
            if st == 0:
                ok_count += 1
            else:
                self.notify_fail_count += 1
        return ok_count

    # High-level gestures --------------------------------------------------

    async def _touch(self, contacts: list[tuple[int, int, int]]) -> None:
        """Send a frame with the given fingers down and remember it for the lift frame."""
        self.contacts = contacts
        await self.send(2, touch_report(contacts))

    async def touch_down(self, x: int, y: int, cid: int = 0) -> None:
        await self._touch([(cid, x, y)])

    async def touch_up(self) -> None:
        """Lift all fingers at their last positions, then clear the state."""
        if self.contacts:
            await self.send(2, touch_report([(c, x, y, False) for c, x, y in self.contacts]))
        self.contacts = []
        await self.send(2, touch_report([]))

    async def tap(self, x: int, y: int, hold_ms: int = 60) -> None:
        await self.touch_down(x, y)
        await asyncio.sleep(hold_ms / 1000)
        await self.touch_up()

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300, steps: int = 20) -> None:
        for i in range(steps + 1):
            t = i / steps
            await self.touch_down(int(x1 + (x2 - x1) * t), int(y1 + (y2 - y1) * t))
            await asyncio.sleep(ms / 1000 / steps)
        await self.touch_up()

    async def pinch(self, cx: int, cy: int, r1: int, r2: int, ms: int = 400, steps: int = 20) -> None:
        for i in range(steps + 1):
            r = int(r1 + (r2 - r1) * i / steps)
            await self._touch([(0, cx - r, cy), (1, cx + r, cy)])
            await asyncio.sleep(ms / 1000 / steps)
        await self.touch_up()

    async def mouse_move(self, dx: int, dy: int, buttons: int = 0, step: int = 127, delay: float = 0.005) -> None:
        # Split into fixed-size steps (smaller constant step reduces iOS pointer acceleration non-linearity).
        step = max(1, min(127, int(step)))
        rx, ry = int(round(dx)), int(round(dy))
        while rx or ry:
            sx = max(-step, min(step, rx))
            sy = max(-step, min(step, ry))
            await self.send(1, mouse_report(sx, sy, 0, buttons))
            rx -= sx
            ry -= sy
            await asyncio.sleep(delay)

    async def mouse_move_linear(self, dx: float, dy: float, buttons: int = 0, max_step: int = 10, delay: float = 0.006) -> None:
        """Move diagonally in small constant-magnitude steps so iOS AssistiveTouch tracks linearly."""
        dist = (dx * dx + dy * dy) ** 0.5
        if dist < 0.5:
            return
        steps = max(1, int(dist / max(1, max_step) + 0.999))
        acc_x = 0.0
        acc_y = 0.0
        sent_x = 0
        sent_y = 0
        for i in range(1, steps + 1):
            acc_x = dx * i / steps
            acc_y = dy * i / steps
            ix = int(round(acc_x)) - sent_x
            iy = int(round(acc_y)) - sent_y
            sent_x += ix
            sent_y += iy
            if ix or iy:
                await self.send(1, mouse_report(ix, iy, 0, buttons))
                await asyncio.sleep(delay)

    async def mouse_buttons(self, buttons: int = 0) -> None:
        await self.send(1, mouse_report(0, 0, 0, buttons))

    async def mouse_click(self, buttons: int = 1, hold_ms: int = 60) -> None:
        await self.send(1, mouse_report(buttons=buttons))
        await asyncio.sleep(max(0.03, hold_ms / 1000.0))
        await self.send(1, mouse_report())

    async def mouse_scroll(self, wheel: int = -3, steps: int = 6, delay: float = 0.035) -> None:
        """Send native HID Mouse Wheel ticks (Report ID 1, Usage 0x38).

        Scrolls iOS UIScrollView lists (Settings, Instagram, Photos) natively even when
        AssistiveTouch 'Perform Touch Gestures' is OFF.
        """
        tick = max(-127, min(127, int(wheel)))
        if tick == 0:
            return
        n = max(1, min(40, int(steps)))
        dt = max(0.012, min(0.25, float(delay)))
        for _ in range(n):
            await self.send(1, mouse_report(0, 0, tick, 0))
            await asyncio.sleep(dt)
        await self.send(1, mouse_report(0, 0, 0, 0))

    async def mouse_home(self, repeats: int = 24) -> None:
        """Push the pointer into the top-left corner (iOS clamps it to (0, 0))."""
        await self.send(1, mouse_report(0, 0, 0, 0))
        for _ in range(repeats):
            await self.send(1, mouse_report(-127, -127, 0, 0))
            await asyncio.sleep(0.004)
        await asyncio.sleep(0.035)

    # Report ID 3: Absolute Mouse / Pointer helpers ------------------------

    async def abs_mouse_move(self, x: int, y: int, buttons: int = 0) -> None:
        self._abs_pos = (max(0, min(AXIS_MAX, int(x))), max(0, min(AXIS_MAX, int(y))))
        self._abs_last_t = time.monotonic()
        await self.send(3, abs_mouse_report(self._abs_pos[0], self._abs_pos[1], buttons))

    async def abs_mouse_down(self, x: int, y: int, buttons: int = 1, settle_s: float = 0.15) -> None:
        cx, cy = max(0, min(AXIS_MAX, int(x))), max(0, min(AXIS_MAX, int(y)))
        # If pointer faded out after idle, wake iOS pointer via Report ID 1 tiny nudge + Report ID 3 pre-move
        # and wait ~180ms so iOS fully restores the pointer before the first click fires.
        if (time.monotonic() - self._abs_last_t) > 1.5:
            if self.subscribed(1) > 0:
                await self.mouse_move(2, 0, buttons=0)
                await asyncio.sleep(0.02)
                await self.mouse_move(-2, 0, buttons=0)
                await asyncio.sleep(0.04)
            wx = cx - 25 if cx >= 25 else cx + 25
            await self.abs_mouse_move(wx, cy, buttons=0)
            await asyncio.sleep(0.18)
        elif (cx, cy) == self._abs_pos:
            wx = cx - 25 if cx >= 25 else cx + 25
            await self.abs_mouse_move(wx, cy, buttons=0)
            await asyncio.sleep(0.03)
        await self.abs_mouse_move(cx, cy, buttons=0)
        if settle_s > 0:
            await asyncio.sleep(settle_s)
        await self.abs_mouse_move(cx, cy, buttons=buttons)

    async def abs_mouse_up(self) -> None:
        x, y = self._abs_pos
        await self.send(3, abs_mouse_report(x, y, buttons=0))
        self._abs_last_t = time.monotonic()

    async def abs_mouse_click(self, x: int, y: int, buttons: int = 1, hold_ms: int = 85) -> None:
        await self.abs_mouse_down(x, y, buttons=buttons, settle_s=0.14)
        await asyncio.sleep(max(0.05, hold_ms / 1000.0))
        await self.abs_mouse_up()

    async def abs_mouse_tap(self, x: int, y: int, hold_ms: int = 75) -> None:
        await self.abs_mouse_click(x, y, buttons=1, hold_ms=hold_ms)

    async def abs_mouse_swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300, steps: int = 20) -> None:
        await self.abs_mouse_down(x1, y1, buttons=1, settle_s=0.075)
        await asyncio.sleep(0.035)
        dt = max(0.006, (ms / 1000.0) / max(1, steps))
        for i in range(1, steps + 1):
            t = i / steps
            await self.abs_mouse_move(int(x1 + (x2 - x1) * t), int(y1 + (y2 - y1) * t), buttons=1)
            await asyncio.sleep(dt)
        await asyncio.sleep(0.025)
        await self.abs_mouse_up()

    # Report ID 4: Consumer Control AC Home --------------------------------

    async def consumer_home(self) -> bool:
        if self.subscribed(4) == 0:
            return False
        await self.send(4, bytes([0x01]))
        await asyncio.sleep(0.055)
        await self.send(4, bytes([0x00]))
        return True

    # Report ID 5: Optional HID Boot Keyboard ------------------------------

    async def keyboard_press(self, modifiers: int, keycode: int, hold_ms: int = 25) -> bool:
        if 5 not in self.report_chars or self.subscribed(5) == 0:
            return False
        hold_s = max(0.012, min(0.5, hold_ms / 1000.0))
        await self.send(5, keyboard_report(modifiers, [keycode]))
        await asyncio.sleep(hold_s)
        await self.send(5, keyboard_report(0, []))
        return True

    async def keyboard_type(self, text: str, delay_ms: int = 25, press_enter: bool = False) -> tuple[bool, int, list[str]]:
        if 5 not in self.report_chars or self.subscribed(5) == 0:
            return False, 0, []
        delay_s = max(0.012, min(0.3, int(delay_ms) / 1000.0))
        hold_ms = max(12, min(40, int(delay_ms)))
        sent = 0
        skipped: list[str] = []
        # Normalize CRLF -> LF so we don't send double Enter
        norm = str(text or "").replace("\r\n", "\n")
        for ch in norm:
            enc = encode_ascii_key(ch)
            if enc is None:
                skipped.append(ch)
                continue
            mod, code = enc
            await self.keyboard_press(mod, code, hold_ms=hold_ms)
            sent += 1
            await asyncio.sleep(delay_s)
        if press_enter:
            await self.keyboard_press(MOD_NONE, NAMED_KEYS["enter"], hold_ms=hold_ms)
            sent += 1
            await asyncio.sleep(delay_s)
        return True, sent, skipped

    async def keyboard_hotkey(self, modifiers, key: str = "", hold_ms: int = 45) -> bool:
        if 5 not in self.report_chars or self.subscribed(5) == 0:
            return False
        mod, code = parse_hotkey(modifiers, key)
        return await self.keyboard_press(mod, code, hold_ms=hold_ms)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

HELP = """commands (touch coordinates are 0..10000, (0,0) = top-left):
  status                         show advertising / subscription state
  tap X Y [hold_ms]              absolute tap
  swipe X1 Y1 X2 Y2 [ms]         absolute swipe
  pinch CX CY R1 R2 [ms]         two-finger pinch (radius R1 -> R2)
  down X Y / move X Y / up       manual single-finger drag
  m DX DY                        relative mouse move (pixels-ish)
  home                           relative mouse: pin pointer to top-left
  click                          relative mouse: left click
  grid                           tap a 3x3 grid of points (blind, no measurement)
  probe                          3x3 absolute taps, compared with what the Safari probe page received
  events [N]                     print the last N events the probe page received (default 20)
  clear                          forget collected probe events
  help / quit

Measurement: open the URL printed at startup in iPhone Safari (same Wi-Fi as this PC).
"""

NO_ARG_COMMANDS = ("status", "help", "quit", "exit", "grid", "up", "home", "click", "probe", "clear")


def _linfit(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    """Least squares y = a*x + b; None if x has no spread."""
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return a, my - a * mx


def orientation_report(matched: list[tuple[int, int, dict]]) -> str:
    """Tell how the digitizer axes map onto the page: swapped? flipped? (rotation of the screen).

    Compares the two pairings sent_x/sent_y -> page_x/page_y by least squares and reads the slope
    signs. Rotation names match poc/poc3-integrated (r0 = portrait, r90/r270 = the two landscapes):
      r0   page_x ~ +sent_x, page_y ~ +sent_y        r180 page_x ~ -sent_x, page_y ~ -sent_y
      r90  page_x ~ +sent_y, page_y ~ -sent_x        r270 page_x ~ -sent_y, page_y ~ +sent_x
    """
    sx = [float(m[0]) for m in matched]
    sy = [float(m[1]) for m in matched]
    px = [m[2]["cx"] for m in matched]
    py = [m[2]["cy"] for m in matched]

    def sse(xs, ys):
        fit = _linfit(xs, ys)
        if not fit:
            return None
        a, b = fit
        return sum((a * x + b - y) ** 2 for x, y in zip(xs, ys)), a

    straight = (sse(sx, px), sse(sy, py))
    swapped = (sse(sy, px), sse(sx, py))
    if None in straight and None in swapped:
        return "orientation: not enough spread to tell"
    cost = lambda pair: float("inf") if None in pair else pair[0][0] + pair[1][0]  # noqa: E731
    is_swapped = cost(swapped) < cost(straight)
    (_, ap), (_, aq) = swapped if is_swapped else straight
    sp, sq = ("+" if ap > 0 else "-"), ("+" if aq > 0 else "-")
    names = {(False, "+", "+"): "r0", (True, "+", "-"): "r90", (False, "-", "-"): "r180", (True, "-", "+"): "r270"}
    name = names.get((is_swapped, sp, sq))
    src_p, src_q = ("sent_y", "sent_x") if is_swapped else ("sent_x", "sent_y")
    text = f"orientation: page_x ~ {sp}{src_p}, page_y ~ {sq}{src_q}  ->  axes {'SWAPPED' if is_swapped else 'not swapped'}"
    return text + (f", matches rotation {name}" if name else ", mirrored (unexpected)")


async def run_probe(hid: HidPeripheral, web: ProbeServer) -> None:
    web.clear()
    # Keep both axes away from the edges: Safari's address bar / toolbars swallow the extremes, and
    # in landscape the axes may swap, so an x that looks safe could land on the thin vertical axis.
    points = [(gx, gy) for gy in (3000, 5000, 7000) for gx in (3000, 5000, 7000)]
    sent: list[tuple[int, int, float]] = []
    for gx, gy in points:
        t0 = time.time()
        await hid.tap(gx, gy, hold_ms=120)
        sent.append((gx, gy, t0))
        await asyncio.sleep(0.7)
    await asyncio.sleep(0.5)

    events = web.snapshot()
    downs = [e for e in events if e.get("type") == "pointerdown"]
    print(f"probe page received {len(events)} events ({len(downs)} pointerdown)")
    if not events:
        print("  -> nothing arrived. Is the probe page open in Safari and in the foreground?")
        return

    matched: list[tuple[int, int, dict]] = []
    print(" sent(x,y)      -> observed norm(x,y)  client(x,y)    type   latency")
    for i, (gx, gy, t0) in enumerate(sent):
        t1 = sent[i + 1][2] if i + 1 < len(sent) else t0 + 1.2
        hit = next((e for e in downs if t0 <= e["t"] < t1), None)
        if hit is None:
            print(f" ({gx:5d},{gy:5d}) -> (no pointerdown in window)")
            continue
        matched.append((gx, gy, hit))
        print(
            f" ({gx:5d},{gy:5d}) -> ({hit['nx']:6d},{hit['ny']:6d})   "
            f"({hit['cx']:6.1f},{hit['cy']:6.1f})  {hit['ptype']:<6} {(hit['t'] - t0) * 1000:5.0f} ms"
        )
    print(f"matched {len(matched)}/{len(sent)} points; extra pointerdowns: {len(downs) - len(matched)}")
    fx = _linfit([m[0] for m in matched], [m[2]["nx"] for m in matched])
    fy = _linfit([m[1] for m in matched], [m[2]["ny"] for m in matched])
    if fx and fy:
        print(
            f"fit: observed_x = {fx[0]:.3f}*sent_x + {fx[1]:.0f}   observed_y = {fy[0]:.3f}*sent_y + {fy[1]:.0f}"
            "   (relative to the Safari viewport)"
        )
    if matched:
        # If the digitizer spans the whole screen 1:1, the viewport origin implied by every point is the same.
        lefts = [gx / 10000 * h["sw"] - h["cx"] for gx, gy, h in matched]
        tops = [gy / 10000 * h["sh"] - h["cy"] for gx, gy, h in matched]
        sw, sh = matched[0][2]["sw"], matched[0][2]["sh"]
        print(
            f"implied viewport origin if 0..10000 spans the {sw}x{sh} screen: "
            f"left={sum(lefts) / len(lefts):.1f}px (spread {max(lefts) - min(lefts):.1f}) "
            f"top={sum(tops) / len(tops):.1f}px (spread {max(tops) - min(tops):.1f})"
        )
        print("  -> a spread of a few px or less means the mapping is linear and 1:1 over the whole screen")

    if len(matched) >= 4:
        print("  " + orientation_report(matched))

    def lift_check(ev: list[dict]) -> str:
        """Each finger must be lifted where it last was; a jump means a bogus (0,0) lift frame."""
        bad = []
        for pid in sorted({e["id"] for e in ev}):
            mine = [e for e in ev if e["id"] == pid]
            ups = [e for e in mine if e["type"] == "pointerup"]
            before = [e for e in mine if e["type"] != "pointerup"]
            if not ups or not before:
                bad.append(f"id {pid}: no pointerup" if not ups else f"id {pid}: no move before up")
                continue
            d = ((ups[-1]["cx"] - before[-1]["cx"]) ** 2 + (ups[-1]["cy"] - before[-1]["cy"]) ** 2) ** 0.5
            if d > 20:
                bad.append(f"id {pid}: lifted {d:.0f}px away from its last position")
        return "lift OK (each finger lifted at its last position)" if not bad else "LIFT JUMP: " + "; ".join(bad)

    # Phase 2: single-finger swipe (expects pointermove events).
    t_swipe = time.time()
    await hid.swipe(5000, 7500, 5000, 2500, ms=600)
    await asyncio.sleep(0.6)
    ev = [e for e in web.snapshot() if e["t"] >= t_swipe and e.get("type") in ("pointerdown", "pointermove", "pointerup")]
    moves = [e for e in ev if e["type"] == "pointermove"]
    ys = [e["cy"] for e in ev]
    print(
        f"swipe: {len(ev)} events, {len(moves)} pointermove, "
        f"client y range {min(ys):.0f}..{max(ys):.0f}" if ys else "swipe: NO events reached the page"
    )
    if ev:
        print("  ", lift_check(ev))

    # Phase 3: two-finger pinch (expects two distinct pointer ids).
    t_pinch = time.time()
    await hid.pinch(5000, 5000, 800, 2800, ms=600)
    await asyncio.sleep(0.6)
    ev = [e for e in web.snapshot() if e["t"] >= t_pinch and e.get("type") in ("pointerdown", "pointermove", "pointerup")]
    ids = sorted({e["id"] for e in ev})
    xs_by_id = {i: [e["cx"] for e in ev if e["id"] == i] for i in ids}
    spans = ", ".join(f"id {i}: x {min(v):.0f}..{max(v):.0f}" for i, v in xs_by_id.items())
    print(f"pinch: {len(ev)} events, distinct pointer ids = {len(ids)}  ({spans})" if ev else "pinch: NO events reached the page")
    print("  -> 2 distinct ids that move apart means multi-touch works")
    if ev:
        print("  ", lift_check(ev))


async def run_command(hid: HidPeripheral, web: ProbeServer, line: str) -> bool:
    parts = line.split()
    if not parts:
        return True
    cmd = parts[0].lower()
    args = [int(a) for a in parts[1:]] if cmd not in NO_ARG_COMMANDS else []
    if cmd in ("quit", "exit"):
        return False
    if cmd == "probe":
        await run_probe(hid, web)
        return True
    if cmd == "clear":
        web.clear()
        return True
    if cmd == "events":
        for e in web.snapshot()[-(args[0] if args else 20):]:
            print(
                f"  {e['type']:<13} {e['ptype']:<6} id={e['id']} norm=({e['nx']},{e['ny']}) "
                f"buttons={e.get('buttons', 0)} viewport={e['vw']}x{e['vh']}"
            )
        return True
    if cmd == "help":
        print(HELP)
    elif cmd == "status":
        for s in hid.status():
            print("  ", s)
        print("   subscribed: mouse=%d touch=%d" % (hid.subscribed(1), hid.subscribed(2)))
    elif cmd == "tap":
        await hid.tap(*args)
    elif cmd == "swipe":
        await hid.swipe(*args)
    elif cmd == "pinch":
        await hid.pinch(*args)
    elif cmd in ("down", "move"):
        await hid.touch_down(*args)
    elif cmd == "up":
        await hid.touch_up()
    elif cmd == "m":
        await hid.mouse_move(*args)
    elif cmd == "home":
        await hid.mouse_home()
    elif cmd == "click":
        await hid.mouse_click()
    elif cmd == "grid":
        for gy in (1000, 5000, 9000):
            for gx in (1000, 5000, 9000):
                await hid.tap(gx, gy)
                await asyncio.sleep(0.4)
    else:
        print("unknown command; type 'help'")
    return True


async def amain(ns: argparse.Namespace) -> int:
    adapter = await BluetoothAdapter.get_default_async()
    if adapter is None or not adapter.is_peripheral_role_supported:
        print("ERROR: no Bluetooth LE adapter with peripheral role support", file=sys.stderr)
        return 2
    print(f"adapter: LE peripheral role supported = {adapter.is_peripheral_role_supported}")

    loop = asyncio.get_running_loop()
    hid = HidPeripheral(loop)
    await hid.build()
    await hid.start()
    await asyncio.sleep(1.0)
    states = hid.status()
    for s in states:
        print("service", s[0], "->", s[1])
    started = all(s[1].upper().endswith("STARTED") or s[1].endswith("2") for s in states)
    print("report map: %d bytes" % len(REPORT_MAP))

    if ns.selftest:
        await asyncio.sleep(ns.selftest)
        print("SELFTEST", "OK" if started else "FAILED")
        return 0 if started else 1

    web = ProbeServer(ns.web_port)
    try:
        web.start()
        for ip in ProbeServer.lan_ips():
            print(f"probe page: open http://{ip}:{ns.web_port}/ in iPhone Safari")
    except OSError as exc:
        print("warning: probe web server not started:", exc)

    print("\nOn the iPhone: Settings > Bluetooth > pair with this PC, and for the touch path")
    print("enable Settings > Accessibility > Zoom. For the mouse path enable AssistiveTouch.")
    print("Waiting for the iPhone to subscribe; type 'help' for commands.\n")
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        try:
            if not await run_command(hid, web, line.strip()):
                break
        except Exception as exc:  # keep the prompt alive on bad input
            print("error:", exc)
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selftest", type=float, metavar="SECONDS",
                    help="publish the service, wait, and exit (no phone needed)")
    ap.add_argument("--web-port", type=int, default=8000, help="port of the touch-probe page (default 8000)")
    ns = ap.parse_args()
    sys.exit(asyncio.run(amain(ns)))


if __name__ == "__main__":
    main()
