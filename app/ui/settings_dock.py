"""Collapsible Settings, Secondary Tools, Fleet Mesh, and Agent Guide dock for Apple Remote."""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog
import webbrowser

import customtkinter as ctk
from PIL import Image

from fleet import (
    FleetNode,
    http_bytes_node,
    http_json_node,
    load_fleet,
    probe_fleet_parallel,
    remove_node,
    upsert_node,
)
from remote_client import RemoteClientEngine
from ui.theme import (
    C_BTN,
    C_BTN_HOVER,
    C_CARD,
    C_MUTED,
    C_PANEL,
    C_STAT,
    DECODER_LABELS,
    DECODER_TO_LABEL,
    FPS_CHOICES,
    IDLE_OPTIONS,
    IDLE_VALUE_TO_LABEL,
    INPUT_MODE_LABELS,
    INPUT_MODE_TO_LABEL,
    PROFILE_LABELS,
    PROFILE_TO_LABEL,
    ROLE_LABELS,
    ROLE_TO_LABEL,
    ROT_OPTIONS,
)


class SettingsDockMixin:
    """Houses all secondary controls, fleet management, detailed settings, logs, and AGENT_GUIDE launcher."""

    def _open_agent_guide(self) -> None:
        guide_path = self._base_dir / "docs" / "AGENT_GUIDE.md"  # type: ignore[attr-defined]
        if not guide_path.exists():
            self._show_toast(f"Chưa thấy file: {guide_path}", 3000)  # type: ignore[attr-defined]
            return
        try:
            if os.name == "nt":
                os.startfile(str(guide_path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(guide_path)])
            else:
                webbrowser.open(guide_path.as_uri())
            self._show_toast("Đã mở docs/AGENT_GUIDE.md", 2000)  # type: ignore[attr-defined]
        except Exception as exc:
            self._show_toast(f"Không mở được file: {exc}", 3000)  # type: ignore[attr-defined]

    def _build_control_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_ctrl, corner_radius=8, fg_color="transparent")  # type: ignore[attr-defined]
        scroll.pack(fill="both", expand=True, padx=0, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        # 1. Saved-Device Selector & Power Mode Bar
        power_card = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
        power_card.grid(row=0, column=0, padx=2, pady=(2, 8), sticky="ew")
        power_card.grid_columnconfigure(0, weight=1)
        power_card.grid_columnconfigure(1, weight=1)

        saved_names = [str(d.get("name") or d.get("profile") or "Device") for d in (self.config_data.saved_devices or [])]  # type: ignore[attr-defined]
        if not saved_names:
            saved_names = [self.config_data.ipad_name or "iPhone"]  # type: ignore[attr-defined]
        cur_dev_name = self.config_data.ipad_name if self.config_data.ipad_name in saved_names else saved_names[0]  # type: ignore[attr-defined]
        self.var_quick_dev = ctk.StringVar(value=cur_dev_name)
        self.menu_quick_dev = ctk.CTkOptionMenu(
            power_card,
            values=saved_names,
            variable=self.var_quick_dev,
            height=30,
            corner_radius=8,
            fg_color=("#e2e8f0", "#0f1522"),
            button_color="#0284c7",
            button_hover_color="#0369a1",
            text_color=("gray10", "#f1f5f9"),
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_quick_switch_device,  # type: ignore[attr-defined]
        )
        self.menu_quick_dev.grid(row=0, column=0, columnspan=2, padx=8, pady=(8, 4), sticky="ew")

        self.btn_connect = ctk.CTkButton(
            power_card,
            text="🟢 Remote (Bật)",
            height=36,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._on_quick_connect,  # type: ignore[attr-defined]
        )
        self.btn_connect.grid(row=1, column=0, padx=(8, 4), pady=(4, 8), sticky="ew")

        self.btn_charge = ctk.CTkButton(
            power_card,
            text="🔋 Chỉ Sạc (Mát)",
            height=36,
            corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="#b45309",
            hover_color="#92400e",
            command=self._on_charge_mode,  # type: ignore[attr-defined]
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
        self.banner_label.grid(row=0, column=0, padx=10, pady=6, sticky="w")

        # 3. 2x2 Stats Grid
        stats_card = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
        stats_card.grid(row=2, column=0, padx=2, pady=(0, 8), sticky="ew")
        stats_card.grid_columnconfigure(0, weight=1)
        stats_card.grid_columnconfigure(1, weight=1)

        hdr = ctk.CTkFrame(stats_card, fg_color="transparent")
        hdr.grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="ew")
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="TRẠNG THÁI THIẾT BỊ",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=C_MUTED,
        ).grid(row=0, column=0, sticky="w")
        self.fps_badge = ctk.CTkLabel(
            hdr,
            text="60 FPS Native" if self.active_role == "bridge" else "-- FPS · --ms",  # type: ignore[attr-defined]
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            text_color="#38bdf8",
        )
        self.fps_badge.grid(row=0, column=1, sticky="e")

        self.st_hid = self._make_stat_tile(stats_card, 1, 0, "Bluetooth HID")
        self.st_air = self._make_stat_tile(stats_card, 1, 1, "AirPlay Mirror")
        self.st_dev = self._make_stat_tile(stats_card, 2, 0, "Thiết bị / Input")
        self.st_net = self._make_stat_tile(
            stats_card,
            2,
            1,
            "Bridge API" if self.active_role == "bridge" else "Kết nối Bridge",  # type: ignore[attr-defined]
        )

        # 4. Secondary Tools (tucked inside Settings Drawer so main window stays ultra-clean)
        actions = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
        actions.grid(row=3, column=0, padx=2, pady=(0, 8), sticky="ew")
        actions.grid_columnconfigure(0, weight=1)
        actions.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            actions,
            text="CÔNG CỤ & MÀN HÌNH",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=C_MUTED,
        ).grid(row=0, column=0, columnspan=2, padx=10, pady=(8, 6), sticky="w")

        ctk.CTkButton(
            actions,
            text="📺 Tự Chiếu AirPlay",
            height=34,
            corner_radius=8,
            fg_color="#0891b2",
            hover_color="#0e7490",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_auto_mirror,  # type: ignore[attr-defined]
        ).grid(row=1, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            actions,
            text="🔄 Reset AirPlay",
            height=34,
            corner_radius=8,
            fg_color="#0e7490",
            hover_color="#155e75",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self.engine.restart_airplay("Nút Reset AirPlay trong Cài đặt"),  # type: ignore[attr-defined]
        ).grid(row=1, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            actions,
            text="🚀 Cài Máy Mới",
            height=34,
            corner_radius=8,
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            text_color="white",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._on_open_studio_miniapp("#setup"),  # type: ignore[attr-defined]
        ).grid(row=2, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            actions,
            text="📤 Đẩy Media",
            height=34,
            corner_radius=8,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            text_color="white",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_push_media_dialog,
        ).grid(row=2, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

        self.btn_dock_grid = None
        if self.active_role == "bridge":  # type: ignore[attr-defined]
            self.btn_embed_toggle = ctk.CTkButton(
                actions,
                text="🪟 Tách cửa sổ" if self.config_data.embed_screen else "📥 Gộp vào app",  # type: ignore[attr-defined]
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_toggle_embed,  # type: ignore[attr-defined]
            )
            self.btn_embed_toggle.grid(row=3, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

            ctk.CTkButton(
                actions,
                text="↻ Xoay 90°",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_cycle_rot,  # type: ignore[attr-defined]
            ).grid(row=3, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

            ctk.CTkButton(
                actions,
                text="🔗 Ghép Bluetooth",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_pair_click,  # type: ignore[attr-defined]
            ).grid(row=4, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

            ctk.CTkButton(
                actions,
                text="📖 Hướng dẫn Agent",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._open_agent_guide,
            ).grid(row=4, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

            self.var_ai_ctl = ctk.BooleanVar(value=self.config_data.ai_control_enabled)  # type: ignore[attr-defined]
            ctk.CTkSwitch(
                actions,
                text=f"🤖 Mở API cho Studio & AI (:{self.config_data.ai_port})",  # type: ignore[attr-defined]
                variable=self.var_ai_ctl,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_toggle_ai,  # type: ignore[attr-defined]
            ).grid(row=5, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="w")
            self.fps_seg = None
        else:
            self.btn_embed_toggle = None
            self.var_ai_ctl = ctk.BooleanVar(value=self.config_data.ai_control_enabled)  # type: ignore[attr-defined]
            self.btn_dock_grid = ctk.CTkButton(
                actions,
                text="⊞ Lưới 0.1–0.9",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_toggle_grid,  # type: ignore[attr-defined]
            )
            self.btn_dock_grid.grid(row=3, column=0, padx=(8, 4), pady=(0, 6), sticky="ew")

            ctk.CTkButton(
                actions,
                text="📸 Lưu Ảnh",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_save_snapshot,  # type: ignore[attr-defined]
            ).grid(row=3, column=1, padx=(4, 8), pady=(0, 6), sticky="ew")

            ctk.CTkButton(
                actions,
                text="🔌 Nối Lại",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._on_reconnect_tunnel,  # type: ignore[attr-defined]
            ).grid(row=4, column=0, padx=(8, 4), pady=(0, 8), sticky="ew")

            ctk.CTkButton(
                actions,
                text="📖 Hướng dẫn Agent",
                height=32,
                corner_radius=8,
                fg_color=C_BTN,
                hover_color=C_BTN_HOVER,
                text_color=("gray10", "white"),
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self._open_agent_guide,
            ).grid(row=4, column=1, padx=(4, 8), pady=(0, 8), sticky="ew")

            # 5. MJPEG Smooth Stream FPS Selector (Use mode)
            fps_card = ctk.CTkFrame(scroll, corner_radius=12, fg_color=C_CARD)
            fps_card.grid(row=4, column=0, padx=2, pady=(0, 8), sticky="ew")
            fps_card.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                fps_card,
                text="LUỒNG VIDEO MJPEG (KEEP-ALIVE)",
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
                command=self._on_fps_seg,  # type: ignore[attr-defined]
            )
            cur_fps = self.config_data.use_target_fps  # type: ignore[attr-defined]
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

    def _build_mesh_stage_overlay(self) -> None:
        if hasattr(self, "mesh_stage") and self.mesh_stage is not None:
            return
        self.mesh_stage = ctk.CTkFrame(
            self,
            corner_radius=12,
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
            font=ctk.CTkFont(size=11), command=lambda: self._set_mesh_wall(False),  # type: ignore[attr-defined]
        ).pack(side="left", padx=2)

        self.mesh_wall_scroll = ctk.CTkScrollableFrame(self.mesh_stage, corner_radius=12, fg_color="#05070c")
        self.mesh_wall_scroll.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="nsew")
        self.mesh_wall_scroll.grid_columnconfigure(0, weight=1)
        self.mesh_wall_scroll.grid_columnconfigure(1, weight=1)

    def _build_mesh_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_mesh, corner_radius=8, fg_color="transparent")  # type: ignore[attr-defined]
        scroll.pack(fill="both", expand=True, padx=0, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        top.grid(row=0, column=0, padx=2, pady=(2, 8), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        top.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
            top, text="🕸 Mở tường nhiều máy", height=32, corner_radius=8,
            fg_color="#7c3aed", hover_color="#6d28d9", font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_toggle_mesh_wall,  # type: ignore[attr-defined]
        ).grid(row=0, column=0, padx=(8, 4), pady=8, sticky="ew")

        ctk.CTkButton(
            top, text="🔄 Quét mạng ngay", height=32, corner_radius=8,
            fg_color="#0284c7", hover_color="#0369a1", font=ctk.CTkFont(size=11, weight="bold"),
            command=self._refresh_fleet_async,
        ).grid(row=0, column=1, padx=(4, 8), pady=8, sticky="ew")

        self.fleet_list_frame = ctk.CTkFrame(scroll, corner_radius=10, fg_color="transparent")
        self.fleet_list_frame.grid(row=1, column=0, padx=2, pady=(0, 8), sticky="ew")
        self.fleet_list_frame.grid_columnconfigure(0, weight=1)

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

    def _schedule_mesh_poll(self) -> None:
        if not self._mesh_wall_open:  # type: ignore[attr-defined]
            return
        self._refresh_fleet_async(with_thumbs=True)
        self.after(2600, self._schedule_mesh_poll)  # type: ignore[attr-defined]

    def _refresh_fleet_async(self, with_thumbs: bool = False) -> None:
        if self._mesh_probe_busy:  # type: ignore[attr-defined]
            return
        self._mesh_probe_busy = True  # type: ignore[attr-defined]

        def worker() -> None:
            try:
                nodes = load_fleet()
                results = probe_fleet_parallel(nodes, timeout=2.0)
                thumbs: dict[str, Image.Image] = {}
                if with_thumbs or self._mesh_wall_open:  # type: ignore[attr-defined]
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
                self.after(0, lambda: self._render_fleet_views(nodes, results, thumbs))  # type: ignore[attr-defined]
            finally:
                self._mesh_probe_busy = False  # type: ignore[attr-defined]

        threading.Thread(target=worker, name="fleet-probe", daemon=True).start()

    def _render_fleet_views(self, nodes: list[FleetNode], results: list[dict], thumbs: dict[str, Image.Image]) -> None:
        self._fleet_nodes = nodes  # type: ignore[attr-defined]
        self._mesh_results = results  # type: ignore[attr-defined]
        online_cnt = sum(1 for r in results if r["online"])
        if hasattr(self, "mesh_title_lbl"):
            self.mesh_title_lbl.configure(text=f"🕸 Mạng lưới điện thoại ({online_cnt}/{len(results)} online)")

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

        if self._mesh_wall_open and hasattr(self, "mesh_wall_scroll"):  # type: ignore[attr-defined]
            for w in self.mesh_wall_scroll.winfo_children():
                w.destroy()
            self._mesh_thumb_refs.clear()  # type: ignore[attr-defined]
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
                    self._mesh_thumb_refs[node.id] = ctk_im  # type: ignore[attr-defined]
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
        if self.active_role != "bridge":  # type: ignore[attr-defined]
            return False
        u = node.normalized_url().lower()
        local_port = f":{self.config_data.ai_port}"  # type: ignore[attr-defined]
        if local_port not in u:
            return False
        if "127.0.0.1" in u or "localhost" in u:
            return True
        return bool(self._local_ts_ip and self._local_ts_ip.lower() in u)  # type: ignore[attr-defined]

    def _on_focus_fleet_node(self, node: FleetNode) -> None:
        if self.active_role == "use" and isinstance(self.engine, RemoteClientEngine):  # type: ignore[attr-defined]
            self.engine.switch_target_node(node.bridge_url, node.ssh_tunnel_host, node.tunnel_local_port, node.name)
            self.title(f"Apple Remote · Use · {node.name}")  # type: ignore[attr-defined]
            self._set_mesh_wall(False)  # type: ignore[attr-defined]
            self._show_toast(f"Đã chuyển sang điều khiển {node.name}!", 2200)  # type: ignore[attr-defined]
            return
        if self._is_local_bridge_node(node):
            self._set_mesh_wall(False)  # type: ignore[attr-defined]
            return
        cmd = [sys.executable, "-X", "utf8", str(self._app_dir / "main.py"), "--mode", "use", "--node", node.id]  # type: ignore[attr-defined]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            subprocess.Popen(cmd, cwd=str(self._app_dir), creationflags=flags)  # type: ignore[attr-defined]
            self._show_toast(f"Đang mở cửa sổ điều khiển {node.name}!", 2800)  # type: ignore[attr-defined]
        except Exception as exc:
            self._show_toast(f"Lỗi mở cửa sổ Use: {exc}", 3200)  # type: ignore[attr-defined]

    def _fleet_node_post(self, node: FleetNode, path: str, body: dict, label: str) -> None:
        self._show_toast(f"{node.name}: đang gửi {label}...")  # type: ignore[attr-defined]

        def run() -> None:
            ok, res = http_json_node("POST", f"{node.normalized_url()}{path}", body=body, timeout=28.0)
            msg = res.get("message") or res.get("error") or ("OK" if ok else "FAIL")
            self.after(0, lambda: self._show_toast(f"{node.name} · {label}: {msg}", 2600))  # type: ignore[attr-defined]

        threading.Thread(target=run, daemon=True).start()

    def _fleet_broadcast(self, path: str, body: dict, label: str) -> None:
        nodes = [n for n in load_fleet() if n.enabled]
        self._show_toast(f"Đang gửi '{label}' tới {len(nodes)} máy...")  # type: ignore[attr-defined]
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
            self._show_toast("Cần nhập đủ Mã ID và URL Bridge!", 2800)  # type: ignore[attr-defined]
            return
        if not url.startswith(("http://", "https://")):
            url = "http://" + url
        upsert_node(FleetNode(id=nid, name=name, bridge_url=url, profile=prof, tags=[prof]))
        self.ent_node_id.delete(0, tk.END)
        self.ent_node_name.delete(0, tk.END)
        self.ent_node_url.delete(0, tk.END)
        self._show_toast(f"Đã thêm '{name}' vào mạng lưới!", 2400)  # type: ignore[attr-defined]
        self._refresh_fleet_async()

    def _on_remove_fleet_node(self, node_id: str) -> None:
        remove_node(node_id)
        self._show_toast(f"Đã xóa node '{node_id}'.", 2200)  # type: ignore[attr-defined]
        self._refresh_fleet_async()

    def _on_push_media_dialog(self, usb_push: bool = False) -> None:
        selected = filedialog.askopenfilenames(
            title="Chọn ảnh / video đẩy vào iPhone / iPad",
            filetypes=[("Ảnh & Video", "*.jpg *.jpeg *.png *.webp *.heic *.mp4 *.mov *.m4v *.gif"), ("Tất cả file", "*.*")],
        )
        if not selected:
            return
        paths = [Path(p) for p in selected]
        self._show_toast(f"Đang đẩy {len(paths)} file vào Media Inbox...", 2600)  # type: ignore[attr-defined]

        def run() -> None:
            ok, res = self.engine.upload_media_files(paths, clear=False, usb_push=usb_push)  # type: ignore[attr-defined]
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
                    txt = f"Đã đẩy {len(res.get('uploaded') or [])} file! Chạm Shortcut 'Sync Media'."
                self.after(0, lambda: self._show_toast(txt, 4000))  # type: ignore[attr-defined]
                if murl and hasattr(self, "media_info_lbl"):
                    self.after(0, lambda: self.media_info_lbl.configure(text=f"Sẵn sàng ({m.get('pending_count', len(paths))} file mới):\n{murl}"))  # type: ignore[attr-defined]
            else:
                err = res.get("error", "Upload lỗi")
                self.after(0, lambda: self._show_toast(f"Đẩy media thất bại: {err}", 3500))  # type: ignore[attr-defined]

        threading.Thread(target=run, daemon=True).start()

    def _on_push_media_to_node(self, node: FleetNode) -> None:
        selected = filedialog.askopenfilenames(
            title=f"Chọn ảnh / video đẩy tới {node.name}",
            filetypes=[("Ảnh & Video", "*.jpg *.jpeg *.png *.webp *.heic *.mp4 *.mov *.m4v *.gif"), ("Tất cả file", "*.*")],
        )
        if not selected:
            return
        paths = [Path(p) for p in selected]
        self._show_toast(f"Đang đẩy {len(paths)} file tới {node.name}...", 2600)  # type: ignore[attr-defined]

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
            self.after(0, lambda: self._show_toast(msg, 3800))  # type: ignore[attr-defined]

        threading.Thread(target=run, daemon=True).start()

    def _build_settings_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_settings, corner_radius=8, fg_color="transparent")  # type: ignore[attr-defined]
        scroll.pack(fill="both", expand=True, padx=0, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        s0 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s0.grid(row=0, column=0, padx=2, pady=(0, 8), sticky="ew")
        s0.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s0, text="🌐  Chế độ máy (Bridge / Use)", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )
        ctk.CTkLabel(s0, text="Chế độ khởi động:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=4, sticky="w")
        self.var_role = ctk.StringVar(value=ROLE_TO_LABEL.get(self.config_data.app_role, "Tự động (Auto)"))  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(s0, values=list(ROLE_LABELS.keys()), variable=self.var_role, width=180).grid(
            row=1, column=1, padx=10, pady=4, sticky="e"
        )

        ctk.CTkLabel(s0, text="URL Bridge (Tailscale):", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=4, sticky="w")
        self.entry_bridge_url = ctk.CTkEntry(s0, width=180)
        self.entry_bridge_url.insert(0, self.config_data.remote_bridge_url)  # type: ignore[attr-defined]
        self.entry_bridge_url.grid(row=2, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkLabel(s0, text="SSH Tunnel host (Use):", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=4, sticky="w")
        self.entry_ssh_host = ctk.CTkEntry(s0, width=180)
        self.entry_ssh_host.insert(0, self.config_data.ssh_tunnel_host)  # type: ignore[attr-defined]
        self.entry_ssh_host.grid(row=3, column=1, padx=10, pady=4, sticky="e")

        self.var_ts_api = ctk.BooleanVar(value=self.config_data.allow_tailscale_api)  # type: ignore[attr-defined]
        ctk.CTkSwitch(s0, text="Mở API cổng 18765 trên IP Tailscale", variable=self.var_ts_api, font=ctk.CTkFont(size=11)).grid(
            row=4, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="w"
        )

        s1 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s1.grid(row=1, column=0, padx=2, pady=(0, 8), sticky="ew")
        s1.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s1, text="📱  Thiết bị & Cảm ứng", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )

        saved_labels = [f"{d['name']} ({d['mac']})" for d in self.config_data.saved_devices]  # type: ignore[attr-defined]
        cur_label = f"{self.config_data.ipad_name} ({self.config_data.ipad_bt_address})"  # type: ignore[attr-defined]
        if cur_label not in saved_labels:
            saved_labels.insert(0, cur_label)
        for d in self.config_data.saved_devices:  # type: ignore[attr-defined]
            self._scanned_devices[f"{d['name']} ({d['mac']})"] = (d["name"], d["mac"])  # type: ignore[attr-defined]

        self.var_found_dev = ctk.StringVar(value=cur_label)
        self.menu_found_dev = ctk.CTkOptionMenu(
            s1, values=saved_labels, variable=self.var_found_dev, command=self._on_pick_scanned_device  # type: ignore[attr-defined]
        )
        self.menu_found_dev.grid(row=1, column=0, columnspan=2, padx=10, pady=4, sticky="ew")

        ctk.CTkLabel(s1, text="MAC Bluetooth:", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=4, sticky="w")
        self.entry_mac = ctk.CTkEntry(s1, width=180)
        self.entry_mac.insert(0, self.config_data.ipad_bt_address)  # type: ignore[attr-defined]
        self.entry_mac.grid(row=2, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkLabel(s1, text="Kiểu thiết bị:", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=4, sticky="w")
        self.var_profile = ctk.StringVar(value=PROFILE_TO_LABEL.get(self.config_data.device_profile, "Tự động"))  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(s1, values=list(PROFILE_LABELS.keys()), variable=self.var_profile, width=180).grid(
            row=3, column=1, padx=10, pady=4, sticky="e"
        )

        ctk.CTkLabel(s1, text="Chế độ chuột/chạm:", font=ctk.CTkFont(size=11)).grid(row=4, column=0, padx=10, pady=4, sticky="w")
        self.var_input_mode = ctk.StringVar(value=INPUT_MODE_TO_LABEL.get(self.config_data.input_mode, "Tự động (khuyên dùng)"))  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(s1, values=list(INPUT_MODE_LABELS.keys()), variable=self.var_input_mode, width=180).grid(
            row=4, column=1, padx=10, pady=4, sticky="e"
        )

        bt_btns = ctk.CTkFrame(s1, fg_color="transparent")
        bt_btns.grid(row=5, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="ew")
        bt_btns.grid_columnconfigure(0, weight=1)
        bt_btns.grid_columnconfigure(1, weight=1)
        bt_state = "normal" if self.active_role == "bridge" else "disabled"  # type: ignore[attr-defined]
        self.btn_scan = ctk.CTkButton(bt_btns, text="🔍 Quét Bluetooth", height=30, state=bt_state, command=self._on_scan_bt)  # type: ignore[attr-defined]
        self.btn_scan.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        ctk.CTkButton(
            bt_btns, text="♻️ Ghép lại", height=30, fg_color="#dc2626", hover_color="#b91c1c", state=bt_state,
            command=lambda: self.engine.pair_ipad(force_unpair=True),  # type: ignore[attr-defined]
        ).grid(row=0, column=1, padx=(4, 0), sticky="ew")

        s2 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s2.grid(row=2, column=0, padx=2, pady=(0, 8), sticky="ew")
        s2.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s2, text="📺  AirPlay & Màn hình", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )
        ctk.CTkLabel(s2, text="Tên AirPlay:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=4, sticky="w")
        self.entry_airplay = ctk.CTkEntry(s2, width=180)
        self.entry_airplay.insert(0, self.config_data.airplay_name)  # type: ignore[attr-defined]
        self.entry_airplay.grid(row=1, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkLabel(s2, text="Decoder video:", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=10, pady=4, sticky="w")
        self.var_decoder = ctk.StringVar(value=DECODER_TO_LABEL.get(self.config_data.airplay_decoder, "Tự động (GPU D3D11 + tự fallback)"))  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(s2, values=list(DECODER_LABELS.keys()), variable=self.var_decoder, width=180).grid(
            row=2, column=1, padx=10, pady=4, sticky="e"
        )

        ctk.CTkLabel(s2, text="FPS / Xoay ngang:", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=10, pady=4, sticky="w")
        fr_fps = ctk.CTkFrame(s2, fg_color="transparent")
        fr_fps.grid(row=3, column=1, padx=10, pady=4, sticky="e")
        self.var_fps = ctk.StringVar(value=f"{self.config_data.fps} FPS")  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(fr_fps, values=["60 FPS", "30 FPS"], variable=self.var_fps, width=86).pack(side="left", padx=(0, 6))
        self.var_rot = ctk.StringVar(value=f"{self.config_data.landscape_rot}°")  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(fr_fps, values=ROT_OPTIONS, variable=self.var_rot, width=86).pack(side="left")

        ctk.CTkLabel(s2, text="Hẹn giờ về Sạc:", font=ctk.CTkFont(size=11)).grid(row=4, column=0, padx=10, pady=4, sticky="w")
        self.var_idle = ctk.StringVar(value=IDLE_VALUE_TO_LABEL.get(self.config_data.idle_charge_minutes, "Không tự tắt"))  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(s2, values=list(IDLE_OPTIONS.keys()), variable=self.var_idle, width=180).grid(
            row=4, column=1, padx=10, pady=4, sticky="e"
        )

        self.var_embed = ctk.BooleanVar(value=self.config_data.embed_screen)  # type: ignore[attr-defined]
        ctk.CTkSwitch(s2, text="Gộp màn hình AirPlay vào trong app (Bridge)", variable=self.var_embed, font=ctk.CTkFont(size=11)).grid(
            row=5, column=0, columnspan=2, padx=10, pady=3, sticky="w"
        )
        self.var_autoconnect = ctk.BooleanVar(value=self.config_data.auto_connect_on_launch)  # type: ignore[attr-defined]
        ctk.CTkSwitch(s2, text="Tự bật Remote khi mở app (Bridge)", variable=self.var_autoconnect, font=ctk.CTkFont(size=11)).grid(
            row=6, column=0, columnspan=2, padx=10, pady=3, sticky="w"
        )
        self.var_automirror = ctk.BooleanVar(value=self.config_data.auto_mirror_on_connect)  # type: ignore[attr-defined]
        ctk.CTkSwitch(s2, text="Tự bấm 'Phản chiếu màn hình' khi kết nối", variable=self.var_automirror, font=ctk.CTkFont(size=11)).grid(
            row=7, column=0, columnspan=2, padx=10, pady=3, sticky="w"
        )
        self.var_audio_off = ctk.BooleanVar(value=self.config_data.audio_off)  # type: ignore[attr-defined]
        ctk.CTkSwitch(s2, text="Tắt tiếng trên PC (giữ loa trên thiết bị)", variable=self.var_audio_off, font=ctk.CTkFont(size=11)).grid(
            row=8, column=0, columnspan=2, padx=10, pady=(3, 10), sticky="w"
        )

        s3 = ctk.CTkFrame(scroll, corner_radius=10, fg_color=C_CARD)
        s3.grid(row=3, column=0, padx=2, pady=(0, 8), sticky="ew")
        s3.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(s3, text="🎨  Giao diện & Icon Desktop", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky="w"
        )
        ctk.CTkLabel(s3, text="Màu nền app:", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=10, pady=4, sticky="w")
        self.var_theme = ctk.StringVar(value="Tối (Dark)" if self.config_data.theme == "dark" else "Sáng (Light)")  # type: ignore[attr-defined]
        ctk.CTkOptionMenu(
            s3, values=["Tối (Dark)", "Sáng (Light)"], variable=self.var_theme, width=180, command=self._on_theme_change  # type: ignore[attr-defined]
        ).grid(row=1, column=1, padx=10, pady=4, sticky="e")

        ctk.CTkButton(
            s3,
            text="🖥  Cập nhật icon 'Apple Remote' ngoài Desktop",
            height=32,
            fg_color=C_BTN,
            hover_color=C_BTN_HOVER,
            text_color=("gray10", "white"),
            command=self._on_create_shortcut,  # type: ignore[attr-defined]
        ).grid(row=2, column=0, columnspan=2, padx=10, pady=(4, 10), sticky="ew")

        self.btn_save = ctk.CTkButton(
            scroll,
            text="💾  Lưu & Áp dụng cài đặt",
            height=38,
            corner_radius=10,
            fg_color="#16a34a",
            hover_color="#15803d",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._on_save_settings,  # type: ignore[attr-defined]
        )
        self.btn_save.grid(row=4, column=0, padx=2, pady=(2, 4), sticky="ew")

        self.save_msg = ctk.CTkLabel(
            scroll, text="", font=ctk.CTkFont(size=11, weight="bold"), text_color="#22c55e", wraplength=330
        )
        self.save_msg.grid(row=5, column=0, padx=4, pady=(0, 6), sticky="w")

    def _build_help_tab(self) -> None:
        tab = self.tab_help  # type: ignore[attr-defined]
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        guide = ctk.CTkFrame(tab, corner_radius=10, fg_color=C_CARD)
        guide.grid(row=0, column=0, padx=2, pady=(2, 8), sticky="ew")
        guide_path = self._base_dir / "docs" / "AGENT_GUIDE.md"  # type: ignore[attr-defined]
        guide_text = (
            "HƯỚNG DẪN NHANH & TÀI LIỆU CHO AI AGENT:\n"
            f"• File chuẩn cho Agent đọc: {guide_path}\n"
            "• Bridge: Gắn gần iPhone/iPad (BLE HID + AirPlay + OCR RAM ~30ms).\n"
            "• Use: Điều khiển từ xa qua luồng MJPEG Keep-Alive mượt 12–24 FPS."
        )
        ctk.CTkLabel(guide, text=guide_text, font=ctk.CTkFont(size=11), justify="left", wraplength=335).pack(
            padx=10, pady=(8, 4), anchor="w"
        )
        ctk.CTkButton(
            guide,
            text="📖 Mở file docs/AGENT_GUIDE.md",
            height=28,
            corner_radius=7,
            fg_color="#0284c7",
            hover_color="#0369a1",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._open_agent_guide,
        ).pack(fill="x", padx=10, pady=(0, 8))

        self.log_box = ctk.CTkTextbox(
            tab, font=ctk.CTkFont(family="Consolas", size=11), corner_radius=10, fg_color=C_STAT, state="disabled"
        )
        self.log_box.grid(row=1, column=0, padx=2, pady=(0, 4), sticky="nsew")
