"""Shared Apple-Glass color palette and option label maps for Apple Remote UI."""

from __future__ import annotations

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
    ("4 FPS", 4.0),
    ("12 FPS", 12.0),
    ("24 FPS", 24.0),
    ("Pause", 0.0),
]


def format_mmss(sec: int) -> str:
    m, s = divmod(max(0, sec), 60)
    return f"{m:02d}:{s:02d}"
