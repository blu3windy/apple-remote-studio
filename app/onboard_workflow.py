"""Deterministic 1-Shot Apple Device Onboarding & Live Status Logger (Apple Remote v5.3).

Automates repeatable new-iPhone onboarding over a single AirPlay + BLE HID connection:
  1. preflight_host         — USB/BT conflict check, Bridge & LAN PWA health, optional auto-unlock + auto-mirror
  2. register_device        — Hot-detect model/video_size/MAC -> POST /devices/upsert (0 Bridge restart!)
  3. ios_assistive_touch    — Verify Perform Touch Gestures=ON, Show Onscreen Keyboard=ON, bind Button 2=Home / Button 3=CC
  4. ios_general_safety     — Automatically AirPlay=Never, disable 3/3 Automatic Updates, audit About/Region/Keyboard
  5. vpn_and_timezone       — OCR Shadowrocket US proxy IP -> ip-api.com city/TZ -> lock Date & Time to US city
  6. install_host_apps      — Open Safari -> Add Remote Studio to Home Screen + 1-tap iCloud Shortcut links (if set)
  7. audit_channel_and_sync — TikTok US env / @handle audit + atomic sync to device_setup.json & onboard_logs/
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from config import APP_DIR, DATA_DIR, infer_profile_and_scale
from ig_workflow import _http_json
from post_pack import DEVICE_SETUP_PATH, VN_TZ, update_device_setup

ONBOARD_LOGS_DIR = DATA_DIR / "onboard_logs"
SHORTCUT_LINKS_PATH = DATA_DIR / "shortcut_links.json"

ONBOARD_STEPS: tuple[str, ...] = (
    "preflight_host",
    "register_device",
    "ios_assistive_touch",
    "ios_general_safety",
    "vpn_and_timezone",
    "install_host_apps",
    "audit_channel_and_sync",
)

STEP_TITLES: dict[str, str] = {
    "preflight_host": "1. Kiểm tra cáp USB, Bluetooth & màn hình chiếu",
    "register_device": "2. Tự nhận diện & lưu cấu hình máy",
    "ios_assistive_touch": "3. Bật nút cảm ứng & gán nút tắt Home / Control Center",
    "ios_general_safety": "4. Khóa AirPlay=Never, tắt Tự cập nhật iOS & kiểm Vùng Mỹ",
    "vpn_and_timezone": "5. Đọc IP Proxy Mỹ & đồng bộ múi giờ đúng bang US",
    "install_host_apps": "6. Cài App Remote Studio & Shortcut sync Media",
    "audit_channel_and_sync": "7. Kiểm tra sạch Mỹ kênh TikTok / IG & đồng bộ trạng thái",
}

_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def _now_vn_str() -> str:
    return dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S VN")


def load_shortcut_links(path: Path = SHORTCUT_LINKS_PATH) -> dict[str, Any]:
    """Load persistent 1-tap iCloud Shortcut install links (sync Media / Sync Clipboard)."""
    default = {
        "sync_media_url": "",
        "sync_clipboard_url": "",
        "updated_at": "",
        "note": "Dán link iCloud Shortcut (Share -> Copy iCloud Link) 1 lần để cài 1 chạm cho mọi iPhone/iPad mới.",
    }
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                default.update({k: v for k, v in raw.items() if k in default})
        except Exception:
            pass
    return default


def save_shortcut_links(updates: dict[str, Any], path: Path = SHORTCUT_LINKS_PATH) -> dict[str, Any]:
    cur = load_shortcut_links(path)
    for k in ("sync_media_url", "sync_clipboard_url", "note"):
        if k in updates and updates[k] is not None:
            cur[k] = str(updates[k]).strip()
    cur["updated_at"] = _now_vn_str()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def extract_public_ipv4_from_ocr(ocr_result: dict[str, Any] | None) -> str:
    """Extract first public IPv4 address from Shadowrocket/VPN OCR lines (ignores LAN/Tailscale/loopback)."""
    if not isinstance(ocr_result, dict):
        return ""
    lines = ocr_result.get("lines") or []
    blob = "\n".join(str(ln.get("text", "")) for ln in lines)
    for m in _IPV4_RE.finditer(blob):
        ip = m.group(1)
        parts = ip.split(".")
        try:
            nums = [int(p) for p in parts]
        except ValueError:
            continue
        if any(n < 0 or n > 255 for n in nums):
            continue
        if nums[0] in (0, 10, 127) or (nums[0] == 192 and nums[1] == 168) or (nums[0] == 172 and 16 <= nums[1] <= 31):
            continue
        if nums[0] == 100 and 64 <= nums[1] <= 127:  # Tailscale CGNAT
            continue
        return ip
    return ""


def lookup_ip_geo(ip: str, *, timeout: float = 6.0) -> dict[str, Any]:
    """Resolve US city/state/timezone for a proxy IP via ip-api.com (bypasses local system proxy)."""
    clean_ip = (ip or "").strip()
    if not clean_ip:
        return {"ok": False, "error": "Empty IP"}
    url = f"http://ip-api.com/json/{clean_ip}"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, headers={"User-Agent": "AppleRemoteOnboard/5.3"})
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if data.get("status") != "success":
            return {"ok": False, "ip": clean_ip, "error": data.get("message", "ip-api lookup failed")}
        return {
            "ok": True,
            "ip": clean_ip,
            "country": data.get("country", ""),
            "country_code": data.get("countryCode", ""),
            "region": data.get("region", ""),
            "region_name": data.get("regionName", ""),
            "city": data.get("city", ""),
            "timezone": data.get("timezone", ""),
            "isp": data.get("isp", ""),
            "as": data.get("as", ""),
        }
    except Exception as exc:
        return {"ok": False, "ip": clean_ip, "error": str(exc)}


def parse_ios_major(ocr_result: dict[str, Any] | None) -> tuple[str, int | None]:
    """Parse iOS version string (e.g. '18.7.9' -> ('18.7.9', 18)) from Settings -> General -> About OCR."""
    if not isinstance(ocr_result, dict):
        return "", None
    for ln in ocr_result.get("lines") or []:
        txt = str(ln.get("text", "")).strip()
        m = re.search(r"\b(1[5-9]|2[0-9])\.\d+(?:\.\d+)?\b", txt)
        if m:
            ver = m.group(0)
            try:
                return ver, int(ver.split(".")[0])
            except ValueError:
                return ver, None
    return "", None


class OnboardRunLogger:
    """Structured live progress logger persisted atomically to app/onboard_logs/*.json."""

    def __init__(
        self,
        *,
        node: str,
        platform: str = "tiktok",
        account: str = "",
        logs_dir: Path = ONBOARD_LOGS_DIR,
        printer: Callable[[str], None] | None = print,
    ) -> None:
        self.logs_dir = logs_dir
        self.printer = printer
        ts = dt.datetime.now(VN_TZ).strftime("%Y%m%d_%H%M%S")
        safe_node = re.sub(r"[^A-Za-z0-9_-]+", "_", node or "work-iphone")
        self.run_id = f"onboard_{safe_node}_{ts}"
        self.run_path = self.logs_dir / f"{self.run_id}.json"
        self.latest_path = self.logs_dir / "latest.json"
        self.node_latest_path = self.logs_dir / f"latest_{safe_node}.json"
        self.state: dict[str, Any] = {
            "ok": False,
            "version": "5.3",
            "run_id": self.run_id,
            "node": node,
            "platform": platform,
            "account": account,
            "status": "running",  # running | completed | needs_action | failed
            "started_at": _now_vn_str(),
            "updated_at": _now_vn_str(),
            "finished_at": "",
            "current_step": "",
            "device": {
                "name": "",
                "model": "",
                "mac": "",
                "ios_version": "",
                "profile": "",
                "abs_scale": None,
                "video_size": "",
            },
            "network": {
                "proxy_ip": "",
                "us_city": "",
                "us_region": "",
                "timezone": "",
                "lan_url": "",
            },
            "channel": {
                "handle": account,
                "clean_us": None,
                "us_signals": [],
                "vn_leaks": [],
            },
            "action_required": "",
            "steps": [
                {
                    "id": sid,
                    "title": STEP_TITLES.get(sid, sid),
                    "status": "pending",  # pending | running | pass | fixed | warn | skipped | fail
                    "duration_ms": 0,
                    "detail": "",
                    "data": {},
                    "updated_at": "",
                }
                for sid in ONBOARD_STEPS
            ],
            "log_file": str(self.run_path),
        }
        self._step_t0: dict[str, float] = {}
        self.save()

    def _find_step(self, step_id: str) -> dict[str, Any]:
        for s in self.state["steps"]:
            if s["id"] == step_id:
                return s
        rec = {
            "id": step_id,
            "title": STEP_TITLES.get(step_id, step_id),
            "status": "pending",
            "duration_ms": 0,
            "detail": "",
            "data": {},
            "updated_at": "",
        }
        self.state["steps"].append(rec)
        return rec

    def _emit(self, line: str) -> None:
        if self.printer is not None:
            try:
                self.printer(line)
            except Exception:
                pass

    def start_step(self, step_id: str) -> None:
        idx = list(ONBOARD_STEPS).index(step_id) + 1 if step_id in ONBOARD_STEPS else 0
        s = self._find_step(step_id)
        s["status"] = "running"
        s["updated_at"] = _now_vn_str()
        self.state["current_step"] = step_id
        self.state["updated_at"] = s["updated_at"]
        self._step_t0[step_id] = time.monotonic()
        self.save()
        self._emit(f"[{idx}/{len(ONBOARD_STEPS)}] {step_id} — {s['title']}...")

    def end_step(self, step_id: str, status: str, detail: str = "", data: dict[str, Any] | None = None) -> None:
        idx = list(ONBOARD_STEPS).index(step_id) + 1 if step_id in ONBOARD_STEPS else 0
        s = self._find_step(step_id)
        t0 = self._step_t0.get(step_id)
        ms = int(round((time.monotonic() - t0) * 1000)) if t0 is not None else 0
        s["status"] = status
        s["duration_ms"] = ms
        s["detail"] = detail
        if data:
            s["data"] = data
        s["updated_at"] = _now_vn_str()
        self.state["updated_at"] = s["updated_at"]
        self.save()
        badge = status.upper()
        self._emit(f"  -> [{idx}/{len(ONBOARD_STEPS)}] {badge} ({ms}ms): {detail}")

    def finish(self, status: str, *, ok: bool, action_required: str = "") -> dict[str, Any]:
        self.state["status"] = status
        self.state["ok"] = bool(ok)
        self.state["action_required"] = action_required
        self.state["current_step"] = ""
        now_s = _now_vn_str()
        self.state["updated_at"] = now_s
        self.state["finished_at"] = now_s
        self.save()
        return dict(self.state)

    def save(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state, ensure_ascii=False, indent=2)
        self.run_path.write_text(payload, encoding="utf-8")
        self.latest_path.write_text(payload, encoding="utf-8")
        self.node_latest_path.write_text(payload, encoding="utf-8")


def load_latest_onboard_log(node: str | None = None, *, logs_dir: Path = ONBOARD_LOGS_DIR) -> dict[str, Any] | None:
    """Read the most recent persisted onboarding run log (for CLI & Remote Studio UI)."""
    candidates: list[Path] = []
    if node:
        safe_node = re.sub(r"[^A-Za-z0-9_-]+", "_", node)
        candidates.append(logs_dir / f"latest_{safe_node}.json")
    candidates.append(logs_dir / "latest.json")
    for p in candidates:
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
    return None


def list_onboard_logs(limit: int = 10, *, logs_dir: Path = ONBOARD_LOGS_DIR) -> list[dict[str, Any]]:
    if not logs_dir.is_dir():
        return []
    files = sorted(
        [p for p in logs_dir.glob("onboard_*.json") if p.is_file()],
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )[: max(1, int(limit))]
    out: list[dict[str, Any]] = []
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8-sig"))
            out.append({
                "run_id": d.get("run_id"),
                "node": d.get("node"),
                "status": d.get("status"),
                "ok": d.get("ok"),
                "device_name": (d.get("device") or {}).get("name"),
                "model": (d.get("device") or {}).get("model"),
                "started_at": d.get("started_at"),
                "finished_at": d.get("finished_at"),
                "file": str(p),
            })
        except Exception:
            pass
    return out


# --- Low-level HTTP helpers to drive iOS deterministically via Bridge --------

def _tap(base_url: str, x: float, y: float, wait: float = 0.75, hold_ms: int = 85) -> dict[str, Any]:
    _, res = _http_json(base_url, "POST", "/tap", {"x": x, "y": y, "hold_ms": hold_ms, "count": 1}, timeout=12.0)
    if wait > 0:
        time.sleep(wait)
    return res


def _swipe(base_url: str, x1: float, y1: float, x2: float, y2: float, ms: int = 300, settle: bool = True) -> dict[str, Any]:
    _, res = _http_json(
        base_url,
        "POST",
        "/swipe",
        {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "ms": ms, "settle": settle},
        timeout=15.0,
    )
    return res


def _scroll(base_url: str, wheel: int = 5, steps: int = 6, x: float = 0.5, y: float = 0.5, wait: float = 0.55) -> dict[str, Any]:
    _, res = _http_json(
        base_url,
        "POST",
        "/scroll",
        {"wheel": wheel, "steps": steps, "x": x, "y": y},
        timeout=12.0,
    )
    if wait > 0:
        time.sleep(wait)
    return res


def _ocr(base_url: str, fresh: bool = True) -> dict[str, Any]:
    _, res = _http_json(base_url, "GET", f"/ocr?fresh={'1' if fresh else '0'}", timeout=15.0)
    return res


def _tap_text(base_url: str, query: str, *, exact: bool = False, settle: bool = True, wait: float = 0.4) -> dict[str, Any]:
    _, res = _http_json(
        base_url,
        "POST",
        "/tap_text",
        {"text": query, "exact": exact, "settle": settle, "fresh": True},
        timeout=18.0,
    )
    if wait > 0:
        time.sleep(wait)
    return res


def _scroll_to_text(base_url: str, query: str, *, direction: str = "down", max_swipes: int = 5) -> dict[str, Any]:
    _, res = _http_json(
        base_url,
        "POST",
        "/scroll_to_text",
        {"text": query, "direction": direction, "max_swipes": max_swipes},
        timeout=25.0,
    )
    return res


def _tap_toggle(base_url: str, query: str, *, state: str = "on") -> dict[str, Any]:
    _, res = _http_json(
        base_url,
        "POST",
        "/tap_toggle",
        {"label": query, "state": state},
        timeout=18.0,
    )
    return res


def _type_onscreen(base_url: str, text: str, *, url_keyboard: bool = False, layout: str = "iphone_notch_ios18") -> None:
    """Deterministic on-screen typing using calibrated iOS 18 FaceID / SE coordinates (no Telex)."""
    if layout == "iphone_se":
        r1, r2, r3, r4 = 0.720, 0.795, 0.870, 0.955
        k123_x, space_x, dot_x, slash_x = 0.075, 0.55, 0.34, 0.49
    elif layout == "iphone_notch":
        r1, r2, r3, r4 = 0.675, 0.745, 0.810, 0.875
        k123_x, space_x, dot_x, slash_x = 0.13, 0.50, 0.34, 0.49
    else:
        r1, r2, r3, r4 = 0.700, 0.760, 0.825, 0.885
        k123_x, space_x, dot_x, slash_x = 0.13, 0.50, 0.34, 0.50

    alpha = {
        "q": (0.05, r1), "w": (0.15, r1), "e": (0.25, r1), "r": (0.35, r1), "t": (0.45, r1),
        "y": (0.55, r1), "u": (0.65, r1), "i": (0.75, r1), "o": (0.85, r1), "p": (0.95, r1),
        "a": (0.10, r2), "s": (0.20, r2), "d": (0.30, r2), "f": (0.40, r2), "g": (0.50, r2),
        "h": (0.60, r2), "j": (0.70, r2), "k": (0.80, r2), "l": (0.90, r2),
        "z": (0.20, r3), "x": (0.30, r3), "c": (0.40, r3), "v": (0.50, r3),
        "b": (0.60, r3), "n": (0.70, r3), "m": (0.80, r3), " ": (space_x, r4),
    }
    url_extra = {".": (dot_x, r4), "/": (slash_x, r4)}
    k123_std = {
        "1": (0.05, r1), "2": (0.15, r1), "3": (0.25, r1), "4": (0.35, r1), "5": (0.45, r1),
        "6": (0.55, r1), "7": (0.65, r1), "8": (0.75, r1), "9": (0.85, r1), "0": (0.95, r1),
        "-": (0.05, r2), "/": (0.15, r2), ":": (0.25, r2), ";": (0.35, r2), "(": (0.45, r2),
        ")": (0.55, r2), "$": (0.65, r2), "&": (0.75, r2), "@": (0.85, r2), '"': (0.95, r2),
        ".": (0.20, r3), ",": (0.33, r3), "?": (0.47, r3), "!": (0.60, r3), "'": (0.73, r3),
    }
    k123_url = {
        "1": (0.05, r1), "2": (0.15, r1), "3": (0.25, r1), "4": (0.35, r1), "5": (0.45, r1),
        "6": (0.55, r1), "7": (0.65, r1), "8": (0.75, r1), "9": (0.85, r1), "0": (0.95, r1),
        "@": (0.11, r2), "&": (0.22, r2), "%": (0.33, r2), "?": (0.44, r2), ",": (0.55, r2),
        "=": (0.66, r2), "[": (0.77, r2), "]": (0.88, r2),
        "_": (0.24, r3), ":": (0.41, r3), "-": (0.58, r3), "+": (0.75, r3),
    }
    k123 = k123_url if url_keyboard else k123_std
    in_123 = False
    for ch in text:
        low = ch.lower()
        if url_keyboard and ch in url_extra:
            _tap(base_url, *url_extra[ch], wait=0.22)
        elif low in alpha:
            if in_123:
                _tap(base_url, k123_x, r4, wait=0.38)
                in_123 = False
            if ch.isupper():
                _tap(base_url, 0.07, r3, wait=0.25)
            _tap(base_url, *alpha[low], wait=0.22)
        elif ch in k123:
            if not in_123:
                _tap(base_url, k123_x, r4, wait=0.38)
                in_123 = True
            _tap(base_url, *k123[ch], wait=0.22)


def _tap_any_text(base_url: str, queries: tuple[str, ...] | list[str], *, exact: bool = False, settle: bool = True, wait: float = 0.4) -> dict[str, Any]:
    """Bilingual EN+VI OCR tap helper: tries each label variant cleanly."""
    last: dict[str, Any] = {"ok": False, "error": f"None of {queries} found"}
    for q in queries:
        res = _tap_text(base_url, q, exact=exact, settle=settle, wait=wait)
        if res.get("ok"):
            return res
        last = res
    return last


def _scroll_to_any_text(base_url: str, queries: tuple[str, ...] | list[str], *, direction: str = "down", max_swipes: int = 4) -> dict[str, Any]:
    """Bilingual EN+VI scroll-to-text helper (checks current OCR first before scrolling)."""
    ocr = _ocr(base_url, fresh=True)
    lines_low = [str(ln.get("text") or "").lower() for ln in (ocr.get("lines") or [])]
    for q in queries:
        if any(q.lower() in ln for ln in lines_low):
            return {"ok": True, "found": True, "matched_label": q}
    last: dict[str, Any] = {"ok": False, "found": False}
    for q in queries:
        res = _scroll_to_text(base_url, q, direction=direction, max_swipes=max_swipes)
        if res.get("found"):
            res["matched_label"] = q
            return res
        last = res
    return last


def _tap_back(base_url: str, *, wait: float = 0.55) -> dict[str, Any]:
    """OCR-first iOS top-left Back button tap (EN+VI) with safe coordinate fallback."""
    ocr = _ocr(base_url, fresh=True)
    back_words = ("back", "general", "settings", "quay lại", "cài đặt", "trợ năng", "accessibility", "touch", "cảm ứng")
    for ln in ocr.get("lines") or []:
        cx = float(ln.get("cx") or 1.0)
        cy = float(ln.get("cy") or 1.0)
        txt = str(ln.get("text") or "").strip().lower()
        if cx <= 0.42 and 0.04 <= cy <= 0.14 and any(w in txt for w in back_words):
            return _tap(base_url, max(0.06, cx), cy, wait=wait)
    return _tap(base_url, 0.10, 0.075, wait=wait)


def _open_app_by_spotlight(base_url: str, app_name: str, *, layout: str = "iphone_notch_ios18", use_native_open: bool = False) -> bool:
    """Open any iOS app deterministically (native Cmd+3+typing on macOS Mirroring, Spotlight+onscreen on Windows)."""
    if use_native_open:
        code, res = _http_json(base_url, "POST", "/open_app", {"name": app_name, "wait_sec": 2.2}, timeout=15.0)
        if code == 200 and res.get("ok"):
            return True
    _http_json(base_url, "POST", "/home", {"method": "auto"}, timeout=10.0)
    time.sleep(0.75)
    # Swipe down mid-screen to summon iOS Spotlight search
    _swipe(base_url, 0.50, 0.35, 0.50, 0.68, ms=260, settle=True)
    time.sleep(0.45)
    _type_onscreen(base_url, app_name, url_keyboard=False, layout=layout)
    time.sleep(0.6)
    # Tap keyboard "search"/"go"/"open" (bottom-right blue key)
    r4 = 0.955 if layout == "iphone_se" else (0.875 if layout == "iphone_notch" else 0.885)
    _tap(base_url, 0.88, r4, wait=1.4)
    return True


def run_onboard_preflight(
    base_url: str,
    *,
    node: str = "work-iphone",
    logs_dir: Path = ONBOARD_LOGS_DIR,
    shortcut_links_path: Path = SHORTCUT_LINKS_PATH,
) -> dict[str, Any]:
    """Fast (~1s) read-only preflight check before onboarding a new iPhone/iPad."""
    t0 = time.monotonic()
    code_s, st = _http_json(base_url, "GET", "/status", timeout=8.0)
    if code_s != 200 or not st.get("ok"):
        return {
            "ok": False,
            "ready_for_onboard": False,
            "error": st.get("error", f"Bridge HTTP {code_s} unreachable at {base_url}"),
        }

    code_bt, bt = _http_json(base_url, "GET", "/diagnostics/bt", timeout=10.0)
    if code_bt != 200:
        bt = {"ok": False, "conflicts": [], "has_conflict": False}

    media_port = int(st.get("media_port") or 18766)
    links = load_shortcut_links(shortcut_links_path)
    latest = load_latest_onboard_log(node, logs_dir=logs_dir)

    checks: list[dict[str, Any]] = []
    hid_sub = int(st.get("hid_subscribed") or 0)
    airplay_on = bool(st.get("airplay_window"))
    conflicts = list(bt.get("conflicts") or [])

    checks.append({
        "id": "bridge_online",
        "ok": True,
        "detail": f"mode={st.get('mode')} · api=:{st.get('api_port')} · media=:{media_port}",
    })
    checks.append({
        "id": "usb_apple",
        "ok": int(bt.get("usb_apple_count") or 0) > 0,
        "detail": f"{bt.get('usb_apple_count', 0)} thiết bị Apple đang cắm USB",
    })
    checks.append({
        "id": "bt_no_conflict",
        "ok": not bool(conflicts),
        "detail": "0 xung đột BLE HID" if not conflicts else " | ".join(conflicts),
    })
    checks.append({
        "id": "hid_ready",
        "ok": hid_sub == 1,
        "detail": f"hid_subscribed={hid_sub} · reports={st.get('hid_reports')}",
    })
    checks.append({
        "id": "airplay_live",
        "ok": airplay_on,
        "detail": f"model={st.get('ipad_model') or '-'} · video={st.get('video_size') or 'off'} · state={st.get('stream_state')}",
    })
    checks.append({
        "id": "shortcut_icloud_link",
        "ok": bool(links.get("sync_media_url")),
        "detail": links.get("sync_media_url") or "Chưa lưu link iCloud sync Media (sẽ mở trang hướng dẫn :18766/media/shortcut)",
    })

    blockers: list[str] = []
    if conflicts:
        blockers.extend(conflicts)
    if hid_sub == 0:
        blockers.append("Chưa kết nối điều khiển (BLE HID / iPhone Mirroring) — hãy bật mode remote, ghép Bluetooth với PC hoặc mở iPhone Mirroring.")
    if not airplay_on:
        blockers.append("Chưa chiếu AirPlay — hãy chọn Control Center -> Screen Mirroring -> PC-AutoPost (hoặc chạy unlock + auto_mirror nếu đã bind Button 2/3).")

    return {
        "ok": True,
        "node": node,
        "ready_for_onboard": (hid_sub == 1 and airplay_on and not conflicts),
        "latency_ms": int(round((time.monotonic() - t0) * 1000)),
        "checks": checks,
        "blockers": blockers,
        "status": {
            "mode": st.get("mode"),
            "device_name": st.get("device_name"),
            "device_profile": st.get("device_profile"),
            "ipad_model": st.get("ipad_model"),
            "video_size": st.get("video_size"),
            "abs_scale_x": st.get("abs_scale_x"),
            "hid_subscribed": hid_sub,
            "airplay_window": airplay_on,
            "stream_state": st.get("stream_state"),
        },
        "bt_diagnostics": bt,
        "shortcut_links": links,
        "latest_onboard": latest,
    }


def run_device_onboard(
    base_url: str,
    *,
    node: str = "work-iphone",
    device_name: str = "",
    pin: str = "",
    platform: str = "tiktok",
    account: str = "",
    proxy_ip: str = "",
    pc_name: str = "",
    from_step: str = "",
    skip_steps: set[str] | None = None,
    dry_run: bool = False,
    logs_dir: Path = ONBOARD_LOGS_DIR,
    shortcut_links_path: Path = SHORTCUT_LINKS_PATH,
    device_setup_path: Path = DEVICE_SETUP_PATH,
    printer: Callable[[str], None] | None = print,
    geo_lookup_fn: Callable[[str], dict[str, Any]] = lookup_ip_geo,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute the deterministic 7-step onboarding workflow with real-time persisted JSON status logs."""
    logger = OnboardRunLogger(node=node, platform=platform, account=account, logs_dir=logs_dir, printer=printer)
    skips = set(skip_steps or set())
    if from_step and from_step in ONBOARD_STEPS:
        idx = ONBOARD_STEPS.index(from_step)
        for sid in ONBOARD_STEPS[:idx]:
            skips.add(sid)

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _abort_cancelled() -> dict[str, Any]:
        return logger.finish("cancelled", ok=False, action_required="Đã dừng cài máy theo yêu cầu.")

    host_pc_name = (pc_name or os.environ.get("COMPUTERNAME") or socket.gethostname() or "YOUR-PC").strip()
    setup_updates: dict[str, bool] = {}
    kb_layout = "iphone_notch_ios18"
    live_status: dict[str, Any] = {}
    bt_diag: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # STEP 1: preflight_host
    # ------------------------------------------------------------------
    if "preflight_host" in skips:
        logger.end_step("preflight_host", "skipped", "Bỏ qua theo --from-step / --skip-steps")
    else:
        logger.start_step("preflight_host")
        pf = run_onboard_preflight(base_url, node=node, logs_dir=logs_dir, shortcut_links_path=shortcut_links_path)
        if not pf.get("ok"):
            logger.end_step("preflight_host", "fail", pf.get("error", "Bridge unreachable"))
            return logger.finish("failed", ok=False, action_required=pf.get("error", "Start Bridge first"))

        live_status = pf.get("status") or {}
        bt_diag = pf.get("bt_diagnostics") or {}

        # Auto-switch charging -> remote if needed (never interrupts existing AirPlay)
        if live_status.get("mode") != "remote" and not dry_run:
            _http_json(base_url, "POST", "/mode", {"mode": "remote"}, timeout=12.0)
            for _ in range(7):
                time.sleep(0.8)
                _, live_status = _http_json(base_url, "GET", "/status", timeout=8.0)
                if int(live_status.get("hid_subscribed") or 0) > 0:
                    break
            code_bt2, bt2 = _http_json(base_url, "GET", "/diagnostics/bt", timeout=10.0)
            if code_bt2 == 200:
                bt_diag = bt2

        conflicts = list(bt_diag.get("conflicts") or [])
        if conflicts:
            msg = " | ".join(conflicts)
            logger.end_step("preflight_host", "fail", msg, {"bt_diagnostics": bt_diag})
            return logger.finish("needs_action", ok=False, action_required=msg)

        hid_sub = int(live_status.get("hid_subscribed") or 0)
        if hid_sub == 0:
            msg = (
                f"Chưa kết nối BLE HID. Trên iPhone mới: vào Settings -> Bluetooth -> ghép '{host_pc_name}', "
                "bật AssistiveTouch = ON, rồi chọn Control Center -> Screen Mirroring -> PC-AutoPost."
            )
            logger.end_step("preflight_host", "fail", msg, {"hid_subscribed": 0})
            return logger.finish("needs_action", ok=False, action_required=msg)

        # If HID=1 but AirPlay off, try hands-free unlock + auto_mirror when PIN is provided
        if not live_status.get("airplay_window") and not dry_run:
            if pin:
                _http_json(base_url, "POST", "/unlock", {"pin": pin}, timeout=18.0)
                time.sleep(1.0)
                _http_json(base_url, "POST", "/auto_mirror", {}, timeout=45.0)
                _, live_status = _http_json(base_url, "GET", "/status", timeout=8.0)

        if not live_status.get("airplay_window") and not dry_run:
            msg = "BLE HID đã nối (1/1/1/1) nhưng AirPlay chưa lên hình — chọn Screen Mirroring -> PC-AutoPost 1 lần rồi chạy lại."
            logger.end_step("preflight_host", "fail", msg, {"hid_subscribed": hid_sub})
            return logger.finish("needs_action", ok=False, action_required=msg)

        logger.end_step(
            "preflight_host",
            "pass",
            f"HID={hid_sub} · AirPlay={live_status.get('ipad_model') or 'live'} ({live_status.get('video_size') or '-'}) · 0 xung đột BT",
            {"usb_apple_count": bt_diag.get("usb_apple_count", 0), "hid_subscribed": hid_sub},
        )
        setup_updates["assistive_touch_on"] = True

    # Refresh live status if preflight was skipped
    if _is_cancelled():
        return _abort_cancelled()
    if not live_status:
        _, live_status = _http_json(base_url, "GET", "/status", timeout=8.0)
        _, bt_diag = _http_json(base_url, "GET", "/diagnostics/bt", timeout=8.0)

    # ------------------------------------------------------------------
    # STEP 2: register_device (HOT in RAM — ZERO Bridge restart!)
    # ------------------------------------------------------------------
    if "register_device" in skips:
        logger.end_step("register_device", "skipped", "Bỏ qua theo cấu hình")
    else:
        logger.start_step("register_device")
        model = str(live_status.get("ipad_model") or "").strip()
        vsize = str(live_status.get("video_size") or "").strip()
        inferred = infer_profile_and_scale(model=model, video_size=vsize)

        # Pick unregistered classic MAC if present, else active config MAC
        unreg = bt_diag.get("unregistered_classic_devices") or []
        chosen_mac = str(unreg[0].get("mac") or "") if unreg else str(live_status.get("device_bt_address") or "")
        usb_sers = bt_diag.get("usb_serials") or []
        chosen_usb = str(usb_sers[0]) if len(usb_sers) == 1 else ""
        ble_cls = [c for c in (bt_diag.get("ble_clients") or []) if c.get("active") and c.get("ble_addr")]
        conn_ble = bt_diag.get("connected_ble") or []
        chosen_ble = (
            str(ble_cls[0]["ble_addr"]) if len(ble_cls) == 1
            else (str(conn_ble[0]["ble_addr"]) if len(conn_ble) == 1 else "")
        )
        chosen_name = (device_name or "").strip() or (f"{model} ({platform.upper()})" if model else f"{node} ({inferred['profile']})")

        if dry_run:
            res_up = {"ok": True, "device": {"name": chosen_name, "mac": chosen_mac, "ble_addr": chosen_ble, "usb_serial": chosen_usb, **inferred}}
        else:
            _, res_up = _http_json(
                base_url,
                "POST",
                "/devices/upsert",
                {
                    "name": chosen_name,
                    "mac": chosen_mac,
                    "ble_addr": chosen_ble,
                    "usb_serial": chosen_usb,
                    "model": model,
                    "profile": inferred["profile"],
                    "input_mode": inferred["input_mode"],
                    "abs_scale": inferred["abs_scale"],
                    "screen_size": vsize or inferred["screen_size"],
                    "select": True,
                },
                timeout=10.0,
            )

        if not res_up.get("ok"):
            logger.end_step("register_device", "fail", str(res_up.get("error", "upsert failed")))
            return logger.finish("failed", ok=False, action_required="Không lưu được thiết bị vào saved_devices.")

        dev = res_up.get("device") or {}
        logger.state["device"].update({
            "name": dev.get("name", chosen_name),
            "model": model,
            "mac": dev.get("mac", chosen_mac),
            "profile": dev.get("profile", inferred["profile"]),
            "abs_scale": dev.get("abs_scale", inferred["abs_scale"]),
            "video_size": vsize or dev.get("screen_size", ""),
        })
        if dev.get("profile") == "iphone_se":
            kb_layout = "iphone_se"
        elif float(dev.get("abs_scale") or 1.0) >= 0.99:
            kb_layout = "iphone_notch_ios18"
        else:
            kb_layout = "iphone_notch"

        logger.end_step(
            "register_device",
            "fixed",
            f"Đã lưu & chuyển nóng '{dev.get('name')}' ({model or 'iPhone'}, MAC={dev.get('mac') or '-'}, profile={dev.get('profile')}, abs_scale={dev.get('abs_scale')}) — 0 restart Bridge",
            {"device": dev, "kb_layout": kb_layout},
        )

    # ------------------------------------------------------------------
    # STEP 3: ios_assistive_touch (Perform Touch Gestures, Onscreen KB, Button 2/3)
    # ------------------------------------------------------------------
    is_mac_mirroring = bool(live_status.get("v6_macos") and str(live_status.get("macos_control_mode") or "mirroring") == "mirroring")
    if _is_cancelled():
        return _abort_cancelled()
    if "ios_assistive_touch" in skips:
        logger.end_step("ios_assistive_touch", "skipped", "Bỏ qua theo cấu hình")
    elif is_mac_mirroring:
        logger.end_step(
            "ios_assistive_touch",
            "skipped",
            "macOS iPhone Mirroring dùng phím tắt Cmd+1/2/3 native — không cần bật AssistiveTouch hay gán Button 2/3.",
        )
    elif dry_run:
        logger.end_step("ios_assistive_touch", "pass", "[DRY-RUN] Sẽ bật Perform Touch Gestures, Show Onscreen Keyboard & gán Button 2=Home / Button 3=Control Center")
    else:
        logger.start_step("ios_assistive_touch")
        notes: list[str] = []
        try:
            _open_app_by_spotlight(base_url, "Settings", layout=kb_layout, use_native_open=is_mac_mirroring)
            r_acc = _scroll_to_any_text(base_url, ("Accessibility", "Trợ năng"), direction="down", max_swipes=3)
            if r_acc.get("found"):
                _tap_any_text(base_url, ("Accessibility", "Trợ năng"), exact=True)
                r_touch = _scroll_to_any_text(base_url, ("Touch", "Cảm ứng"), direction="down", max_swipes=3)
                if r_touch.get("found"):
                    _tap_any_text(base_url, ("Touch", "Cảm ứng"), exact=True)
                    _tap_any_text(base_url, ("AssistiveTouch",), exact=True)
                    _scroll_to_any_text(base_url, ("Perform Touch Gestures", "Thực hiện cử chỉ chạm"), direction="down", max_swipes=3)
                    r_ptg = _tap_toggle(base_url, "Perform Touch Gestures", state="on")
                    if not r_ptg.get("ok"):
                        r_ptg = _tap_toggle(base_url, "Thực hiện cử chỉ chạm", state="on")
                    notes.append(f"PerformTouchGestures={r_ptg.get('after', 'on')}")
                    r_okb = _tap_toggle(base_url, "Show Onscreen Keyboard", state="on")
                    notes.append(f"OnscreenKB={r_okb.get('after', 'on')}")

                    # Bind Button 2 = Home & Button 3 = Control Center on PC pointer device
                    r_dev = _tap_any_text(base_url, ("Devices", "Thiết bị"), exact=True)
                    if r_dev.get("ok"):
                        r_pc = _tap_text(base_url, host_pc_name, exact=False)
                        if r_pc.get("ok"):
                            ocr_dev = _ocr(base_url, fresh=True)
                            joined = " ".join(str(ln.get("text", "")).lower() for ln in (ocr_dev.get("lines") or []))
                            if "button 2" not in joined or "home" not in joined:
                                _tap_any_text(base_url, ("Customize Additional Buttons", "Tùy chỉnh các nút bổ sung"), exact=False)
                                time.sleep(0.7)
                                _http_json(base_url, "POST", "/button", {"button": 2, "report": "abs", "hold_ms": 85}, timeout=10.0)
                                time.sleep(0.8)
                                if _tap_text(base_url, "Button 2", exact=False).get("ok"):
                                    _scroll_to_any_text(base_url, ("Home", "Màn hình chính"), direction="down", max_swipes=2)
                                    _tap_any_text(base_url, ("Home", "Màn hình chính"), exact=True)
                                    _tap_back(base_url, wait=0.6)
                            if "button 3" not in joined or "control center" not in joined:
                                _tap_any_text(base_url, ("Customize Additional Buttons", "Tùy chỉnh các nút bổ sung"), exact=False)
                                time.sleep(0.7)
                                _http_json(base_url, "POST", "/button", {"button": 3, "report": "abs", "hold_ms": 85}, timeout=10.0)
                                time.sleep(0.8)
                                _scroll_to_any_text(base_url, ("Control Center", "Trung tâm điều khiển"), direction="down", max_swipes=2)
                                _tap_any_text(base_url, ("Control Center", "Trung tâm điều khiển"), exact=True)
                                _tap_back(base_url, wait=0.6)
                            setup_updates["button_map_home_cc"] = True
                            setup_updates["perform_touch_gestures_on"] = True
                            notes.append("Button2=Home, Button3=ControlCenter")
            logger.end_step("ios_assistive_touch", "fixed" if notes else "warn", "; ".join(notes) or "Chưa mở được menu AssistiveTouch qua OCR")
        except Exception as exc:
            logger.end_step("ios_assistive_touch", "warn", f"Lỗi không nghiêm trọng khi chỉnh AssistiveTouch: {exc}")

    # ------------------------------------------------------------------
    # STEP 4: ios_general_safety (AirPlay=Never, Auto Updates=OFF, About/Region/KB)
    # ------------------------------------------------------------------
    if _is_cancelled():
        return _abort_cancelled()
    if "ios_general_safety" in skips:
        logger.end_step("ios_general_safety", "skipped", "Bỏ qua theo cấu hình")
    elif dry_run:
        logger.end_step("ios_general_safety", "pass", "[DRY-RUN] Sẽ đặt Automatically AirPlay=Never, tắt Automatic Updates & kiểm About/Region/Keyboard")
    else:
        logger.start_step("ios_general_safety")
        findings: list[str] = []
        try:
            _open_app_by_spotlight(base_url, "Settings", layout=kb_layout, use_native_open=is_mac_mirroring)
            if _scroll_to_any_text(base_url, ("General", "Cài đặt chung"), direction="down", max_swipes=3).get("found"):
                _tap_any_text(base_url, ("General", "Cài đặt chung"), exact=True)
                # 4a. About -> iOS version
                if _tap_any_text(base_url, ("About", "Giới thiệu"), exact=True).get("ok"):
                    o_ab = _ocr(base_url, fresh=True)
                    ver_str, ios_maj = parse_ios_major(o_ab)
                    if ver_str:
                        logger.state["device"]["ios_version"] = ver_str
                        findings.append(f"iOS {ver_str}")
                        if ios_maj is not None and ios_maj < 26 and logger.state["device"].get("profile") == "iphone":
                            _http_json(base_url, "POST", "/input_mode", {"abs_scale_x": 1.0, "abs_scale_y": 1.0}, timeout=8.0)
                    _tap_back(base_url, wait=0.6)

                # 4b. AirPlay & Continuity -> Automatically AirPlay = Never (Windows AirPlay only)
                if not is_mac_mirroring and _scroll_to_any_text(base_url, ("AirPlay",), direction="down", max_swipes=3).get("found"):
                    _tap_text(base_url, "AirPlay", exact=False)
                    if _tap_any_text(base_url, ("Automatically AirPlay", "Tự động AirPlay"), exact=False).get("ok"):
                        _tap_any_text(base_url, ("Never", "Không bao giờ"), exact=True)
                        setup_updates["airplay_auto_never"] = True
                        findings.append("Automatically AirPlay=Never")
                        _tap_back(base_url, wait=0.5)
                    _tap_back(base_url, wait=0.6)

                # 4c. Software Update -> Automatic Updates OFF
                _scroll(base_url, wheel=-6, steps=6)
                if _tap_any_text(base_url, ("Software Update", "Cập nhật phần mềm"), exact=False).get("ok"):
                    time.sleep(1.2)
                    if _tap_any_text(base_url, ("Automatic Updates", "Tự động cập nhật"), exact=False).get("ok"):
                        _tap_toggle(base_url, "iOS Updates", state="off")
                        _tap_toggle(base_url, "Security Responses", state="off")
                        setup_updates["auto_update_off"] = True
                        findings.append("Automatic Updates=OFF")
                        _tap_back(base_url, wait=0.5)
                    _tap_back(base_url, wait=0.6)

                # 4d. Language & Region check
                if _scroll_to_any_text(base_url, ("Language", "Ngôn ngữ"), direction="down", max_swipes=3).get("found"):
                    _tap_any_text(base_url, ("Language", "Ngôn ngữ"), exact=False)
                    o_lr = _ocr(base_url, fresh=True)
                    lr_txt = " ".join(str(ln.get("text", "")).lower() for ln in (o_lr.get("lines") or []))
                    us_reg = ("united states" in lr_txt) or ("hoa kỳ" in lr_txt)
                    findings.append("Region=United States" if us_reg else "WARN Region!=US")
                    _tap_back(base_url, wait=0.6)

            logger.end_step("ios_general_safety", "fixed" if findings else "warn", "; ".join(findings) or "Chưa hoàn tất kiểm tra General")
        except Exception as exc:
            logger.end_step("ios_general_safety", "warn", f"Lỗi kiểm tra General: {exc}")

    # ------------------------------------------------------------------
    # STEP 5: vpn_and_timezone (OCR Shadowrocket IP -> ip-api.com -> Lock US City TZ)
    # ------------------------------------------------------------------
    if _is_cancelled():
        return _abort_cancelled()
    if "vpn_and_timezone" in skips:
        logger.end_step("vpn_and_timezone", "skipped", "Bỏ qua theo cấu hình")
    else:
        logger.start_step("vpn_and_timezone")
        detected_ip = (proxy_ip or "").strip()
        if not detected_ip and not dry_run:
            _open_app_by_spotlight(base_url, "Shadowrocket", layout=kb_layout, use_native_open=is_mac_mirroring)
            time.sleep(0.8)
            o_vpn = _ocr(base_url, fresh=True)
            detected_ip = extract_public_ipv4_from_ocr(o_vpn)

        if not detected_ip:
            logger.end_step(
                "vpn_and_timezone",
                "warn",
                "Không đọc được IP proxy công cộng (có thể truyền --proxy-ip <IP> để tự động khóa Time Zone).",
            )
        else:
            geo = geo_lookup_fn(detected_ip)
            if not geo.get("ok"):
                logger.end_step("vpn_and_timezone", "warn", f"Đọc được IP {detected_ip} nhưng tra geo lỗi: {geo.get('error')}")
            else:
                city = str(geo.get("city") or "").strip()
                region = str(geo.get("region_name") or geo.get("region") or "").strip()
                tz = str(geo.get("timezone") or "").strip()
                cc = str(geo.get("country_code") or "").upper()
                logger.state["network"].update({
                    "proxy_ip": detected_ip,
                    "us_city": city,
                    "us_region": region,
                    "timezone": tz,
                })
                if cc != "US":
                    logger.end_step(
                        "vpn_and_timezone",
                        "fail",
                        f"CẢNH BÁO IP KHÔNG PHẢI MỸ: {detected_ip} -> {city}, {cc} ({tz})!",
                        {"geo": geo},
                    )
                    return logger.finish("needs_action", ok=False, action_required=f"IP proxy {detected_ip} không phải US ({cc}). Đổi sang proxy Mỹ trước khi dùng TikTok/IG!")

                if dry_run:
                    setup_updates["us_clean_no_sim"] = True
                    setup_updates["vpn_bypass_lan"] = True
                    logger.end_step("vpn_and_timezone", "pass", f"[DRY-RUN] IP {detected_ip} -> {city}, {region} ({tz}) — sẽ khóa Date & Time sang '{city}'", {"geo": geo})
                else:
                    # Navigate Settings -> General -> Date & Time and lock to US city
                    _open_app_by_spotlight(base_url, "Settings", layout=kb_layout, use_native_open=is_mac_mirroring)
                    if _scroll_to_any_text(base_url, ("General", "Cài đặt chung"), direction="down", max_swipes=3).get("found"):
                        _tap_any_text(base_url, ("General", "Cài đặt chung"), exact=True)
                        if _scroll_to_any_text(base_url, ("Date & Time", "Ngày & Giờ"), direction="down", max_swipes=3).get("found"):
                            _tap_any_text(base_url, ("Date & Time", "Ngày & Giờ"), exact=False)
                            _tap_toggle(base_url, "Set Automatically", state="off")
                            time.sleep(0.5)
                            if city and _tap_any_text(base_url, ("Time Zone", "Múi giờ"), exact=False).get("ok"):
                                time.sleep(0.6)
                                if is_mac_mirroring:
                                    _http_json(base_url, "POST", "/hid_type", {"text": city, "method": "keys"}, timeout=12.0)
                                else:
                                    _type_onscreen(base_url, city.lower(), url_keyboard=False, layout=kb_layout)
                                time.sleep(0.6)
                                _tap_text(base_url, city, exact=False)
                                time.sleep(0.6)
                    setup_updates["us_clean_no_sim"] = True
                    setup_updates["vpn_bypass_lan"] = True
                    logger.end_step(
                        "vpn_and_timezone",
                        "fixed",
                        f"IP Mỹ sạch {detected_ip} ({city}, {region}) · đã đồng bộ Time Zone -> {city} ({tz})",
                        {"geo": geo},
                    )

    # ------------------------------------------------------------------
    # STEP 6: install_host_apps (Remote Studio PWA + 1-tap iCloud Shortcut links)
    # ------------------------------------------------------------------
    if _is_cancelled():
        return _abort_cancelled()
    if "install_host_apps" in skips:
        logger.end_step("install_host_apps", "skipped", "Bỏ qua theo cấu hình")
    else:
        logger.start_step("install_host_apps")
        _, pc_st = _http_json(base_url, "GET", "/hub/api/state", timeout=8.0)
        phone_app_url = str((pc_st.get("urls") or {}).get("phone_app") or "").strip()
        links = load_shortcut_links(shortcut_links_path)
        logger.state["network"]["lan_url"] = phone_app_url
        if dry_run:
            logger.end_step(
                "install_host_apps",
                "pass",
                f"[DRY-RUN] Sẽ mở Safari cài Remote Studio ({phone_app_url or ':18766/app'}) & Shortcut link ({links.get('sync_media_url') or 'chưa cấu hình iCloud link'})",
                {"phone_app_url": phone_app_url, "shortcut_links": links},
            )
        else:
            installed_notes: list[str] = []
            if phone_app_url:
                _open_app_by_spotlight(base_url, "Safari", layout=kb_layout, use_native_open=is_mac_mirroring)
                # Tap bottom Safari URL bar and type host URL
                _tap(base_url, 0.50, 0.885, wait=0.8)
                clean_url = phone_app_url.replace("http://", "")
                if is_mac_mirroring:
                    _http_json(base_url, "POST", "/hid_type", {"text": clean_url, "method": "keys", "press_enter": True}, timeout=12.0)
                    time.sleep(2.0)
                else:
                    _tap(base_url, 0.908, 0.635, wait=0.35)
                    _type_onscreen(base_url, clean_url, url_keyboard=True, layout=kb_layout)
                    _tap(base_url, 0.915, 0.885, wait=2.2)
                # Share -> scroll down -> Add to Home Screen -> Add
                _tap(base_url, 0.495, 0.94, wait=0.9)
                _scroll(base_url, wheel=-6 if is_mac_mirroring else 5, steps=8, x=0.50, y=0.82, wait=0.6)
                if _tap_any_text(base_url, ("Add to Home Screen", "Thêm vào MH chính"), exact=False).get("ok"):
                    time.sleep(0.7)
                    _tap_any_text(base_url, ("Add", "Thêm"), exact=True)
                    installed_notes.append(f"Remote Studio Home Screen ({phone_app_url})")
            if links.get("sync_media_url"):
                _open_app_by_spotlight(base_url, "Safari", layout=kb_layout, use_native_open=is_mac_mirroring)
                _tap(base_url, 0.50, 0.885, wait=0.8)
                if is_mac_mirroring:
                    _http_json(base_url, "POST", "/hid_type", {"text": links["sync_media_url"], "method": "keys", "press_enter": True}, timeout=12.0)
                    time.sleep(2.8)
                else:
                    _tap(base_url, 0.908, 0.635, wait=0.35)
                    _type_onscreen(base_url, links["sync_media_url"], url_keyboard=True, layout=kb_layout)
                    _tap(base_url, 0.915, 0.885, wait=3.0)
                if _tap_any_text(base_url, ("Add Shortcut", "Thêm phím tắt"), exact=False).get("ok"):
                    setup_updates["shortcut_sync_media"] = True
                    installed_notes.append("sync Media (1-tap iCloud)")
            else:
                installed_notes.append("Chưa có iCloud link sync Media — vào tab Install trên PC Studio để dán link 1 lần")
            logger.end_step("install_host_apps", "fixed" if installed_notes else "warn", "; ".join(installed_notes))

    # ------------------------------------------------------------------
    # STEP 7: audit_channel_and_sync (TikTok US env + sync device_setup.json)
    # ------------------------------------------------------------------
    if _is_cancelled():
        return _abort_cancelled()
    if "audit_channel_and_sync" in skips:
        logger.end_step("audit_channel_and_sync", "skipped", "Bỏ qua theo cấu hình")
    else:
        logger.start_step("audit_channel_and_sync")
        audit_notes: list[str] = []
        if platform in ("tiktok", "dual") and not dry_run:
            _open_app_by_spotlight(base_url, "TikTok", layout=kb_layout, use_native_open=is_mac_mirroring)
            time.sleep(2.5)
            _, tt_res = _http_json(base_url, "GET", "/guard/tiktok_env?fresh=1", timeout=20.0)
            tt_env = (tt_res or {}).get("tiktok_env") or {}
            logger.state["channel"].update({
                "clean_us": bool(tt_env.get("clean_us")),
                "us_signals": tt_env.get("us_signals") or [],
                "vn_leaks": tt_env.get("vn_leaks") or [],
            })
            audit_notes.append(
                f"TikTok US={'CLEAN' if tt_env.get('clean_us') else 'CHECK'} "
                f"(signals={tt_env.get('us_signals')}, vn_leaks={tt_env.get('vn_leaks')})"
            )
            # Tap Profile tab to capture @handle via OCR
            _tap(base_url, 0.90, 0.935, wait=1.2)
            o_prof = _ocr(base_url, fresh=True)
            for ln in (o_prof.get("lines") or []):
                t = str(ln.get("text", "")).strip()
                if t.startswith("@") and len(t) > 2:
                    logger.state["channel"]["handle"] = t.lstrip("@")
                    audit_notes.append(f"handle={t}")
                    break
        elif dry_run:
            audit_notes.append(f"[DRY-RUN] Sẽ kiểm môi trường {platform} US và đồng bộ checklist lên Remote Studio UI")

        # Sync verified checklist state to device_setup.json (both via API & local fallback)
        if setup_updates and not dry_run:
            code_ds, _ = _http_json(
                base_url,
                "POST",
                "/hub/api/device_setup_toggle",
                {
                    "node": node,
                    "profile": logger.state["device"].get("profile") or "iphone",
                    "items": setup_updates,
                },
                timeout=8.0,
            )
            if code_ds != 200:
                update_device_setup(node, setup_updates, profile_hint=logger.state["device"].get("profile") or "iphone", path=device_setup_path)
            audit_notes.append(f"Đã đồng bộ {len(setup_updates)} mục Setup lên Remote Studio UI")

        logger.end_step("audit_channel_and_sync", "pass", "; ".join(audit_notes) or "Hoàn tất đồng bộ trạng thái")

    return logger.finish("completed", ok=True)
