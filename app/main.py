from __future__ import annotations

import argparse
import ctypes
import io
import math
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk
from PIL import Image, ImageTk

from config import APP_DIR, APP_VERSION, BASE_DIR, AppConfig, normalize_app_role

POC3_DIR = BASE_DIR / "IceScreenTouch" / "poc" / "poc3-integrated"
for _p in (str(APP_DIR), str(POC3_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

if sys.platform == "win32":
    from ctypes import wintypes as wt
    import winapi  # noqa: E402
else:
    wt = None  # type: ignore[assignment]
    winapi = None  # type: ignore[assignment]

from fleet import (  # noqa: E402
    FleetNode,
    find_node,
    http_bytes_node,
    http_json_node,
    load_fleet,
    probe_fleet_parallel,
    remove_node,
    upsert_node,
)
from icon_gen import ensure_icon  # noqa: E402
from models import EngineStatus, can_run_bridge, detect_tailscale_ipv4  # noqa: E402
from remote_client import RemoteClientEngine, detect_app_role  # noqa: E402
import updater  # noqa: E402

APP_USER_MODEL_ID = "AppleRemoteStudio.Unified"

# Ensure Windows taskbar groups and displays our unified icon
if sys.platform == "win32":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass

    # Win32 window embedding & branding helpers (64-bit safe)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _IS_64BIT = ctypes.sizeof(ctypes.c_void_p) == 8
    _GetWindowLongPtr = _user32.GetWindowLongPtrW if _IS_64BIT else _user32.GetWindowLongW
    _SetWindowLongPtr = _user32.SetWindowLongPtrW if _IS_64BIT else _user32.SetWindowLongW
    _GetWindowLongPtr.argtypes = [wt.HWND, ctypes.c_int]
    _GetWindowLongPtr.restype = ctypes.c_ssize_t
    _SetWindowLongPtr.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
    _SetWindowLongPtr.restype = ctypes.c_ssize_t
    _user32.SetParent.argtypes = [wt.HWND, wt.HWND]
    _user32.SetParent.restype = wt.HWND
    _user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    _user32.SetWindowPos.restype = wt.BOOL
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
else:
    _user32 = None
    _GetWindowLongPtr = None
    _SetWindowLongPtr = None

GWL_STYLE = -16
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000
WS_BORDER = 0x00800000
WS_DLGFRAME = 0x00400000
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

# Dark Apple-Glass palette matching Work PC + Home PC unified styling
C_BG = ("#f1f5f9", "#0b0e14")
C_PANEL = ("#ffffff", "#121722")
C_CARD = ("#f8fafc", "#181f2e")
C_STAT = ("#eef2f7", "#0f1522")
C_BEZEL = ("#e2e8f0", "#131a29")
C_MUTED = ("#475569", "#8b99b2")
C_BTN = ("#e2e8f0", "#1f293b")
C_BTN_HOVER = ("#cbd5e1", "#2b3750")

IDLE_OPTIONS = {
    "Không tự tắt": 0,
    "Sau 10 phút": 10,
    "Sau 30 phút": 30,
    "Sau 60 phút": 60,
}
IDLE_VALUE_TO_LABEL = {v: k for k, v in IDLE_OPTIONS.items()}
ROT_OPTIONS = ["90°", "270°", "0°", "180°"]

INPUT_MODE_LABELS = {
    "Tự động (khuyên dùng)": "auto",
    "Abs Mouse (iPhone iOS 26)": "abs_mouse",
    "Rel Mouse (AssistiveTouch)": "iphone_mouse",
    "Touch Digitizer (iPad)": "touch",
}
INPUT_MODE_TO_LABEL = {v: k for k, v in INPUT_MODE_LABELS.items()}

PROFILE_LABELS = {
    "Tự động": "auto",
    "iPhone 11 Pro (500×1080)": "iphone",
    "iPhone SE (608×1080)": "iphone_se",
    "iPad (810×1080)": "ipad",
}
PROFILE_TO_LABEL = {v: k for k, v in PROFILE_LABELS.items()}

DECODER_LABELS = {
    "Tự động (GPU D3D11 + tự fallback)": "auto",
    "GPU D3D11 (d3d11h264dec)": "d3d11",
    "CPU ổn định (avdec_h264)": "avdec",
}
DECODER_TO_LABEL = {v: k for k, v in DECODER_LABELS.items()}

ROLE_LABELS = {
    "Tự động (Auto)": "auto",
    "Bridge (Máy gắn iPhone/iPad)": "bridge",
    "Use (Điều khiển từ xa)": "use",
}
ROLE_TO_LABEL = {v: k for k, v in ROLE_LABELS.items()}

FPS_CHOICES = [
    ("1.5 FPS", 1.5),
    ("4 FPS", 4.0),
    ("Max", 10.0),
    ("Pause", 0.0),
]


def _format_mmss(sec: int) -> str:
    m, s = divmod(max(0, sec), 60)
    return f"{m:02d}:{s:02d}"


def _apply_win32_branding(hwnd: int, icon_path: Path, dark: bool = True) -> None:
    """Apply dark Windows titlebar and crisp custom .ico to titlebar & taskbar."""
    if os.name != "nt" or not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(attr), ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass
    try:
        if icon_path.exists():
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            LR_DEFAULTSIZE = 0x0040
            WM_SETICON = 0x0080
            _user32.LoadImageW.restype = wt.HANDLE
            h_small = _user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            h_big = _user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if h_small:
                _user32.SendMessageW(wt.HWND(hwnd), WM_SETICON, 0, h_small)
            if h_big:
                _user32.SendMessageW(wt.HWND(hwnd), WM_SETICON, 1, h_big)
    except Exception:
        pass


def create_desktop_shortcut() -> tuple[bool, str]:
    try:
        icon_path = ensure_icon(APP_DIR / "ipad_remote.ico", force=True)
        launcher = BASE_DIR / "iPad-Remote.vbs"
        desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
        updated = []
        for name in ("Apple Remote.lnk", "iPad-Remote.vbs - Shortcut.lnk", "iPad Remote.lnk"):
            shortcut_path = desktop / name
            if name != "Apple Remote.lnk" and not shortcut_path.exists():
                continue
            ps = (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$s = $ws.CreateShortcut('{str(shortcut_path).replace(chr(39), chr(39)*2)}'); "
                "$s.TargetPath = 'wscript.exe'; "
                f"$s.Arguments = '\"{str(launcher)}\"'; "
                f"$s.WorkingDirectory = '{str(BASE_DIR).replace(chr(39), chr(39)*2)}'; "
                f"$s.IconLocation = '{str(icon_path).replace(chr(39), chr(39)*2)},0'; "
                "$s.Description = 'Apple Remote - Unified Bridge & Use App (iPhone/iPad)'; "
                "$s.Save()"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
            updated.append(name)
        return True, f"Đã cập nhật icon & lối tắt Desktop: {', '.join(updated)}"
    except Exception as exc:
        return False, f"Không tạo được lối tắt: {exc}"


class AppleRemoteApp(ctk.CTk):
    """Single Unified Apple Remote App: Bridge (Host), Use (Remote Controller), and Mesh Wall (Multi-Phone)."""

    def __init__(
        self,
        mode_override: str | None = None,
        node_override: str | None = None,
        open_mesh: bool = False,
    ) -> None:
        self.config_data = AppConfig.load()
        ctk.set_appearance_mode(self.config_data.theme)
        ctk.set_default_color_theme("blue")

        super().__init__()
        self._node_override_obj = find_node(node_override) if node_override else None
        if self._node_override_obj is not None:
            mode_override = "use"
            self.config_data.remote_bridge_url = self._node_override_obj.normalized_url()
            self.config_data.ssh_tunnel_host = self._node_override_obj.ssh_tunnel_host
            self.config_data.tunnel_local_port = self._node_override_obj.tunnel_local_port
            self.config_data.ipad_name = self._node_override_obj.name
            if self._node_override_obj.profile in ("ipad", "iphone", "iphone_se"):
                self.config_data.device_profile = self._node_override_obj.profile

        self._mode_override = normalize_app_role(mode_override) if mode_override else None
        self.active_role = detect_app_role(self.config_data, override=self._mode_override)
        self._bridge_available, self._bridge_reason = can_run_bridge(self.config_data)
        self._icon_path = ensure_icon(APP_DIR / "ipad_remote.ico", force=False)
        self._dock_open: bool = not bool(getattr(self.config_data, "compact_dock", True))
        self._mesh_wall_open = bool(open_mesh)
        self._fleet_nodes: list[FleetNode] = load_fleet()
        self._mesh_probe_busy = False
        self._mesh_results: list[dict] = []
        self._mesh_thumb_refs: dict[str, ctk.CTkImage] = {}
        self._mesh_card_widgets: dict[str, dict] = {}
        self._local_ts_ip = detect_tailscale_ipv4()

        role_tag = "Bridge" if self.active_role == "bridge" else (
            f"Use · {self._node_override_obj.name}" if self._node_override_obj else "Use"
        )
        self.title(f"Apple Remote v{APP_VERSION} · {role_tag}")
        self.configure(fg_color=C_BG)
        # Start tall and uncluttered so embedded AirPlay captures stay full-size & crisp (>=800px height)
        try:
            sw = int(self.winfo_screenwidth() or 1920)
            sh = int(self.winfo_screenheight() or 1080)
            default_w = 1140 if self._dock_open else 760
            win_w = min(default_w, max(640, sw - 80))
            win_h = min(1000, max(820, sh - 56))
        except Exception:
            win_w, win_h = (1120 if self._dock_open else 760), 940
        self.geometry(self.config_data.window_geometry.strip() or f"{win_w}x{win_h}")
        self.minsize(540, 600)
        if self.config_data.window_maximized:
            self.after(250, lambda: self.state("zoomed"))

        self._logo_ctk_img = None
        try:
            self.iconbitmap(default=str(self._icon_path))
            png_path = self._icon_path.with_suffix(".png")
            if png_path.exists():
                pil_logo = Image.open(png_path)
                self._logo_ctk_img = ctk.CTkImage(light_image=pil_logo, dark_image=pil_logo, size=(34, 34))
        except Exception:
            pass

        self.engine = self._create_engine(self.active_role)
        self.engine.start_engine()

        self._scanned_devices: dict[str, tuple[str, str]] = {}
        self._last_log_count = 0
        self._toast_after_id: str | None = None

        # Embedded D3D11 window state (Bridge mode)
        self._embedded_hwnd: int | None = None
        self._embedded_orig_style: int | None = None
        self._last_embed_layout: tuple[int, int, str] | None = None

        # Interactive Canvas state (Use mode)
        self._remote_photo: ImageTk.PhotoImage | None = None
        self._remote_frame_seq: int = -1
        self._remote_draw_rect: tuple[int, int, int, int] = (0, 0, 1, 1)
        self._canvas_drag: dict | None = None
        self._last_click_info: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._pending_tap_id: str | None = None
        self._wheel_lock_until: float = 0.0
        self._show_grid: bool = False
        self._ripples: list[tuple[float, float, float, str]] = []

        self._build_ui()
        self.after(80, self._apply_window_chrome)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Global keyboard shortcuts
        for seq, fn in (
            ("<KeyPress-h>", self._hk(self.engine.send_home, "Home")),
            ("<KeyPress-H>", self._hk(self.engine.send_home, "Home")),
            ("<KeyPress-w>", self._hk(self.engine.wake_screen, "Wake")),
            ("<KeyPress-W>", self._hk(self.engine.wake_screen, "Wake")),
            ("<KeyPress-m>", self._hk(self._on_auto_mirror, None)),
            ("<KeyPress-M>", self._hk(self._on_auto_mirror, None)),
            ("<KeyPress-r>", self._hk(self._on_cycle_rot, None)),
            ("<KeyPress-R>", self._hk(self._on_cycle_rot, None)),
            ("<KeyPress-g>", self._hk(self._on_toggle_grid, None)),
            ("<KeyPress-G>", self._hk(self._on_toggle_grid, None)),
            ("<KeyPress-s>", self._hk(self._on_save_snapshot, None)),
            ("<KeyPress-S>", self._hk(self._on_save_snapshot, None)),
        ):
            self.bind(seq, fn)

        if self.active_role == "bridge" and self.config_data.auto_connect_on_launch:
            self.after(400, lambda: self.engine.start_remote(auto_pair_if_needed=True))

        self._poll_status()
        if self.active_role == "use" or sys.platform != "win32":
            self._poll_remote_frame()
        if self._mesh_wall_open:
            self.after(200, lambda: self._set_mesh_wall(True))
        self.after(1200, self._refresh_fleet_async)
        self.after(2400, self._check_update_async)

    def _create_engine(self, role: str):
        if role == "bridge":
            if sys.platform == "darwin":
                try:
                    from macos_backend import MacRemoteEngine

                    return MacRemoteEngine(self.config_data)
                except Exception as exc:
                    self.active_role = "use"
                    self._bridge_available = False
                    self._bridge_reason = f"Không tải được macOS Engine: {exc}"
            else:
                try:
                    from backend import RemoteEngine  # Lazy import: safe on Use PCs without WinRT!
                    return RemoteEngine(self.config_data)
                except Exception as exc:
                    self.active_role = "use"
                    self._bridge_available = False
                    self._bridge_reason = f"Không tải được Bridge engine: {exc}"
        return RemoteClientEngine(self.config_data)

    def _apply_window_chrome(self) -> None:
        if sys.platform != "win32":
            return
        try:
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id()) or self.winfo_id()
            _apply_win32_branding(int(hwnd), self._icon_path, dark=(self.config_data.theme == "dark"))
        except Exception:
            pass

    def _show_toast(self, text: str, duration_ms: int = 2400) -> None:
        if not hasattr(self, "toast_label"):
            return
        self.toast_label.configure(text=f"  {text}  ")
        # Anchor cleanly inside the top header so toast NEVER covers the live mirror screen
        self.toast_label.place(relx=0.5, y=10, anchor="n")
        self.toast_label.lift()
        if self._toast_after_id:
            try:
                self.after_cancel(self._toast_after_id)
            except Exception:
                pass
        self._toast_after_id = self.after(duration_ms, lambda: self.toast_label.place_forget())

    # --- UI Construction -----------------------------------------------------

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)
        self.grid_rowconfigure(1, weight=1)

        # Unified Slim Top Header Bar
        header = ctk.CTkFrame(self, corner_radius=12, fg_color=C_PANEL, border_width=1, border_color=("#cbd5e1", "#1e293b"))
        header.grid(row=0, column=0, columnspan=2, padx=8, pady=(6, 4), sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        if self._logo_ctk_img is not None:
            ctk.CTkLabel(header, text="", image=self._logo_ctk_img).grid(row=0, column=0, padx=(10, 6), pady=5, sticky="w")

        title_col = ctk.CTkFrame(header, fg_color="transparent")
        title_col.grid(row=0, column=1, padx=(2, 8), pady=4, sticky="w")
        ctk.CTkLabel(
            title_col,
            text=f"Apple Remote v{APP_VERSION}",
            font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"),
        ).pack(anchor="w")
        self.subtitle_label = ctk.CTkLabel(
            title_col,
            text=f"{self.config_data.ipad_name} • {'Bridge' if self.active_role == 'bridge' else 'Use'}",
            font=ctk.CTkFont(family="Segoe UI", size=10),
            text_color=C_MUTED,
        )
        self.subtitle_label.pack(anchor="w")

        # Right Header Controls: Minimal clutter-free bar (Studio + Update + Expand/Collapse Dock + Live Status)
        right_bar = ctk.CTkFrame(header, fg_color="transparent")
        right_bar.grid(row=0, column=2, padx=10, pady=5, sticky="e")

        self.btn_studio_open = ctk.CTkButton(
            right_bar,
            text="🚀 Studio",
            width=76,
            height=28,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#0ea5e9",
            hover_color="#0284c7",
            text_color="white",
            command=self._on_open_studio_miniapp,
        )
        self.btn_studio_open.pack(side="left", padx=(0, 6))

        self._update_info: dict = {}
        self.btn_update = ctk.CTkButton(
            right_bar,
            text="⬆️ Update",
            width=76,
            height=28,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=("#e2e8f0", "#1b2436"),
            hover_color=("#cbd5e1", "#26324a"),
            text_color=("gray10", "#cbd5e1"),
            command=self._on_click_update,
        )
        self.btn_update.pack(side="left", padx=(0, 6))

        self.btn_dock_toggle = ctk.CTkButton(
            right_bar,
            text="◀ Gọn" if self._dock_open else "⚙️ Bảng",
            width=74,
            height=28,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#0284c7" if self._dock_open else ("#e2e8f0", "#1b2436"),
            hover_color="#0369a1" if self._dock_open else ("#cbd5e1", "#26324a"),
            text_color="white" if self._dock_open else ("gray10", "#e2e8f0"),
            command=self._on_toggle_dock,
        )
        self.btn_dock_toggle.pack(side="left", padx=(0, 8))

        self.conn_pill = ctk.CTkLabel(
            right_bar,
            text="● STANDBY",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            corner_radius=12,
            fg_color=("#cbd5e1", "#1e293b"),
            text_color=("#0f172a", "#e2e8f0"),
            padx=10,
            pady=4,
        )
        self.conn_pill.pack(side="left")

        # LEFT PANEL: Live Bezel Screen Stage (expands full width when dock is collapsed)
        self._build_screen_stage()

        # RIGHT PANEL: Collapsible Control Dock (hidden by default for clean full-size mirror)
        self.dock_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.dock_frame.grid_columnconfigure(0, weight=1)
        self.dock_frame.grid_rowconfigure(1, weight=1)

        dock_top = ctk.CTkFrame(self.dock_frame, fg_color="transparent")
        dock_top.grid(row=0, column=0, padx=0, pady=(0, 6), sticky="ew")

        self.role_switcher = ctk.CTkSegmentedButton(
            dock_top,
            values=["🖥 Bridge", "🌐 Use"],
            height=28,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            selected_color="#0284c7",
            selected_hover_color="#0369a1",
            unselected_color=("#e2e8f0", "#1b2436"),
            unselected_hover_color=("#cbd5e1", "#26324a"),
            command=self._on_header_switch_role,
        )
        self.role_switcher.set("🖥 Bridge" if self.active_role == "bridge" else "🌐 Use")
        self.role_switcher.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_mesh_toggle = ctk.CTkButton(
            dock_top,
            text="🕸 Mesh",
            width=74,
            height=28,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#7c3aed" if self._mesh_wall_open else ("#e2e8f0", "#1b2436"),
            hover_color="#6d28d9",
            text_color="white" if self._mesh_wall_open else ("gray10", "#e2e8f0"),
            command=self._on_toggle_mesh_wall,
        )
        self.btn_mesh_toggle.pack(side="right")

        self.tabs = ctk.CTkTabview(
            self.dock_frame,
            width=376,
            corner_radius=12,
            fg_color=C_PANEL,
            segmented_button_fg_color=("#e2e8f0", "#0f1522"),
            segmented_button_selected_color="#0284c7",
            segmented_button_selected_hover_color="#0369a1",
            border_width=1,
            border_color=("#cbd5e1", "#1e293b"),
        )
        self.tabs.grid(row=1, column=0, sticky="nsew")
        self.tab_ctrl = self.tabs.add("Điều khiển")
        self.tab_mesh = self.tabs.add("Mạng lưới")
        self.tab_settings = self.tabs.add("Cài đặt")
        self.tab_help = self.tabs.add("Nhật ký")

        self._build_control_tab()
        self._build_mesh_tab()
        self._build_settings_tab()
        self._build_help_tab()

        if self._dock_open:
            self.dock_frame.grid(row=1, column=1, padx=(4, 8), pady=(0, 8), sticky="nsew")
        else:
            self.dock_frame.grid_remove()

        # Floating Toast Notification (anchored in header, never over screen)
        self.toast_label = ctk.CTkLabel(
            self,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            corner_radius=14,
            fg_color="#0f172a",
            text_color="#e0f2fe",
            padx=12,
            pady=5,
        )

    def _build_screen_stage(self) -> None:
        stage_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            fg_color=C_PANEL,
            border_width=1,
            border_color=("#cbd5e1", "#1e293b"),
        )
        stage_card.grid(
            row=1,
            column=0,
            columnspan=(1 if self._dock_open else 2),
            padx=((8, 4) if self._dock_open else 8),
            pady=(0, 8),
            sticky="nsew",
        )
        stage_card.grid_columnconfigure(0, weight=1)
        stage_card.grid_rowconfigure(1, weight=1)

        # Compact mini toolbar above bezel (zero clutter, zero screen overlap)
        bar = ctk.CTkFrame(stage_card, corner_radius=9, fg_color=C_CARD)
        bar.grid(row=0, column=0, padx=6, pady=(6, 4), sticky="ew")
        bar.grid_columnconfigure(0, weight=1)

        self.stage_info = ctk.CTkLabel(
            bar,
            text="📱 Đang chờ màn hình...",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("gray15", "#e2e8f0"),
            anchor="w",
        )
        self.stage_info.grid(row=0, column=0, padx=8, pady=4, sticky="w")

        mini_btns = ctk.CTkFrame(bar, fg_color="transparent")
        mini_btns.grid(row=0, column=1, padx=4, pady=3, sticky="e")

        if not (self.active_role == "bridge" and sys.platform == "win32"):
            self.coord_hud = ctk.CTkLabel(
                mini_btns,
                text="",
                font=ctk.CTkFont(family="Consolas", size=10),
                text_color="#7dd3fc",
                padx=4,
            )
            self.coord_hud.pack(side="left", padx=(0, 4))
        else:
            self.coord_hud = None

        self.btn_stage_power = ctk.CTkButton(
            mini_btns, text="🔋 Sạc", width=62, height=25, corner_radius=7,
            fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
            font=ctk.CTkFont(size=11, weight="bold"), command=self._on_toggle_power_quick,
        )
        self.btn_stage_power.pack(side="left", padx=2)

        ctk.CTkButton(
            mini_btns, text="🏠 Home", width=64, height=25, corner_radius=7,
            fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
            font=ctk.CTkFont(size=11, weight="bold"), command=self.engine.send_home,
        ).pack(side="left", padx=2)

        ctk.CTkButton(
            mini_btns, text="🔄 Reset", width=66, height=25, corner_radius=7,
            fg_color="#0e7490", hover_color="#155e75",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self.engine.restart_airplay("Nút Reset AirPlay trên toolbar"),
        ).pack(side="left", padx=2)

        if self.active_role == "bridge":
            self.btn_embed_toggle = ctk.CTkButton(
                mini_btns,
                text="🪟 Tách" if self.config_data.embed_screen else "📥 Gộp",
                width=60,
                height=25,
                corner_radius=7,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11),
                command=self._on_toggle_embed,
            )
            self.btn_embed_toggle.pack(side="left", padx=2)
            self.btn_stage_grid = None
        else:
            self.btn_embed_toggle = None
            self.btn_stage_grid = ctk.CTkButton(
                mini_btns,
                text="⊞ Lưới",
                width=58,
                height=25,
                corner_radius=7,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11),
                command=self._on_toggle_grid,
            )
            self.btn_stage_grid.pack(side="left", padx=2)

        # Device Bezel Stage (minimal padding for maximum capture resolution)
        self.stage_card = stage_card
        self.screen_outer = ctk.CTkFrame(
            stage_card,
            corner_radius=12,
            fg_color="#05070c",
            border_width=1,
            border_color=("#cbd5e1", "#1e293b"),
        )
        self.screen_outer.grid(row=1, column=0, padx=6, pady=(0, 6), sticky="nsew")
        self.screen_outer.grid_columnconfigure(0, weight=1)
        self.screen_outer.grid_rowconfigure(0, weight=1)

        if self.active_role == "bridge" and sys.platform == "win32":
            self.screen_host = tk.Frame(self.screen_outer, bg="#05070c", highlightthickness=0, bd=0)
            self.screen_host.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
            self.screen_host.bind("<Configure>", lambda _e: self._layout_embedded_hwnd(force=True))
            self.remote_canvas = None
        else:
            self.screen_host = None
            self.remote_canvas = tk.Canvas(
                self.screen_outer, bg="#05070c", highlightthickness=0, bd=0, cursor="crosshair"
            )
            self.remote_canvas.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
            self.remote_canvas.bind("<Motion>", self._on_canvas_motion)
            self.remote_canvas.bind("<ButtonPress-1>", self._on_canvas_down)
            self.remote_canvas.bind("<B1-Motion>", self._on_canvas_drag)
            self.remote_canvas.bind("<ButtonRelease-1>", self._on_canvas_up)
            self.remote_canvas.bind("<ButtonPress-3>", self._on_canvas_right_click)
            self.remote_canvas.bind("<MouseWheel>", self._on_canvas_wheel)
            self.remote_canvas.bind("<Configure>", lambda _e: self._redraw_remote_canvas(force_resize=True))

        # Standby / Waiting Overlay
        self.placeholder = ctk.CTkFrame(
            self.screen_outer, corner_radius=16, fg_color="#111827", border_width=1, border_color="#26324a"
        )
        self.placeholder.place(relx=0.5, rely=0.5, anchor="center")

        self.placeholder_title = ctk.CTkLabel(
            self.placeholder,
            text="📱 Chưa có màn hình AirPlay",
            font=ctk.CTkFont(family="Segoe UI", size=16, weight="bold"),
            text_color="#f8fafc",
        )
        self.placeholder_title.pack(padx=28, pady=(22, 6))

        self.placeholder_sub = ctk.CTkLabel(
            self.placeholder,
            text=f"Trên {self.config_data.ipad_name}, chọn Phản chiếu màn hình → '{self.config_data.airplay_name}'\nhoặc bấm Auto Mirror bên dưới.",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#94a3b8",
            justify="center",
            wraplength=340,
        )
        self.placeholder_sub.pack(padx=24, pady=(0, 16))

        ph_btns = ctk.CTkFrame(self.placeholder, fg_color="transparent")
        ph_btns.pack(padx=20, pady=(0, 20))
        ctk.CTkButton(
            ph_btns, text="⚡ Auto Mirror", width=124, height=34, corner_radius=9,
            fg_color="#0284c7", hover_color="#0369a1", font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_auto_mirror,
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            ph_btns, text="☀️ Wake", width=84, height=34, corner_radius=9,
            fg_color="#1f293b", hover_color="#334155", font=ctk.CTkFont(size=12, weight="bold"),
            command=self.engine.wake_screen,
        ).pack(side="left", padx=4)
        if self.active_role == "use":
            ctk.CTkButton(
                ph_btns, text="🔌 Re-Tunnel", width=106, height=34, corner_radius=9,
                fg_color="#0e7490", hover_color="#155e75", font=ctk.CTkFont(size=12, weight="bold"),
                command=self._on_reconnect_tunnel,
            ).pack(side="left", padx=4)
        else:
            ctk.CTkButton(
                ph_btns, text="🔄 Reset AirPlay", width=120, height=34, corner_radius=9,
                fg_color="#0e7490", hover_color="#155e75", font=ctk.CTkFont(size=12, weight="bold"),
                command=lambda: self.engine.restart_airplay("Placeholder Reset AirPlay"),
            ).pack(side="left", padx=4)

    def _build_control_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_ctrl, corner_radius=8, fg_color="transparent")
        scroll.pack(fill="both", expand=True, padx=0, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        # 1. Dynamic Saved-Device Selector (USB hot-swap + exclusive BLE lock) & Power Mode Bar
        power_card = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
        power_card.grid(row=0, column=0, padx=2, pady=(2, 8), sticky="ew")
        power_card.grid_columnconfigure(0, weight=1)
        power_card.grid_columnconfigure(1, weight=1)

        saved_names = [str(d.get("name") or d.get("profile") or "Device") for d in (self.config_data.saved_devices or [])]
        if not saved_names:
            saved_names = [self.config_data.ipad_name or "iPhone"]
        cur_dev_name = self.config_data.ipad_name if self.config_data.ipad_name in saved_names else saved_names[0]
        self.var_quick_dev = ctk.StringVar(value=cur_dev_name)
        self.menu_quick_dev = ctk.CTkOptionMenu(
            power_card,
            values=saved_names,
            variable=self.var_quick_dev,
            height=32,
            corner_radius=9,
            fg_color=("#e2e8f0", "#0f1522"),
            button_color="#0284c7",
            button_hover_color="#0369a1",
            text_color=("gray10", "#f1f5f9"),
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_quick_switch_device,
        )
        self.menu_quick_dev.grid(row=0, column=0, columnspan=2, padx=8, pady=(8, 4), sticky="ew")

        self.btn_connect = ctk.CTkButton(
            power_card,
            text="🟢 Remote (Bật)",
            height=40,
            corner_radius=9,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._on_quick_connect,
        )
        self.btn_connect.grid(row=1, column=0, padx=(8, 4), pady=(4, 8), sticky="ew")

        self.btn_charge = ctk.CTkButton(
            power_card,
            text="🔋 Chỉ Sạc (Mát)",
            height=40,
            corner_radius=9,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#b45309",
            hover_color="#92400e",
            command=self._on_charge_mode,
        )
        self.btn_charge.grid(row=1, column=1, padx=(4, 8), pady=(4, 8), sticky="ew")

        # 2. Live Status Banner
        self.banner_frame = ctk.CTkFrame(scroll, corner_radius=10, fg_color=("#dbeafe", "#1e293b"))
        self.banner_frame.grid(row=1, column=0, padx=2, pady=(0, 8), sticky="ew")
        self.banner_frame.grid_columnconfigure(0, weight=1)

        self.banner_label = ctk.CTkLabel(
            self.banner_frame,
            text="Đang kiểm tra kết nối...",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            wraplength=330,
            justify="left",
        )
        self.banner_label.grid(row=0, column=0, padx=10, pady=7, sticky="w")

        # 3. 2x2 Apple-Glass Stats Grid
        stats_card = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
        stats_card.grid(row=2, column=0, padx=2, pady=(0, 8), sticky="ew")
        stats_card.grid_columnconfigure(0, weight=1)
        stats_card.grid_columnconfigure(1, weight=1)

        hdr = ctk.CTkFrame(stats_card, fg_color="transparent")
        hdr.grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="ew")
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr, text="TRẠNG THÁI THIẾT BỊ",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=C_MUTED,
        ).grid(row=0, column=0, sticky="w")
        self.fps_badge = ctk.CTkLabel(
            hdr, text="60 FPS Native" if self.active_role == "bridge" else "-- FPS · --ms",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            text_color="#38bdf8",
        )
        self.fps_badge.grid(row=0, column=1, sticky="e")

        self.st_hid = self._make_stat_tile(stats_card, 1, 0, "Bluetooth HID")
        self.st_air = self._make_stat_tile(stats_card, 1, 1, "AirPlay Mirror")
        self.st_dev = self._make_stat_tile(stats_card, 2, 0, "Thiết bị / Input")
        self.st_net = self._make_stat_tile(
            stats_card, 2, 1, "Bridge API" if self.active_role == "bridge" else "Kết nối Bridge"
        )

        # 4. Simplified Quick Controls (5 clean buttons, zero duplicates)
        actions = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
        actions.grid(row=3, column=0, padx=2, pady=(0, 8), sticky="ew")
        actions.grid_columnconfigure(0, weight=1)
        actions.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            actions, text="THAO TÁC NHANH",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=C_MUTED,
        ).grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 6), sticky="w")

        ctk.CTkButton(
            actions, text="📺 Tự Chiếu Màn Hình", height=38, corner_radius=9,
            fg_color="#0891b2", hover_color="#0e7490",
            font=ctk.CTkFont(size=12, weight="bold"), command=self._on_auto_mirror,
        ).grid(row=1, column=0, columnspan=2, padx=8, pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            actions, text="🚀 Cài Máy Mới", height=36, corner_radius=9,
            fg_color="#2563eb", hover_color="#1d4ed8", text_color="white",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._on_open_studio_miniapp("#setup"),
        ).grid(row=2, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            actions, text="📤 Đẩy Media", height=36, corner_radius=9,
            fg_color="#7c3aed", hover_color="#6d28d9", text_color="white",
            font=ctk.CTkFont(size=12, weight="bold"), command=self._on_push_media_dialog,
        ).grid(row=2, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

        self.btn_dock_grid = None
        if self.active_role == "bridge":
            ctk.CTkButton(
                actions, text="🔗 Ghép Bluetooth", height=34, corner_radius=9,
                fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
                font=ctk.CTkFont(size=12, weight="bold"), command=self._on_pair_click,
            ).grid(row=3, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

            ctk.CTkButton(
                actions, text="↻ Xoay 90°", height=34, corner_radius=9,
                fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
                font=ctk.CTkFont(size=12), command=self._on_cycle_rot,
            ).grid(row=3, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

            self.var_ai_ctl = ctk.BooleanVar(value=self.config_data.ai_control_enabled)
            ctk.CTkSwitch(
                actions,
                text=f"🤖 Mở API cho Studio & AI (:{self.config_data.ai_port})",
                variable=self.var_ai_ctl,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_toggle_ai,
            ).grid(row=4, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="w")
            self.fps_seg = None
        else:
            self.var_ai_ctl = ctk.BooleanVar(value=self.config_data.ai_control_enabled)
            ctk.CTkButton(
                actions, text="🔌 Nối Lại", height=34, corner_radius=9,
                fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
                font=ctk.CTkFont(size=12, weight="bold"), command=self._on_reconnect_tunnel,
            ).grid(row=3, column=0, padx=(8, 4), pady=(0, 8), sticky="ew")

            ctk.CTkButton(
                actions, text="📸 Lưu Ảnh", height=34, corner_radius=9,
                fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
                font=ctk.CTkFont(size=12), command=self._on_save_snapshot,
            ).grid(row=3, column=1, padx=(4, 8), pady=(0, 8), sticky="ew")

            # 5. FPS Selector Card (Use mode)
            fps_card = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
            fps_card.grid(row=4, column=0, padx=2, pady=(0, 8), sticky="ew")
            fps_card.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                fps_card, text="TỐC ĐỘ KHUNG HÌNH",
                font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
                text_color=C_MUTED,
            ).grid(row=0, column=0, padx=10, pady=(8, 4), sticky="w")

            self.fps_seg = ctk.CTkSegmentedButton(
                fps_card,
                values=[lbl for lbl, _ in FPS_CHOICES],
                height=30,
                corner_radius=8,
                font=ctk.CTkFont(size=11, weight="bold"),
                selected_color="#0284c7",
                command=self._on_fps_seg,
            )
            cur_fps = self.config_data.use_target_fps
            best_lbl = min(FPS_CHOICES, key=lambda kv: abs(kv[1] - cur_fps))[0]
            self.fps_seg.set(best_lbl)
            self.fps_seg.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="ew")

    def _make_stat_tile(self, parent, row: int, col: int, title: str) -> ctk.CTkLabel:
        tile = ctk.CTkFrame(parent, corner_radius=9, fg_color=C_STAT)
        px = (8, 4) if col == 0 else (4, 8)
        py = (0, 6) if row == 1 else (0, 8)
        tile.grid(row=row, column=col, padx=px, pady=py, sticky="ew")
        ctk.CTkLabel(
            tile, text=title, font=ctk.CTkFont(family="Segoe UI", size=10), text_color=C_MUTED, anchor="w"
        ).pack(fill="x", padx=8, pady=(5, 0))
        val = ctk.CTkLabel(
            tile, text="--", font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), anchor="w"
        )
        val.pack(fill="x", padx=8, pady=(1, 6))
        return val

    # --- Phone Mesh Wall & Fleet Tab -----------------------------------------

    def _build_mesh_stage_overlay(self) -> None:
        if hasattr(self, "mesh_stage") and self.mesh_stage is not None:
            return
        self.mesh_stage = ctk.CTkFrame(
            self,
            corner_radius=14,
            fg_color=C_PANEL,
            border_width=1,
            border_color=("#cbd5e1", "#1e293b"),
        )
        self.mesh_stage.grid_columnconfigure(0, weight=1)
        self.mesh_stage.grid_rowconfigure(1, weight=1)

        mbar = ctk.CTkFrame(self.mesh_stage, corner_radius=10, fg_color=C_CARD)
        mbar.grid(row=0, column=0, padx=10, pady=(10, 6), sticky="ew")
        mbar.grid_columnconfigure(0, weight=1)

        self.mesh_title_lbl = ctk.CTkLabel(
            mbar,
            text="🕸 Mạng lưới điện thoại (Apple Mesh)",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            anchor="w",
        )
        self.mesh_title_lbl.grid(row=0, column=0, padx=10, pady=7, sticky="w")

        mbtns = ctk.CTkFrame(mbar, fg_color="transparent")
        mbtns.grid(row=0, column=1, padx=6, pady=4, sticky="e")

        ctk.CTkButton(
            mbtns, text="🔄 Quét", width=68, height=27, corner_radius=8,
            fg_color="#0284c7", hover_color="#0369a1",
            font=ctk.CTkFont(size=11, weight="bold"), command=self._refresh_fleet_async,
        ).pack(side="left", padx=2)
        ctk.CTkButton(
            mbtns, text="⚡ Mirror All", width=92, height=27, corner_radius=8,
            fg_color="#0891b2", hover_color="#0e7490",
            font=ctk.CTkFont(size=11, weight="bold"), command=lambda: self._fleet_broadcast("/auto_mirror", {}, "Auto Mirror All"),
        ).pack(side="left", padx=2)
        ctk.CTkButton(
            mbtns, text="🔋 Sạc All", width=76, height=27, corner_radius=8,
            fg_color="#b45309", hover_color="#92400e",
            font=ctk.CTkFont(size=11, weight="bold"), command=lambda: self._fleet_broadcast("/mode", {"mode": "charging"}, "Chỉ Sạc All"),
        ).pack(side="left", padx=2)
        ctk.CTkButton(
            mbtns, text="✕ Đóng Mesh", width=92, height=27, corner_radius=8,
            fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"),
            font=ctk.CTkFont(size=11), command=lambda: self._set_mesh_wall(False),
        ).pack(side="left", padx=2)

        self.mesh_wall_scroll = ctk.CTkScrollableFrame(self.mesh_stage, corner_radius=12, fg_color="#05070c")
        self.mesh_wall_scroll.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="nsew")
        self.mesh_wall_scroll.grid_columnconfigure(0, weight=1)
        self.mesh_wall_scroll.grid_columnconfigure(1, weight=1)

    def _build_mesh_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_mesh, corner_radius=8, fg_color="transparent")
        scroll.pack(fill="both", expand=True, padx=0, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        # Quick Fleet Header Card
        top = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        top.grid(row=0, column=0, padx=2, pady=(2, 8), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        top.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
            top, text="🕸 Mở tường nhiều máy", height=34, corner_radius=9,
            fg_color="#7c3aed", hover_color="#6d28d9", font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_toggle_mesh_wall,
        ).grid(row=0, column=0, padx=(8, 4), pady=8, sticky="ew")

        ctk.CTkButton(
            top, text="🔄 Quét mạng ngay", height=34, corner_radius=9,
            fg_color="#0284c7", hover_color="#0369a1", font=ctk.CTkFont(size=12, weight="bold"),
            command=self._refresh_fleet_async,
        ).grid(row=0, column=1, padx=(4, 8), pady=8, sticky="ew")

        # Live Fleet Nodes List Container
        self.fleet_list_frame = ctk.CTkFrame(scroll, corner_radius=10, fg_color="transparent")
        self.fleet_list_frame.grid(row=1, column=0, padx=2, pady=(0, 8), sticky="ew")
        self.fleet_list_frame.grid_columnconfigure(0, weight=1)

        # Media Inbox Quick Card (LAN Shortcut + USB AFC)
        mcard = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        mcard.grid(row=2, column=0, padx=2, pady=(0, 8), sticky="ew")
        mcard.grid_columnconfigure(0, weight=1)
        mcard.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            mcard, text="📤 ĐẨY ẢNH / VIDEO VÀO IPHONE & IPAD",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=C_MUTED,
        ).grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w")

        ctk.CTkButton(
            mcard, text="📤 Chọn file đẩy LAN", height=32, corner_radius=8,
            fg_color="#7c3aed", hover_color="#6d28d9", font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self._on_push_media_dialog(usb_push=False),
        ).grid(row=1, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            mcard, text="🔌 Đẩy USB (xuyên VPN)", height=32, corner_radius=8,
            fg_color="#0e7490", hover_color="#155e75", font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self._on_push_media_dialog(usb_push=True),
        ).grid(row=1, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

        self.media_info_lbl = ctk.CTkLabel(
            mcard,
            text="Shortcut 'Sync Media' kéo cả lô vào Photos (0 cảnh báo HTTPS).",
            font=ctk.CTkFont(size=11), text_color=C_MUTED, wraplength=330, justify="left",
        )
        self.media_info_lbl.grid(row=2, column=0, columnspan=2, padx=10, pady=(0, 8), sticky="w")

        # Add Node Inline Form
        acard = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        acard.grid(row=3, column=0, padx=2, pady=(0, 8), sticky="ew")
        acard.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            acard, text="➕ THÊM MÁY VÀO MẠNG LƯỚI (FLEET.JSON)",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=C_MUTED,
        ).grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w")

        ctk.CTkLabel(acard, text="Mã ID:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=3, sticky="w")
        self.ent_node_id = ctk.CTkEntry(acard, placeholder_text="vd: iphone-ig2", width=185)
        self.ent_node_id.grid(row=1, column=1, padx=10, pady=3, sticky="e")

        ctk.CTkLabel(acard, text="Tên hiển thị:", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=3, sticky="w")
        self.ent_node_name = ctk.CTkEntry(acard, placeholder_text="vd: iPhone VPN #2", width=185)
        self.ent_node_name.grid(row=2, column=1, padx=10, pady=3, sticky="e")

        ctk.CTkLabel(acard, text="URL Bridge:", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=3, sticky="w")
        self.ent_node_url = ctk.CTkEntry(acard, placeholder_text="http://100.x.x.x:18765", width=185)
        self.ent_node_url.grid(row=3, column=1, padx=10, pady=3, sticky="e")

        ctk.CTkLabel(acard, text="Loại máy:", font=ctk.CTkFont(size=11)).grid(row=4, column=0, padx=10, pady=3, sticky="w")
        self.var_node_prof = ctk.StringVar(value="iphone_se")
        ctk.CTkOptionMenu(acard, values=["iphone_se", "iphone", "ipad"], variable=self.var_node_prof, width=185).grid(
            row=4, column=1, padx=10, pady=3, sticky="e"
        )

        ctk.CTkButton(
            acard, text="➕ Lưu máy vào Mạng lưới", height=32, corner_radius=8,
            fg_color="#16a34a", hover_color="#15803d", font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_add_fleet_node,
        ).grid(row=5, column=0, columnspan=2, padx=10, pady=(6, 10), sticky="ew")

    def _on_open_studio_miniapp(self, hash_tab: str = "") -> None:
        from studio_hub import launch_windows_mini_app

        if self.active_role == "bridge":
            url = f"http://127.0.0.1:{self.config_data.ai_port}/app{hash_tab}"
        else:
            url = f"{self.config_data.remote_bridge_url.rstrip('/')}/app{hash_tab}"
        res = launch_windows_mini_app(url)
        self._show_toast(f"Đang mở Apple Remote Studio ({res.get('mode', 'app')})!", 2200)

    def _on_toggle_dock(self) -> None:
        self._set_dock_open(not self._dock_open)

    def _set_dock_open(self, open_flag: bool) -> None:
        self._dock_open = bool(open_flag)
        self.config_data.compact_dock = not self._dock_open
        try:
            self.config_data.save()
        except Exception:
            pass
        if self._dock_open:
            self.btn_dock_toggle.configure(text="◀ Gọn", fg_color="#0284c7", hover_color="#0369a1", text_color="white")
            self.dock_frame.grid(row=1, column=1, padx=(4, 8), pady=(0, 8), sticky="nsew")
        else:
            self.btn_dock_toggle.configure(
                text="⚙️ Bảng", fg_color=("#e2e8f0", "#1b2436"), hover_color=("#cbd5e1", "#26324a"), text_color=("gray10", "#e2e8f0")
            )
            self.dock_frame.grid_remove()
        col_span = 1 if self._dock_open else 2
        pad_x = (8, 4) if self._dock_open else 8
        if self._mesh_wall_open and hasattr(self, "mesh_stage") and self.mesh_stage is not None:
            self.mesh_stage.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 8), sticky="nsew")
        else:
            self.stage_card.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 8), sticky="nsew")
        self.after(
            30,
            lambda: self._layout_embedded_hwnd(force=True)
            if (self.active_role == "bridge" and sys.platform == "win32")
            else self._redraw_remote_canvas(force_resize=True),
        )

    def _on_toggle_power_quick(self) -> None:
        st = self.engine.get_status()
        if st.mode == "charging":
            self._on_quick_connect()
        else:
            self._on_charge_mode()

    def _on_toggle_mesh_wall(self) -> None:
        self._set_mesh_wall(not self._mesh_wall_open)

    def _set_mesh_wall(self, open_flag: bool) -> None:
        self._mesh_wall_open = bool(open_flag)
        self._build_mesh_stage_overlay()
        col_span = 1 if self._dock_open else 2
        pad_x = (8, 4) if self._dock_open else 8
        if self._mesh_wall_open:
            self.btn_mesh_toggle.configure(fg_color="#7c3aed", text_color="white")
            # Hide embedded D3D11 window cleanly WITHOUT stopping local Bridge AirPlay!
            if sys.platform == "win32" and _user32 is not None and self._embedded_hwnd and _user32.IsWindow(self._embedded_hwnd):
                try:
                    _user32.ShowWindow(self._embedded_hwnd, 0)  # SW_HIDE
                except Exception:
                    pass
            self.stage_card.grid_remove()
            self.mesh_stage.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 8), sticky="nsew")
            self._refresh_fleet_async()
            self._schedule_mesh_poll()
        else:
            self.btn_mesh_toggle.configure(fg_color=("#e2e8f0", "#1b2436"), text_color=("gray10", "#e2e8f0"))
            self.mesh_stage.grid_remove()
            self.stage_card.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 8), sticky="nsew")
            if sys.platform == "win32" and _user32 is not None and self._embedded_hwnd and _user32.IsWindow(self._embedded_hwnd):
                try:
                    _user32.ShowWindow(self._embedded_hwnd, 5)  # SW_SHOW
                    self._layout_embedded_hwnd(force=True)
                except Exception:
                    pass

    def _schedule_mesh_poll(self) -> None:
        if not self._mesh_wall_open:
            return
        self._refresh_fleet_async(with_thumbs=True)
        self.after(2600, self._schedule_mesh_poll)

    def _refresh_fleet_async(self, with_thumbs: bool = False) -> None:
        if self._mesh_probe_busy:
            return
        self._mesh_probe_busy = True

        def worker() -> None:
            try:
                nodes = load_fleet()
                results = probe_fleet_parallel(nodes, timeout=2.0)
                thumbs: dict[str, Image.Image] = {}
                if with_thumbs or self._mesh_wall_open:
                    for item in results:
                        st = item.get("status")
                        node: FleetNode = item["node"]
                        if item["online"] and st and st.get("airplay_window"):
                            raw = http_bytes_node(f"{node.normalized_url()}/screenshot?fmt=jpg&q=58&nosave=1", timeout=2.0)
                            if raw:
                                try:
                                    im = Image.open(io.BytesIO(raw)).convert("RGB")
                                    im.thumbnail((220, 290), Image.Resampling.BILINEAR)
                                    thumbs[node.id] = im
                                except Exception:
                                    pass
                self.after(0, lambda: self._render_fleet_views(nodes, results, thumbs))
            finally:
                self._mesh_probe_busy = False

        threading.Thread(target=worker, name="fleet-probe", daemon=True).start()

    def _render_fleet_views(self, nodes: list[FleetNode], results: list[dict], thumbs: dict[str, Image.Image]) -> None:
        self._fleet_nodes = nodes
        self._mesh_results = results
        online_cnt = sum(1 for r in results if r["online"])
        if hasattr(self, "mesh_title_lbl"):
            self.mesh_title_lbl.configure(text=f"🕸 Mạng lưới điện thoại ({online_cnt}/{len(results)} online)")

        # 1. Update compact list inside right-dock "Mạng lưới" tab
        for w in self.fleet_list_frame.winfo_children():
            w.destroy()
        for row_i, item in enumerate(results):
            node: FleetNode = item["node"]
            st = item.get("status") or {}
            media = item.get("media") or {}
            online = item["online"]
            air = bool(st.get("airplay_window"))
            hid = int(st.get("hid_subscribed") or 0)
            dot_col = "#22c55e" if (online and air and hid > 0) else ("#f59e0b" if online else "#ef4444")
            state_txt = (
                f"LIVE {st.get('video_size') or ''} · {item['latency_ms']}ms"
                if (online and air)
                else (f"Standby ({st.get('mode') or '?'}) · HID:{hid} · {item['latency_ms']}ms" if online else "Offline")
            )
            media_cnt = media.get("total_count")
            media_txt = f" · Inbox:{media_cnt}" if media_cnt is not None else ""

            card = ctk.CTkFrame(self.fleet_list_frame, corner_radius=10, fg_color=C_CARD)
            card.grid(row=row_i, column=0, pady=(0, 6), sticky="ew")
            card.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                card, text=f"● {node.name}", font=ctk.CTkFont(size=12, weight="bold"),
                text_color=dot_col, anchor="w",
            ).grid(row=0, column=0, padx=10, pady=(6, 0), sticky="ew")
            ctk.CTkLabel(
                card, text=f"{state_txt}{media_txt}\n{node.bridge_url}",
                font=ctk.CTkFont(family="Consolas", size=10), text_color=C_MUTED, anchor="w", justify="left",
            ).grid(row=1, column=0, padx=10, pady=(1, 4), sticky="ew")

            brow = ctk.CTkFrame(card, fg_color="transparent")
            brow.grid(row=2, column=0, padx=8, pady=(0, 8), sticky="ew")
            brow.grid_columnconfigure(0, weight=1)
            brow.grid_columnconfigure(1, weight=1)
            brow.grid_columnconfigure(2, weight=0)
            ctk.CTkButton(
                brow, text="🎮 Điều khiển", height=26, corner_radius=7,
                fg_color="#0284c7", hover_color="#0369a1", font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda n=node: self._on_focus_fleet_node(n),
            ).grid(row=0, column=0, padx=(0, 3), sticky="ew")
            ctk.CTkButton(
                brow, text="📤 Đẩy media", height=26, corner_radius=7,
                fg_color="#7c3aed", hover_color="#6d28d9", font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda n=node: self._on_push_media_to_node(n),
            ).grid(row=0, column=1, padx=3, sticky="ew")
            ctk.CTkButton(
                brow, text="🗑", width=28, height=26, corner_radius=7,
                fg_color=C_BTN, hover_color="#dc2626", text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11),
                command=lambda nid=node.id: self._on_remove_fleet_node(nid),
            ).grid(row=0, column=2, padx=(3, 0))

        # 2. Update Left Big Stage Mesh Wall cards if visible
        if self._mesh_wall_open and hasattr(self, "mesh_wall_scroll"):
            for w in self.mesh_wall_scroll.winfo_children():
                w.destroy()
            self._mesh_thumb_refs.clear()
            for idx, item in enumerate(results):
                node = item["node"]
                st = item.get("status") or {}
                online = item["online"]
                air = bool(st.get("airplay_window"))
                hid = int(st.get("hid_subscribed") or 0)
                r, c = divmod(idx, 2)

                tile = ctk.CTkFrame(
                    self.mesh_wall_scroll, corner_radius=12, fg_color=C_CARD,
                    border_width=1, border_color="#22c55e" if (online and air) else ("#f59e0b" if online else "#334155"),
                )
                tile.grid(row=r, column=c, padx=6, pady=6, sticky="nsew")
                tile.grid_columnconfigure(0, weight=1)

                ctk.CTkLabel(
                    tile, text=f"{node.name} ({node.id})",
                    font=ctk.CTkFont(size=13, weight="bold"), anchor="w",
                ).grid(row=0, column=0, padx=10, pady=(8, 2), sticky="ew")

                sub_txt = (
                    f"● LIVE · {st.get('device_name', '')} · {st.get('video_size', '')} · HID:{hid} · {item['latency_ms']}ms"
                    if (online and air)
                    else (f"● STANDBY · {st.get('device_name', '')} · HID:{hid} · {item['latency_ms']}ms" if online else f"● OFFLINE ({item['error'][:36]})")
                )
                ctk.CTkLabel(
                    tile, text=sub_txt,
                    font=ctk.CTkFont(size=11),
                    text_color="#4ade80" if (online and air) else ("#fbbf24" if online else "#f87171"),
                    anchor="w",
                ).grid(row=1, column=0, padx=10, pady=(0, 6), sticky="ew")

                if node.id in thumbs:
                    im = thumbs[node.id]
                    ctk_im = ctk.CTkImage(light_image=im, dark_image=im, size=(im.width, im.height))
                    self._mesh_thumb_refs[node.id] = ctk_im
                    lbl = ctk.CTkLabel(tile, text="", image=ctk_im, fg_color="#05070c", corner_radius=8)
                else:
                    placeholder_txt = "📱 Đang chờ AirPlay\n(Bấm ⚡ Mirror bên dưới)" if online else "🔌 Không kết nối được Bridge"
                    lbl = ctk.CTkLabel(
                        tile, text=placeholder_txt, height=220, fg_color="#05070c", corner_radius=8,
                        font=ctk.CTkFont(size=12), text_color="#94a3b8",
                    )
                lbl.grid(row=2, column=0, padx=10, pady=(0, 8), sticky="ew")
                lbl.bind("<Button-1>", lambda _e, n=node: self._on_focus_fleet_node(n))

                act = ctk.CTkFrame(tile, fg_color="transparent")
                act.grid(row=3, column=0, padx=8, pady=(0, 8), sticky="ew")
                act.grid_columnconfigure((0, 1, 2), weight=1)
                ctk.CTkButton(
                    act, text="🎮 Mở", height=28, corner_radius=7,
                    fg_color="#0284c7", hover_color="#0369a1", font=ctk.CTkFont(size=11, weight="bold"),
                    command=lambda n=node: self._on_focus_fleet_node(n),
                ).grid(row=0, column=0, padx=2, sticky="ew")
                ctk.CTkButton(
                    act, text="⚡ Mirror", height=28, corner_radius=7,
                    fg_color="#0891b2", hover_color="#0e7490", font=ctk.CTkFont(size=11, weight="bold"),
                    command=lambda n=node: self._fleet_node_post(n, "/auto_mirror", {}, "Auto Mirror"),
                ).grid(row=0, column=1, padx=2, sticky="ew")
                ctk.CTkButton(
                    act, text="📤 Media", height=28, corner_radius=7,
                    fg_color="#7c3aed", hover_color="#6d28d9", font=ctk.CTkFont(size=11, weight="bold"),
                    command=lambda n=node: self._on_push_media_to_node(n),
                ).grid(row=0, column=2, padx=2, sticky="ew")

    def _is_local_bridge_node(self, node: FleetNode) -> bool:
        if self.active_role != "bridge":
            return False
        u = node.normalized_url().lower()
        local_port = f":{self.config_data.ai_port}"
        if local_port not in u:
            return False
        if "127.0.0.1" in u or "localhost" in u:
            return True
        return bool(self._local_ts_ip and self._local_ts_ip.lower() in u)

    def _on_focus_fleet_node(self, node: FleetNode) -> None:
        if self.active_role == "use" and isinstance(self.engine, RemoteClientEngine):
            self.engine.switch_target_node(node.bridge_url, node.ssh_tunnel_host, node.tunnel_local_port, node.name)
            self.title(f"Apple Remote · Use · {node.name}")
            self._set_mesh_wall(False)
            self._show_toast(f"Đã chuyển sang điều khiển {node.name}!", 2200)
            return
        # Bridge mode: if user clicks our own local Bridge node, just return to local 60 FPS screen!
        if self._is_local_bridge_node(node):
            self._set_mesh_wall(False)
            return
        # For a REMOTE phone while this PC is Bridge, open a dedicated Use window without stopping our Bridge!
        cmd = [sys.executable, "-X", "utf8", str(APP_DIR / "main.py"), "--mode", "use", "--node", node.id]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            subprocess.Popen(cmd, cwd=str(APP_DIR), creationflags=flags)
            self._show_toast(f"Đang mở cửa sổ điều khiển {node.name} (giữ nguyên Bridge máy này)!", 2800)
        except Exception as exc:
            self._show_toast(f"Lỗi mở cửa sổ Use: {exc}", 3200)

    def _fleet_node_post(self, node: FleetNode, path: str, body: dict, label: str) -> None:
        self._show_toast(f"{node.name}: đang gửi {label}...")
        def run() -> None:
            ok, res = http_json_node("POST", f"{node.normalized_url()}{path}", body=body, timeout=28.0)
            msg = res.get("message") or res.get("error") or ("OK" if ok else "FAIL")
            self.after(0, lambda: self._show_toast(f"{node.name} · {label}: {msg}", 2600))
        threading.Thread(target=run, daemon=True).start()

    def _fleet_broadcast(self, path: str, body: dict, label: str) -> None:
        nodes = [n for n in load_fleet() if n.enabled]
        self._show_toast(f"Đang gửi '{label}' tới {len(nodes)} máy trong mạng lưới...")
        for n in nodes:
            threading.Thread(
                target=lambda node=n: http_json_node("POST", f"{node.normalized_url()}{path}", body=body, timeout=28.0),
                daemon=True,
            ).start()

    def _on_add_fleet_node(self) -> None:
        nid = self.ent_node_id.get().strip()
        name = self.ent_node_name.get().strip() or nid
        url = self.ent_node_url.get().strip().rstrip("/")
        prof = self.var_node_prof.get().strip() or "iphone"
        if not nid or not url:
            self._show_toast("Cần nhập đủ Mã ID và URL Bridge (vd http://100.x.x.x:18765)!", 2800)
            return
        if not url.startswith("http://") and not url.startswith("https://"):
            url = "http://" + url
        upsert_node(FleetNode(id=nid, name=name, bridge_url=url, profile=prof, tags=[prof]))
        self.ent_node_id.delete(0, tk.END)
        self.ent_node_name.delete(0, tk.END)
        self.ent_node_url.delete(0, tk.END)
        self._show_toast(f"Đã thêm '{name}' vào mạng lưới!", 2400)
        self._refresh_fleet_async()

    def _on_remove_fleet_node(self, node_id: str) -> None:
        remove_node(node_id)
        self._show_toast(f"Đã xóa node '{node_id}' khỏi danh bạ.", 2200)
        self._refresh_fleet_async()

    def _on_push_media_dialog(self, usb_push: bool = False) -> None:
        selected = filedialog.askopenfilenames(
            title="Chọn ảnh / video đẩy vào iPhone / iPad",
            filetypes=[("Ảnh & Video", "*.jpg *.jpeg *.png *.webp *.heic *.mp4 *.mov *.m4v *.gif"), ("Tất cả file", "*.*")],
        )
        if not selected:
            return
        paths = [Path(p) for p in selected]
        self._show_toast(f"Đang đẩy {len(paths)} file vào Media Inbox...", 2600)

        def run() -> None:
            ok, res = self.engine.upload_media_files(paths, clear=False, usb_push=usb_push)
            if ok:
                m = res.get("manifest") or {}
                murl = m.get("pending_manifest_url") or m.get("manifest_url") or ""
                usb_info = res.get("usb") or {}
                if usb_push:
                    txt = (
                        f"USB OK ({usb_info.get('pushed_count')} file -> {usb_info.get('app_folder')})"
                        if usb_info.get("ok")
                        else f"Đã nạp LAN OK; USB lỗi: {usb_info.get('error', '')}"
                    )
                else:
                    txt = f"Đã đẩy {len(res.get('uploaded') or [])} file! Chạm Shortcut 'Sync Media' trên máy."
                self.after(0, lambda: self._show_toast(txt, 4000))
                if murl and hasattr(self, "media_info_lbl"):
                    self.after(0, lambda: self.media_info_lbl.configure(text=f"Sẵn sàng ({m.get('pending_count', len(paths))} file mới):\n{murl}"))
            else:
                err = res.get("error", "Upload lỗi")
                self.after(0, lambda: self._show_toast(f"Đẩy media thất bại: {err}", 3500))

        threading.Thread(target=run, daemon=True).start()

    def _on_push_media_to_node(self, node: FleetNode) -> None:
        selected = filedialog.askopenfilenames(
            title=f"Chọn ảnh / video đẩy tới {node.name}",
            filetypes=[("Ảnh & Video", "*.jpg *.jpeg *.png *.webp *.heic *.mp4 *.mov *.m4v *.gif"), ("Tất cả file", "*.*")],
        )
        if not selected:
            return
        paths = [Path(p) for p in selected]
        self._show_toast(f"Đang đẩy {len(paths)} file tới {node.name}...", 2600)

        def run() -> None:
            import urllib.request as _ur
            opener = _ur.build_opener(_ur.ProxyHandler({}))
            uploaded = 0
            err = ""
            for p in paths:
                try:
                    req = _ur.Request(
                        f"{node.normalized_url()}/media/upload",
                        data=p.read_bytes(),
                        headers={"Content-Type": "application/octet-stream", "X-Filename": p.name},
                        method="POST",
                    )
                    with opener.open(req, timeout=60.0) as resp:
                        if resp.status == 200:
                            uploaded += 1
                except Exception as exc:
                    err = str(exc)
                    break
            msg = (
                f"{node.name}: Đã đẩy {uploaded}/{len(paths)} file! Chạm Shortcut 'Sync Media'."
                if uploaded == len(paths)
                else f"{node.name}: Đẩy được {uploaded}/{len(paths)} (lỗi: {err})"
            )
            self.after(0, lambda: self._show_toast(msg, 3800))

        threading.Thread(target=run, daemon=True).start()

    def _build_settings_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_settings, corner_radius=8, fg_color="transparent")
        scroll.pack(fill="both", expand=True, padx=0, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        # Section 0: Mode Bridge vs Use
        s0 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s0.grid(row=0, column=0, padx=2, pady=(0, 8), sticky="ew")
        s0.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s0, text="🌐  Chế độ máy (Bridge / Use)", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )
        ctk.CTkLabel(s0, text="Chế độ khởi động:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=4, sticky="w")
        self.var_role = ctk.StringVar(value=ROLE_TO_LABEL.get(self.config_data.app_role, "Tự động (Auto)"))
        ctk.CTkOptionMenu(s0, values=list(ROLE_LABELS.keys()), variable=self.var_role, width=180).grid(
            row=1, column=1, padx=10, pady=4, sticky="e"
        )

        ctk.CTkLabel(s0, text="URL Bridge (Tailscale):", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=4, sticky="w")
        self.entry_bridge_url = ctk.CTkEntry(s0, width=180)
        self.entry_bridge_url.insert(0, self.config_data.remote_bridge_url)
        self.entry_bridge_url.grid(row=2, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkLabel(s0, text="SSH Tunnel host (Use):", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=4, sticky="w")
        self.entry_ssh_host = ctk.CTkEntry(s0, width=180)
        self.entry_ssh_host.insert(0, self.config_data.ssh_tunnel_host)
        self.entry_ssh_host.grid(row=3, column=1, padx=10, pady=4, sticky="e")

        self.var_ts_api = ctk.BooleanVar(value=self.config_data.allow_tailscale_api)
        ctk.CTkSwitch(s0, text="Mở API cổng 18765 trên IP Tailscale", variable=self.var_ts_api, font=ctk.CTkFont(size=11)).grid(
            row=4, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="w"
        )

        # Section 1: Thiết bị & Cảm ứng
        s1 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s1.grid(row=1, column=0, padx=2, pady=(0, 8), sticky="ew")
        s1.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s1, text="📱  Thiết bị & Cảm ứng", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )

        saved_labels = [f"{d['name']} ({d['mac']})" for d in self.config_data.saved_devices]
        cur_label = f"{self.config_data.ipad_name} ({self.config_data.ipad_bt_address})"
        if cur_label not in saved_labels:
            saved_labels.insert(0, cur_label)
        for d in self.config_data.saved_devices:
            self._scanned_devices[f"{d['name']} ({d['mac']})"] = (d["name"], d["mac"])

        self.var_found_dev = ctk.StringVar(value=cur_label)
        self.menu_found_dev = ctk.CTkOptionMenu(
            s1, values=saved_labels, variable=self.var_found_dev, command=self._on_pick_scanned_device
        )
        self.menu_found_dev.grid(row=1, column=0, columnspan=2, padx=10, pady=4, sticky="ew")

        ctk.CTkLabel(s1, text="MAC Bluetooth:", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=4, sticky="w")
        self.entry_mac = ctk.CTkEntry(s1, width=180)
        self.entry_mac.insert(0, self.config_data.ipad_bt_address)
        self.entry_mac.grid(row=2, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkLabel(s1, text="Kiểu thiết bị:", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=4, sticky="w")
        self.var_profile = ctk.StringVar(value=PROFILE_TO_LABEL.get(self.config_data.device_profile, "Tự động"))
        ctk.CTkOptionMenu(s1, values=list(PROFILE_LABELS.keys()), variable=self.var_profile, width=180).grid(
            row=3, column=1, padx=10, pady=4, sticky="e"
        )

        ctk.CTkLabel(s1, text="Chế độ chuột/chạm:", font=ctk.CTkFont(size=11)).grid(row=4, column=0, padx=10, pady=4, sticky="w")
        self.var_input_mode = ctk.StringVar(value=INPUT_MODE_TO_LABEL.get(self.config_data.input_mode, "Tự động (khuyên dùng)"))
        ctk.CTkOptionMenu(s1, values=list(INPUT_MODE_LABELS.keys()), variable=self.var_input_mode, width=180).grid(
            row=4, column=1, padx=10, pady=4, sticky="e"
        )

        bt_btns = ctk.CTkFrame(s1, fg_color="transparent")
        bt_btns.grid(row=5, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="ew")
        bt_btns.grid_columnconfigure(0, weight=1)
        bt_btns.grid_columnconfigure(1, weight=1)
        bt_state = "normal" if self.active_role == "bridge" else "disabled"
        self.btn_scan = ctk.CTkButton(bt_btns, text="🔍 Quét Bluetooth", height=30, state=bt_state, command=self._on_scan_bt)
        self.btn_scan.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        ctk.CTkButton(
            bt_btns, text="♻️ Ghép lại", height=30, fg_color="#dc2626", hover_color="#b91c1c", state=bt_state,
            command=lambda: self.engine.pair_ipad(force_unpair=True),
        ).grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # Section 2: AirPlay & Màn hình
        s2 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s2.grid(row=2, column=0, padx=2, pady=(0, 8), sticky="ew")
        s2.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s2, text="📺  AirPlay & Màn hình", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )
        ctk.CTkLabel(s2, text="Tên AirPlay:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=4, sticky="w")
        self.entry_airplay = ctk.CTkEntry(s2, width=180)
        self.entry_airplay.insert(0, self.config_data.airplay_name)
        self.entry_airplay.grid(row=1, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkLabel(s2, text="Decoder video:", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=4, sticky="w")
        self.var_decoder = ctk.StringVar(value=DECODER_TO_LABEL.get(self.config_data.airplay_decoder, "Tự động (GPU D3D11 + tự fallback)"))
        ctk.CTkOptionMenu(s2, values=list(DECODER_LABELS.keys()), variable=self.var_decoder, width=180).grid(
            row=2, column=1, padx=10, pady=4, sticky="e"
        )

        ctk.CTkLabel(s2, text="FPS / Xoay ngang:", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=4, sticky="w")
        fr_fps = ctk.CTkFrame(s2, fg_color="transparent")
        fr_fps.grid(row=3, column=1, padx=10, pady=4, sticky="e")
        self.var_fps = ctk.StringVar(value=f"{self.config_data.fps} FPS")
        ctk.CTkOptionMenu(fr_fps, values=["60 FPS", "30 FPS"], variable=self.var_fps, width=86).pack(side="left", padx=(0, 6))
        self.var_rot = ctk.StringVar(value=f"{self.config_data.landscape_rot}°")
        ctk.CTkOptionMenu(fr_fps, values=ROT_OPTIONS, variable=self.var_rot, width=86).pack(side="left")

        ctk.CTkLabel(s2, text="Hẹn giờ về Sạc:", font=ctk.CTkFont(size=11)).grid(row=4, column=0, padx=10, pady=4, sticky="w")
        self.var_idle = ctk.StringVar(value=IDLE_VALUE_TO_LABEL.get(self.config_data.idle_charge_minutes, "Không tự tắt"))
        ctk.CTkOptionMenu(s2, values=list(IDLE_OPTIONS.keys()), variable=self.var_idle, width=180).grid(
            row=4, column=1, padx=10, pady=4, sticky="e"
        )

        self.var_embed = ctk.BooleanVar(value=self.config_data.embed_screen)
        ctk.CTkSwitch(s2, text="Gộp màn hình AirPlay vào trong app (Bridge)", variable=self.var_embed, font=ctk.CTkFont(size=11)).grid(
            row=5, column=0, columnspan=2, padx=10, pady=3, sticky="w"
        )
        self.var_autoconnect = ctk.BooleanVar(value=self.config_data.auto_connect_on_launch)
        ctk.CTkSwitch(s2, text="Tự bật Remote khi mở app (Bridge)", variable=self.var_autoconnect, font=ctk.CTkFont(size=11)).grid(
            row=6, column=0, columnspan=2, padx=10, pady=3, sticky="w"
        )
        self.var_automirror = ctk.BooleanVar(value=self.config_data.auto_mirror_on_connect)
        ctk.CTkSwitch(s2, text="Tự bấm 'Phản chiếu màn hình' khi kết nối", variable=self.var_automirror, font=ctk.CTkFont(size=11)).grid(
            row=7, column=0, columnspan=2, padx=10, pady=3, sticky="w"
        )
        self.var_audio_off = ctk.BooleanVar(value=self.config_data.audio_off)
        ctk.CTkSwitch(s2, text="Tắt tiếng trên PC (giữ loa trên thiết bị)", variable=self.var_audio_off, font=ctk.CTkFont(size=11)).grid(
            row=8, column=0, columnspan=2, padx=10, pady=(3, 10), sticky="w"
        )

        # Section 3: Giao diện & Icon Desktop
        s3 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s3.grid(row=3, column=0, padx=2, pady=(0, 8), sticky="ew")
        s3.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s3, text="🎨  Giao diện & Icon Desktop", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )
        ctk.CTkLabel(s3, text="Màu nền app:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=4, sticky="w")
        self.var_theme = ctk.StringVar(value="Tối (Dark)" if self.config_data.theme == "dark" else "Sáng (Light)")
        ctk.CTkOptionMenu(
            s3, values=["Tối (Dark)", "Sáng (Light)"], variable=self.var_theme, width=180, command=self._on_theme_change
        ).grid(row=1, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkButton(
            s3,
            text="🖥  Cập nhật icon 'Apple Remote' ngoài Desktop",
            height=32,
            fg_color=C_BTN,
            hover_color=C_BTN_HOVER,
            text_color=("gray10", "white"),
            command=self._on_create_shortcut,
        ).grid(row=2, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="ew")

        self.btn_save = ctk.CTkButton(
            scroll,
            text="💾  Lưu & Áp dụng cài đặt",
            height=38,
            corner_radius=10,
            fg_color="#16a34a",
            hover_color="#15803d",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._on_save_settings,
        )
        self.btn_save.grid(row=4, column=0, padx=2, pady=(2, 4), sticky="ew")

        self.save_msg = ctk.CTkLabel(
            scroll, text="", font=ctk.CTkFont(size=11, weight="bold"), text_color="#22c55e", wraplength=330
        )
        self.save_msg.grid(row=5, column=0, padx=4, pady=(0, 6), sticky="w")

    def _build_help_tab(self) -> None:
        tab = self.tab_help
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        guide = ctk.CTkFrame(tab, corner_radius=10, fg_color=C_CARD)
        guide.grid(row=0, column=0, padx=2, pady=(2, 8), sticky="ew")
        guide_text = (
            "1 TOOL DUY NHẤT — 2 CHẾ ĐỘ (BRIDGE & USE):\n"
            "• Bridge: Chạy trên PC đặt gần iPhone/iPad (BLE HID + AirPlay + API 18765).\n"
            "• Use: Chạy trên máy làm việc (tự nối Bridge qua Tailscale hoặc SSH Tunnel).\n"
            "• iPhone iOS 26: Bật AssistiveTouch → dùng Abs Mouse (ID 3) + AC Home (ID 4).\n"
            "• Chuyển nhanh Bridge ↔ Use ngay trên thanh tiêu đề góc trên phải."
        )
        ctk.CTkLabel(guide, text=guide_text, font=ctk.CTkFont(size=11), justify="left", wraplength=335).pack(
            padx=10, pady=8, anchor="w"
        )

        self.log_box = ctk.CTkTextbox(
            tab, font=ctk.CTkFont(family="Consolas", size=11), corner_radius=10, fg_color=C_STAT, state="disabled"
        )
        self.log_box.grid(row=1, column=0, padx=2, pady=(0, 4), sticky="nsew")

    # --- Role Switcher (Bridge <-> Use) --------------------------------------

    def _on_header_switch_role(self, label: str) -> None:
        target = "bridge" if "Bridge" in label else "use"
        if target == self.active_role:
            return
        if target == "bridge":
            ok, reason = can_run_bridge(self.config_data)
            if not ok:
                self.role_switcher.set("🌐 Use")
                self._show_toast(f"Máy này không thể chạy Bridge: {reason}", 3800)
                return

        self.config_data.app_role = target
        self.config_data.save()
        self._relaunch_in_role(target)

    def _relaunch_in_role(self, target_role: str) -> None:
        """Cleanly shut down current engine and relaunch this unified app in the chosen role."""
        self._show_toast(f"Đang chuyển sang chế độ {target_role.upper()}...", 1500)
        self.update_idletasks()
        if self.active_role == "bridge":
            self._unembed_uxplay_hwnd()
        try:
            self.engine.shutdown()
        except Exception:
            pass
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--mode", target_role]
        else:
            cmd = [sys.executable, "-X", "utf8", str(APP_DIR / "main.py"), "--mode", target_role]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            subprocess.Popen(cmd, cwd=str(APP_DIR), creationflags=flags)
        except Exception:
            pass
        self.destroy()

    def _check_update_async(self) -> None:
        def _worker() -> None:
            info = updater.check_for_updates(repo=getattr(self.config_data, "github_repo", ""))
            self._update_info = info
            if info.get("ok") and info.get("has_update"):
                ver = info.get("latest_version") or info.get("remote_sha") or "Mới"
                self.after(
                    0,
                    lambda: self.btn_update.configure(
                        text=f"⬆️ v{ver}",
                        fg_color="#059669",
                        hover_color="#047857",
                        text_color="white",
                    ),
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _on_click_update(self) -> None:
        self._show_toast("⏳ Đang kiểm tra & cập nhật từ GitHub...", 3000)

        def _worker() -> None:
            info = updater.check_for_updates(repo=getattr(self.config_data, "github_repo", ""))
            self._update_info = info
            if not info.get("ok"):
                self.after(0, lambda: self._show_toast(f"⚠️ {info.get('error', 'Không kiểm tra được bản mới')}", 3800))
                return
            if not info.get("has_update"):
                self.after(0, lambda: self._show_toast(f"✅ Đang dùng bản mới nhất (v{APP_VERSION})", 2800))
                return
            res = updater.apply_update(repo=getattr(self.config_data, "github_repo", ""))
            if res.get("ok"):
                msg = res.get("message") or "Đã cập nhật xong!"
                if res.get("mode") == "open_release" and res.get("release_url"):
                    import webbrowser
                    webbrowser.open(str(res["release_url"]))
                self.after(0, lambda: self._show_toast(f"✅ {msg}", 4800))
            else:
                self.after(0, lambda: self._show_toast(f"❌ {res.get('error', 'Cập nhật thất bại')}", 4200))

        threading.Thread(target=_worker, daemon=True).start()

    # --- Embedded D3D11 Window Management (Bridge mode) ----------------------

    def _embed_uxplay_hwnd(self, hwnd: int) -> None:
        if sys.platform != "win32" or _user32 is None or not self.screen_host or not _user32.IsWindow(hwnd):
            return
        try:
            self.update_idletasks()
            host_hwnd = self.screen_host.winfo_id()
            if not host_hwnd:
                return
            orig_style = _GetWindowLongPtr(hwnd, GWL_STYLE)
            strip_mask = WS_POPUP | WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU | WS_BORDER | WS_DLGFRAME
            new_style = (orig_style & ~strip_mask) | WS_CHILD | WS_VISIBLE
            _SetWindowLongPtr(hwnd, GWL_STYLE, new_style)
            _user32.SetParent(hwnd, host_hwnd)
            self._embedded_hwnd = hwnd
            self._embedded_orig_style = orig_style
            self._last_embed_layout = None
            self.engine.set_embedded_mode(True)
            self.placeholder.place_forget()
            self._layout_embedded_hwnd(force=True)
        except Exception:
            pass

    def _unembed_uxplay_hwnd(self) -> None:
        hwnd = self._embedded_hwnd
        orig = self._embedded_orig_style
        self._embedded_hwnd = None
        self._embedded_orig_style = None
        self._last_embed_layout = None
        self.engine.set_embedded_mode(False)
        if sys.platform == "win32" and _user32 is not None and hwnd and _user32.IsWindow(hwnd):
            try:
                _user32.SetParent(hwnd, 0)
                if orig is not None:
                    _SetWindowLongPtr(hwnd, GWL_STYLE, orig | WS_VISIBLE)
                _user32.SetWindowPos(hwnd, 0, 80, 80, 520, 960, SWP_NOZORDER | SWP_FRAMECHANGED | SWP_SHOWWINDOW)
            except Exception:
                pass

    def _layout_embedded_hwnd(self, force: bool = False) -> None:
        if sys.platform != "win32" or _user32 is None or winapi is None or not self.screen_host or not self._embedded_hwnd:
            return
        if not _user32.IsWindow(self._embedded_hwnd):
            self._embedded_hwnd = None
            self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
            return
        host_hwnd = self.screen_host.winfo_id()
        rc = winapi.client_rect_screen(host_hwnd)
        if not rc:
            return
        _l, _t, phys_w, phys_h = rc
        if phys_w < 40 or phys_h < 40:
            return

        st = self.engine.get_status()
        vsize_str = st.video_size or (
            "608x1080" if st.device_profile == "iphone_se" else ("500x1080" if st.device_profile == "iphone" else "810x1080")
        )
        key = (phys_w, phys_h, vsize_str)
        if not force and key == self._last_embed_layout:
            return
        self._last_embed_layout = key

        try:
            vw, vh = (float(p) for p in vsize_str.lower().split("x", 1))
        except Exception:
            vw, vh = 500.0, 1080.0
        pad = 2
        avail_w = max(40.0, phys_w - pad * 2)
        avail_h = max(40.0, phys_h - pad * 2)
        scale = min(avail_w / vw, avail_h / vh)
        rw = max(40, int(round(vw * scale)))
        rh = max(40, int(round(vh * scale)))
        ox = max(0, (phys_w - rw) // 2)
        oy = max(0, (phys_h - rh) // 2)
        _user32.SetWindowPos(
            self._embedded_hwnd,
            0,
            ox,
            oy,
            rw,
            rh,
            SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW,
        )

    def _on_toggle_embed(self) -> None:
        self.config_data.embed_screen = not self.config_data.embed_screen
        self.var_embed.set(self.config_data.embed_screen)
        self.config_data.save()
        if not self.config_data.embed_screen:
            self._unembed_uxplay_hwnd()
            if self.btn_embed_toggle:
                self.btn_embed_toggle.configure(text="📥 Gộp")
        else:
            self.engine.set_embedded_mode(True)
            if self.btn_embed_toggle:
                self.btn_embed_toggle.configure(text="🪟 Tách")
            hwnd = self.engine.get_mirror_hwnd()
            if hwnd:
                self._embed_uxplay_hwnd(hwnd)

    # --- Interactive Live Canvas (Use mode) ----------------------------------

    def _get_canvas_frame(self) -> tuple[int, Image.Image | None]:
        raw = self.engine.get_latest_frame()
        if isinstance(raw, tuple) and len(raw) == 2:
            return int(raw[0]), raw[1]
        if raw is not None:
            return int(time.monotonic() * 10), raw
        return self._remote_frame_seq, None

    def _poll_remote_frame(self) -> None:
        if self.remote_canvas is None:
            return
        seq, img = self._get_canvas_frame()
        need_overlay = bool(self._ripples) or bool(self._canvas_drag and self._canvas_drag.get("moved"))
        if img is not None and seq != self._remote_frame_seq:
            self._remote_frame_seq = seq
            self._redraw_remote_canvas(force_resize=True)
        elif need_overlay:
            self._draw_canvas_overlays()
        interval = 45 if self.active_role == "use" else 220
        self.after(interval, self._poll_remote_frame)

    def _redraw_remote_canvas(self, force_resize: bool = False) -> None:
        if self.remote_canvas is None:
            return
        _seq, img = self._get_canvas_frame()
        if img is None:
            return
        cw = max(1, self.remote_canvas.winfo_width())
        ch = max(1, self.remote_canvas.winfo_height())
        if cw < 24 or ch < 24:
            return
        pad = 8
        scale = min((cw - pad * 2) / img.width, (ch - pad * 2) / img.height)
        rw = max(20, int(round(img.width * scale)))
        rh = max(20, int(round(img.height * scale)))
        ox = (cw - rw) // 2
        oy = (ch - rh) // 2
        if force_resize or self._remote_photo is None or self._remote_draw_rect != (ox, oy, rw, rh):
            resized = img.resize((rw, rh), Image.Resampling.BILINEAR)
            self._remote_photo = ImageTk.PhotoImage(resized)
            self._remote_draw_rect = (ox, oy, rw, rh)
            self.remote_canvas.delete("frame")
            self.remote_canvas.create_image(ox, oy, anchor="nw", image=self._remote_photo, tags="frame")
            self.remote_canvas.tag_lower("frame")
            self.placeholder.place_forget()
        self._draw_canvas_overlays()

    def _draw_canvas_overlays(self) -> None:
        c = self.remote_canvas
        if c is None:
            return
        c.delete("overlay")
        ox, oy, rw, rh = self._remote_draw_rect
        if rw <= 2 or rh <= 2:
            return

        # Optional 0.1..0.9 coordinate grid
        if self._show_grid:
            for i in range(1, 10):
                f = i / 10.0
                gx = ox + int(round(rw * f))
                gy = oy + int(round(rh * f))
                c.create_line(gx, oy, gx, oy + rh, fill="#00dcff", stipple="gray50", width=1, tags="overlay")
                c.create_line(ox, gy, ox + rw, gy, fill="#00dcff", stipple="gray50", width=1, tags="overlay")
                c.create_rectangle(gx + 2, oy + 2, gx + 28, oy + 17, fill="#05070c", outline="", tags="overlay")
                c.create_text(gx + 15, oy + 9, text=f"{f:.1f}", fill="#34d399", font=("Consolas", 8, "bold"), tags="overlay")
                c.create_rectangle(ox + 2, gy + 2, ox + 28, gy + 17, fill="#05070c", outline="", tags="overlay")
                c.create_text(ox + 15, gy + 9, text=f"{f:.1f}", fill="#34d399", font=("Consolas", 8, "bold"), tags="overlay")

        # Live swipe vector preview
        if self._canvas_drag and self._canvas_drag.get("moved"):
            x1 = ox + self._canvas_drag["u1"] * rw
            y1 = oy + self._canvas_drag["v1"] * rh
            x2 = ox + self._canvas_drag["u2"] * rw
            y2 = oy + self._canvas_drag["v2"] * rh
            c.create_line(x1, y1, x2, y2, fill="#38bdf8", width=3, arrow=tk.LAST, tags="overlay")
            c.create_oval(x1 - 5, y1 - 5, x1 + 5, y1 + 5, fill="#38bdf8", outline="", tags="overlay")
            c.create_oval(x2 - 6, y2 - 6, x2 + 6, y2 + 6, fill="#f97316", outline="", tags="overlay")

        # Animated touch ripples
        now = time.monotonic()
        alive = []
        for u, v, t0, color in self._ripples:
            age = now - t0
            if age < 0.38:
                alive.append((u, v, t0, color))
                p = age / 0.38
                rad = 8 + p * 26
                cx = ox + u * rw
                cy = oy + v * rh
                c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad, outline=color, width=2, tags="overlay")
        self._ripples = alive

    def _add_ripple(self, u: float, v: float, color: str = "#38bdf8") -> None:
        self._ripples.append((u, v, time.monotonic(), color))
        self._draw_canvas_overlays()

    def _canvas_to_unit(self, x: int, y: int) -> tuple[float, float] | None:
        ox, oy, rw, rh = self._remote_draw_rect
        if rw <= 1 or rh <= 1 or not (ox <= x <= ox + rw and oy <= y <= oy + rh):
            return None
        u = max(0.0, min(1.0, (x - ox) / rw))
        v = max(0.0, min(1.0, (y - oy) / rh))
        return u, v

    def _on_canvas_motion(self, event) -> None:
        pt = self._canvas_to_unit(event.x, event.y)
        if pt and self.coord_hud:
            self.coord_hud.configure(text=f"x={pt[0]:.3f} y={pt[1]:.3f}")

    def _on_canvas_down(self, event) -> None:
        pt = self._canvas_to_unit(event.x, event.y)
        if not pt:
            return
        self._canvas_drag = {
            "x1": event.x,
            "y1": event.y,
            "u1": pt[0],
            "v1": pt[1],
            "u2": pt[0],
            "v2": pt[1],
            "t0": time.monotonic(),
            "moved": False,
        }

    def _on_canvas_drag(self, event) -> None:
        if not self._canvas_drag:
            return
        pt = self._canvas_to_unit(event.x, event.y)
        if pt:
            self._canvas_drag["u2"], self._canvas_drag["v2"] = pt
            if self.coord_hud:
                self.coord_hud.configure(text=f"x={pt[0]:.3f} y={pt[1]:.3f}")
        dist = math.hypot(event.x - self._canvas_drag["x1"], event.y - self._canvas_drag["y1"])
        if dist >= 12:
            self._canvas_drag["moved"] = True
            self._draw_canvas_overlays()

    def _on_canvas_up(self, event) -> None:
        ds = self._canvas_drag
        self._canvas_drag = None
        self._draw_canvas_overlays()
        if not ds or not hasattr(self.engine, "remote_tap"):
            return
        pt2 = self._canvas_to_unit(event.x, event.y) or (ds["u2"], ds["v2"])
        dur_ms = int((time.monotonic() - ds["t0"]) * 1000)

        if ds["moved"]:
            self.engine.remote_swipe(ds["u1"], ds["v1"], pt2[0], pt2[1], ms=max(180, min(700, dur_ms or 280)))
            return

        if dur_ms >= 480:
            self._add_ripple(ds["u1"], ds["v1"], "#f97316")
            self.engine.remote_long_press(ds["u1"], ds["v1"], hold_ms=min(1500, dur_ms))
            return

        # Rapid double-click detection
        now = time.monotonic()
        lt, lu, lv = self._last_click_info
        if (now - lt) < 0.26 and math.hypot(ds["u1"] - lu, ds["v1"] - lv) < 0.035:
            if self._pending_tap_id:
                try:
                    self.after_cancel(self._pending_tap_id)
                except Exception:
                    pass
                self._pending_tap_id = None
            self._last_click_info = (0.0, 0.0, 0.0)
            self._add_ripple(ds["u1"], ds["v1"], "#38bdf8")
            self.engine.remote_tap(ds["u1"], ds["v1"], hold_ms=85, count=2)
        else:
            self._last_click_info = (now, ds["u1"], ds["v1"])
            self._add_ripple(ds["u1"], ds["v1"], "#38bdf8")
            u1, v1 = ds["u1"], ds["v1"]

            def fire_single() -> None:
                self._pending_tap_id = None
                if hasattr(self.engine, "remote_tap"):
                    self.engine.remote_tap(u1, v1, hold_ms=85, count=1)

            self._pending_tap_id = self.after(165, fire_single)

    def _on_canvas_right_click(self, event) -> None:
        if not hasattr(self.engine, "remote_long_press"):
            return
        pt = self._canvas_to_unit(event.x, event.y)
        if not pt:
            return
        self._add_ripple(pt[0], pt[1], "#f97316")
        self.engine.remote_long_press(pt[0], pt[1], hold_ms=700)

    def _on_canvas_wheel(self, event) -> None:
        if not hasattr(self.engine, "remote_swipe"):
            return
        now = time.monotonic()
        if now < self._wheel_lock_until:
            return
        self._wheel_lock_until = now + 0.30
        pt = self._canvas_to_unit(event.x, event.y) or (0.5, 0.5)
        ctrl_pressed = bool(event.state & 0x0004)
        if ctrl_pressed:
            zoom_in = event.delta > 0
            self.engine.remote_pinch(pt[0], pt[1], 0.12 if zoom_in else 0.30, 0.30 if zoom_in else 0.12, ms=320)
        else:
            down = event.delta < 0
            y1, y2 = (0.68, 0.30) if down else (0.32, 0.70)
            self.engine.remote_swipe(0.5, y1, 0.5, y2, ms=260)

    # --- UI Handlers ---------------------------------------------------------

    def _focused_in_entry(self) -> bool:
        w = self.focus_get()
        return isinstance(w, (tk.Entry, tk.Text))

    def _hk(self, fn, toast_msg: str | None):
        def handler(_event) -> None:
            if not self._focused_in_entry():
                fn()
                if toast_msg:
                    self._show_toast(toast_msg, 1200)
        return handler

    def _on_quick_connect(self) -> None:
        self.engine.start_remote(auto_pair_if_needed=True)
        self._show_toast("Đã bật chế độ Remote")

    def _on_charge_mode(self) -> None:
        if self.active_role == "bridge":
            self._unembed_uxplay_hwnd()
        self.engine.switch_to_charging()
        self._show_toast("Đã chuyển Chế độ Chỉ Sạc (mát máy)")

    def _on_auto_mirror(self) -> None:
        self._show_toast(f"Đang đánh thức & nối '{self.config_data.airplay_name}'...")
        self.engine.trigger_auto_mirror()

    def _on_pair_click(self) -> None:
        self.engine.pair_ipad(force_unpair=False)

    def _on_cycle_rot(self) -> None:
        deg = self.engine.cycle_rotation()
        self.var_rot.set(f"{deg}°")
        self._show_toast(f"Xoay ngang: {deg}°")

    def _on_toggle_grid(self) -> None:
        if self.active_role != "use":
            return
        self._show_grid = not self._show_grid
        active_fg = "#0284c7" if self._show_grid else C_BTN
        if self.btn_stage_grid:
            self.btn_stage_grid.configure(fg_color=active_fg)
        if self.btn_dock_grid:
            self.btn_dock_grid.configure(fg_color=active_fg)
        self._draw_canvas_overlays()
        self._show_toast("Đã BẬT lưới 0.1–0.9" if self._show_grid else "Đã TẮT lưới tọa độ", 1400)

    def _on_fps_seg(self, label: str) -> None:
        if isinstance(self.engine, RemoteClientEngine):
            for lbl, val in FPS_CHOICES:
                if lbl == label:
                    self.engine.set_target_fps(val)
                    self._show_toast(f"Tốc độ khung hình: {lbl}", 1500)
                    break

    def _on_reconnect_tunnel(self) -> None:
        if isinstance(self.engine, RemoteClientEngine):
            self._show_toast("Đang nối lại kết nối Bridge / SSH Tunnel...")
            self.engine.reconnect_tunnel()

    def _on_save_snapshot(self) -> None:
        ok, info = self.engine.save_snapshot()
        self._show_toast(f"Đã lưu ảnh: captures/{info}" if ok else f"Lưu ảnh lỗi: {info}", 2600)

    def _on_toggle_ai(self) -> None:
        enabled = bool(self.var_ai_ctl.get())
        self.config_data.ai_control_enabled = enabled
        self.config_data.save()
        self.engine._log("Đã BẬT API cho máy Use & AI." if enabled else "Đã TẮT API điều khiển từ xa.")

    def _on_theme_change(self, val: str) -> None:
        theme = "dark" if "Dark" in val else "light"
        ctk.set_appearance_mode(theme)
        self.config_data.theme = theme
        self.config_data.save()
        self.after(50, self._apply_window_chrome)

    def _on_scan_bt(self) -> None:
        self.btn_scan.configure(state="disabled", text="⏳ Đang quét...")

        def done(devices: list[tuple[str, str, bool]]) -> None:
            def update_ui() -> None:
                self.btn_scan.configure(state="normal", text="🔍 Quét Bluetooth")
                if not devices:
                    self.save_msg.configure(text="Không thấy thiết bị Bluetooth nào.", text_color="#f59e0b")
                    return
                labels = []
                for name, mac, is_paired in devices:
                    tag = "Đã ghép" if is_paired else "Chưa ghép"
                    lbl = f"{name} ({mac}) [{tag}]"
                    self._scanned_devices[lbl] = (name, mac)
                    labels.append(lbl)
                self.menu_found_dev.configure(values=labels)
                self.var_found_dev.set(labels[0])
                self._on_pick_scanned_device(labels[0])
                self.save_msg.configure(text=f"Tìm thấy {len(labels)} thiết bị. Chọn rồi bấm Lưu!", text_color="#22c55e")

            self.after(0, update_ui)

        self.engine.scan_bluetooth_devices(done)

    def _on_quick_switch_device(self, label: str) -> None:
        ok, info = self.engine.select_device(label)
        if ok:
            prof = str(info.get("device_profile") or info.get("profile") or "iphone")
            inp = str(info.get("input_mode_config") or info.get("input_mode") or ("abs_mouse" if prof.startswith("iphone") else "touch"))
            self.var_profile.set(PROFILE_TO_LABEL.get(prof, "Tự động"))
            self.var_input_mode.set(INPUT_MODE_TO_LABEL.get(inp, "Tự động (khuyên dùng)"))
            self.entry_mac.delete(0, tk.END)
            self.entry_mac.insert(0, self.config_data.ipad_bt_address)
            ble_s = " · 🔒 BT riêng" if info.get("device_ble_address") else ""
            self._show_toast(f"Đã chuyển sang {self.config_data.ipad_name} ({prof}{ble_s})", 2400)

    def _on_pick_scanned_device(self, label: str) -> None:
        if label in self._scanned_devices:
            name, mac = self._scanned_devices[label]
            self.entry_mac.delete(0, tk.END)
            self.entry_mac.insert(0, mac)
            self.config_data.ipad_name = name
            nl = name.lower()
            prof = "iphone_se" if ("se" in nl and "iphone" in nl) else ("iphone" if "iphone" in nl else "ipad")
            inp = "abs_mouse" if prof.startswith("iphone") else "touch"
            self.var_profile.set(PROFILE_TO_LABEL.get(prof, "Tự động"))
            self.var_input_mode.set(INPUT_MODE_TO_LABEL.get(inp, "Tự động (khuyên dùng)"))

    def _on_create_shortcut(self) -> None:
        ok, msg = create_desktop_shortcut()
        self.save_msg.configure(text=msg, text_color="#22c55e" if ok else "#ef4444")
        self._show_toast(msg, 2800)

    def _on_save_settings(self) -> None:
        airplay = self.entry_airplay.get().strip() or "iPadMirror"
        mac = self.entry_mac.get().strip()
        fps = 60 if "60" in self.var_fps.get() else 30
        rot = int(self.var_rot.get().replace("°", "").strip())
        idle = IDLE_OPTIONS.get(self.var_idle.get(), 0)
        theme = "dark" if "Dark" in self.var_theme.get() else "light"
        profile = PROFILE_LABELS.get(self.var_profile.get(), "auto")
        inp = INPUT_MODE_LABELS.get(self.var_input_mode.get(), "auto")
        dec = DECODER_LABELS.get(self.var_decoder.get(), "auto")
        role = ROLE_LABELS.get(self.var_role.get(), "auto")
        bridge_url = self.entry_bridge_url.get().strip() or "http://127.0.0.1:18765"
        ssh_host = self.entry_ssh_host.get().strip()

        restart_needed = (
            airplay != self.config_data.airplay_name
            or fps != self.config_data.fps
            or dec != self.config_data.airplay_decoder
            or self.var_audio_off.get() != self.config_data.audio_off
        )

        self.config_data.airplay_name = airplay
        if mac:
            self.config_data.ipad_bt_address = mac
        self.config_data.device_profile = profile
        self.config_data.input_mode = inp
        self.config_data.airplay_decoder = dec
        self.config_data.low_latency_gpu = dec != "avdec"
        self.config_data.fps = fps
        self.config_data.landscape_rot = rot
        self.config_data.idle_charge_minutes = idle
        self.config_data.embed_screen = self.var_embed.get()
        self.config_data.auto_connect_on_launch = self.var_autoconnect.get()
        self.config_data.auto_mirror_on_connect = self.var_automirror.get()
        self.config_data.audio_off = self.var_audio_off.get()
        self.config_data.allow_tailscale_api = self.var_ts_api.get()
        self.config_data.app_role = role
        self.config_data.remote_bridge_url = bridge_url
        self.config_data.ssh_tunnel_host = ssh_host
        self.config_data.theme = theme

        new_resolved = detect_app_role(self.config_data)
        self.engine.apply_settings(restart_if_remote=restart_needed)

        if new_resolved != self.active_role:
            self._relaunch_in_role(new_resolved)
            return

        if self.active_role == "bridge":
            if not self.config_data.embed_screen:
                self._unembed_uxplay_hwnd()
                if self.btn_embed_toggle:
                    self.btn_embed_toggle.configure(text="📥 Gộp")
            elif self.btn_embed_toggle:
                self.btn_embed_toggle.configure(text="🪟 Tách")

        self.save_msg.configure(text="Đã lưu & áp dụng cài đặt!", text_color="#22c55e")
        self._show_toast("Đã lưu cài đặt!")
        self.after(3500, lambda: self.save_msg.configure(text=""))

    # --- Live UI Refresh Loop ------------------------------------------------

    def _poll_status(self) -> None:
        st: EngineStatus = self.engine.get_status()
        self._render_status(st)
        self._sync_embedded_screen(st)
        self.after(350, self._poll_status)

    def _sync_embedded_screen(self, st: EngineStatus) -> None:
        if self.active_role == "use":
            if not st.airplay_window:
                self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
                if st.connection_via == "Offline":
                    self.placeholder_title.configure(text="🔌 Chưa kết nối được máy Bridge")
                    self.placeholder_sub.configure(
                        text=f"Đang thử nối {self.config_data.remote_bridge_url} và SSH '{self.config_data.ssh_tunnel_host}'.\nKiểm tra máy Bridge đã bật Apple Remote chưa."
                    )
                elif st.mode == "charging":
                    self.placeholder_title.configure(text="🔋 Thiết bị đang ở Chế độ Chỉ Sạc")
                    self.placeholder_sub.configure(text="Bấm '🟢 Remote (Bật)' bên phải hoặc bấm '⚡ Auto Mirror'.")
                else:
                    self.placeholder_title.configure(text="🌙 Màn hình đang tắt / chưa chiếu AirPlay")
                    self.placeholder_sub.configure(
                        text=f"Bluetooth đã nối ({st.input_mode_active}). Bấm '⚡ Auto Mirror' hoặc chọn '{self.config_data.airplay_name}'."
                    )
                self.stage_info.configure(text=f"🌐 Use ({st.connection_via or 'Connecting'}) • Chờ AirPlay")
            else:
                self.placeholder.place_forget()
                self.stage_info.configure(
                    text=f"🌐 {st.ipad_model or self.config_data.ipad_name} ({st.video_size}) • {st.input_mode_active} • {st.connection_via}"
                )
            return

        # Bridge mode: manage embedded D3D11 window lifecycle
        hwnd = self.engine.get_mirror_hwnd()
        is_minimized = False
        try:
            is_minimized = self.state() == "iconic"
        except Exception:
            pass
        if self.config_data.embed_screen and hwnd and not is_minimized and not self._mesh_wall_open:
            self.placeholder.place_forget()
            if hwnd != self._embedded_hwnd:
                self._embed_uxplay_hwnd(hwnd)
            else:
                self._layout_embedded_hwnd(force=False)
            self.stage_info.configure(
                text=f"🖥 Bridge • {st.ipad_model or self.config_data.ipad_name} ({st.video_size or 'AirPlay'}) • {st.input_mode_active} • {st.airplay_decoder_active}"
            )
        elif self.config_data.embed_screen and hwnd and is_minimized:
            # Parent app is minimized — keep AirPlay stream alive without re-parenting into an iconic window
            self.stage_info.configure(
                text=f"🖥 Bridge (Thu nhỏ) • {st.ipad_model or self.config_data.ipad_name} ({st.video_size or 'AirPlay'})"
            )
        elif not hwnd:
            if self._embedded_hwnd is not None:
                self._embedded_hwnd = None
                self._embedded_orig_style = None
                self._last_embed_layout = None
            self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
            if st.mode == "charging":
                self.placeholder_title.configure(text="🔋 Đang ở Chế độ Chỉ Sạc")
                self.placeholder_sub.configure(text="Bấm '🟢 Remote (Bật)' bên phải để mở AirPlay & BLE HID.")
            else:
                self.placeholder_title.configure(text=f"📱 Đang chờ '{self.config_data.airplay_name}'")
                self.placeholder_sub.configure(
                    text=f"Trên {self.config_data.ipad_name}, chọn Phản chiếu màn hình → '{self.config_data.airplay_name}'\nhoặc bấm ⚡ Auto Mirror / 🔄 Reset AirPlay."
                )
            self.stage_info.configure(
                text=f"🖥 Bridge • Chờ AirPlay '{self.config_data.airplay_name}' (reset={self.config_data.airplay_reset_sec}s)"
            )
        else:
            self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
            self.placeholder_title.configure(text="🪟 Màn hình đang tách cửa sổ riêng")
            self.placeholder_sub.configure(text="Bấm '📥 Gộp' ở thanh công cụ trên để nhúng màn hình vào đây.")
            self.stage_info.configure(text=f"🪟 Cửa sổ tách rời • {st.video_size or 'AirPlay'}")

    def _render_status(self, st: EngineStatus) -> None:
        # Connection Pill in Header
        if self.active_role == "use" and st.connection_via == "Offline":
            self.conn_pill.configure(text="● OFFLINE", fg_color="#991b1b", text_color="white")
        elif st.mode == "charging":
            self.conn_pill.configure(text="● CHARGING", fg_color="#b45309", text_color="white")
        elif st.airplay_window and st.hid_subscribed > 0:
            self.conn_pill.configure(text="● LIVE", fg_color="#15803d", text_color="white")
        elif st.mode in ("starting", "stopping"):
            self.conn_pill.configure(text="● SWITCHING", fg_color="#0369a1", text_color="white")
        else:
            self.conn_pill.configure(text="● STANDBY", fg_color="#0e7490", text_color="white")

        # Power Mode buttons highlight
        if st.mode == "remote":
            self.btn_connect.configure(fg_color="#15803d", hover_color="#166534")
            self.btn_charge.configure(fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "#cbd5e1"))
            if hasattr(self, "btn_stage_power"):
                self.btn_stage_power.configure(text="🔋 Sạc", fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"))
        else:
            self.btn_connect.configure(fg_color="#0284c7", hover_color="#0369a1")
            self.btn_charge.configure(fg_color="#b45309", hover_color="#92400e", text_color="white")
            if hasattr(self, "btn_stage_power"):
                self.btn_stage_power.configure(text="🟢 Bật", fg_color="#15803d", hover_color="#166534", text_color="white")

        # Banner
        banner_colors = {
            "info": ("#dbeafe", "#1e293b"),
            "ok": ("#dcfce7", "#14532d"),
            "warn": ("#fef3c7", "#78350f"),
            "error": ("#fee2e2", "#7f1d1d"),
        }
        self.banner_frame.configure(fg_color=banner_colors.get(st.banner_level, ("#dbeafe", "#1e293b")))
        self.banner_label.configure(text=st.banner_text)

        role_lbl = "Bridge" if self.active_role == "bridge" else f"Use ({st.connection_via or '...'})"
        self.subtitle_label.configure(
            text=f"{self.config_data.ipad_name} ({st.ipad_model or st.device_profile}) • {st.video_size or 'Standby'} • {st.input_mode_active} • {role_lbl}"
        )
        if hasattr(self, "menu_quick_dev") and hasattr(self, "var_quick_dev"):
            saved_names = [str(d.get("name") or d.get("profile") or "Device") for d in (self.config_data.saved_devices or [])]
            if saved_names:
                cur_vals = list(self.menu_quick_dev.cget("values") or [])
                if cur_vals != saved_names:
                    self.menu_quick_dev.configure(values=saved_names)
                if self.config_data.ipad_name in saved_names and self.var_quick_dev.get() != self.config_data.ipad_name:
                    self.var_quick_dev.set(self.config_data.ipad_name)

        # FPS badge
        if self.active_role == "use":
            self.fps_badge.configure(text=f"{st.stream_fps:.1f} FPS · {st.stream_latency_ms}ms")
        else:
            self.fps_badge.configure(text=f"{self.config_data.fps} FPS · {st.airplay_decoder_active}")

        # 2x2 Stats Grid
        reps = st.hid_reports or {}
        active_cnt = sum(1 for v in reps.values() if v > 0)
        if st.bt_pairing_busy:
            self.st_hid.configure(text=f"Pairing {st.bt_pairing_pin}", text_color="#fbbf24")
        elif st.hid_subscribed > 0:
            self.st_hid.configure(text=f"Connected ({active_cnt}/4)", text_color="#4ade80")
        elif st.mode == "charging":
            self.st_hid.configure(text="Standby (Sạc)", text_color="#94a3b8")
        else:
            self.st_hid.configure(text="Disconnected", text_color="#f87171")

        if st.airplay_window:
            self.st_air.configure(text=f"Mirroring {st.video_size}", text_color="#4ade80")
        elif st.uxplay_up:
            self.st_air.configure(text=f"Chờ '{self.config_data.airplay_name}'", text_color="#fbbf24")
        elif st.mode == "charging":
            self.st_air.configure(text="Tắt (Chỉ Sạc)", text_color="#94a3b8")
        else:
            self.st_air.configure(text="Offline", text_color="#f87171")

        idle_s = f" · {_format_mmss(st.idle_remaining_sec)}" if st.idle_remaining_sec is not None else ""
        self.st_dev.configure(text=f"{st.input_mode_active} · {st.landscape_rot}°{idle_s}", text_color="#7dd3fc")

        if self.active_role == "bridge":
            addr = f"{st.tailscale_ip}:{self.config_data.ai_port}" if st.tailscale_ip else f"127.0.0.1:{self.config_data.ai_port}"
            self.st_net.configure(text=addr, text_color="#4ade80")
        else:
            via = st.connection_via or "Offline"
            col = "#4ade80" if via != "Offline" else "#f87171"
            self.st_net.configure(text=via, text_color=col)

        # Logs refresh
        if len(st.logs) != self._last_log_count:
            self._last_log_count = len(st.logs)
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", tk.END)
            self.log_box.insert(tk.END, "\n".join(st.logs))
            self.log_box.see(tk.END)
            self.log_box.configure(state="disabled")

    def _on_close(self) -> None:
        if self.active_role == "bridge":
            self._unembed_uxplay_hwnd()
        self.engine.shutdown()
        self.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description="Apple Remote — Unified Bridge, Use & Phone Mesh App")
    parser.add_argument(
        "--mode",
        choices=["auto", "bridge", "use", "client", "mesh"],
        default=None,
        help="Override operating mode (bridge = host, use = remote controller, mesh = multi-phone wall)",
    )
    parser.add_argument(
        "--node",
        default=None,
        help="Open Use mode directly targeting a fleet node ID from app/fleet.json (e.g. work-iphone, home-ipad)",
    )
    args, _unknown = parser.parse_known_args()
    open_mesh = args.mode == "mesh"
    mode_arg = None if open_mesh else args.mode
    app = AppleRemoteApp(mode_override=mode_arg, node_override=args.node, open_mesh=open_mesh)
    app.mainloop()


if __name__ == "__main__":
    main()
