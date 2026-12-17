"""Pre-Post Staging Pack, Channel Rule Linter & Per-Account Health Registry (Apple Remote v4).

Moves 90% of editing and compliance verification to the PC BEFORE touching the phone:
  - Edit video, cover, caption line 1, hashtags, AI label, audio, and target account cleanly in JSON/CLI.
  - Enforces hard channel rules (Caption 2.0 <= 42 chars, 3 dot lines, forbidden medical/promo words,
    forbidden broad hashtags, US golden posting hours in VN UTC+7).
  - Tracks per-account verified IG settings (Creator, Upload at highest quality, India/Iran 25+,
    Save Story to Archive, iOS permissions) so nothing is forgotten when managing multiple accounts.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from config import APP_DIR, DATA_DIR
from video_preflight import VIDEO_EXTENSIONS, check_ios_reel_safety, ensure_ios_safe_video, probe_video

ACCOUNT_REGISTRY_PATH = DATA_DIR / "account_registry.json"
CHANNEL_PROFILES_PATH = DATA_DIR / "channel_profiles.json"
DEVICE_SETUP_PATH = DATA_DIR / "device_setup.json"

VN_TZ = dt.timezone(dt.timedelta(hours=7))

# Lifecycle enums for Post Pack workflow (v5.2)
POST_STAGES = (
    "pc_raw",            # Video vừa render xong trên PC
    "preflight_ok",      # Đã đạt chuẩn iOS-Safe MP4 + Lint Caption
    "photos_synced",     # Đã hút Video + Cover vào Photos điện thoại
    "draft_saved",       # Đã lưu Draft trong IG / TikTok
    "ready_to_publish",  # Đủ 100% (Nhạc, Tiêu đề, Cover, Preview 9:16), chờ giờ vàng
    "published",         # Đã đăng lên kênh
    "blocked",           # Đang vướng lỗi cần xử lý
)
AUDIO_SOURCES = (
    "baked_in_video",    # Nhạc đã ghép sẵn trong video gốc từ PC
    "platform_pending",  # Chưa có nhạc — cần vào Draft chọn nhạc nền tảng
    "platform_added",    # Đã gắn nhạc nền tảng trong Draft
)
TITLE_STATUSES = ("pending", "lint_ok", "pasted_in_draft", "error")
STORY_STATUSES = ("none", "pending", "posted", "posted_with_link", "highlight_saved")
TRAFFIC_STATUSES = ("tracking", "us_clean", "zero_view_warn", "non_us_skew")

# Built-in reusable channel rule presets (customize per account via app/channel_profiles.json)
DEFAULT_CHANNEL_RULES: dict[str, dict[str, Any]] = {
    "demo_shop": {
        "handle": "demo_shop",
        "default_node": "local-device",
        "max_line1_chars": 42,
        "min_line1_words": 3,
        "max_line1_words": 7,
        "require_dot_separator": True,
        "dot_lines": 3,
        "min_hashtags": 0,
        "max_hashtags": 5,
        "required_first_tag": "#demoshop",
        "forbidden_hashtags": ["#fyp", "#viral", "#foryou", "#foryoupage", "#generic"],
        "forbidden_words": [],
        "default_add_ai_label": True,
        "golden_windows_vn": [["06:30", "10:30"], ["00:30", "02:00"]],
        "forbidden_windows_vn": [["10:31", "23:30"]],
    },
    "demo_skincare": {
        "handle": "demo_skincare",
        "default_node": "local-device",
        "max_line1_chars": 42,
        "min_line1_words": 3,
        "max_line1_words": 8,
        "require_dot_separator": True,
        "dot_lines": 3,
        "min_hashtags": 3,
        "max_hashtags": 5,
        "required_first_tag": "",
        "forbidden_hashtags": ["#fyp", "#viral", "#foryou", "#foryoupage", "#promo"],
        "forbidden_words": [
            "cure",
            "cured",
            "treat",
            "treatment",
            "heal",
            "heals",
            "removal",
            "remove permanently",
            "amazon",
            "$",
            "% off",
            "discount",
            "sale",
            "promo",
            "buy now",
            "precio",
            "compra",
            "gratis",
        ],
        "default_add_ai_label": False,
        "golden_windows_vn": [["06:30", "12:30"]],
        "forbidden_windows_vn": [["13:00", "23:59"]],
    },
    "generic": {
        "handle": "",
        "default_node": "",
        "max_line1_chars": 48,
        "min_line1_words": 2,
        "max_line1_words": 10,
        "require_dot_separator": False,
        "dot_lines": 3,
        "min_hashtags": 0,
        "max_hashtags": 8,
        "required_first_tag": "",
        "forbidden_hashtags": ["#fyp", "#viral"],
        "forbidden_words": [],
        "default_add_ai_label": False,
        "golden_windows_vn": [],
        "forbidden_windows_vn": [],
    },
    # TikTok US Organic presets (no IG dot-lines; AI-disclosure toggle supported; clean niche US tags)
    "demo_shop_tt": {
        "handle": "demo_shop",
        "platform": "tiktok",
        "default_node": "local-device",
        "max_line1_chars": 95,
        "min_line1_words": 3,
        "max_line1_words": 16,
        "require_dot_separator": False,
        "dot_lines": 0,
        "min_hashtags": 2,
        "max_hashtags": 5,
        "required_first_tag": "#demoshop",
        "forbidden_hashtags": ["#fyp", "#viral", "#foryou", "#foryoupage", "#xyzbca", "#generic"],
        "forbidden_words": [],
        "default_add_ai_label": True,
        "golden_windows_vn": [["06:30", "10:30"], ["00:30", "02:00"]],
        "forbidden_windows_vn": [["10:31", "23:30"]],
    },
    "demo_skincare_tt": {
        "handle": "demo_skincare",
        "platform": "tiktok",
        "default_node": "local-device",
        "max_line1_chars": 95,
        "min_line1_words": 3,
        "max_line1_words": 16,
        "require_dot_separator": False,
        "dot_lines": 0,
        "min_hashtags": 3,
        "max_hashtags": 5,
        "required_first_tag": "",
        "forbidden_hashtags": ["#fyp", "#viral", "#foryou", "#foryoupage", "#promo"],
        "forbidden_words": [
            "cure", "cured", "treat", "treatment", "heal", "heals", "removal",
            "amazon", "$", "% off", "discount", "sale", "promo", "precio", "compra",
        ],
        "default_add_ai_label": True,
        "golden_windows_vn": [["06:30", "12:30"]],
        "forbidden_windows_vn": [["13:00", "23:59"]],
    },
}

DEFAULT_ACCOUNT_REGISTRY: dict[str, dict[str, Any]] = {
    "demo_shop": {
        "handle": "demo_shop",
        "node": "local-device",
        "platforms": ["instagram", "tiktok"],
        "channel_rule": "demo_shop",
        "account_type": "Creator",
        "highest_quality_on": True,
        "save_story_archive_on": True,
        "min_age_countries": ["Default 18+", "India 25+", "Iran 25+"],
        "ios_permissions_granted": ["Photos", "Camera", "Microphone", "Local Network"],
        "auto_update_disabled": False,
        "tiktok_us_verified": True,
        "tiktok_ai_label_default": True,
        "bio_link": "https://example.com/shop",
        "bio_text": "Everyday gear made simple 👇",
        "bio_verified_ok": True,
        "bio_status_code": 200,
        "bio_checked_at": "",
        "traffic_snapshot": {
            "followers": 0,
            "views_7d": 0,
            "us_audience_pct": None,
            "link_clicks_7d": 0,
            "story_views_avg": 0,
            "note": "",
            "updated_at": "",
        },
        "notes": "Example product channel — customize in app/account_registry.json",
    },
    "demo_skincare": {
        "handle": "demo_skincare",
        "node": "local-device",
        "platforms": ["instagram", "tiktok"],
        "channel_rule": "demo_skincare",
        "account_type": "Creator",
        "highest_quality_on": False,
        "save_story_archive_on": True,
        "min_age_countries": ["Default 18+", "India 25+", "Iran 25+"],
        "ios_permissions_granted": ["Photos", "Camera", "Microphone", "Local Network"],
        "auto_update_disabled": False,
        "tiktok_us_verified": False,
        "tiktok_ai_label_default": True,
        "bio_link": "https://example.com/routine",
        "bio_text": "Gentle daily routine & tips 👇",
        "bio_verified_ok": True,
        "bio_status_code": 200,
        "bio_checked_at": "",
        "traffic_snapshot": {
            "followers": 0,
            "views_7d": 0,
            "us_audience_pct": None,
            "link_clicks_7d": 0,
            "story_views_avg": 0,
            "note": "",
            "updated_at": "",
        },
        "notes": "Example claim-safe wellness channel — customize in app/account_registry.json",
    },
}

# Tailored Device Tool-Setup Checklists (what must be enabled on iPhone vs iPad for Apple Remote to work smoothly)
DEVICE_SETUP_TEMPLATES: dict[str, list[dict[str, Any]]] = {
    "iphone_abs_mouse": [
        {"id": "assistive_touch_on", "group": "tool", "required": True, "label": "Bật AssistiveTouch = ON", "tip": "Settings → Accessibility → Touch → AssistiveTouch (bắt buộc cho chuột abs_mouse trên iPhone)."},
        {"id": "perform_touch_gestures_on", "group": "tool", "required": True, "label": "Bật Perform Touch Gestures = ON + Show Onscreen Keyboard = ON", "tip": "Trong AssistiveTouch: bật Perform Touch Gestures để swipe mượt & bật Show Onscreen Keyboard để gõ chữ."},
        {"id": "button_map_home_cc", "group": "tool", "required": True, "label": "Gán nút chuột: Button 2 = Home · Button 3 = Control Center", "tip": "AssistiveTouch → Devices → Customize Additional Buttons."},
        {"id": "airplay_auto_never", "group": "tool", "required": True, "label": "AirPlay & Continuity → Automatically AirPlay = Never", "tip": "Bắt buộc để Never chống iOS tự đẩy AVPlayer sang 16:9 gây co khung Reel 1/3."},
        {"id": "shortcut_sync_media", "group": "tool", "required": True, "label": "Shortcut 'sync media' có vòng lặp Repeat with Each", "tip": "Bắt buộc dùng Repeat with Each quanh Get Contents of URL + Save to Photos để lưu đủ MP4 + Cover."},
        {"id": "shortcut_sync_clipboard", "group": "tool", "required": False, "label": "Shortcut 'Sync Clipboard' (dán Emoji + 3 dấu chấm < 0.3s)", "tip": "Get Contents of URL :18766/clipboard → Copy to Clipboard."},
        {"id": "vpn_bypass_lan", "group": "us_env", "required": True, "label": "Shadowrocket bật Bypass LAN (192.168.0.0/16)", "tip": "Cho phép Safari/Mini App & Shortcut gọi PC 192.168.x.x mà vẫn giữ IP Mỹ ra ngoài."},
        {"id": "ios_tcc_pregranted", "group": "ios_tcc", "required": True, "label": "Cấp sẵn quyền TCC (Photos Full · Camera · Mic · Local Network)", "tip": "Mở IG/TikTok cấp sẵn 1 lần bằng tay để tránh popup hệ thống khóa cứng chuột HID."},
        {"id": "auto_update_off", "group": "ios_tcc", "required": False, "label": "Tắt iOS Automatic Updates", "tip": "Settings → General → Software Update → Automatic Updates = OFF."},
        {"id": "us_clean_no_sim", "group": "us_env", "required": True, "label": "NO SIM + Region United States + Timezone khớp bang IP Mỹ", "tip": "Không cắm SIM VN, kiểm tra Timezone khớp Arizona/Utah."},
    ],
    "ipad_touch": [
        {"id": "touch_mode_direct", "group": "tool", "required": True, "label": "Chế độ Touch trực tiếp (không bật AssistiveTouch)", "tip": "iPad dùng BLE Digitizer touch trực tiếp 1:1 theo tọa độ chuẩn hóa."},
        {"id": "auto_lock_never", "group": "tool", "required": False, "label": "Auto-Lock = Never (hoặc biết passcode) khi chạy phiên", "tip": "Settings → Display & Brightness → Auto-Lock để AirPlay không tắt giữa chừng."},
        {"id": "shortcut_get_media", "group": "tool", "required": True, "label": "Shortcut 'Get media' có vòng lặp Repeat with Each", "tip": "Bắt buộc dùng Repeat with Each trên iPadOS 17+ để lưu đủ mọi slide Story/Reel."},
        {"id": "shortcut_sync_clipboard", "group": "tool", "required": True, "label": "Shortcut 'Sync Clipboard' (:18769/clipboard)", "tip": "Hút caption Emoji 🏀🙄 + Tiếng Việt thẳng vào Clipboard trong 0.3s."},
        {"id": "vpn_bypass_lan", "group": "us_env", "required": True, "label": "VPN Mỹ bật Bypass LAN (192.168.0.0/16)", "tip": "Để iPad tải file từ PC nhà :18769 trong khi traffic ngoài đi qua IP Utah."},
        {"id": "ios_tcc_pregranted", "group": "ios_tcc", "required": True, "label": "Cấp sẵn quyền TCC (Photos Full · Camera · Mic · Local Network)", "tip": "Cấp sẵn cho Instagram, TikTok, Safari & Shortcuts để 0 bị popup chặn."},
        {"id": "auto_update_off", "group": "ios_tcc", "required": False, "label": "Tắt iPadOS Automatic Updates", "tip": "Chống hộp thoại Software Update hiện ngang chặn cảm ứng."},
        {"id": "us_clean_no_sim", "group": "us_env", "required": True, "label": "NO SIM + Region United States + Timezone khớp bang IP Mỹ", "tip": "Đảm bảo không rò dấu hiệu VN (đặc biệt khi đăng TikTok US)."},
    ],
}

DEFAULT_DEVICE_SETUP_STATE: dict[str, dict[str, Any]] = {
    "work-iphone": {
        "node": "work-iphone",
        "template": "iphone_abs_mouse",
        "device_label": "iPhone SE 2 (US-AZ · abs_mouse)",
        "items": {
            "assistive_touch_on": True,
            "perform_touch_gestures_on": True,
            "button_map_home_cc": True,
            "airplay_auto_never": True,
            "shortcut_sync_media": True,
            "shortcut_sync_clipboard": False,
            "vpn_bypass_lan": True,
            "ios_tcc_pregranted": False,
            "auto_update_off": False,
            "us_clean_no_sim": True,
        },
        "updated_at": "",
    },
    "home-ipad": {
        "node": "home-ipad",
        "template": "ipad_touch",
        "device_label": "iPad Pro 12.9\" (US-UT · touch)",
        "items": {
            "touch_mode_direct": True,
            "auto_lock_never": True,
            "shortcut_get_media": True,
            "shortcut_sync_clipboard": True,
            "vpn_bypass_lan": True,
            "ios_tcc_pregranted": True,
            "auto_update_off": False,
            "us_clean_no_sim": True,
        },
        "updated_at": "",
    },
}


def norm_handle(handle: str) -> str:
    return (handle or "").strip().lower().lstrip("@")


def load_channel_rules() -> dict[str, dict[str, Any]]:
    rules = {k: dict(v) for k, v in DEFAULT_CHANNEL_RULES.items()}
    if CHANNEL_PROFILES_PATH.is_file():
        try:
            custom = json.loads(CHANNEL_PROFILES_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(custom, dict):
                for k, v in custom.items():
                    if isinstance(v, dict):
                        base = dict(rules.get(k, DEFAULT_CHANNEL_RULES["generic"]))
                        base.update(v)
                        rules[k] = base
        except Exception:
            pass
    return rules


def get_channel_rule(name_or_handle: str, *, platform: str = "instagram") -> dict[str, Any]:
    rules = load_channel_rules()
    key = norm_handle(name_or_handle)
    plat = (platform or "instagram").strip().lower()
    if plat == "tiktok":
        tt_key = key if key.endswith("_tt") else f"{key}_tt"
        if tt_key in rules:
            return dict(rules[tt_key])
    if key in rules:
        return dict(rules[key])
    for _k, r in rules.items():
        if norm_handle(str(r.get("handle", ""))) == key and key:
            if plat == "tiktok" and str(r.get("platform", "")) == "tiktok":
                return dict(r)
            if plat != "tiktok" and str(r.get("platform", "instagram")) != "tiktok":
                return dict(r)
    fallback = dict(rules["generic"])
    if plat == "tiktok":
        fallback.update({"platform": "tiktok", "max_line1_chars": 95, "max_line1_words": 16, "require_dot_separator": False, "default_add_ai_label": True})
    return fallback


def load_device_setup(path: Path = DEVICE_SETUP_PATH) -> dict[str, dict[str, Any]]:
    data = {k: {**v, "items": dict(v.get("items") or {})} for k, v in DEFAULT_DEVICE_SETUP_STATE.items()}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        base = dict(data.get(k, {"node": k, "template": "ipad_touch" if "ipad" in k.lower() else "iphone_abs_mouse", "device_label": k, "items": {}}))
                        merged_items = dict(base.get("items") or {})
                        if isinstance(v.get("items"), dict):
                            merged_items.update({ik: bool(iv) for ik, iv in v["items"].items()})
                        base.update({fk: fv for fk, fv in v.items() if fk != "items"})
                        base["items"] = merged_items
                        data[k] = base
        except Exception:
            pass
    return data


def save_device_setup(state: dict[str, dict[str, Any]], path: Path = DEVICE_SETUP_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def update_device_setup(
    node_id: str,
    item_updates: dict[str, bool],
    *,
    profile_hint: str = "",
    path: Path = DEVICE_SETUP_PATH,
) -> dict[str, Any]:
    nid = (node_id or "work-iphone").strip()
    state = load_device_setup(path)
    if nid not in state:
        tpl = "ipad_touch" if ("ipad" in nid.lower() or "ipad" in (profile_hint or "").lower()) else "iphone_abs_mouse"
        state[nid] = {"node": nid, "template": tpl, "device_label": nid, "items": {}, "updated_at": ""}
    items = dict(state[nid].get("items") or {})
    for k, v in (item_updates or {}).items():
        if v is not None:
            items[str(k)] = bool(v)
    state[nid]["items"] = items
    state[nid]["updated_at"] = dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M VN")
    save_device_setup(state, path)
    return get_device_setup_status(nid, profile_hint=profile_hint, path=path)


def get_device_setup_status(
    node_id: str,
    *,
    profile_hint: str = "",
    path: Path = DEVICE_SETUP_PATH,
) -> dict[str, Any]:
    nid = (node_id or "work-iphone").strip()
    state = load_device_setup(path)
    rec = state.get(nid)
    if not rec:
        tpl_key = "ipad_touch" if ("ipad" in nid.lower() or "ipad" in (profile_hint or "").lower()) else "iphone_abs_mouse"
        rec = {"node": nid, "template": tpl_key, "device_label": nid, "items": {}, "updated_at": ""}
    tpl_key = rec.get("template") or ("ipad_touch" if "ipad" in nid.lower() else "iphone_abs_mouse")
    tpl = DEVICE_SETUP_TEMPLATES.get(tpl_key, DEVICE_SETUP_TEMPLATES["iphone_abs_mouse"])
    saved = rec.get("items") or {}
    rows: list[dict[str, Any]] = []
    missing_req: list[str] = []
    done_cnt = 0
    for spec in tpl:
        done = bool(saved.get(spec["id"], False))
        if done:
            done_cnt += 1
        elif spec.get("required"):
            missing_req.append(spec["label"])
        rows.append({**spec, "done": done})
    return {
        "node": nid,
        "template": tpl_key,
        "device_label": rec.get("device_label") or nid,
        "ready": len(missing_req) == 0,
        "done_count": done_cnt,
        "total_count": len(rows),
        "missing_required": missing_req,
        "items": rows,
        "updated_at": rec.get("updated_at") or "",
    }


def load_account_registry(path: Path = ACCOUNT_REGISTRY_PATH) -> dict[str, dict[str, Any]]:
    data = {k: dict(v) for k, v in DEFAULT_ACCOUNT_REGISTRY.items()}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        hk = norm_handle(k)
                        base = dict(data.get(hk, {}))
                        base.update(v)
                        base["handle"] = hk
                        data[hk] = base
        except Exception:
            pass
    return data


def save_account_registry(registry: dict[str, dict[str, Any]], path: Path = ACCOUNT_REGISTRY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")


def update_account_record(
    handle: str,
    updates: dict[str, Any],
    *,
    path: Path = ACCOUNT_REGISTRY_PATH,
) -> dict[str, Any]:
    hk = norm_handle(handle)
    reg = load_account_registry(path)
    rec = dict(reg.get(hk, {"handle": hk}))
    now_s = dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M VN")
    for k, v in (updates or {}).items():
        if v is None:
            continue
        if k == "traffic_snapshot" and isinstance(v, dict):
            cur = dict(rec.get("traffic_snapshot") or {})
            for tk, tv in v.items():
                if tv is not None:
                    cur[tk] = tv
            cur["updated_at"] = now_s
            rec["traffic_snapshot"] = cur
        else:
            rec[k] = v
    rec["handle"] = hk
    rec["verified_at"] = now_s
    reg[hk] = rec
    save_account_registry(reg, path)
    return rec


def check_account_readiness(
    handle: str,
    *,
    path: Path = ACCOUNT_REGISTRY_PATH,
) -> dict[str, Any]:
    """Verify per-account IG & iOS checklist items before posting."""
    hk = norm_handle(handle)
    reg = load_account_registry(path)
    rec = reg.get(hk)
    if not rec:
        return {
            "ready": False,
            "handle": hk,
            "registered": False,
            "missing": ["Account not registered in account_registry.json"],
            "warnings": [],
            "record": None,
        }

    missing: list[str] = []
    warnings: list[str] = []

    if str(rec.get("account_type", "")).lower() != "creator":
        missing.append(f"account_type is '{rec.get('account_type')}' (must be 'Creator' for native trending audio)")
    if not rec.get("highest_quality_on"):
        missing.append("Upload at highest quality is OFF (must be enabled per-account in IG Media quality)")
    if not rec.get("save_story_archive_on"):
        warnings.append("Save story to archive is not verified ON")

    ages = [str(x).lower() for x in (rec.get("min_age_countries") or [])]
    if not any("india" in a for a in ages):
        warnings.append("Minimum Age does not include India 25+")
    if not any("iran" in a for a in ages):
        missing.append("Minimum Age does not include Iran 25+ (risk of Iran traffic skew)")

    perms = [str(x).lower() for x in (rec.get("ios_permissions_granted") or [])]
    for req_p in ("photos", "microphone"):
        if req_p not in perms:
            warnings.append(f"iOS permission '{req_p}' not marked pre-granted (risk of TCC popup blocking HID)")
    if not rec.get("auto_update_disabled"):
        warnings.append("iOS Automatic Updates not confirmed OFF (risk of Software Update modal blocking HID)")

    return {
        "ready": len(missing) == 0,
        "handle": hk,
        "registered": True,
        "missing": missing,
        "warnings": warnings,
        "record": rec,
    }


def normalize_hashtags(tags: list[str] | str | None) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        raw = [t for t in re.split(r"[\s,]+", tags.strip()) if t]
    else:
        raw = [str(t).strip() for t in tags if str(t).strip()]
    out: list[str] = []
    seen: set[str] = set()
    for t in raw:
        clean = "#" + t.lstrip("#")
        low = clean.lower()
        if len(clean) > 1 and low not in seen:
            seen.add(low)
            out.append(clean)
    return out


def format_caption_2_0(
    line1: str,
    hashtags: list[str] | str | None = None,
    *,
    dot_lines: int = 3,
) -> str:
    """Format compact Caption 2.0: 1 crisp hook line + N dot separator lines + niche US hashtags."""
    first = re.sub(r"\s+", " ", (line1 or "").strip())
    tags = normalize_hashtags(hashtags)
    if not tags:
        return first
    if dot_lines <= 0:
        return f"{first} {' '.join(tags)}".strip()
    dots = "\n".join(["."] * max(1, int(dot_lines)))
    return f"{first}\n{dots}\n{' '.join(tags)}"


def format_tiktok_caption(
    line1: str,
    hashtags: list[str] | str | None = None,
) -> str:
    """Format clean TikTok US caption: punchy hook + inline niche US hashtags (no IG dot lines)."""
    first = re.sub(r"\s+", " ", (line1 or "").strip())
    tags = normalize_hashtags(hashtags)
    if not tags:
        return first
    return f"{first} {' '.join(tags)}".strip()


def _hhmm_to_min(hhmm: str) -> int:
    h, m = hhmm.strip().split(":", 1)
    return int(h) * 60 + int(m)


def _in_window(minute_of_day: int, start_s: str, end_s: str) -> bool:
    s = _hhmm_to_min(start_s)
    e = _hhmm_to_min(end_s)
    if s <= e:
        return s <= minute_of_day <= e
    # Overnight wrap (e.g. 23:30..02:00)
    return minute_of_day >= s or minute_of_day <= e


def check_posting_window(
    rule: dict[str, Any],
    *,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Check whether current Vietnam time (UTC+7) falls inside the channel's US golden window."""
    utc_dt = now_utc or dt.datetime.now(dt.timezone.utc)
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=dt.timezone.utc)
    vn_dt = utc_dt.astimezone(VN_TZ)
    cur_min = vn_dt.hour * 60 + vn_dt.minute
    vn_str = vn_dt.strftime("%H:%M VN")

    golden = rule.get("golden_windows_vn") or []
    forbidden = rule.get("forbidden_windows_vn") or []

    in_golden = any(_in_window(cur_min, w[0], w[1]) for w in golden if len(w) == 2)
    in_forbidden = any(_in_window(cur_min, w[0], w[1]) for w in forbidden if len(w) == 2)

    golden_fmt = ", ".join(f"{w[0]}-{w[1]}" for w in golden if len(w) == 2)

    if not golden and not forbidden:
        return {"ok": True, "in_golden": True, "in_forbidden": False, "vn_time": vn_str, "message": f"{vn_str} (no time restriction)"}

    if in_golden and not in_forbidden:
        return {"ok": True, "in_golden": True, "in_forbidden": False, "vn_time": vn_str, "message": f"{vn_str} inside US golden window ({golden_fmt} VN)"}

    return {
        "ok": False,
        "in_golden": in_golden,
        "in_forbidden": in_forbidden,
        "vn_time": vn_str,
        "golden_windows_vn": golden,
        "message": f"{vn_str} is OUTSIDE US golden window ({golden_fmt} VN — risk of non-US Turkey/India skew)",
    }


