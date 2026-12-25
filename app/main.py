from __future__ import annotations

import argparse
import ctypes
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import tkinter as tk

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

from fleet import FleetNode, find_node, load_fleet  # noqa: E402
from icon_gen import ensure_icon  # noqa: E402
from models import EngineStatus, can_run_bridge, detect_tailscale_ipv4  # noqa: E402
from remote_client import RemoteClientEngine, detect_app_role  # noqa: E402
from ui.settings_dock import SettingsDockMixin  # noqa: E402
from ui.theme import (  # noqa: E402
    C_BG,
    C_BTN,
    C_BTN_HOVER,
    C_PANEL,
    DECODER_LABELS,
    FPS_CHOICES,
    IDLE_OPTIONS,
    INPUT_MODE_LABELS,
    INPUT_MODE_TO_LABEL,
    PROFILE_LABELS,
    PROFILE_TO_LABEL,
    ROLE_LABELS,
    format_mmss,
)
import updater  # noqa: E402

APP_USER_MODEL_ID = "AppleRemoteStudio.Unified"

if sys.platform == "win32":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass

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


def _apply_win32_branding(hwnd: int, icon_path: Path, dark: bool = True) -> None:
    if sys.platform != "win32" or _user32 is None or not hwnd:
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
    if sys.platform != "win32":
        return True, "macOS dùng trực tiếp trong /Applications/Apple Remote Studio.app"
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
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            updated.append(name)
        return True, f"Đã cập nhật icon & lối tắt Desktop: {', '.join(updated)}"
    except Exception as exc:
        return False, f"Không tạo được lối tắt: {exc}"


