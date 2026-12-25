from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_VERSION = "6.2.0"
DEFAULT_GITHUB_REPO = "blu3windy/apple-remote-studio"


def get_bundle_app_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = Path(getattr(sys, "_MEIPASS")) / "app"
        if p.exists():
            return p
    return Path(__file__).resolve().parent


def get_user_data_dir() -> Path:
    env_dir = (os.environ.get("APPLE_REMOTE_DATA_DIR") or "").strip()
    if env_dir:
        d = Path(env_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            d = Path.home() / "Library" / "Application Support" / "AppleRemoteStudio"
        elif sys.platform == "win32":
            d = Path(os.environ.get("APPDATA") or Path.home()) / "AppleRemoteStudio"
        else:
            d = Path.home() / ".config" / "apple-remote-studio"
        d.mkdir(parents=True, exist_ok=True)
        return d
    return Path(__file__).resolve().parent


APP_DIR = get_bundle_app_dir()
DATA_DIR = get_user_data_dir()
BASE_DIR = APP_DIR.parent
CONFIG_PATH = DATA_DIR / "config.json"
DEFAULT_UXPLAY_EXE = (
    "/opt/homebrew/bin/uxplay" if sys.platform == "darwin"
    else str(BASE_DIR / "UxPlayDesktop" / "uxplay.exe")
)

# Separate calibrated device profiles & coordinate tables (never mix iPad 810x1080, iPhone FaceID 500x1080, and iPhone SE 608x1080)
VALID_DEVICE_PROFILES = ("ipad", "iphone", "iphone_se")

DEVICE_PROFILES: dict[str, dict] = {
    "ipad": {
        "label": "iPad",
        "screen_size": "810x1080",
        "default_input_mode": "touch",
        "default_abs_scale": 1.0,
        "keyboard_layout": "ipad",
        "auto_mirror_safe": True,
        "neutral_tap": (0.25, 0.50),
        "cc_swipe": (0.92, 0.008, 0.92, 0.30, 260),
        "mirror_btn": (0.74, 0.24),
        "mirror_row1": (0.73, 0.20),
        "mirror_row2": (0.73, 0.255),
        "dismiss_tap": (0.25, 0.50),
        "home_swipe": (0.50, 0.992, 0.50, 0.56, 240),
    },
    "iphone": {
        "label": "iPhone (FaceID)",
        "screen_size": "500x1080",
        "default_input_mode": "abs_mouse",
        "default_abs_scale": 0.93,
        "keyboard_layout": "iphone_notch",
        # iOS 26 iPhone blocks mouse edge-swipes for Control Center unless Button 3 (Middle-Click)
        # is bound to Control Center in AssistiveTouch -> Devices -> PC.
        "auto_mirror_safe": False,
        "cc_button_mask": 4,       # Report ID 3 Button 3 (Middle-Click -> Control Center)
        "home_button_mask": 2,     # Report ID 3 Button 2 (Right-Click -> Home)
        "mirror_btn": (0.395, 0.387),  # Measured from live iOS 26 Control Center --grid
        "mirror_row1": (0.50, 0.38),
        "mirror_row2": (0.50, 0.45),
        "dismiss_tap": (0.50, 0.85),   # Measured empty bottom area to dismiss iOS 26 CC
        "home_swipe": (0.50, 0.985, 0.50, 0.45, 260),
    },
    "iphone_se": {
        "label": "iPhone SE (16:9)",
        "screen_size": "608x1080",
        "default_input_mode": "abs_mouse",
        # 16:9 Home-button iPhone (iPhone SE 2/3, iOS 26) has ZERO 7% AssistiveTouch touch inset:
        # visual cursor == actual touch 1:1 (abs_scale=1.0) and full edges (0.94..0.98) are reachable.
        "default_abs_scale": 1.0,
        "keyboard_layout": "iphone_se",
        "auto_mirror_safe": False,
        "cc_button_mask": 4,
        "home_button_mask": 2,
        "mirror_btn": (0.40, 0.39),    # Measured live on iPhone SE 2 (608x1080) Control Center
        # Row 2 (0.495) first avoids accidentally triggering LG TV (row 1, 0.42) PIN modal on office LAN;
        # when no TV is present, 0.495 is harmless empty space and fallback row 2 (0.42) hits PC AirPlay.
        "mirror_row1": (0.50, 0.495),
        "mirror_row2": (0.50, 0.42),
        "dismiss_tap": (0.50, 0.85),
        "home_swipe": (0.50, 0.985, 0.50, 0.45, 260),
    },
}

DEFAULT_SAVED_DEVICES = [
    {
        "name": "iPad",
        "mac": "",
        "profile": "ipad",
        "input_mode": "touch",
        "abs_scale": 1.0,
        "screen_size": "810x1080",
    },
    {
        "name": "iPhone (FaceID)",
        "mac": "",
        "profile": "iphone",
        "input_mode": "abs_mouse",
        "abs_scale": 0.93,
        "screen_size": "500x1080",
    },
    {
        "name": "iPhone SE (16:9)",
        "mac": "",
        "profile": "iphone_se",
        "input_mode": "abs_mouse",
        "abs_scale": 1.0,
        "screen_size": "608x1080",
    },
]


def infer_profile_and_scale(
    model: str = "",
    video_size: str = "",
    ios_major: int | None = None,
) -> dict:
    """Infer optimal device profile, input_mode, abs_scale, and screen_size from AirPlay model/geometry.

    Tested hardware rules:
      - iPad* / 810x1080          -> profile='ipad',      input_mode='touch',     abs_scale=1.0
      - iPhone12,8 / 14,6 / 608x  -> profile='iphone_se', input_mode='abs_mouse', abs_scale=1.0
      - iPhone11,* (XR/XS/XS Max) -> profile='iphone',    input_mode='abs_mouse', abs_scale=1.0 (max iOS 18)
      - FaceID iPhone on iOS < 26 -> profile='iphone',    input_mode='abs_mouse', abs_scale=1.0
      - FaceID iPhone on iOS 26+  -> profile='iphone',    input_mode='abs_mouse', abs_scale=0.93
    """
    mdl = (model or "").strip()
    mdl_l = mdl.lower()
    vsz = (video_size or "").strip().lower().replace(" ", "")

    if "ipad" in mdl_l or vsz.startswith(("810x", "1080x810", "768x", "820x", "834x")):
        return {
            "profile": "ipad",
            "input_mode": "touch",
            "abs_scale": 1.0,
            "screen_size": "810x1080",
            "reason": f"iPad detected (model={mdl or '?'}, video={vsz or '?'})",
        }

    # 16:9 Home-button iPhones: iPhone SE 2 (iPhone12,8), SE 3 (iPhone14,6), iPhone 8 (iPhone10,1/10,4)
    if (
        mdl_l in ("iphone12,8", "iphone14,6", "iphone10,1", "iphone10,4", "iphone10,2", "iphone10,5")
        or vsz.startswith(("608x", "1080x608", "607x", "606x"))
    ):
        return {
            "profile": "iphone_se",
            "input_mode": "abs_mouse",
            "abs_scale": 1.0,
            "screen_size": "608x1080",
            "reason": f"16:9 Home-button iPhone (model={mdl or '?'}, video={vsz or '?'})",
        }

    # FaceID Notch / Dynamic Island iPhones (500x1080 / 498x1080 / 19.5:9)
    # A12 generation (iPhone11,2 XS / 11,4 & 11,6 XS Max / 11,8 XR) caps at iOS 18 -> exact 1:1 abs_scale=1.0
    if mdl_l.startswith("iphone11,") or (ios_major is not None and ios_major < 26):
        scale = 1.0
        reason = f"FaceID iPhone iOS<=18 (model={mdl or '?'}, ios={ios_major or '18'}) -> abs_scale=1.0"
    else:
        scale = 0.93
        reason = f"FaceID iPhone iOS 26+ default (model={mdl or '?'}, video={vsz or '?'}) -> abs_scale=0.93"

    return {
        "profile": "iphone",
        "input_mode": "abs_mouse",
        "abs_scale": scale,
        "screen_size": "500x1080",
        "reason": reason,
    }


def normalize_app_role(role: str | None) -> str:
    """Normalize app_role to canonical 'auto' | 'bridge' | 'use' (maps legacy 'client' -> 'use')."""
    val = (role or "auto").strip().lower()
    if val in ("client", "viewer", "remote"):
        return "use"
    if val in ("auto", "bridge", "use"):
        return val
    return "auto"


@dataclass
class AppConfig:
    airplay_name: str = "AppleRemote"
    ipad_bt_address: str = ""
    ipad_ble_address: str = ""
    ipad_usb_serial: str = ""
    ipad_name: str = "My iPhone"
    auto_usb_hotswap: bool = True
    macos_control_mode: str = "mirroring"  # "mirroring" | "esp32_hid" | "remote_client"
    esp32_serial_port: str = "auto"        # "auto" or "/dev/cu.usbmodem..." / "COMx"
    humanize_input: bool = True            # Anti-bot micro-jitter + natural glide curves
    github_repo: str = DEFAULT_GITHUB_REPO
    device_profile: str = "iphone"  # "auto" | "ipad" | "iphone" | "iphone_se"
    input_mode: str = "abs_mouse"  # "auto" | "touch" | "abs_mouse" | "iphone_mouse"
    mouse_range_x: float = 414.0
    mouse_range_y: float = 896.0
    mouse_step: int = 10
    mouse_step_delay_ms: int = 6
    abs_scale_x: float = 0.93         # iOS 26 AssistiveTouch Perform Touch Gestures touch-vs-cursor scale X
    abs_scale_y: float = 0.93         # iOS 26 AssistiveTouch Perform Touch Gestures touch-vs-cursor scale Y
    iphone_home_mapped: bool = False  # True once AssistiveTouch Button 2 is bound to Home on this PC
    iphone_cc_mapped: bool = False    # True once AssistiveTouch Button 3 is bound to Control Center on this PC
    enable_hid_keyboard: bool = False # Strictly opt-in Report ID 5 Keyboard (requires BLE re-pair when flipped)
    landscape_rot: int = 90
    auto_resize_window: bool = True
    embed_screen: bool = True
    compact_dock: bool = True
    window_maximized: bool = False
    window_geometry: str = ""
    low_latency_gpu: bool = True
    airplay_decoder: str = "auto"  # "auto" | "d3d11" | "avdec"
    airplay_reset_sec: int = 12
    fps: int = 60
    audio_off: bool = False
    idle_charge_minutes: int = 0
    auto_connect_on_launch: bool = True
    auto_mirror_on_connect: bool = True
    ai_control_enabled: bool = True
    ai_port: int = 18765
    allow_tailscale_api: bool = True
    app_role: str = "auto"  # "auto" | "bridge" | "use"
    remote_bridge_url: str = "http://127.0.0.1:18765"
    ssh_tunnel_host: str = ""
    tunnel_local_port: int = 18765
    use_target_fps: float = 12.0
    theme: str = "dark"
    uxplay_exe: str = DEFAULT_UXPLAY_EXE
    saved_devices: list[dict] = field(default_factory=lambda: [dict(d) for d in DEFAULT_SAVED_DEVICES])

    def find_saved_device(
        self,
        *,
        usb_serial: str = "",
        mac: str = "",
        ble_addr: str = "",
        name: str = "",
    ) -> dict | None:
        """Look up an exact saved device by USB serial, Classic MAC, BLE identity address, or name."""
        us = (usb_serial or "").strip().upper()
        mc = (mac or "").strip().lower()
        ba = (ble_addr or "").strip().lower()
        nm = (name or "").strip().lower()
        for d in (self.saved_devices or []):
            if us and str(d.get("usb_serial", "")).strip().upper() == us:
                return d
            if mc and str(d.get("mac", "")).strip().lower() == mc:
                return d
            if ba and str(d.get("ble_addr", "")).strip().lower() == ba:
                return d
            if nm and str(d.get("name", "")).strip().lower() == nm:
                return d
        return None

    def select_device(self, key_or_name: str) -> dict | None:
        """Switch active device by USB serial, BLE addr, MAC, name, or profile, applying its separate profile & input mode."""
        q = (key_or_name or "").strip().lower()
        if not q:
            return None
        pool = list(self.saved_devices or []) + [
            d for d in DEFAULT_SAVED_DEVICES if all(d["mac"].lower() != s.get("mac", "").lower() for s in (self.saved_devices or []))
        ]
        chosen = None
        # Pass 1: exact match on unique identifiers (USB serial, MAC, BLE addr, exact name)
        for d in pool:
            if q in (
                str(d.get("usb_serial", "")).strip().lower(),
                str(d.get("mac", "")).strip().lower(),
                str(d.get("ble_addr", "")).strip().lower(),
                str(d.get("name", "")).strip().lower(),
            ):
                chosen = dict(d)
                break
        # Pass 2: profile or name substring match
        if chosen is None:
            for d in pool:
                if q == str(d.get("profile", "")).lower() or q in str(d.get("name", "")).lower():
                    chosen = dict(d)
                    break
        if chosen is None:
            return None
        prof = str(chosen.get("profile", "ipad")).lower()
        if prof not in VALID_DEVICE_PROFILES:
            nm = str(chosen.get("name", "")).lower()
            if "se" in nm and "iphone" in nm:
                prof = "iphone_se"
            else:
                prof = "iphone" if "iphone" in nm else "ipad"
        inp = str(chosen.get("input_mode") or DEVICE_PROFILES[prof]["default_input_mode"]).lower()
        scale = float(chosen.get("abs_scale") or DEVICE_PROFILES[prof].get("default_abs_scale", 1.0))
        self.ipad_name = str(chosen.get("name") or DEVICE_PROFILES[prof]["label"])
        self.ipad_bt_address = str(chosen.get("mac") or self.ipad_bt_address)
        self.ipad_ble_address = str(chosen.get("ble_addr") or "").strip().lower()
        self.ipad_usb_serial = str(chosen.get("usb_serial") or "").strip().upper()
        self.device_profile = prof
        self.input_mode = inp
        self.abs_scale_x = max(0.75, min(1.25, scale))
        self.abs_scale_y = max(0.75, min(1.25, scale))
        chosen["profile"] = prof
        chosen["input_mode"] = inp
        chosen["abs_scale"] = self.abs_scale_x
        chosen["screen_size"] = DEVICE_PROFILES[prof]["screen_size"]
        chosen["ble_addr"] = self.ipad_ble_address
        chosen["usb_serial"] = self.ipad_usb_serial
        self.save()
        return chosen

    def upsert_device(
        self,
        *,
        name: str,
        mac: str = "",
        ble_addr: str = "",
        usb_serial: str = "",
        profile: str = "",
        input_mode: str = "",
        abs_scale: float | None = None,
        screen_size: str = "",
        model: str = "",
        ios_major: int | None = None,
        select: bool = True,
    ) -> dict:
        """Register or update a device in saved_devices without clobbering existing entries, and optionally select it."""
        inferred = infer_profile_and_scale(model=model, video_size=screen_size, ios_major=ios_major)
        prof = (profile or "").strip().lower()
        if prof not in VALID_DEVICE_PROFILES:
            prof = inferred["profile"]
        inp = (input_mode or "").strip().lower()
        if inp not in ("touch", "abs_mouse", "iphone_mouse"):
            inp = inferred["input_mode"] if prof == inferred["profile"] else DEVICE_PROFILES[prof]["default_input_mode"]
        if abs_scale is not None:
            scale = max(0.75, min(1.25, float(abs_scale)))
        else:
            scale = float(inferred["abs_scale"]) if prof == inferred["profile"] else float(DEVICE_PROFILES[prof].get("default_abs_scale", 1.0))
        scr = (screen_size or "").strip() or DEVICE_PROFILES[prof]["screen_size"]
        clean_mac = (mac or "").strip().lower()
        clean_ble = (ble_addr or "").strip().lower()
        clean_usb = (usb_serial or "").strip().upper()
        clean_name = (name or "").strip() or (f"{model}" if model else DEVICE_PROFILES[prof]["label"])

        if not isinstance(self.saved_devices, list):
            self.saved_devices = [dict(d) for d in DEFAULT_SAVED_DEVICES]

        entry = {
            "name": clean_name,
            "mac": clean_mac,
            "profile": prof,
            "input_mode": inp,
            "abs_scale": round(scale, 3),
            "screen_size": scr,
        }
        if clean_ble:
            entry["ble_addr"] = clean_ble
        if clean_usb:
            entry["usb_serial"] = clean_usb
        if model:
            entry["model"] = model

        matched_idx = None
        for idx, existing in enumerate(self.saved_devices):
            emac = str(existing.get("mac", "")).strip().lower()
            eble = str(existing.get("ble_addr", "")).strip().lower()
            eusb = str(existing.get("usb_serial", "")).strip().upper()
            ename = str(existing.get("name", "")).strip().lower()
            if (
                (clean_usb and eusb == clean_usb)
                or (clean_mac and emac == clean_mac)
                or (clean_ble and eble == clean_ble)
                or (not clean_mac and not clean_usb and not clean_ble and ename == clean_name.lower())
            ):
                matched_idx = idx
                break

        if matched_idx is not None:
            merged = dict(self.saved_devices[matched_idx])
            merged.update({k: v for k, v in entry.items() if v != ""})
            self.saved_devices[matched_idx] = merged
            entry = merged
        else:
            self.saved_devices.insert(0, entry)

        if select:
            self.ipad_name = str(entry["name"])
            if entry.get("mac"):
                self.ipad_bt_address = str(entry["mac"])
            self.ipad_ble_address = str(entry.get("ble_addr") or "").strip().lower()
            self.ipad_usb_serial = str(entry.get("usb_serial") or "").strip().upper()
            self.device_profile = str(entry["profile"])
            self.input_mode = str(entry["input_mode"])
            self.abs_scale_x = max(0.75, min(1.25, float(entry["abs_scale"])))
            self.abs_scale_y = max(0.75, min(1.25, float(entry["abs_scale"])))
        self.save()
        return dict(entry)

    @classmethod
    def load(cls) -> "AppConfig":
        if not CONFIG_PATH.exists():
            cfg = cls()
            cfg.save()
            return cfg
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
            cfg = cls(**valid)
            if cfg.landscape_rot not in (0, 90, 180, 270):
                cfg.landscape_rot = 90
            if cfg.fps not in (30, 60):
                cfg.fps = 60
            if cfg.theme not in ("dark", "light"):
                cfg.theme = "dark"
            if cfg.device_profile not in ("auto", "iphone", "iphone_se", "ipad"):
                cfg.device_profile = "auto"
            if cfg.input_mode not in ("auto", "touch", "abs_mouse", "iphone_mouse"):
                cfg.input_mode = "auto"
            if cfg.airplay_decoder not in ("auto", "d3d11", "avdec"):
                cfg.airplay_decoder = "auto"
            cfg.app_role = normalize_app_role(cfg.app_role)
            cfg.airplay_reset_sec = max(8, min(30, int(cfg.airplay_reset_sec or 12)))
            cfg.tunnel_local_port = max(1024, min(65535, int(cfg.tunnel_local_port or 18765)))
            cfg.use_target_fps = max(0.0, min(30.0, float(cfg.use_target_fps if cfg.use_target_fps is not None else 12.0)))
            cfg.mouse_range_x = max(80.0, min(5000.0, float(cfg.mouse_range_x or 414.0)))
            cfg.mouse_range_y = max(80.0, min(5000.0, float(cfg.mouse_range_y or 896.0)))
            cfg.mouse_step = max(2, min(60, int(cfg.mouse_step or 10)))
            cfg.mouse_step_delay_ms = max(2, min(30, int(cfg.mouse_step_delay_ms or 6)))
            cfg.abs_scale_x = max(0.75, min(1.25, float(cfg.abs_scale_x or 0.93)))
            cfg.abs_scale_y = max(0.75, min(1.25, float(cfg.abs_scale_y or 0.93)))
            if not isinstance(cfg.saved_devices, list) or not cfg.saved_devices:
                cfg.saved_devices = [dict(d) for d in DEFAULT_SAVED_DEVICES]
            else:
                # Ensure every saved device carries its input_mode and screen_size
                for d in cfg.saved_devices:
                    prof = str(d.get("profile", "ipad")).lower()
                    if prof not in VALID_DEVICE_PROFILES:
                        nm = str(d.get("name", "")).lower()
                        prof = "iphone_se" if ("se" in nm and "iphone" in nm) else ("iphone" if "iphone" in nm else "ipad")
                        d["profile"] = prof
                    d.setdefault("input_mode", DEVICE_PROFILES[prof]["default_input_mode"])
                    d.setdefault("abs_scale", DEVICE_PROFILES[prof].get("default_abs_scale", 1.0))
                    d.setdefault("screen_size", DEVICE_PROFILES[prof]["screen_size"])
            if not cfg.uxplay_exe or not Path(cfg.uxplay_exe).exists():
                cfg.uxplay_exe = DEFAULT_UXPLAY_EXE
            return cfg
        except Exception:
            cfg = cls()
            cfg.save()
            return cfg

    def save(self) -> None:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def parse_bt_mac(addr: str) -> int | None:
    cleaned = addr.strip().replace(":", "").replace("-", "").replace(" ", "")
    if len(cleaned) != 12:
        return None
    try:
        return int(cleaned, 16)
    except ValueError:
        return None


def format_bt_mac(addr_int: int) -> str:
    h = f"{addr_int:012x}"
    return ":".join(h[i : i + 2] for i in range(0, 12, 2))