def lint_caption(
    caption: str,
    rule: dict[str, Any],
) -> dict[str, Any]:
    """Validate formatted caption against channel Caption 2.0 + compliance rules."""
    errors: list[str] = []
    warnings: list[str] = []
    raw = (caption or "").replace("\r\n", "\n").strip()
    if not raw:
        return {"ok": False, "errors": ["Caption is empty"], "warnings": [], "line1": "", "hashtags": []}

    lines = [ln.strip() for ln in raw.split("\n")]
    line1 = lines[0] if lines else ""
    words = [w for w in re.split(r"\s+", line1) if w]
    tags = normalize_hashtags(re.findall(r"#[A-Za-z0-9_]+", raw))

    max_chars = int(rule.get("max_line1_chars") or 48)
    min_words = int(rule.get("min_line1_words") or 2)
    max_words = int(rule.get("max_line1_words") or 10)

    if len(line1) > max_chars:
        errors.append(f"Line 1 too long: {len(line1)} chars > max {max_chars} ('{line1}') — will truncate with '...' on iPhone")
    if len(words) < min_words:
        warnings.append(f"Line 1 very short ({len(words)} words < {min_words})")
    if len(words) > max_words:
        errors.append(f"Line 1 has {len(words)} words > max {max_words} ('{line1}')")

    if "#" in line1 and rule.get("require_dot_separator"):
        errors.append("Line 1 must NOT contain hashtags (hide hashtags below 3 dot lines)")

    if tags and rule.get("require_dot_separator"):
        dot_need = int(rule.get("dot_lines") or 3)
        dot_count = sum(1 for ln in lines[1:-1] if ln == ".")
        if dot_count < dot_need:
            errors.append(f"Expected at least {dot_need} dot separator lines ('.') before hashtags, found {dot_count}")

    min_tags = int(rule.get("min_hashtags") or 0)
    max_tags = int(rule.get("max_hashtags") or 8)
    if len(tags) < min_tags:
        errors.append(f"Too few hashtags: {len(tags)} < min {min_tags}")
    if len(tags) > max_tags:
        errors.append(f"Too many hashtags: {len(tags)} > max {max_tags}")

    req_first = str(rule.get("required_first_tag") or "").strip().lower()
    if req_first and tags and tags[0].lower() != req_first:
        errors.append(f"First hashtag must be '{req_first}', got '{tags[0]}'")

    banned_tags = {t.lower() for t in (rule.get("forbidden_hashtags") or [])}
    hit_tags = [t for t in tags if t.lower() in banned_tags]
    if hit_tags:
        errors.append(f"Forbidden hashtag(s) detected: {', '.join(hit_tags)}")

    # Compliance word scan (whole-word for alpha words, substring for symbols like '$', '% off')
    low_cap = raw.lower()
    for bw in rule.get("forbidden_words") or []:
        bwl = str(bw).lower().strip()
        if not bwl:
            continue
        if re.fullmatch(r"[a-z0-9]+", bwl):
            if re.search(rf"\b{re.escape(bwl)}\b", low_cap):
                errors.append(f"Forbidden compliance word detected in caption: '{bw}'")
        else:
            if bwl in low_cap:
                errors.append(f"Forbidden compliance phrase/symbol detected in caption: '{bw}'")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "line1": line1,
        "line1_chars": len(line1),
        "line1_words": len(words),
        "hashtags": tags,
    }


