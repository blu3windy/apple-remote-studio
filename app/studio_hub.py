"""Unified Mini App Backend — Apple Remote Studio v5 (PC Desktop App + iOS Home Screen PWA).

Provides one clean shared backend served on:
  - PC Bridge API (:18768 / :18765): full PC Command Center (Post Queue, Video Preflight,
    IG & TikTok staging/finalizer, Fleet connections, Live Phone Settings Audit, Desktop Icon installer).
  - Phone LAN Media Server (:18766 / :18769): phone-safe iOS Home Screen PWA (Active Post Pack,
    1-tap Media Download / Sync Media Shortcut, 1-tap Copy Caption UTF-8/Emoji, 2-way Checklist,
    Bridge status, live US IP/VPN check, Per-Account Settings Checklist, .mobileconfig Web Clip).
"""

from __future__ import annotations

import base64
import datetime as dt
import html
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

from config import APP_DIR, APP_VERSION, BASE_DIR, DATA_DIR
from fleet import find_node, load_fleet, probe_fleet_parallel
from ig_workflow import _http_json, _http_upload_file, run_ig_finalize_reel, run_ig_guard_qa
from media_inbox import get_lan_ipv4
from onboard_workflow import (
    ONBOARD_LOGS_DIR,
    SHORTCUT_LINKS_PATH,
    list_onboard_logs,
    load_latest_onboard_log,
    load_shortcut_links,
    run_device_onboard,
    run_onboard_preflight,
    save_shortcut_links,
)
from post_pack import (
    ACCOUNT_REGISTRY_PATH,
    AUDIO_SOURCES,
    DEVICE_SETUP_PATH,
    POST_STAGES,
    STORY_STATUSES,
    TITLE_STATUSES,
    TRAFFIC_STATUSES,
    VN_TZ,
    build_post_pack,
    check_account_readiness,
    check_posting_window,
    get_channel_rule,
    get_device_setup_status,
    load_account_registry,
    load_channel_rules,
    load_device_setup,
    norm_handle,
    normalize_hashtags,
    update_account_record,
    update_device_setup,
    validate_post_pack,
)
from tiktok_workflow import run_tiktok_check_env, run_tiktok_finalize
from video_preflight import VIDEO_EXTENSIONS, check_ios_reel_safety, ensure_ios_safe_video, probe_video

QUEUE_DIR = DATA_DIR / "post_packs"
PREVIEWS_DIR = QUEUE_DIR / "previews"
QUEUE_FILE = QUEUE_DIR / "queue.json"
STUDIO_HTML_PATH = APP_DIR / "studio_app.html"

_STAGE_RANK = {name: i for i, name in enumerate(POST_STAGES)}


def default_checklist_for_platform(platform: str) -> list[dict[str, Any]]:
    plat = (platform or "instagram").strip().lower()
    items = [
        {"id": "ios_safe", "text": "Video chuẩn iOS-Safe 9:16 sạch metadata (0 watermark)", "done": False},
        {"id": "vpn_us", "text": "Kiểm máy sạch US (NO SIM · VPN Mỹ · không rò VN)", "done": False},
        {"id": "account_match", "text": "Xác nhận đúng @handle kênh đích (không đăng nhầm nick)", "done": False},
    ]
    if plat in ("instagram", "dual"):
        items.extend([
            {"id": "ig_cover", "text": "[IG] Cover 3:4 chuẩn & Caption 2.0 (<=42 ký tự + 3 dấu chấm)", "done": False},
            {"id": "ig_ai", "text": "[IG] Kiểm trạng thái Add AI Label theo quy định kênh", "done": False},
            {"id": "ig_preview", "text": "[IG] Mở Preview xác nhận FULL 9:16 sát mép (0 viền nâu)", "done": False},
        ])
    if plat in ("tiktok", "dual"):
        items.extend([
            {"id": "tt_env", "text": "[TikTok] Xác nhận môi trường US sạch (tab Shop / $ / bang US)", "done": False},
            {"id": "tt_ai", "text": "[TikTok] Bật bắt buộc AI-generated content = ON trong More options", "done": False},
            {"id": "tt_tags", "text": "[TikTok] Caption gọn + tag ngách US (cấm #fyp/#viral/#basketball)", "done": False},
        ])
    items.append({"id": "golden_time", "text": "Đúng khung Giờ Vàng Mỹ (06:30–10:30 / 12:30 VN)", "done": False})
    return items


