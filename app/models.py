from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from config import AppConfig


def parse_tailscale_ipv4_from_text(text: str) -> str:
    """Extract the first valid Tailscale CGNAT IPv4 address (100.64.0.0/10) from CLI/ifconfig output."""
    net = ipaddress.IPv4Network("100.64.0.0/10")
    for tok in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text or ""):
        try:
            ip = ipaddress.IPv4Address(tok)
            if ip in net:
                return tok
        except ValueError:
            continue
    return ""


def detect_tailscale_ipv4() -> str:
    """Return local Tailscale CGNAT IPv4 (100.64.0.0/10) if active, else ''."""
    net = ipaddress.IPv4Network("100.64.0.0/10")
    # 1. Fast zero-subprocess adapter check (<0.5ms; safe for background polling on Windows)
    try:
        import socket

        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            cand = info[4][0]
            try:
                if ipaddress.IPv4Address(cand) in net:
                    return cand
            except ValueError:
                continue
    except Exception:
        pass
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    cmds: list[list[str]] = [["tailscale", "ip", "-4"]]
    if os.name == "nt":
        cmds.extend([
            [r"C:\Program Files\Tailscale\tailscale.exe", "ip", "-4"],
            [r"C:\Program Files (x86)\Tailscale\tailscale.exe", "ip", "-4"],
        ])
    elif sys.platform == "darwin":
        cmds.extend([
            ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
            ["/usr/local/bin/tailscale", "ip", "-4"],
            ["/opt/homebrew/bin/tailscale", "ip", "-4"],
        ])
    for cmd in cmds:
        try:
            out = subprocess.check_output(
                cmd,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
                timeout=3,
            )
            found = parse_tailscale_ipv4_from_text(out)
            if found:
                return found
        except Exception:
            continue
    if os.name != "nt":
        try:
            out = subprocess.check_output(
                ["/sbin/ifconfig"] if Path("/sbin/ifconfig").exists() else ["ifconfig"],
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            found = parse_tailscale_ipv4_from_text(out)
            if found:
                return found
        except Exception:
            pass
    return ""


def can_run_bridge(config: "AppConfig") -> tuple[bool, str]:
    """Check whether this machine can act as a local Bridge (Windows WinRT BLE or macOS Native)."""
    if sys.platform == "darwin":
        return True, "macOS Native Engine (iPhone Mirroring / ESP32-S3)"
    if not config.uxplay_exe or not Path(config.uxplay_exe).exists():
        return False, f"Không tìm thấy uxplay.exe ({config.uxplay_exe or 'chưa cấu hình'})"
    try:
        import winrt.windows.devices.bluetooth  # noqa: F401
        import winrt.windows.devices.enumeration  # noqa: F401
    except Exception as exc:
        return False, f"Thiếu thư viện WinRT BLE (winrt): {exc}"
    return True, "OK"


@dataclass
class EngineStatus:
    mode: str = "charging"  # "charging" | "starting" | "remote" | "stopping"
    pc_name: str = ""
    wifi_ssid: str = ""
    tailscale_ip: str = ""
    bt_adapter_ok: bool | None = None
    bt_paired: bool = False
    bt_pairing_busy: bool = False
    bt_pairing_pin: str = ""
    hid_advertising: bool = False
    hid_subscribed: int = 0
    hid_reports: dict[str, int] = field(default_factory=lambda: {"1": 0, "2": 0, "3": 0, "4": 0})
    device_profile: str = "iphone"
    input_mode_active: str = "abs_mouse"
    uxplay_up: bool = False
    uxplay_pid: int | None = None
    airplay_window: bool = False
    airplay_decoder_active: str = "d3d11"
    airplay_restarts: int = 0
    stream_healthy: bool = False
    stream_state: str = "idle"  # "idle" | "healthy" | "stalled" | "frozen" | "disconnected" | "error"
    last_frame_age_sec: float | None = None
    last_feedback_age_sec: float | None = None
    last_visual_change_age_sec: float | None = None
    same_frame_streak: int = 0
    freeze_count: int = 0
    ipad_model: str = ""
    video_size: str = ""
    usb_plugged: bool = False
    landscape_rot: int = 90
    gestures: int = 0
    idle_remaining_sec: int | None = None
    banner_text: str = "Đang ở Chế độ Chỉ Sạc — Bấm 'Remote' khi muốn điều khiển thiết bị."
    banner_level: str = "info"  # "info" | "ok" | "warn" | "error"
    connection_via: str = ""  # Use mode: "Direct Tailscale" | "SSH Tunnel" | "Offline"
    stream_fps: float = 0.0
    stream_latency_ms: int = 0
    logs: list[str] = field(default_factory=list)