def resolve_pack_caption(pack: dict[str, Any], rule: dict[str, Any], *, platform: str | None = None) -> str:
    plat = (platform or str(pack.get("platform") or "instagram")).strip().lower()
    if plat == "tiktok":
        if pack.get("tiktok_caption"):
            return str(pack["tiktok_caption"]).replace("\r\n", "\n").strip()
        tags = pack.get("tiktok_hashtags") if pack.get("tiktok_hashtags") is not None else pack.get("hashtags")
        return format_tiktok_caption(str(pack.get("caption_line1") or ""), tags)
    if pack.get("caption"):
        return str(pack["caption"]).replace("\r\n", "\n").strip()
    return format_caption_2_0(
        str(pack.get("caption_line1") or ""),
        pack.get("hashtags"),
        dot_lines=int(rule.get("dot_lines") if rule.get("dot_lines") is not None else 3),
    )


def build_post_pack(
    *,
    account: str,
    video: str,
    caption_line1: str = "",
    hashtags: list[str] | str | None = None,
    caption: str = "",
    cover: str = "",
    node: str = "",
    channel_rule: str = "",
    platform: str = "instagram",
    tiktok_caption: str = "",
    tiktok_hashtags: list[str] | str | None = None,
    mode: str = "draft",
    add_ai_label: bool | None = None,
    audio_mode: str = "original",
    audio_query: str = "",
    allow_off_hours: bool = False,
    stage: str = "pc_raw",
    audio_source: str = "",
    audio_track: str = "",
    audio_karaoke_checked: bool = False,
    title_status: str = "pending",
    cover_set: bool = False,
    preview_9x16_ok: bool = False,
    preview_image: str = "",
    ai_label_applied: bool | None = None,
    draft_location: str = "",
    scheduled_time_vn: str = "",
    handoff_note: str = "",
    story_status: str = "none",
    story_link: str = "",
    story_note: str = "",
    traffic: dict[str, Any] | None = None,
    published_url: str = "",
    published_at: str = "",
) -> dict[str, Any]:
    handle = norm_handle(account)
    plat = platform if platform in ("instagram", "tiktok", "dual") else "instagram"
    rule = get_channel_rule(channel_rule or handle, platform=("tiktok" if plat == "tiktok" else "instagram"))
    tags = normalize_hashtags(hashtags)
    tt_tags = normalize_hashtags(tiktok_hashtags) if tiktok_hashtags is not None else list(tags)

    eff_stage = stage if stage in POST_STAGES else "pc_raw"
    eff_audio_src = audio_source if audio_source in AUDIO_SOURCES else (
        "platform_pending" if audio_mode == "ig_native_trending" else "baked_in_video"
    )
    eff_title_st = title_status if title_status in TITLE_STATUSES else "pending"
    eff_story_st = story_status if story_status in STORY_STATUSES else "none"
    t_in = traffic if isinstance(traffic, dict) else {}
    t_stat = str(t_in.get("status") or "tracking")
    if t_stat not in TRAFFIC_STATUSES:
        t_stat = "tracking"
    eff_traffic = {
        "views": int(t_in.get("views") or 0),
        "likes": int(t_in.get("likes") or 0),
        "saves": int(t_in.get("saves") or 0),
        "shares": int(t_in.get("shares") or 0),
        "link_clicks": int(t_in.get("link_clicks") or 0),
        "us_pct": float(t_in["us_pct"]) if t_in.get("us_pct") is not None and str(t_in.get("us_pct")) != "" else None,
        "status": t_stat,
        "note": str(t_in.get("note") or ""),
        "updated_at": str(t_in.get("updated_at") or ""),
    }

    pack: dict[str, Any] = {
        "schema_version": 5,
        "platform": plat,
        "account": handle,
        "channel_rule": norm_handle(channel_rule or handle) or "generic",
        "node": node or str(rule.get("default_node") or ""),
        "mode": mode if mode in ("draft", "publish") else "draft",
        "video": str(Path(video).expanduser().resolve()) if video else "",
        "cover": str(Path(cover).expanduser().resolve()) if cover else "",
        "caption_line1": caption_line1.strip(),
        "hashtags": tags,
        "caption": caption.strip() if caption else "",
        "tiktok_caption": tiktok_caption.strip() if tiktok_caption else "",
        "tiktok_hashtags": tt_tags,
        "add_ai_label": bool(rule.get("default_add_ai_label", False)) if add_ai_label is None else bool(add_ai_label),
        "audio_mode": audio_mode,
        "audio_query": audio_query.strip(),
        "allow_off_hours": bool(allow_off_hours),
        # v5.2 Workflow Lifecycle, Draft, Audio, Story & Traffic fields
        "stage": eff_stage,
        "audio_source": eff_audio_src,
        "audio_track": (audio_track or audio_query or "").strip(),
        "audio_karaoke_checked": bool(audio_karaoke_checked),
        "title_status": eff_title_st,
        "cover_set": bool(cover_set),
        "preview_9x16_ok": bool(preview_9x16_ok),
        "preview_image": str(preview_image or "").strip(),
        "ai_label_applied": ai_label_applied if ai_label_applied is None else bool(ai_label_applied),
        "draft_location": str(draft_location or "").strip(),
        "scheduled_time_vn": str(scheduled_time_vn or "").strip(),
        "handoff_note": str(handoff_note or "").strip(),
        "story_status": eff_story_st,
        "story_link": str(story_link or "").strip(),
        "story_note": str(story_note or "").strip(),
        "traffic": eff_traffic,
        "published_url": str(published_url or "").strip(),
        "published_at": str(published_at or "").strip(),
    }
    return pack