class PostQueueStore:
    """Thread-safe persistent Post Queue shared between PC Mini App & iPhone/iPad PWA."""

    def __init__(self, queue_file: Path = QUEUE_FILE) -> None:
        self.queue_file = queue_file
        self._lock = threading.Lock()
        self._data = self._load_locked()

    def _load_locked(self) -> dict[str, Any]:
        if self.queue_file.is_file():
            try:
                raw = json.loads(self.queue_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("packs"), list):
                    raw.setdefault("active_pack_id", raw["packs"][0]["id"] if raw["packs"] else None)
                    return raw
            except Exception:
                pass
        return {"version": 5, "active_pack_id": None, "packs": []}

    def _save_locked(self) -> None:
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        self.queue_file.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")

    def list_packs(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "active_pack_id": self._data.get("active_pack_id"),
                "count": len(self._data.get("packs") or []),
                "packs": [dict(p) for p in (self._data.get("packs") or [])],
            }

    def get_pack(self, pack_id: str) -> dict[str, Any] | None:
        with self._lock:
            for p in self._data.get("packs") or []:
                if p.get("id") == pack_id:
                    return dict(p)
        return None

    def get_active_pack(self) -> dict[str, Any] | None:
        with self._lock:
            aid = self._data.get("active_pack_id")
            packs = self._data.get("packs") or []
            for p in packs:
                if p.get("id") == aid:
                    return dict(p)
            return dict(packs[0]) if packs else None

    def set_active_pack(self, pack_id: str) -> dict[str, Any]:
        with self._lock:
            for p in self._data.get("packs") or []:
                if p.get("id") == pack_id:
                    self._data["active_pack_id"] = pack_id
                    self._save_locked()
                    return {"ok": True, "active_pack_id": pack_id, "pack": dict(p)}
        return {"ok": False, "error": f"Pack '{pack_id}' not found"}

    def upsert_pack(self, payload: dict[str, Any]) -> dict[str, Any]:
        now_s = dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M VN")
        plat = str(payload.get("platform") or "instagram").strip().lower()
        if plat not in ("instagram", "tiktok", "dual"):
            plat = "instagram"
        account = norm_handle(str(payload.get("account") or "demo_skincare"))
        rule = get_channel_rule(str(payload.get("channel_rule") or account), platform=("tiktok" if plat == "tiktok" else "instagram"))

        with self._lock:
            packs = self._data.setdefault("packs", [])
            pid = str(payload.get("id") or "").strip() or f"pack_{uuid.uuid4().hex[:8]}"
            existing = next((p for p in packs if p.get("id") == pid), None)

            def _pick(key: str, default: Any = "") -> Any:
                if key in payload and payload[key] is not None:
                    return payload[key]
                if existing and key in existing:
                    return existing[key]
                return default

            base = build_post_pack(
                account=account,
                video=str(payload.get("video") or ""),
                cover=str(payload.get("cover") or ""),
                caption_line1=str(payload.get("caption_line1") or ""),
                hashtags=payload.get("hashtags"),
                caption=str(payload.get("caption") or ""),
                tiktok_caption=str(payload.get("tiktok_caption") or ""),
                tiktok_hashtags=payload.get("tiktok_hashtags") if "tiktok_hashtags" in payload else payload.get("hashtags"),
                node=str(payload.get("node") or rule.get("default_node") or ""),
                channel_rule=str(payload.get("channel_rule") or account),
                platform=plat,
                mode=str(payload.get("mode") or "draft"),
                add_ai_label=payload.get("add_ai_label"),
                audio_mode=str(payload.get("audio_mode") or "original"),
                audio_query=str(payload.get("audio_query") or ""),
                allow_off_hours=bool(payload.get("allow_off_hours", False)),
                stage=str(_pick("stage", "pc_raw")),
                audio_source=str(_pick("audio_source", "")),
                audio_track=str(_pick("audio_track", "")),
                audio_karaoke_checked=bool(_pick("audio_karaoke_checked", False)),
                title_status=str(_pick("title_status", "pending")),
                cover_set=bool(_pick("cover_set", False)),
                preview_9x16_ok=bool(_pick("preview_9x16_ok", False)),
                preview_image=str(_pick("preview_image", "")),
                ai_label_applied=_pick("ai_label_applied", None),
                draft_location=str(_pick("draft_location", "")),
                scheduled_time_vn=str(_pick("scheduled_time_vn", "")),
                handoff_note=str(_pick("handoff_note", "")),
                story_status=str(_pick("story_status", "none")),
                story_link=str(_pick("story_link", "")),
                story_note=str(_pick("story_note", "")),
                traffic=_pick("traffic", None),
                published_url=str(_pick("published_url", "")),
                published_at=str(_pick("published_at", "")),
            )
            base["id"] = pid
            base["title"] = str(payload.get("title") or "").strip() or (
                base["caption_line1"][:40] if base["caption_line1"] else (Path(base["video"]).stem if base["video"] else pid)
            )
            base["status"] = str(payload.get("status") or (existing.get("status") if existing else base["stage"]))
            base["updated_at"] = now_s
            base["created_at"] = existing.get("created_at", now_s) if existing else now_s

            if isinstance(payload.get("checklist"), list) and payload["checklist"]:
                base["checklist"] = payload["checklist"]
            elif existing and existing.get("platform") == plat and isinstance(existing.get("checklist"), list):
                base["checklist"] = existing["checklist"]
            else:
                base["checklist"] = default_checklist_for_platform(plat)

            if existing is not None:
                idx = packs.index(existing)
                packs[idx] = base
            else:
                packs.insert(0, base)
            self._data["active_pack_id"] = pid
            self._save_locked()
            return {"ok": True, "pack": dict(base)}

    def delete_pack(self, pack_id: str) -> dict[str, Any]:
        with self._lock:
            packs = self._data.get("packs") or []
            new_packs = [p for p in packs if p.get("id") != pack_id]
            if len(new_packs) == len(packs):
                return {"ok": False, "error": f"Pack '{pack_id}' not found"}
            self._data["packs"] = new_packs
            if self._data.get("active_pack_id") == pack_id:
                self._data["active_pack_id"] = new_packs[0]["id"] if new_packs else None
            self._save_locked()
            return {"ok": True, "deleted": pack_id, "active_pack_id": self._data.get("active_pack_id")}

    def toggle_checklist(self, pack_id: str, item_id: str, done: bool | None = None) -> dict[str, Any]:
        with self._lock:
            for p in self._data.get("packs") or []:
                if p.get("id") == pack_id:
                    for item in p.get("checklist") or []:
                        if item.get("id") == item_id:
                            item["done"] = (not bool(item.get("done"))) if done is None else bool(done)
                            p["updated_at"] = dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M VN")
                            self._save_locked()
                            return {"ok": True, "pack_id": pack_id, "item": dict(item), "checklist": list(p["checklist"])}
                    return {"ok": False, "error": f"Checklist item '{item_id}' not found"}
        return {"ok": False, "error": f"Pack '{pack_id}' not found"}

    def update_pack_progress(
        self,
        pack_id: str | None,
        updates: dict[str, Any],
        *,
        auto_checklist: bool = True,
        min_stage_only: bool = False,
    ) -> dict[str, Any]:
        """Single atomic bulk-update for Agent CLI & Phone quick-actions (~5ms, auto-syncs checklist)."""
        now_s = dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M VN")
        with self._lock:
            packs = self._data.get("packs") or []
            target = None
            if pack_id:
                target = next((p for p in packs if p.get("id") == pack_id), None)
            elif packs:
                aid = self._data.get("active_pack_id")
                target = next((p for p in packs if p.get("id") == aid), packs[0])
            if not target:
                return {"ok": False, "error": f"Pack '{pack_id or 'active'}' not found"}

            upd = dict(updates or {})
            if "stage" in upd and upd["stage"] in POST_STAGES:
                new_st = str(upd["stage"])
                cur_st = str(target.get("stage") or "pc_raw")
                if (not min_stage_only) or new_st == "blocked" or _STAGE_RANK.get(new_st, 0) >= _STAGE_RANK.get(cur_st, 0):
                    target["stage"] = new_st
                    target["status"] = new_st
                    if new_st == "published" and not target.get("published_at"):
                        target["published_at"] = now_s

            if "audio_source" in upd and upd["audio_source"] in AUDIO_SOURCES:
                target["audio_source"] = str(upd["audio_source"])
            if "audio_track" in upd and upd["audio_track"] is not None:
                target["audio_track"] = str(upd["audio_track"]).strip()
            if "audio_karaoke_checked" in upd and upd["audio_karaoke_checked"] is not None:
                target["audio_karaoke_checked"] = bool(upd["audio_karaoke_checked"])
            if "title_status" in upd and upd["title_status"] in TITLE_STATUSES:
                target["title_status"] = str(upd["title_status"])
            if "cover_set" in upd and upd["cover_set"] is not None:
                target["cover_set"] = bool(upd["cover_set"])
            if "preview_9x16_ok" in upd and upd["preview_9x16_ok"] is not None:
                target["preview_9x16_ok"] = bool(upd["preview_9x16_ok"])
            if "preview_image" in upd and upd["preview_image"] is not None:
                target["preview_image"] = str(upd["preview_image"]).strip()
            if "ai_label_applied" in upd:
                v = upd["ai_label_applied"]
                target["ai_label_applied"] = None if v is None else bool(v)
            if "draft_location" in upd and upd["draft_location"] is not None:
                target["draft_location"] = str(upd["draft_location"]).strip()
            if "scheduled_time_vn" in upd and upd["scheduled_time_vn"] is not None:
                target["scheduled_time_vn"] = str(upd["scheduled_time_vn"]).strip()
            if "handoff_note" in upd and upd["handoff_note"] is not None:
                target["handoff_note"] = str(upd["handoff_note"]).strip()
            if "story_status" in upd and upd["story_status"] in STORY_STATUSES:
                target["story_status"] = str(upd["story_status"])
            if "story_link" in upd and upd["story_link"] is not None:
                target["story_link"] = str(upd["story_link"]).strip()
            if "story_note" in upd and upd["story_note"] is not None:
                target["story_note"] = str(upd["story_note"]).strip()
            if "published_url" in upd and upd["published_url"] is not None:
                target["published_url"] = str(upd["published_url"]).strip()
            if "published_at" in upd and upd["published_at"] is not None:
                target["published_at"] = str(upd["published_at"]).strip()

            if isinstance(upd.get("traffic"), dict):
                cur_t = dict(target.get("traffic") or {"views": 0, "likes": 0, "saves": 0, "shares": 0, "link_clicks": 0, "us_pct": None, "status": "tracking", "note": ""})
                for k, v in upd["traffic"].items():
                    if v is None and k != "us_pct":
                        continue
                    if k in ("views", "likes", "saves", "shares", "link_clicks"):
                        cur_t[k] = int(v)
                    elif k == "us_pct":
                        cur_t[k] = None if (v is None or str(v) == "") else float(v)
                    elif k == "status" and str(v) in TRAFFIC_STATUSES:
                        cur_t[k] = str(v)
                    elif k == "note":
                        cur_t[k] = str(v)
                cur_t["updated_at"] = now_s
                target["traffic"] = cur_t

            # Explicit checklist bulk dict support (e.g. {"checklist_done": {"ios_safe": True, "vpn_us": True}})
            explicit_checks = dict(upd.get("checklist_done") or {}) if isinstance(upd.get("checklist_done"), dict) else {}
            if auto_checklist:
                st_rank = _STAGE_RANK.get(str(target.get("stage") or "pc_raw"), 0)
                if st_rank >= _STAGE_RANK["preflight_ok"]:
                    explicit_checks.setdefault("ios_safe", True)
                if target.get("preview_9x16_ok"):
                    explicit_checks.setdefault("ig_preview", True)
                if target.get("title_status") in ("lint_ok", "pasted_in_draft"):
                    explicit_checks.setdefault("tt_tags", True)
                    if target.get("cover_set") or not target.get("cover"):
                        explicit_checks.setdefault("ig_cover", True)
                if target.get("ai_label_applied") is not None:
                    explicit_checks.setdefault("ig_ai", True)
                    if target.get("ai_label_applied") is True:
                        explicit_checks.setdefault("tt_ai", True)
                if upd.get("account_verified") is True:
                    explicit_checks.setdefault("account_match", True)
                if upd.get("vpn_us_verified") is True:
                    explicit_checks.setdefault("vpn_us", True)
                if upd.get("tiktok_env_verified") is True:
                    explicit_checks.setdefault("tt_env", True)
                    explicit_checks.setdefault("vpn_us", True)
                if upd.get("golden_time_verified") is True:
                    explicit_checks.setdefault("golden_time", True)

            if explicit_checks:
                for item in target.get("checklist") or []:
                    iid = item.get("id")
                    if iid in explicit_checks:
                        item["done"] = bool(explicit_checks[iid])

            target["updated_at"] = now_s
            self._save_locked()
            return {"ok": True, "pack_id": target["id"], "pack": dict(target)}

    def write_pack_json(self, pack_id: str) -> Path | None:
        p = self.get_pack(pack_id)
        if not p:
            return None
        QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        out = QUEUE_DIR / f"{pack_id}.json"
        out.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
        return out