class AppleRemoteApp(SettingsDockMixin, ctk.CTk):
    """Cross-platform minimal Apple Remote window: 1 slim top bar + pure mirror stage + collapsible Settings."""

    def __init__(
        self,
        mode_override: str | None = None,
        node_override: str | None = None,
        open_mesh: bool = False,
    ) -> None:
        self._app_dir = APP_DIR
        self._base_dir = BASE_DIR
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
        try:
            sw = int(self.winfo_screenwidth() or 1920)
            sh = int(self.winfo_screenheight() or 1080)
            default_w = 1140 if self._dock_open else 760
            win_w = min(default_w, max(640, sw - 80))
            win_h = min(1010, max(840, sh - 52))
        except Exception:
            win_w, win_h = (1120 if self._dock_open else 760), 950
        self.geometry(self.config_data.window_geometry.strip() or f"{win_w}x{win_h}")
        self.minsize(520, 580)
        if self.config_data.window_maximized and sys.platform == "win32":
            self.after(250, lambda: self.state("zoomed"))

        self._logo_ctk_img = None
        try:
            if sys.platform == "win32":
                self.iconbitmap(default=str(self._icon_path))
            png_path = self._icon_path.with_suffix(".png")
            if png_path.exists():
                pil_logo = Image.open(png_path)
                self._logo_ctk_img = ctk.CTkImage(light_image=pil_logo, dark_image=pil_logo, size=(24, 24))
        except Exception:
            pass

        self.engine = self._create_engine(self.active_role)
        self.engine.start_engine()

        self._scanned_devices: dict[str, tuple[str, str]] = {}
        self._last_log_count = 0
        self._toast_after_id: str | None = None

        self._embedded_hwnd: int | None = None
        self._embedded_orig_style: int | None = None
        self._last_embed_layout: tuple[int, int, str] | None = None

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
                    from backend import RemoteEngine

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

    def _show_toast(self, text: str, duration_ms: int = 2200) -> None:
        if not hasattr(self, "toast_label"):
            return
        self.toast_label.configure(text=f"  {text}  ")
        self.toast_label.place(relx=0.5, y=8, anchor="n")
        self.toast_label.lift()
        if self._toast_after_id:
            try:
                self.after_cancel(self._toast_after_id)
            except Exception:
                pass
        self._toast_after_id = self.after(duration_ms, lambda: self.toast_label.place_forget())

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

    # --- Ultra-Clean Single-Header UI ----------------------------------------

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)
        self.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(self, corner_radius=10, fg_color=C_PANEL, border_width=1, border_color=("#cbd5e1", "#1e293b"))
        header.grid(row=0, column=0, columnspan=2, padx=6, pady=(5, 4), sticky="ew")
        header.grid_columnconfigure(2, weight=1)

        if self._logo_ctk_img is not None:
            ctk.CTkLabel(header, text="", image=self._logo_ctk_img).grid(row=0, column=0, padx=(8, 4), pady=4, sticky="w")

        self.conn_pill = ctk.CTkLabel(
            header,
            text="● STANDBY",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            corner_radius=10,
            fg_color=("#cbd5e1", "#1e293b"),
            text_color=("#0f172a", "#e2e8f0"),
            padx=8,
            pady=2,
        )
        self.conn_pill.grid(row=0, column=1, padx=(2, 6), pady=4, sticky="w")

        self.subtitle_label = ctk.CTkLabel(
            header,
            text=f"{self.config_data.ipad_name} · {'Bridge' if self.active_role == 'bridge' else 'Use'}",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("gray15", "#e2e8f0"),
            anchor="w",
        )
        self.subtitle_label.grid(row=0, column=2, padx=(0, 6), pady=4, sticky="ew")
        self.stage_info = self.subtitle_label

        right_bar = ctk.CTkFrame(header, fg_color="transparent")
        right_bar.grid(row=0, column=3, padx=6, pady=3, sticky="e")

        if not (self.active_role == "bridge" and sys.platform == "win32"):
            self.coord_hud = ctk.CTkLabel(
                right_bar,
                text="",
                font=ctk.CTkFont(family="Consolas", size=10),
                text_color="#7dd3fc",
                padx=4,
            )
            self.coord_hud.pack(side="left", padx=(0, 4))
        else:
            self.coord_hud = None

        ctk.CTkButton(
            right_bar,
            text="🏠 Home",
            width=64,
            height=26,
            corner_radius=7,
            fg_color=C_BTN,
            hover_color=C_BTN_HOVER,
            text_color=("gray10", "white"),
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self.engine.send_home,
        ).pack(side="left", padx=2)

        self.btn_stage_power = ctk.CTkButton(
            right_bar,
            text="🔋 Sạc",
            width=62,
            height=26,
            corner_radius=7,
            fg_color=C_BTN,
            hover_color=C_BTN_HOVER,
            text_color=("gray10", "white"),
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._on_toggle_power_quick,
        )
        self.btn_stage_power.pack(side="left", padx=2)

        self.btn_studio_open = ctk.CTkButton(
            right_bar,
            text="🚀 Studio",
            width=72,
            height=26,
            corner_radius=7,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#0ea5e9",
            hover_color="#0284c7",
            text_color="white",
            command=self._on_open_studio_miniapp,
        )
        self.btn_studio_open.pack(side="left", padx=2)

        self._update_info: dict = {}
        self.btn_update = ctk.CTkButton(
            right_bar,
            text="⬆️ Update",
            width=72,
            height=26,
            corner_radius=7,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=("#e2e8f0", "#1b2436"),
            hover_color=("#cbd5e1", "#26324a"),
            text_color=("gray10", "#cbd5e1"),
            command=self._on_click_update,
        )
        self.btn_update.pack(side="left", padx=2)

        self.btn_dock_toggle = ctk.CTkButton(
            right_bar,
            text="✕ Đóng" if self._dock_open else "⚙️ Cài đặt",
            width=82,
            height=26,
            corner_radius=7,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#0284c7" if self._dock_open else ("#e2e8f0", "#1b2436"),
            hover_color="#0369a1" if self._dock_open else ("#cbd5e1", "#26324a"),
            text_color="white" if self._dock_open else ("gray10", "#e2e8f0"),
            command=self._on_toggle_dock,
        )
        self.btn_dock_toggle.pack(side="left", padx=(2, 0))

        self._build_screen_stage()

        self.dock_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.dock_frame.grid_columnconfigure(0, weight=1)
        self.dock_frame.grid_rowconfigure(1, weight=1)

        dock_top = ctk.CTkFrame(self.dock_frame, fg_color="transparent")
        dock_top.grid(row=0, column=0, padx=0, pady=(0, 5), sticky="ew")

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
            width=372,
            corner_radius=12,
            fg_color=C_PANEL,
            segmented_button_fg_color=("#e2e8f0", "#0f1522"),
            segmented_button_selected_color="#0284c7",
            segmented_button_selected_hover_color="#0369a1",
            border_width=1,
            border_color=("#cbd5e1", "#1e293b"),
        )
        self.tabs.grid(row=1, column=0, sticky="nsew")
        self.tab_ctrl = self.tabs.add("Công cụ")
        self.tab_mesh = self.tabs.add("Mạng lưới")
        self.tab_settings = self.tabs.add("Cài đặt")
        self.tab_help = self.tabs.add("Nhật ký")

        self._build_control_tab()
        self._build_mesh_tab()
        self._build_settings_tab()
        self._build_help_tab()

        if self._dock_open:
            self.dock_frame.grid(row=1, column=1, padx=(3, 6), pady=(0, 6), sticky="nsew")
        else:
            self.dock_frame.grid_remove()

        self.toast_label = ctk.CTkLabel(
            self,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            corner_radius=12,
            fg_color="#0f172a",
            text_color="#e0f2fe",
            padx=12,
            pady=4,
        )

    def _build_screen_stage(self) -> None:
        stage_card = ctk.CTkFrame(
            self,
            corner_radius=10,
            fg_color="#05070c",
            border_width=1,
            border_color=("#cbd5e1", "#1e293b"),
        )
        stage_card.grid(
            row=1,
            column=0,
            columnspan=(1 if self._dock_open else 2),
            padx=((6, 3) if self._dock_open else 6),
            pady=(0, 6),
            sticky="nsew",
        )
        stage_card.grid_columnconfigure(0, weight=1)
        stage_card.grid_rowconfigure(0, weight=1)

        self.stage_card = stage_card
        self.screen_outer = stage_card
        self.btn_stage_grid = None

        if self.active_role == "bridge" and sys.platform == "win32":
            self.screen_host = tk.Frame(self.screen_outer, bg="#05070c", highlightthickness=0, bd=0)
            self.screen_host.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
            self.screen_host.bind("<Configure>", lambda _e: self._layout_embedded_hwnd(force=True))
            self.remote_canvas = None
        else:
            self.screen_host = None
            self.remote_canvas = tk.Canvas(
                self.screen_outer, bg="#05070c", highlightthickness=0, bd=0, cursor="crosshair"
            )
            self.remote_canvas.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
            self.remote_canvas.bind("<Motion>", self._on_canvas_motion)
            self.remote_canvas.bind("<ButtonPress-1>", self._on_canvas_down)
            self.remote_canvas.bind("<B1-Motion>", self._on_canvas_drag)
            self.remote_canvas.bind("<ButtonRelease-1>", self._on_canvas_up)
            self.remote_canvas.bind("<ButtonPress-3>", self._on_canvas_right_click)
            self.remote_canvas.bind("<MouseWheel>", self._on_canvas_wheel)
            self.remote_canvas.bind("<Configure>", lambda _e: self._redraw_remote_canvas(force_resize=True))

        self.placeholder = ctk.CTkFrame(
            self.screen_outer, corner_radius=14, fg_color="#111827", border_width=1, border_color="#26324a"
        )
        self.placeholder.place(relx=0.5, rely=0.5, anchor="center")

        self.placeholder_title = ctk.CTkLabel(
            self.placeholder,
            text="📱 Chưa có màn hình AirPlay",
            font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"),
            text_color="#f8fafc",
        )
        self.placeholder_title.pack(padx=24, pady=(18, 6))

        self.placeholder_sub = ctk.CTkLabel(
            self.placeholder,
            text=f"Trên {self.config_data.ipad_name}, chọn Phản chiếu màn hình → '{self.config_data.airplay_name}'\nhoặc bấm Auto Mirror bên dưới.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color="#94a3b8",
            justify="center",
            wraplength=320,
        )
        self.placeholder_sub.pack(padx=20, pady=(0, 14))

        ph_btns = ctk.CTkFrame(self.placeholder, fg_color="transparent")
        ph_btns.pack(padx=16, pady=(0, 18))
        ctk.CTkButton(
            ph_btns, text="⚡ Auto Mirror", width=116, height=32, corner_radius=8,
            fg_color="#0284c7", hover_color="#0369a1", font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_auto_mirror,
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            ph_btns, text="☀️ Wake", width=80, height=32, corner_radius=8,
            fg_color="#1f293b", hover_color="#334155", font=ctk.CTkFont(size=12, weight="bold"),
            command=self.engine.wake_screen,
        ).pack(side="left", padx=4)
        if self.active_role == "use":
            ctk.CTkButton(
                ph_btns, text="🔌 Nối lại", width=92, height=32, corner_radius=8,
                fg_color="#0e7490", hover_color="#155e75", font=ctk.CTkFont(size=12, weight="bold"),
                command=self._on_reconnect_tunnel,
            ).pack(side="left", padx=4)
        else:
            ctk.CTkButton(
                ph_btns, text="🔄 Reset", width=92, height=32, corner_radius=8,
                fg_color="#0e7490", hover_color="#155e75", font=ctk.CTkFont(size=12, weight="bold"),
                command=lambda: self.engine.restart_airplay("Placeholder Reset AirPlay"),
            ).pack(side="left", padx=4)

    def _on_open_studio_miniapp(self, hash_tab: str = "") -> None:
        from studio_hub import launch_windows_mini_app

        if self.active_role == "bridge":
            url = f"http://127.0.0.1:{self.config_data.ai_port}/app{hash_tab}"
        else:
            url = f"{self.config_data.remote_bridge_url.rstrip('/')}/app{hash_tab}"
        res = launch_windows_mini_app(url)
        self._show_toast(f"Đang mở Apple Remote Studio ({res.get('mode', 'app')})!", 2000)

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
            self.btn_dock_toggle.configure(text="✕ Đóng", fg_color="#0284c7", hover_color="#0369a1", text_color="white")
            self.dock_frame.grid(row=1, column=1, padx=(3, 6), pady=(0, 6), sticky="nsew")
        else:
            self.btn_dock_toggle.configure(
                text="⚙️ Cài đặt", fg_color=("#e2e8f0", "#1b2436"), hover_color=("#cbd5e1", "#26324a"), text_color=("gray10", "#e2e8f0")
            )
            self.dock_frame.grid_remove()
        col_span = 1 if self._dock_open else 2
        pad_x = (6, 3) if self._dock_open else 6
        if self._mesh_wall_open and hasattr(self, "mesh_stage") and self.mesh_stage is not None:
            self.mesh_stage.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 6), sticky="nsew")
        else:
            self.stage_card.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 6), sticky="nsew")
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
        pad_x = (6, 3) if self._dock_open else 6
        if self._mesh_wall_open:
            self.btn_mesh_toggle.configure(fg_color="#7c3aed", text_color="white")
            if sys.platform == "win32" and _user32 is not None and self._embedded_hwnd and _user32.IsWindow(self._embedded_hwnd):
                try:
                    _user32.ShowWindow(self._embedded_hwnd, 0)
                except Exception:
                    pass
            self.stage_card.grid_remove()
            self.mesh_stage.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 6), sticky="nsew")
            self._refresh_fleet_async()
            self._schedule_mesh_poll()
        else:
            self.btn_mesh_toggle.configure(fg_color=("#e2e8f0", "#1b2436"), text_color=("gray10", "#e2e8f0"))
            self.mesh_stage.grid_remove()
            self.stage_card.grid(row=1, column=0, columnspan=col_span, padx=pad_x, pady=(0, 6), sticky="nsew")
            if sys.platform == "win32" and _user32 is not None and self._embedded_hwnd and _user32.IsWindow(self._embedded_hwnd):
                try:
                    _user32.ShowWindow(self._embedded_hwnd, 5)
                    self._layout_embedded_hwnd(force=True)
                except Exception:
                    pass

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
        self._show_toast(f"Đang chuyển sang chế độ {target_role.upper()}...", 1500)
        self.update_idletasks()
        if self.active_role == "bridge":
            self._unembed_uxplay_hwnd()
        try:
            self.engine.shutdown()
        except Exception:
            pass
        cmd = [sys.executable, "-X", "utf8", str(APP_DIR / "main.py"), "--mode", target_role]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            subprocess.Popen(cmd, cwd=str(APP_DIR), creationflags=flags)
        except Exception:
            pass
        self.destroy()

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
        pad = 1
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
                self.btn_embed_toggle.configure(text="📥 Gộp vào app")
        else:
            self.engine.set_embedded_mode(True)
            if self.btn_embed_toggle:
                self.btn_embed_toggle.configure(text="🪟 Tách cửa sổ")
            hwnd = self.engine.get_mirror_hwnd()
            if hwnd:
                self._embed_uxplay_hwnd(hwnd)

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
        self.after(33, self._poll_remote_frame)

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
        pad = 2
        scale = min((cw - pad * 2) / img.width, (ch - pad * 2) / img.height)
        rw = max(20, int(round(img.width * scale)))
        rh = max(20, int(round(img.height * scale)))
        ox = (cw - rw) // 2
        oy = (ch - rh) // 2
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

        if self._canvas_drag and self._canvas_drag.get("moved"):
            x1 = ox + self._canvas_drag["u1"] * rw
            y1 = oy + self._canvas_drag["v1"] * rh
            x2 = ox + self._canvas_drag["u2"] * rw
            y2 = oy + self._canvas_drag["v2"] * rh
            c.create_line(x1, y1, x2, y2, fill="#38bdf8", width=3, arrow=tk.LAST, tags="overlay")
            c.create_oval(x1 - 5, y1 - 5, x1 + 5, y1 + 5, fill="#38bdf8", outline="", tags="overlay")
            c.create_oval(x2 - 6, y2 - 6, x2 + 6, y2 + 6, fill="#f97316", outline="", tags="overlay")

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
            self.coord_hud.configure(text=f"{pt[0]:.2f},{pt[1]:.2f}")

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
                self.coord_hud.configure(text=f"{pt[0]:.2f},{pt[1]:.2f}")
        dist = math.hypot(event.x - self._canvas_drag["x1"], event.y - self._canvas_drag["y1"])
        if dist >= 12:
            self._canvas_drag["moved"] = True
            self._draw_canvas_overlays()

    def _on_canvas_up(self, event) -> None:
        ds = self._canvas_drag
        self._canvas_drag = None
        self._draw_canvas_overlays()
        if not ds:
            return
        pt2 = self._canvas_to_unit(event.x, event.y) or (ds["u2"], ds["v2"])
        dur_ms = int((time.monotonic() - ds["t0"]) * 1000)

        if ds["moved"]:
            if hasattr(self.engine, "remote_swipe"):
                self.engine.remote_swipe(ds["u1"], ds["v1"], pt2[0], pt2[1], ms=max(180, min(700, dur_ms or 280)))
            elif hasattr(self.engine, "ai_swipe_sync"):
                threading.Thread(
                    target=self.engine.ai_swipe_sync,
                    args=(ds["u1"], ds["v1"], pt2[0], pt2[1]),
                    kwargs={"ms": max(180, min(700, dur_ms or 280))},
                    daemon=True,
                ).start()
            return

        if dur_ms >= 480:
            self._add_ripple(ds["u1"], ds["v1"], "#f97316")
            if hasattr(self.engine, "remote_long_press"):
                self.engine.remote_long_press(ds["u1"], ds["v1"], hold_ms=min(1500, dur_ms))
            elif hasattr(self.engine, "ai_tap_sync"):
                threading.Thread(
                    target=self.engine.ai_tap_sync,
                    args=(ds["u1"], ds["v1"]),
                    kwargs={"hold_ms": min(1500, dur_ms)},
                    daemon=True,
                ).start()
            return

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
            if hasattr(self.engine, "remote_tap"):
                self.engine.remote_tap(ds["u1"], ds["v1"], hold_ms=85, count=2)
            elif hasattr(self.engine, "ai_tap_sync"):
                threading.Thread(target=self.engine.ai_tap_sync, args=(ds["u1"], ds["v1"]), kwargs={"count": 2}, daemon=True).start()
        else:
            self._last_click_info = (now, ds["u1"], ds["v1"])
            self._add_ripple(ds["u1"], ds["v1"], "#38bdf8")
            u1, v1 = ds["u1"], ds["v1"]

            def fire_single() -> None:
                self._pending_tap_id = None
                if hasattr(self.engine, "remote_tap"):
                    self.engine.remote_tap(u1, v1, hold_ms=85, count=1)
                elif hasattr(self.engine, "ai_tap_sync"):
                    threading.Thread(target=self.engine.ai_tap_sync, args=(u1, v1), daemon=True).start()

            self._pending_tap_id = self.after(165, fire_single)

    def _on_canvas_right_click(self, event) -> None:
        pt = self._canvas_to_unit(event.x, event.y)
        if not pt:
            return
        self._add_ripple(pt[0], pt[1], "#f97316")
        if hasattr(self.engine, "remote_long_press"):
            self.engine.remote_long_press(pt[0], pt[1], hold_ms=700)
        elif hasattr(self.engine, "ai_tap_sync"):
            threading.Thread(target=self.engine.ai_tap_sync, args=(pt[0], pt[1]), kwargs={"hold_ms": 700}, daemon=True).start()

    def _on_canvas_wheel(self, event) -> None:
        now = time.monotonic()
        if now < self._wheel_lock_until:
            return
        self._wheel_lock_until = now + 0.30
        down = event.delta < 0
        y1, y2 = (0.68, 0.30) if down else (0.32, 0.70)
        if hasattr(self.engine, "remote_swipe"):
            self.engine.remote_swipe(0.5, y1, 0.5, y2, ms=260)
        elif hasattr(self.engine, "ai_swipe_sync"):
            threading.Thread(target=self.engine.ai_swipe_sync, args=(0.5, y1, 0.5, y2), kwargs={"ms": 260}, daemon=True).start()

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
        self._show_grid = not self._show_grid
        active_fg = "#0284c7" if self._show_grid else C_BTN
        if self.btn_dock_grid:
            self.btn_dock_grid.configure(fg_color=active_fg)
        self._draw_canvas_overlays()
        self._show_toast("Đã BẬT lưới 0.1–0.9" if self._show_grid else "Đã TẮT lưới tọa độ", 1400)

    def _on_fps_seg(self, label: str) -> None:
        if isinstance(self.engine, RemoteClientEngine):
            for lbl, val in FPS_CHOICES:
                if lbl == label:
                    self.engine.set_target_fps(val)
                    self._show_toast(f"Luồng video: {lbl}", 1500)
                    break

    def _on_reconnect_tunnel(self) -> None:
        if isinstance(self.engine, RemoteClientEngine):
            self._show_toast("Đang nối lại kết nối Bridge...")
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
        airplay = self.entry_airplay.get().strip() or "AppleRemote"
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
                    self.btn_embed_toggle.configure(text="📥 Gộp vào app")
            elif self.btn_embed_toggle:
                self.btn_embed_toggle.configure(text="🪟 Tách cửa sổ")

        self.save_msg.configure(text="Đã lưu & áp dụng cài đặt!", text_color="#22c55e")
        self._show_toast("Đã lưu cài đặt!")
        self.after(3500, lambda: self.save_msg.configure(text=""))

    def _poll_status(self) -> None:
        st: EngineStatus = self.engine.get_status()
        self._render_status(st)
        self._sync_embedded_screen(st)
        self.after(350, self._poll_status)

    def _sync_embedded_screen(self, st: EngineStatus) -> None:
        if self.active_role == "use" or sys.platform != "win32":
            if not st.airplay_window:
                self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
                if self.active_role == "use" and st.connection_via == "Offline":
                    self.placeholder_title.configure(text="🔌 Chưa kết nối được máy Bridge")
                    self.placeholder_sub.configure(
                        text=f"Đang thử nối {self.config_data.remote_bridge_url}.\nKiểm tra máy Bridge đã bật Apple Remote chưa."
                    )
                elif st.mode == "charging":
                    self.placeholder_title.configure(text="🔋 Thiết bị đang ở Chế độ Chỉ Sạc")
                    self.placeholder_sub.configure(text="Bấm '🟢 Bật' trên thanh trên hoặc bấm '⚡ Auto Mirror'.")
                else:
                    self.placeholder_title.configure(text="🌙 Màn hình đang tắt / chưa chiếu")
                    self.placeholder_sub.configure(text="Bấm '⚡ Auto Mirror' hoặc mở iPhone Mirroring / AirPlay.")
            else:
                self.placeholder.place_forget()
            return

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
        elif self.config_data.embed_screen and hwnd and is_minimized:
            pass
        elif not hwnd:
            if self._embedded_hwnd is not None:
                self._embedded_hwnd = None
                self._embedded_orig_style = None
                self._last_embed_layout = None
            self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
            if st.mode == "charging":
                self.placeholder_title.configure(text="🔋 Đang ở Chế độ Chỉ Sạc")
                self.placeholder_sub.configure(text="Bấm '🟢 Bật' trên thanh đầu để mở AirPlay & BLE HID.")
            else:
                self.placeholder_title.configure(text=f"📱 Đang chờ '{self.config_data.airplay_name}'")
                self.placeholder_sub.configure(
                    text=f"Trên {self.config_data.ipad_name}, chọn Phản chiếu màn hình → '{self.config_data.airplay_name}'\nhoặc bấm ⚡ Auto Mirror."
                )
        else:
            self.placeholder.place(relx=0.5, rely=0.5, anchor="center")
            self.placeholder_title.configure(text="🪟 Màn hình đang tách cửa sổ riêng")
            self.placeholder_sub.configure(text="Mở ⚙️ Cài đặt → bấm '📥 Gộp vào app' để nhúng lại.")

    def _render_status(self, st: EngineStatus) -> None:
        if self.active_role == "use" and st.connection_via == "Offline":
            self.conn_pill.configure(text="● OFFLINE", fg_color="#991b1b", text_color="white")
        elif st.mode == "charging":
            self.conn_pill.configure(text="● SẠC", fg_color="#b45309", text_color="white")
        elif st.airplay_window and st.hid_subscribed > 0:
            self.conn_pill.configure(text="● LIVE", fg_color="#15803d", text_color="white")
        elif st.mode in ("starting", "stopping"):
            self.conn_pill.configure(text="● ĐANG MỞ", fg_color="#0369a1", text_color="white")
        else:
            self.conn_pill.configure(text="● CHỜ", fg_color="#0e7490", text_color="white")

        if st.mode == "remote":
            self.btn_connect.configure(fg_color="#15803d", hover_color="#166534")
            self.btn_charge.configure(fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "#cbd5e1"))
            self.btn_stage_power.configure(text="🔋 Sạc", fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=("gray10", "white"))
        else:
            self.btn_connect.configure(fg_color="#0284c7", hover_color="#0369a1")
            self.btn_charge.configure(fg_color="#b45309", hover_color="#92400e", text_color="white")
            self.btn_stage_power.configure(text="🟢 Bật", fg_color="#15803d", hover_color="#166534", text_color="white")

        banner_colors = {
            "info": ("#dbeafe", "#1e293b"),
            "ok": ("#dcfce7", "#14532d"),
            "warn": ("#fef3c7", "#78350f"),
            "error": ("#fee2e2", "#7f1d1d"),
        }
        self.banner_frame.configure(fg_color=banner_colors.get(st.banner_level, ("#dbeafe", "#1e293b")))
        self.banner_label.configure(text=st.banner_text)

        if self.active_role == "use":
            fps_s = f" · {st.stream_fps:.0f}fps" if st.airplay_window and st.stream_fps > 0 else ""
            self.subtitle_label.configure(text=f"{self.config_data.ipad_name} · {st.video_size or 'Standby'}{fps_s}")
        else:
            self.subtitle_label.configure(text=f"{self.config_data.ipad_name} · {st.video_size or 'Standby'}")

        if hasattr(self, "menu_quick_dev") and hasattr(self, "var_quick_dev"):
            saved_names = [str(d.get("name") or d.get("profile") or "Device") for d in (self.config_data.saved_devices or [])]
            if saved_names:
                cur_vals = list(self.menu_quick_dev.cget("values") or [])
                if cur_vals != saved_names:
                    self.menu_quick_dev.configure(values=saved_names)
                if self.config_data.ipad_name in saved_names and self.var_quick_dev.get() != self.config_data.ipad_name:
                    self.var_quick_dev.set(self.config_data.ipad_name)

        if self.active_role == "use":
            self.fps_badge.configure(text=f"{st.stream_fps:.1f} FPS · {st.stream_latency_ms}ms")
        else:
            self.fps_badge.configure(text=f"{self.config_data.fps} FPS · {st.airplay_decoder_active}")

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

        idle_s = f" · {format_mmss(st.idle_remaining_sec)}" if st.idle_remaining_sec is not None else ""
        self.st_dev.configure(text=f"{st.input_mode_active} · {st.landscape_rot}°{idle_s}", text_color="#7dd3fc")

        if self.active_role == "bridge":
            addr = f"{st.tailscale_ip}:{self.config_data.ai_port}" if st.tailscale_ip else f"127.0.0.1:{self.config_data.ai_port}"
            self.st_net.configure(text=addr, text_color="#4ade80")
        else:
            via = st.connection_via or "Offline"
            col = "#4ade80" if via != "Offline" else "#f87171"
            self.st_net.configure(text=via, text_color=col)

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
    parser = argparse.ArgumentParser(description="Apple Remote Studio — Unified Bridge, Use & Phone Mesh App")
    parser.add_argument(
        "--mode",
        choices=["auto", "bridge", "use", "client", "mesh"],
        default=None,
        help="Override operating mode (bridge = host, use = remote controller, mesh = multi-phone wall)",
    )
    parser.add_argument(
        "--node",
        default=None,
        help="Open Use mode directly targeting a fleet node ID from app/fleet.json",
    )
    args, _unknown = parser.parse_known_args()
    open_mesh = args.mode == "mesh"
    mode_arg = None if open_mesh else args.mode
    app = AppleRemoteApp(mode_override=mode_arg, node_override=args.node, open_mesh=open_mesh)
    app.mainloop()


if __name__ == "__main__":
    main()