def validate_post_pack(
    pack: dict[str, Any],
    *,
    fix_video: bool = False,
    check_video: bool = True,
    target_platform: str | None = None,
    now_utc: dt.datetime | None = None,
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
) -> dict[str, Any]:
    """Run full PC-side preflight validation on a Post Pack (Instagram, TikTok, or Dual)."""
    errors: list[str] = []
    warnings: list[str] = []

    handle = norm_handle(str(pack.get("account") or ""))
    if not handle:
        errors.append("Missing required 'account' handle in Post Pack")

    plat = (target_platform or str(pack.get("platform") or "instagram")).strip().lower()
    if plat not in ("instagram", "tiktok", "dual"):
        errors.append(f"Invalid platform '{plat}' (must be 'instagram', 'tiktok', or 'dual')")
        plat = "instagram"

    eff_rule_plat = "tiktok" if plat == "tiktok" else "instagram"
    rule = get_channel_rule(str(pack.get("channel_rule") or handle), platform=eff_rule_plat)
    mode = str(pack.get("mode") or "draft").lower()
    if mode not in ("draft", "publish"):
        errors.append(f"Invalid mode '{mode}' (must be 'draft' or 'publish')")

    # 1. Caption compliance lint (for IG, TikTok, or BOTH when dual!)
    formatted_caption = resolve_pack_caption(pack, rule, platform=("tiktok" if plat == "tiktok" else "instagram"))
    cap_lint = lint_caption(formatted_caption, rule)
    errors.extend(cap_lint["errors"])
    warnings.extend(cap_lint["warnings"])

    tt_rule = get_channel_rule(str(pack.get("channel_rule") or handle), platform="tiktok")
    formatted_tiktok_caption = resolve_pack_caption(pack, tt_rule, platform="tiktok")
    tiktok_cap_lint = None
    if plat in ("tiktok", "dual"):
        tiktok_cap_lint = lint_caption(formatted_tiktok_caption, tt_rule)
        if plat == "dual":
            for e in tiktok_cap_lint["errors"]:
                errors.append(f"[TikTok] {e}")
            for w in tiktok_cap_lint["warnings"]:
                warnings.append(f"[TikTok] {w}")
        if not pack.get("add_ai_label"):
            warnings.append("[TikTok] AI-generated content label is OFF — TikTok US requires ON for realistic AI clips")

    # 2. Video file existence & iOS-safe preflight
    vid_str = str(pack.get("video") or "").strip()
    video_pf: dict[str, Any] | None = None
    resolved_video = vid_str
    if not vid_str:
        errors.append("Missing required 'video' path in Post Pack")
    else:
        vp = Path(vid_str).expanduser().resolve()
        if not vp.is_file():
            errors.append(f"Video file does not exist: {vp}")
        elif check_video and vp.suffix.lower() in VIDEO_EXTENSIONS:
            if fix_video:
                video_pf = ensure_ios_safe_video(vp)
                if video_pf.get("ok"):
                    resolved_video = str(video_pf["path"])
                    if video_pf.get("transcoded"):
                        warnings.append(
                            f"Auto-transcoded unsafe video -> {Path(resolved_video).name} "
                            f"({video_pf.get('elapsed_sec')}s; fixed: {video_pf.get('before_issues')})"
                        )
                else:
                    errors.append(f"Video preflight failed: {video_pf.get('error')}")
            else:
                pr = probe_video(vp)
                if pr.get("ok"):
                    sf = check_ios_reel_safety(pr)
                    video_pf = {"ok": sf["safe"], "path": str(vp), "transcoded": False, "probe": pr, "safety": sf}
                    if not sf["safe"]:
                        errors.append(
                            f"Video failed iOS-safe check (re-run with --fix-video or push_media auto-fix): {sf['issues']}"
                        )
                    warnings.extend(sf.get("warnings") or [])
                else:
                    warnings.append(f"ffprobe unavailable/failed: {pr.get('error')}")

    # 3. Optional Cover existence
    cov_str = str(pack.get("cover") or "").strip()
    if cov_str:
        cp = Path(cov_str).expanduser().resolve()
        if not cp.is_file():
            errors.append(f"Cover file does not exist: {cp}")

    # 4. Posting window check (hard error only for mode='publish' without allow_off_hours; warning for 'draft')
    win = check_posting_window(rule, now_utc=now_utc)
    if not win["ok"]:
        if mode == "publish" and not pack.get("allow_off_hours"):
            errors.append(f"Posting window blocked: {win['message']} (set allow_off_hours=true or use mode='draft')")
        else:
            warnings.append(f"Off-hours notice: {win['message']}")

    # 5. Per-account health registry check
    acct_check = check_account_readiness(handle, path=registry_path) if handle else {"ready": False, "missing": [], "warnings": []}
    if acct_check.get("registered"):
        for m in acct_check.get("missing") or []:
            warnings.append(f"Account @{handle} checklist missing: {m}")
        for w in acct_check.get("warnings") or []:
            warnings.append(f"Account @{handle}: {w}")
    elif handle:
        warnings.append(f"Account @{handle} is not yet audited in account_registry.json")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "platform": plat,
        "account": handle,
        "node": str(pack.get("node") or rule.get("default_node") or ""),
        "mode": mode,
        "formatted_caption": formatted_caption,
        "formatted_tiktok_caption": formatted_tiktok_caption,
        "caption_lint": cap_lint,
        "tiktok_caption_lint": tiktok_cap_lint,
        "resolved_video": resolved_video,
        "video_preflight": video_pf,
        "posting_window": win,
        "account_readiness": acct_check,
    }