# --- PWA Assets, iOS .mobileconfig Web Clip & Windows Desktop App Installer --

def generate_pwa_icon_png(size: int = 180) -> bytes:
    """Return a crisp PNG app icon (180/192/512) for iOS Home Screen & Chrome/Edge PWA."""
    from icon_gen import ensure_icon

    ico_path = ensure_icon(APP_DIR / "ipad_remote.ico", force=False)
    png_src = ico_path.with_suffix(".png")
    if png_src.is_file():
        im = Image.open(png_src).convert("RGBA")
    else:
        im = Image.new("RGBA", (size, size), (14, 165, 233, 255))
    if im.size != (size, size):
        im = im.resize((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def render_pwa_manifest(name: str = "Apple Remote Studio", start_url: str = "/app") -> bytes:
    manifest = {
        "name": name,
        "short_name": "Remote Studio",
        "description": "Apple Remote Mesh v5 — IG Reels & TikTok US Post Hub, Media Sync, Caption & Phone Settings Audit",
        "start_url": start_url,
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#0b0e14",
        "theme_color": "#0b0e14",
        "icons": [
            {"src": "/app/icon-180.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
            {"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")


def render_ios_mobileconfig(app_url: str, label: str = "Remote Studio") -> bytes:
    """Generate a removable iOS Web Clip (.mobileconfig) that adds a fullscreen Home Screen icon."""
    icon_b64 = base64.b64encode(generate_pwa_icon_png(180)).decode("ascii")
    clip_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"apple-remote-clip:{app_url}")).upper()
    prof_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"apple-remote-prof:{app_url}")).upper()
    esc_url = html.escape(app_url)
    esc_lbl = html.escape(label)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>PayloadContent</key>
  <array>
    <dict>
      <key>FullScreen</key>
      <true/>
      <key>Icon</key>
      <data>{icon_b64}</data>
      <key>IgnoreManifestScope</key>
      <true/>
      <key>IsRemovable</key>
      <true/>
      <key>Label</key>
      <string>{esc_lbl}</string>
      <key>PayloadDescription</key>
      <string>Home Screen Mini App for Apple Remote Studio (Media, Caption, Checklist, IP &amp; Settings)</string>
      <key>PayloadDisplayName</key>
      <string>{esc_lbl}</string>
      <key>PayloadIdentifier</key>
      <string>com.hvstudio.appleremote.webclip.{clip_uuid}</string>
      <key>PayloadType</key>
      <string>com.apple.webClip.managed</string>
      <key>PayloadUUID</key>
      <string>{clip_uuid}</string>
      <key>PayloadVersion</key>
      <integer>1</integer>
      <key>Precomposed</key>
      <true/>
      <key>URL</key>
      <string>{esc_url}</string>
    </dict>
  </array>
  <key>PayloadDescription</key>
  <string>Installs the Apple Remote Studio Mini App icon on your Home Screen (0 expiry, removable anytime).</string>
  <key>PayloadDisplayName</key>
  <string>{esc_lbl} Mini App</string>
  <key>PayloadIdentifier</key>
  <string>com.hvstudio.appleremote.profile.{prof_uuid}</string>
  <key>PayloadOrganization</key>
  <string>Apple Remote Mesh</string>
  <key>PayloadRemovalDisallowed</key>
  <false/>
  <key>PayloadType</key>
  <string>Configuration</string>
  <key>PayloadUUID</key>
  <string>{prof_uuid}</string>
  <key>PayloadVersion</key>
  <integer>1</integer>
</dict>
</plist>
"""
    return xml.encode("utf-8")


def _find_chromium_browser() -> str | None:
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return shutil.which("msedge") or shutil.which("chrome")


def install_windows_desktop_mini_app(app_url: str, shortcut_name: str = "Apple Remote Studio.lnk") -> dict[str, Any]:
    """Create a 1-click Desktop Mini App shortcut launching Edge/Chrome in borderless --app= mode."""
    if os.name != "nt":
        return {"ok": False, "error": "Desktop shortcut installer is Windows-only"}
    browser = _find_chromium_browser()
    if not browser:
        return {"ok": False, "error": "Could not locate Microsoft Edge or Google Chrome on this PC"}
    try:
        from icon_gen import ensure_icon

        icon_path = ensure_icon(APP_DIR / "ipad_remote.ico", force=False)
        desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
        shortcut_path = desktop / shortcut_name
        profile_dir = BASE_DIR / "app_profile" / "studio_miniapp"
        profile_dir.mkdir(parents=True, exist_ok=True)
        args_str = f'--app="{app_url}" --user-data-dir="{profile_dir}" --window-size=1260,860'

        ps = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$s = $ws.CreateShortcut('{str(shortcut_path).replace(chr(39), chr(39)*2)}'); "
            f"$s.TargetPath = '{browser.replace(chr(39), chr(39)*2)}'; "
            f"$s.Arguments = '{args_str.replace(chr(39), chr(39)*2)}'; "
            f"$s.WorkingDirectory = '{str(BASE_DIR).replace(chr(39), chr(39)*2)}'; "
            f"$s.IconLocation = '{str(icon_path).replace(chr(39), chr(39)*2)},0'; "
            "$s.Description = 'Apple Remote Studio Mini App (IG & TikTok Hub)'; "
            "$s.Save()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0,
            timeout=15,
        )
        return {
            "ok": True,
            "shortcut_path": str(shortcut_path),
            "browser": browser,
            "app_url": app_url,
            "message": f"Đã tạo icon Mini App ngoài Desktop: {shortcut_path.name}",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to create Desktop shortcut: {exc}"}


def launch_windows_mini_app(app_url: str) -> dict[str, Any]:
    """Open Apple Remote Studio in standalone borderless --app= window mode (or default browser fallback)."""
    browser = _find_chromium_browser() if os.name == "nt" else None
    if browser:
        profile_dir = BASE_DIR / "app_profile" / "studio_miniapp"
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(
                [browser, f"--app={app_url}", f"--user-data-dir={profile_dir}", "--window-size=1260,860"],
                cwd=str(BASE_DIR),
            )
            return {"ok": True, "mode": "standalone_app", "browser": browser, "url": app_url}
        except Exception:
            pass
    import webbrowser

    webbrowser.open(app_url)
    return {"ok": True, "mode": "default_browser", "url": app_url}


def browse_local_file(kind: str = "video") -> dict[str, Any]:
    """Open native OS file picker dialog on the PC/Mac (loopback Studio UI only)."""
    if sys.platform == "darwin":
        prompt = "Chọn ảnh Cover 3:4" if kind == "cover" else "Chọn Video MP4"
        script = f'POSIX path of (choose file with prompt "{prompt}")'
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            chosen = (proc.stdout or "").strip()
            if proc.returncode != 0 or not chosen:
                return {"ok": False, "cancelled": True, "path": ""}
            return {"ok": True, "cancelled": False, "path": chosen}
        except Exception as exc:
            return {"ok": False, "error": f"macOS file picker error: {exc}"}
    if os.name != "nt":
        return {"ok": False, "error": "Native file picker is supported on Windows and macOS"}
    if kind == "cover":
        filt = "Images (*.jpg;*.jpeg;*.png;*.webp)|*.jpg;*.jpeg;*.png;*.webp|All files (*.*)|*.*"
        title = "Chọn ảnh Cover 3:4"
    else:
        filt = "Videos (*.mp4;*.mov;*.m4v)|*.mp4;*.mov;*.m4v|All files (*.*)|*.*"
        title = "Chọn Video MP4"
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$d = New-Object System.Windows.Forms.OpenFileDialog; "
        f"$d.Title = '{title}'; "
        f"$d.Filter = '{filt}'; "
        "$d.TopMost = $true; "
        "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($d.FileName) }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        chosen = proc.stdout.strip()
        if not chosen:
            return {"ok": False, "cancelled": True, "path": ""}
        return {"ok": True, "cancelled": False, "path": chosen}
    except Exception as exc:
        return {"ok": False, "error": f"File picker error: {exc}"}


# --- Studio Hub Orchestrator (Attached to Bridge & LAN Media Server) ---------

class StudioHub:
    """Shared controller powering both the PC Studio Mini App and Phone Home-Screen PWA."""

    def __init__(
        self,
        engine: Any,
        media_inbox: Any,
        *,
        queue_file: Path = QUEUE_FILE,
        registry_path: Path = ACCOUNT_REGISTRY_PATH,
        device_setup_path: Path = DEVICE_SETUP_PATH,
        previews_dir: Path = PREVIEWS_DIR,
        onboard_logs_dir: Path = ONBOARD_LOGS_DIR,
        shortcut_links_path: Path = SHORTCUT_LINKS_PATH,
    ) -> None:
        self.engine = engine
        self.media_inbox = media_inbox
        self.queue = PostQueueStore(queue_file=queue_file)
        self.registry_path = registry_path
        self.device_setup_path = device_setup_path
        self.previews_dir = previews_dir
        self.onboard_logs_dir = onboard_logs_dir
        self.shortcut_links_path = shortcut_links_path
        self._onboard_lock = threading.Lock()
        self._onboard_thread: threading.Thread | None = None
        self._onboard_cancel: threading.Event | None = None
        self._onboard_node: str = ""
        self._onboard_lines: list[str] = []

    def _is_onboard_running(self) -> bool:
        th = self._onboard_thread
        return bool(th is not None and th.is_alive())

    def current_node_id(self) -> str:
        prof = str(getattr(self.engine.config, "device_profile", "") or "").lower() if self.engine else ""
        return "home-ipad" if "ipad" in prof else "work-iphone"

    def save_preview_proof(self, pack_id: str | None, source: str | Path | Image.Image) -> str:
        """Save a lightweight JPEG Preview 9:16 proof screenshot for the Mini App."""
        try:
            self.previews_dir.mkdir(parents=True, exist_ok=True)
            pid = (pack_id or (self.queue.get_active_pack() or {}).get("id") or "latest").strip()
            safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in pid)[:48]
            fname = f"{safe_id}_preview.jpg"
            dest = self.previews_dir / fname
            if isinstance(source, Image.Image):
                im = source.convert("RGB")
            else:
                im = Image.open(Path(source)).convert("RGB")
            im.thumbnail((540, 960), Image.LANCZOS)
            im.save(dest, format="JPEG", quality=82, optimize=True)
            return fname
        except Exception:
            return ""

    def read_preview_file(self, filename: str) -> bytes | None:
        clean = Path(filename or "").name
        if not clean or clean != filename or not clean.lower().endswith((".jpg", ".jpeg", ".png")):
            return None
        p = self.previews_dir / clean
        if p.is_file():
            return p.read_bytes()
        return None

    def check_bio_link(self, handle: str) -> dict[str, Any]:
        """Live-check an account's Bio URL (HTTP status + final redirect) and persist into account_registry."""
        hk = norm_handle(handle)
        reg = load_account_registry(self.registry_path)
        rec = reg.get(hk) or {}
        url = str(rec.get("bio_link") or "").strip()
        now_s = dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M VN")
        if not url:
            return {"ok": False, "handle": hk, "error": "Chưa cấu hình Bio Link cho kênh này"}
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        t0 = time.monotonic()
        status_code = None
        final_url = url
        ok = False
        err = ""
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                url,
                method="GET",
                headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"},
            )
            with opener.open(req, timeout=8.0) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                final_url = str(resp.geturl() or url)
                ok = 200 <= status_code < 400
        except urllib.error.HTTPError as he:
            status_code = int(he.code)
            err = f"HTTP {he.code}"
        except Exception as exc:
            err = str(exc)
        ms = int(round((time.monotonic() - t0) * 1000))
        update_account_record(
            hk,
            {
                "bio_link": url,
                "bio_verified_ok": ok,
                "bio_status_code": status_code,
                "bio_checked_at": now_s,
            },
            path=self.registry_path,
        )
        return {
            "ok": ok,
            "handle": hk,
            "bio_link": url,
            "final_url": final_url,
            "status_code": status_code,
            "latency_ms": ms,
            "checked_at": now_s,
            "error": err,
        }

    def auto_record_event(self, event: str, data: dict[str, Any] | None = None) -> None:
        """Zero-effort automatic progress tracker invoked by Bridge endpoints & workflows."""
        info = data or {}
        pack_id = info.get("pack_id")
        try:
            if event == "media_upload":
                pf = info.get("preflight") or {}
                if pf.get("ok") is True:
                    self.queue.update_pack_progress(pack_id, {"stage": "preflight_ok"}, min_stage_only=True)
            elif event == "media_ack":
                self.queue.update_pack_progress(pack_id, {"stage": "photos_synced"}, min_stage_only=True)
            elif event == "preview_ok":
                upd: dict[str, Any] = {"preview_9x16_ok": True}
                img_src = info.get("image")
                if img_src is not None:
                    fname = self.save_preview_proof(pack_id, img_src)
                    if fname:
                        upd["preview_image"] = fname
                self.queue.update_pack_progress(pack_id, upd)
            elif event == "account_ok":
                self.queue.update_pack_progress(pack_id, {"account_verified": True})
            elif event == "tiktok_env_ok":
                self.queue.update_pack_progress(pack_id, {"tiktok_env_verified": True, "vpn_us_verified": True})
            elif event == "finalize_done":
                plat = str(info.get("platform") or "instagram")
                published = bool(info.get("published"))
                upd = {
                    "stage": "published" if published else "draft_saved",
                    "title_status": "pasted_in_draft",
                    "draft_location": "TikTok Drafts" if plat == "tiktok" else "IG Drafts",
                }
                if "ai_label_applied" in info:
                    upd["ai_label_applied"] = info["ai_label_applied"]
                if info.get("handoff_note"):
                    upd["handoff_note"] = info["handoff_note"]
                self.queue.update_pack_progress(pack_id, upd)
        except Exception:
            pass

    def render_app_html(self, *, client_mode: str = "pc") -> bytes:
        raw = STUDIO_HTML_PATH.read_text(encoding="utf-8") if STUDIO_HTML_PATH.is_file() else "<h1>studio_app.html missing</h1>"
        lan_ip = get_lan_ipv4()
        media_port = getattr(self.media_inbox, "lan_port", 18766)
        api_port = getattr(self.engine.config, "ai_port", 18768) if self.engine else 18768
        boot = {
            "client_mode": client_mode,
            "lan_ip": lan_ip,
            "media_port": media_port,
            "api_port": api_port,
            "phone_app_url": f"http://{lan_ip}:{media_port}/app",
            "pc_app_url": f"http://127.0.0.1:{api_port}/app",
            "mobileconfig_url": f"http://{lan_ip}:{media_port}/app/apple-remote-studio.mobileconfig",
            "device_name": getattr(self.engine.config, "ipad_name", "iPhone/iPad") if self.engine else "Device",
        }
        injected = raw.replace("__STUDIO_BOOT_JSON__", json.dumps(boot, ensure_ascii=False))
        return injected.encode("utf-8")

    def resolve_node_url(self, node_id_or_url: str | None) -> str:
        val = (node_id_or_url or "").strip()
        if val.startswith(("http://", "https://")):
            return val.rstrip("/")
        if val:
            nd = find_node(val)
            if nd is not None:
                return nd.normalized_url()
        port = getattr(self.engine.config, "ai_port", 18768) if self.engine else 18768
        return f"http://127.0.0.1:{port}"

    def get_phone_state(self) -> dict[str, Any]:
        """Safe payload served to the iPhone/iPad Home Screen PWA (no PC filesystem or HID write control)."""
        st = self.engine.get_ai_status_dict() if self.engine else {}
        manifest = self.media_inbox.manifest() if self.media_inbox else {}
        clip = self.media_inbox.get_clipboard() if self.media_inbox else {"text": ""}
        active = self.queue.get_active_pack()
        all_packs = self.queue.list_packs().get("packs") or []
        my_node = self.current_node_id()
        # Put active pack & this device's packs first for fast switching on Phone
        all_packs.sort(
            key=lambda x: (
                0 if (active and x.get("id") == active.get("id")) else 1,
                0 if x.get("node") == my_node else 1,
            )
        )
        safe_packs = []
        for x in all_packs:
            sx = {k: v for k, v in x.items() if k not in ("video", "cover")}
            sx["video_name"] = Path(str(x.get("video") or "")).name if x.get("video") else ""
            sx["cover_name"] = Path(str(x.get("cover") or "")).name if x.get("cover") else ""
            sx["preview_url"] = f"/hub/api/preview/{x['preview_image']}" if x.get("preview_image") else ""
            safe_packs.append(sx)

        ig_caption = ""
        tt_caption = ""
        validation = None
        safe_active = None
        if active:
            val = validate_post_pack(active, check_video=False, registry_path=self.registry_path)
            ig_caption = val.get("formatted_caption", "")
            tt_caption = val.get("formatted_tiktok_caption", "")
            validation = {
                "ok": val.get("ok"),
                "errors": val.get("errors"),
                "warnings": val.get("warnings"),
                "posting_window": val.get("posting_window"),
                "caption_ok": bool((val.get("caption_lint") or {}).get("ok")),
            }
            safe_active = next((x for x in safe_packs if x.get("id") == active.get("id")), None)
        reg = load_account_registry(self.registry_path)
        accounts = {h: check_account_readiness(h, path=self.registry_path) for h in sorted(reg.keys())}
        dev_setup = get_device_setup_status(
            my_node,
            profile_hint=str(st.get("device_profile") or ""),
            path=self.device_setup_path,
        )
        return {
            "ok": True,
            "version": APP_VERSION,
            "platform": os.name if os.name == "nt" else "darwin",
            "vn_time": dt.datetime.now(VN_TZ).strftime("%H:%M VN · %d/%m/%Y"),
            "node_id": my_node,
            "device": {
                "name": st.get("device_name"),
                "profile": st.get("device_profile"),
                "mode": st.get("mode"),
                "hid_subscribed": st.get("hid_subscribed"),
                "hid_keyboard_subscribed": st.get("hid_keyboard_subscribed"),
                "airplay_window": st.get("airplay_window"),
                "stream_state": st.get("stream_state"),
                "capture_size": st.get("capture_size"),
                "v4_guards": st.get("v4_guards", True),
            },
            "active_pack": safe_active,
            "packs": safe_packs,
            "ig_caption": ig_caption or clip.get("text", ""),
            "tt_caption": tt_caption or clip.get("text", ""),
            "clipboard_text": clip.get("text", ""),
            "validation": validation,
            "media": {
                "count": manifest.get("total_count", 0),
                "pending_count": manifest.get("pending_count", 0),
                "files": manifest.get("files", []),
                "manifest_url": manifest.get("pending_manifest_url"),
                "shortcut_page_url": manifest.get("shortcut_page_url"),
                "lan_ip": manifest.get("lan_ip"),
                "media_port": manifest.get("media_port"),
            },
            "accounts": accounts,
            "device_setup": dev_setup,
            "onboard_latest": load_latest_onboard_log(my_node, logs_dir=self.onboard_logs_dir),
            "onboard_running": self._is_onboard_running(),
            "shortcut_links": load_shortcut_links(self.shortcut_links_path),
        }

    def get_pc_state(self) -> dict[str, Any]:
        """Full PC Studio Hub payload: Queue + Accounts + Device Setups + Rules + Local Status + Fleet."""
        q = self.queue.list_packs()
        for p in q.get("packs") or []:
            p["preview_url"] = f"/hub/api/preview/{p['preview_image']}" if p.get("preview_image") else ""
        reg = load_account_registry(self.registry_path)
        accounts = {h: check_account_readiness(h, path=self.registry_path) for h in sorted(reg.keys())}
        nodes = [n.__dict__ for n in load_fleet()]
        node_ids = sorted(set([n["id"] for n in nodes] + list(load_device_setup(self.device_setup_path).keys())))
        device_setups = {nid: get_device_setup_status(nid, path=self.device_setup_path) for nid in node_ids}
        local_st = self.engine.get_ai_status_dict() if self.engine else {}
        lan_ip = get_lan_ipv4()
        media_port = getattr(self.media_inbox, "lan_port", 18766)
        api_port = getattr(self.engine.config, "ai_port", 18768) if self.engine else 18768
        rules = load_channel_rules()
        # Live golden windows for key channels
        windows = {}
        for h_key in sorted(reg.keys())[:4]:
            windows[h_key] = check_posting_window(get_channel_rule(h_key))
        if not windows:
            windows = {
                "demo_shop": check_posting_window(get_channel_rule("demo_shop")),
                "demo_skincare": check_posting_window(get_channel_rule("demo_skincare")),
            }
        return {
            "ok": True,
            "version": APP_VERSION,
            "platform": os.name if os.name == "nt" else "darwin",
            "vn_time": dt.datetime.now(VN_TZ).strftime("%H:%M VN · %d/%m/%Y"),
            "queue": q,
            "accounts": accounts,
            "device_setups": device_setups,
            "fleet_nodes": nodes,
            "channel_rules": sorted(rules.keys()),
            "golden_windows": windows,
            "local_bridge": local_st,
            "onboard_latest": load_latest_onboard_log(self.current_node_id(), logs_dir=self.onboard_logs_dir),
            "onboard_running": self._is_onboard_running(),
            "onboard_running_node": self._onboard_node if self._is_onboard_running() else "",
            "onboard_live_lines": list(self._onboard_lines[-30:]),
            "onboard_history": list_onboard_logs(limit=8, logs_dir=self.onboard_logs_dir),
            "shortcut_links": load_shortcut_links(self.shortcut_links_path),
            "urls": {
                "pc_app": f"http://127.0.0.1:{api_port}/app",
                "tailscale_app": f"http://{local_st.get('tailscale_ip')}:{api_port}/app" if local_st.get("tailscale_ip") else "",
                "phone_app": f"http://{lan_ip}:{media_port}/app",
                "mobileconfig": f"http://{lan_ip}:{media_port}/app/apple-remote-studio.mobileconfig",
                "lan_ip": lan_ip,
                "tailscale_ip": local_st.get("tailscale_ip") or "",
                "media_port": media_port,
            },
        }

    def get_onboard_status(self, node_id: str | None = None) -> dict[str, Any]:
        nid = (node_id or "").strip() or self.current_node_id()
        running = self._is_onboard_running()
        return {
            "ok": True,
            "node": nid,
            "running": running,
            "running_node": self._onboard_node if running else "",
            "cancel_requested": bool(self._onboard_cancel and self._onboard_cancel.is_set()) if running else False,
            "live_lines": list(self._onboard_lines[-40:]),
            "latest": load_latest_onboard_log(nid, logs_dir=self.onboard_logs_dir),
            "history": list_onboard_logs(limit=10, logs_dir=self.onboard_logs_dir),
            "shortcut_links": load_shortcut_links(self.shortcut_links_path),
        }

    def start_onboard_job(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Launch the 7-step device onboarding workflow asynchronously from the UI (1 click, zero CLI)."""
        body = payload or {}
        nid = str(body.get("node") or "").strip() or self.current_node_id()
        with self._onboard_lock:
            if self._is_onboard_running():
                return {
                    "ok": False,
                    "running": True,
                    "node": self._onboard_node,
                    "error": f"Đang chạy cài máy trên {self._onboard_node}. Hãy đợi xong hoặc bấm Dừng.",
                }
            cancel_ev = threading.Event()
            self._onboard_cancel = cancel_ev
            self._onboard_node = nid
            self._onboard_lines = [f"🚀 Bắt đầu cài máy tự động trên {nid}..."]
            base_url = self.resolve_node_url(nid)

            def _emit(line: str) -> None:
                self._onboard_lines.append(str(line))
                if len(self._onboard_lines) > 80:
                    self._onboard_lines = self._onboard_lines[-80:]

            def _worker() -> None:
                try:
                    run_device_onboard(
                        base_url,
                        node=nid,
                        device_name=str(body.get("name") or "").strip(),
                        pin=str(body.get("pin") or "").strip(),
                        platform=str(body.get("platform") or "tiktok").strip().lower(),
                        account=str(body.get("account") or "").strip(),
                        proxy_ip=str(body.get("proxy_ip") or "").strip(),
                        from_step=str(body.get("from_step") or "").strip(),
                        dry_run=bool(body.get("dry_run", False)),
                        logs_dir=self.onboard_logs_dir,
                        shortcut_links_path=self.shortcut_links_path,
                        device_setup_path=self.device_setup_path,
                        printer=_emit,
                        cancel_event=cancel_ev,
                    )
                except Exception as exc:
                    _emit(f"❌ Lỗi ngoài dự kiến: {exc}")

            th = threading.Thread(target=_worker, name=f"onboard-{nid}", daemon=True)
            self._onboard_thread = th
            th.start()
        return {"ok": True, "started": True, "running": True, "node": nid}

    def stop_onboard_job(self) -> dict[str, Any]:
        with self._onboard_lock:
            if not self._is_onboard_running():
                return {"ok": True, "running": False, "message": "Không có tiến trình cài máy nào đang chạy."}
            if self._onboard_cancel is not None:
                self._onboard_cancel.set()
            self._onboard_lines.append("⏹ Đang yêu cầu dừng an toàn sau bước hiện tại...")
            return {"ok": True, "running": True, "stopping": True, "node": self._onboard_node}

    def run_onboard_preflight_node(self, node_id_or_url: str | None = None) -> dict[str, Any]:
        nid = (node_id_or_url or "").strip() or self.current_node_id()
        base_url = self.resolve_node_url(nid)
        return run_onboard_preflight(
            base_url,
            node=nid,
            logs_dir=self.onboard_logs_dir,
            shortcut_links_path=self.shortcut_links_path,
        )

    def get_shortcut_links(self) -> dict[str, Any]:
        return {"ok": True, "shortcut_links": load_shortcut_links(self.shortcut_links_path)}

    def update_shortcut_links(self, payload: dict[str, Any]) -> dict[str, Any]:
        saved = save_shortcut_links(payload, path=self.shortcut_links_path)
        return {"ok": True, "shortcut_links": saved}

    def probe_fleet(self) -> dict[str, Any]:
        probed = probe_fleet_parallel(timeout=2.5)
        items = []
        for item in probed:
            n = item["node"]
            st = item.get("status") or {}
            m = item.get("media") or {}
            items.append({
                "id": n.id,
                "name": n.name,
                "bridge_url": n.bridge_url,
                "profile": st.get("device_profile") or n.profile,
                "online": item["online"],
                "latency_ms": item["latency_ms"],
                "mode": st.get("mode"),
                "device_name": st.get("device_name") or n.name,
                "hid_subscribed": st.get("hid_subscribed", 0),
                "hid_keyboard_subscribed": st.get("hid_keyboard_subscribed", 0),
                "airplay_window": bool(st.get("airplay_window")),
                "stream_state": st.get("stream_state"),
                "video_size": st.get("video_size") or "",
                "capture_size": st.get("capture_size") or "",
                "v4_guards": bool(st.get("v4_guards")),
                "media_count": m.get("total_count", 0),
                "error": item.get("error"),
            })
        return {"ok": True, "nodes": items}

    def lint_pack_payload(self, pack: dict[str, Any], *, fix_video: bool = False) -> dict[str, Any]:
        return validate_post_pack(pack, fix_video=fix_video, check_video=True, registry_path=self.registry_path)

    def preflight_video_path(self, path: str, *, fix: bool = False) -> dict[str, Any]:
        if fix:
            return ensure_ios_safe_video(path)
        pr = probe_video(path)
        sf = check_ios_reel_safety(pr) if pr.get("ok") else {"safe": False, "issues": [pr.get("error", "probe failed")], "warnings": []}
        return {"ok": bool(sf.get("safe")), "path": path, "probe": pr, "safety": sf}

    def stage_pack_to_node(
        self,
        pack_id: str,
        *,
        target_node: str | None = None,
        target_platform: str | None = None,
        fix_video: bool = True,
    ) -> dict[str, Any]:
        pack = self.queue.get_pack(pack_id)
        if not pack:
            return {"ok": False, "error": f"Pack '{pack_id}' not found"}
        plat = (target_platform or str(pack.get("platform") or "instagram")).strip().lower()
        val = validate_post_pack(pack, fix_video=fix_video, check_video=True, target_platform=plat, registry_path=self.registry_path)
        if not val["ok"]:
            return {"ok": False, "stage": "lint", "validation": val, "error": "; ".join(val["errors"])}

        # Persist auto-fixed video path back to queue
        if val.get("resolved_video") and val["resolved_video"] != pack.get("video"):
            pack["video"] = val["resolved_video"]

        base_url = self.resolve_node_url(target_node or pack.get("node"))
        files: list[Path] = [Path(val["resolved_video"])]
        if pack.get("cover"):
            files.append(Path(str(pack["cover"])).expanduser().resolve())

        uploaded = []
        for idx, fp in enumerate(files):
            code, ures = _http_upload_file(base_url, fp, clear=(idx == 0))
            if code != 200 or not ures.get("ok"):
                return {"ok": False, "stage": "upload", "target_url": base_url, "error": ures.get("error", f"HTTP {code}")}
            uploaded.append({"filename": ures.get("filename"), "size": ures.get("size")})

        cap_text = val["formatted_tiktok_caption"] if plat == "tiktok" else val["formatted_caption"]
        code_c, clip_res = _http_json(base_url, "POST", "/clipboard", {"text": cap_text})
        if code_c != 200 or not clip_res.get("ok"):
            return {"ok": False, "stage": "clipboard", "error": clip_res.get("error", f"HTTP {code_c}")}

        pack["status"] = "staged"
        pack["stage"] = "preflight_ok"
        pack["title_status"] = "lint_ok"
        self.queue.upsert_pack(pack)
        self.queue.update_pack_progress(pack_id, {"stage": "preflight_ok", "title_status": "lint_ok"}, min_stage_only=True)
        return {
            "ok": True,
            "stage": "staged",
            "pack_id": pack_id,
            "target_url": base_url,
            "platform": plat,
            "uploaded": uploaded,
            "clipboard": clip_res,
            "validation": val,
        }

    def live_audit_device(self, node_id_or_url: str | None, *, account: str = "") -> dict[str, Any]:
        """Comprehensive 1-click check of Phone Connection + Live Screen Settings + Account Checklist."""
        base_url = self.resolve_node_url(node_id_or_url)
        t0 = time.monotonic()
        code, st = _http_json(base_url, "GET", "/status", timeout=8.0)
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if code != 200 or not st.get("ok"):
            return {"ok": False, "online": False, "target_url": base_url, "error": st.get("error", f"Bridge HTTP {code}")}

        checks: list[dict[str, Any]] = [
            {"id": "bridge", "label": "Bridge API & v4/v5 Guards", "ok": bool(st.get("v4_guards")), "detail": f"{latency_ms}ms · {st.get('device_name')} ({st.get('device_profile')})"},
            {"id": "hid", "label": "Bluetooth BLE HID (4/4 Reports)", "ok": int(st.get("hid_subscribed") or 0) > 0, "detail": f"reports={st.get('hid_reports')} · mode={st.get('input_mode_active')}"},
            {"id": "hid_kb", "label": "BLE HID Keyboard (ID5 — Gõ/Dán 1.5s)", "ok": int(st.get("hid_keyboard_subscribed") or 0) > 0, "detail": "Sẵn sàng" if int(st.get("hid_keyboard_subscribed") or 0) > 0 else "Chưa bật (đang dùng Clipboard/ảo)"},
            {"id": "airplay", "label": "AirPlay Mirror & Độ nét OCR", "ok": bool(st.get("airplay_window")) and bool(st.get("stream_healthy")), "detail": f"state={st.get('stream_state')} · video={st.get('video_size') or 'off'} · capture={st.get('capture_size') or '-'}"},
        ]

        live_screen = None
        tiktok_env = None
        account_live = None
        if st.get("airplay_window"):
            _cs, scr = _http_json(base_url, "GET", "/guard/screen?fresh=1", timeout=18.0)
            live_screen = scr
            modal = (scr or {}).get("blocking_modal") or {}
            checks.append({
                "id": "blocking_modal",
                "label": "Không có Popup TCC / Software Update chặn máy",
                "ok": not bool(modal.get("blocked")),
                "detail": "Sạch 0 popup" if not modal.get("blocked") else f"BỊ CHẶN: {modal.get('kind')} — {modal.get('title')}",
            })
            ocr_lines = ((scr or {}).get("ocr") or {}).get("lines") or []
            joined = " ".join(str(ln.get("text", "")).lower() for ln in ocr_lines)
            has_vpn = "vpn" in joined
            has_no_sim = "no sim" in joined
            checks.append({
                "id": "status_vpn",
                "label": "Thanh trạng thái iOS (NO SIM · VPN)",
                "ok": has_vpn,
                "detail": f"NO SIM={'OK' if has_no_sim else '?'} · VPN={'ON' if has_vpn else 'Không thấy trên status bar'}",
            })
            _ct, tt = _http_json(base_url, "GET", "/guard/tiktok_env?fresh=0", timeout=12.0)
            tiktok_env = (tt or {}).get("tiktok_env")
            if tiktok_env is not None:
                checks.append({
                    "id": "us_locale",
                    "label": "Kiểm tra dấu hiệu vùng Mỹ / không rò VN",
                    "ok": bool(tiktok_env.get("ok")),
                    "detail": (
                        f"US={tiktok_env.get('us_signals')} · VN_leaks={tiktok_env.get('vn_leaks')}"
                        if tiktok_env.get("ok")
                        else str(tiktok_env.get("error"))
                    ),
                })
            if account:
                others = [h for h in load_account_registry(self.registry_path).keys() if h != norm_handle(account)]
                _ca, account_live = _http_json(
                    base_url,
                    "POST",
                    "/guard/assert_account",
                    {"expected": norm_handle(account), "known_other_handles": others, "fresh": False},
                    timeout=10.0,
                )
                checks.append({
                    "id": "live_handle",
                    "label": f"Xác nhận đang mở đúng @{norm_handle(account)}",
                    "ok": bool(account_live.get("ok")),
                    "detail": "Khớp 100%" if account_live.get("ok") else str(account_live.get("error")),
                })

        acct_reg = check_account_readiness(account, path=self.registry_path) if account else None
        return {
            "ok": True,
            "online": True,
            "target_url": base_url,
            "latency_ms": latency_ms,
            "status": st,
            "checks": checks,
            "tiktok_env": tiktok_env,
            "account_live": account_live,
            "account_registry": acct_reg,
        }

    def run_device_action(self, node_id_or_url: str | None, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        base_url = self.resolve_node_url(node_id_or_url)
        body = payload or {}
        act = (action or "").strip().lower()
        if act == "select_device":
            target = str(body.get("target") or body.get("device") or "").strip()
            _, r = _http_json(base_url, "POST", "/device", {"device": target}, timeout=12.0)
            return r
        if act == "smart_connect":
            _, st = _http_json(base_url, "GET", "/status", timeout=8.0)
            if st.get("airplay_window"):
                _, r = _http_json(base_url, "POST", "/restart_airplay", {}, timeout=25.0)
                return r
            if st.get("mode") != "remote":
                _http_json(base_url, "POST", "/mode", {"mode": "remote"}, timeout=15.0)
                time.sleep(1.5)
            _, r = _http_json(base_url, "POST", "/auto_mirror", {}, timeout=35.0)
            return r
        if act == "mode_remote":
            _, r = _http_json(base_url, "POST", "/mode", {"mode": "remote"}, timeout=15.0)
            return r
        if act == "mode_charging":
            _, r = _http_json(base_url, "POST", "/mode", {"mode": "charging"}, timeout=15.0)
            return r
        if act == "auto_mirror":
            _, r = _http_json(base_url, "POST", "/auto_mirror", {}, timeout=35.0)
            return r
        if act == "restart_airplay":
            _, r = _http_json(base_url, "POST", "/restart_airplay", body, timeout=25.0)
            return r
        if act == "wake":
            _, r = _http_json(base_url, "POST", "/wake", {}, timeout=12.0)
            return r
        if act == "home":
            _, r = _http_json(base_url, "POST", "/home", {}, timeout=15.0)
            return r
        if act == "media_clear":
            _, r = _http_json(base_url, "POST", "/media/clear", {}, timeout=12.0)
            return r
        if act == "guard_qa":
            return run_ig_guard_qa(base_url, str(body.get("account") or ""), check_preview=bool(body.get("check_preview", True)), registry_path=self.registry_path)
        if act == "tiktok_check_env":
            return run_tiktok_check_env(base_url, expected_account=str(body.get("account") or ""), registry_path=self.registry_path)
        if act in ("ig_finalize", "tiktok_finalize"):
            pack_id = str(body.get("pack_id") or "")
            pfile = self.queue.write_pack_json(pack_id)
            if not pfile:
                return {"ok": False, "error": f"Pack '{pack_id}' not found"}
            if act == "ig_finalize":
                res = run_ig_finalize_reel(
                    base_url,
                    pfile,
                    skip_caption=bool(body.get("skip_caption", False)),
                    skip_ai_label=bool(body.get("skip_ai_label", False)),
                    confirm_publish=bool(body.get("confirm_publish", False)),
                    allow_off_hours=bool(body.get("allow_off_hours", False)),
                    registry_path=self.registry_path,
                )
                if res.get("ok"):
                    self.auto_record_event("finalize_done", {"pack_id": pack_id, "platform": "instagram", "published": bool(body.get("confirm_publish", False))})
                return res
            res = run_tiktok_finalize(
                base_url,
                pfile,
                skip_caption=bool(body.get("skip_caption", False)),
                skip_ai_label=bool(body.get("skip_ai_label", False)),
                confirm_publish=bool(body.get("confirm_publish", False)),
                allow_off_hours=bool(body.get("allow_off_hours", False)),
                registry_path=self.registry_path,
            )
            if res.get("ok"):
                self.auto_record_event("finalize_done", {"pack_id": pack_id, "platform": "tiktok", "published": bool(body.get("confirm_publish", False))})
            return res
        return {"ok": False, "error": f"Unsupported action: {act!r}"}
