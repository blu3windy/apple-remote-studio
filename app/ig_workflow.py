"""Deterministic Guarded Instagram Reel Workflow & Fast Caption Engine (Apple Remote v4).

Eliminates slow 1-tap-per-LLM-turn loops and prevents posting violations by running:
  1. PC-side Post Pack lint + auto iOS-safe video transcode + Media Inbox + UTF-8 Clipboard staging.
  2. Fast caption input (~1.5s via BLE HID Keyboard + Spotlight Sync Clipboard + Cmd+V instead of 2.5 min tap typing).
  3. Live Guard QA Gate (blocking TCC/Update modal check + Visual 9:16 Shrink Detector + Account Identity Lock).
  4. Music Karaoke filter + idempotent 'Add AI Label' toggle.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from post_pack import (
    ACCOUNT_REGISTRY_PATH,
    load_account_registry,
    norm_handle,
    validate_post_pack,
)

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(
    base_url: str,
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: float = 25.0,
) -> tuple[int, dict[str, Any]]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"ok": False, "error": body or f"HTTP {exc.code}"}
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}


def _http_upload_file(
    base_url: str,
    file_path: Path,
    *,
    clear: bool = False,
    timeout: float = 120.0,
) -> tuple[int, dict[str, Any]]:
    q = "?clear=1" if clear else ""
    url = f"{base_url.rstrip('/')}/media/upload{q}"
    req = urllib.request.Request(
        url,
        data=file_path.read_bytes(),
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": file_path.name,
        },
        method="POST",
    )
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"ok": False, "error": body or f"HTTP {exc.code}"}
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}


def fast_input_caption(
    base_url: str,
    caption: str,
    *,
    field_xy: tuple[float, float] | None = None,
    sync_shortcut_name: str = "Sync Clipboard",
    clear_existing: bool = True,
    delay_ms: int = 22,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Insert caption into the currently active iOS/iPadOS text field in ~1.5-2.0s.

    Strategy priority:
      1. Always stages full UTF-8/Emoji text to Bridge ``/clipboard`` first.
      2. If BLE HID Keyboard (Report ID 5) is subscribed:
         - Pure ASCII (<= 220 chars): taps field -> Cmd+A -> Backspace -> ``/hid_type`` (~1.2-2.0s).
         - UTF-8 / Emoji / Long text: Spotlight Cmd+Space -> runs ``Sync Clipboard`` Shortcut ->
           Cmd+Tab back to app -> taps field -> Cmd+A -> Backspace -> Cmd+V (~2.2s).
      3. Otherwise returns ``strategy='clipboard_staged'`` so the caller can trigger the on-device
         Sync Clipboard Shortcut + Paste bubble (never silently spending 2.5 min on virtual keys!).
    """
    t0 = time.monotonic()
    _, clip_res = _http_json(base_url, "POST", "/clipboard", {"text": caption}, timeout=timeout)
    if not clip_res.get("ok"):
        return {"ok": False, "strategy": "clipboard_failed", "error": clip_res.get("error", "Clipboard stage failed")}

    _, st = _http_json(base_url, "GET", "/status", timeout=min(timeout, 8.0))
    kb_ready = bool(st.get("ok") and int(st.get("hid_keyboard_subscribed") or 0) > 0)
    is_pure_ascii = all(32 <= ord(ch) <= 126 or ch in "\n\r\t" for ch in caption)

    if kb_ready and is_pure_ascii and len(caption) <= 220:
        steps: list[dict[str, Any]] = []
        if field_xy is not None:
            steps.append({"op": "safe_tap", "x": field_xy[0], "y": field_xy[1]})
            steps.append({"op": "sleep", "ms": 350})
        if clear_existing:
            steps.append({"op": "hid_hotkey", "combo": "cmd+a"})
            steps.append({"op": "sleep", "ms": 120})
            steps.append({"op": "hid_hotkey", "combo": "backspace"})
            steps.append({"op": "sleep", "ms": 120})
        steps.append({"op": "hid_type", "text": caption, "delay_ms": delay_ms})
        _, bres = _http_json(base_url, "POST", "/batch", {"steps": steps}, timeout=max(timeout, 45.0))
        return {
            "ok": bool(bres.get("ok")),
            "strategy": "hid_keyboard_direct",
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "clipboard": clip_res,
            "batch": bres,
            "error": bres.get("error"),
        }

    if kb_ready:
        # Full UTF-8 / Emoji / multiline paste via Spotlight -> Sync Clipboard Shortcut -> Cmd+Tab -> Cmd+V
        steps = [
            {"op": "hid_hotkey", "combo": "cmd+space"},
            {"op": "sleep", "ms": 450},
            {"op": "hid_type", "text": sync_shortcut_name, "delay_ms": 20, "press_enter": True},
            {"op": "sleep", "ms": 1100},
            {"op": "hid_hotkey", "combo": "cmd+tab"},
            {"op": "sleep", "ms": 450},
        ]
        if field_xy is not None:
            steps.append({"op": "safe_tap", "x": field_xy[0], "y": field_xy[1]})
            steps.append({"op": "sleep", "ms": 300})
        if clear_existing:
            steps.append({"op": "hid_hotkey", "combo": "cmd+a"})
            steps.append({"op": "sleep", "ms": 120})
            steps.append({"op": "hid_hotkey", "combo": "backspace"})
            steps.append({"op": "sleep", "ms": 120})
        steps.append({"op": "hid_hotkey", "combo": "cmd+v"})
        steps.append({"op": "sleep", "ms": 250})
        _, bres = _http_json(base_url, "POST", "/batch", {"steps": steps}, timeout=max(timeout, 45.0))
        return {
            "ok": bool(bres.get("ok")),
            "strategy": "hid_spotlight_clipboard_paste",
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "clipboard": clip_res,
            "batch": bres,
            "error": bres.get("error"),
        }

    return {
        "ok": True,
        "strategy": "clipboard_staged_manual_shortcut",
        "hid_keyboard_ready": False,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "clipboard": clip_res,
        "note": (
            "UTF-8 caption staged to Bridge /clipboard. Enable BLE HID Keyboard (enable_hid_keyboard=true + re-pair) "
            "for 1.5s fully automated paste, or tap the 'Sync Clipboard' Shortcut then Paste."
        ),
    }


def run_ig_preflight_and_stage(
    base_url: str,
    pack_path: str | Path,
    *,
    fix_video: bool = True,
    skip_upload: bool = False,
    allow_off_hours: bool = False,
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
) -> dict[str, Any]:
    """Phase 1 (PC-side): Lint Post Pack -> Auto iOS-safe Video Gate -> Push Media Inbox + Stage Clipboard."""
    pp = Path(pack_path).expanduser().resolve()
    if not pp.is_file():
        return {"ok": False, "error": f"Post Pack file not found: {pp}"}
    try:
        pack = json.loads(pp.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {"ok": False, "error": f"Invalid Post Pack JSON: {exc}"}

    if allow_off_hours:
        pack["allow_off_hours"] = True

    val = validate_post_pack(pack, fix_video=fix_video, check_video=True, registry_path=registry_path)
    if not val["ok"]:
        return {"ok": False, "stage": "preflight_lint", "validation": val, "error": "; ".join(val["errors"])}

    # Persist auto-transcoded video path back into result (never silently mutates source pack unless requested)
    files_to_push: list[Path] = [Path(val["resolved_video"])]
    if pack.get("cover"):
        files_to_push.append(Path(str(pack["cover"])).expanduser().resolve())

    uploaded: list[dict[str, Any]] = []
    clipboard_res: dict[str, Any] | None = None

    if not skip_upload:
        for idx, fp in enumerate(files_to_push):
            code, ures = _http_upload_file(base_url, fp, clear=(idx == 0))
            if code != 200 or not ures.get("ok"):
                return {
                    "ok": False,
                    "stage": "media_upload",
                    "file": str(fp),
                    "validation": val,
                    "error": ures.get("error", f"Upload failed HTTP {code}"),
                }
            uploaded.append({"filename": ures.get("filename"), "size": ures.get("size")})

        code, clipboard_res = _http_json(
            base_url,
            "POST",
            "/clipboard",
            {"text": val["formatted_caption"]},
        )
        if code != 200 or not clipboard_res.get("ok"):
            return {
                "ok": False,
                "stage": "clipboard_stage",
                "validation": val,
                "uploaded": uploaded,
                "error": (clipboard_res or {}).get("error", f"Clipboard stage failed HTTP {code}"),
            }

    return {
        "ok": True,
        "stage": "staged_ready",
        "pack_path": str(pp),
        "account": val["account"],
        "node": val["node"],
        "mode": val["mode"],
        "formatted_caption": val["formatted_caption"],
        "resolved_video": val["resolved_video"],
        "cover": str(pack.get("cover") or ""),
        "add_ai_label": bool(pack.get("add_ai_label", False)),
        "audio_mode": str(pack.get("audio_mode") or "original"),
        "audio_query": str(pack.get("audio_query") or ""),
        "uploaded": uploaded,
        "clipboard": clipboard_res,
        "validation": val,
    }


def run_ig_guard_qa(
    base_url: str,
    expected_account: str,
    *,
    check_preview: bool = True,
    out_path: str | None = None,
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Single-call live QA gate before Save Draft / Share: Modal + 9:16 Shrink + Account Identity Lock."""
    exp = norm_handle(expected_account)
    reg = load_account_registry(registry_path)
    other_handles = [h for h in reg.keys() if h != exp]

    q = "/guard/screen?fresh=1&preview=1" if check_preview else "/guard/screen?fresh=1"
    code_s, scr = _http_json(base_url, "GET", q, timeout=timeout)
    modal = scr.get("blocking_modal") or {}
    if modal.get("blocked"):
        return {
            "ok": False,
            "pass_to_share": False,
            "gate_failed": "blocking_modal",
            "blocking_modal": modal,
            "error": scr.get("error") or f"BLOCKING_MODAL: {modal.get('kind')}",
        }

    preview_qa = scr.get("preview_qa")
    if check_preview:
        if out_path:
            # Also save full-resolution QA proof image on Bridge
            _code_p, p_res = _http_json(base_url, "POST", "/guard/check_preview", {"out": out_path}, timeout=timeout)
            if isinstance(p_res, dict) and "shrunk" in p_res:
                preview_qa = p_res
        if not preview_qa or preview_qa.get("shrunk") or not preview_qa.get("ok"):
            return {
                "ok": False,
                "pass_to_share": False,
                "gate_failed": "preview_9x16",
                "preview_qa": preview_qa,
                "error": (preview_qa or {}).get("reason") or "VIDEO_SHRUNK_OR_INVALID_PREVIEW",
            }

    code_a, acct = _http_json(
        base_url,
        "POST",
        "/guard/assert_account",
        {"expected": exp, "known_other_handles": other_handles, "fresh": False},
        timeout=timeout,
    )
    if code_a != 200 or not acct.get("ok"):
        return {
            "ok": False,
            "pass_to_share": False,
            "gate_failed": "account_identity",
            "account_check": acct,
            "preview_qa": preview_qa,
            "error": acct.get("error") or f"Account '@{exp}' mismatch",
        }

    return {
        "ok": True,
        "pass_to_share": True,
        "account": exp,
        "capture_size": scr.get("capture_size"),
        "stream_healthy": scr.get("stream_healthy"),
        "blocking_modal": modal,
        "preview_qa": preview_qa,
        "account_check": acct,
    }


def run_ig_stage_workflow(
    base_url: str,
    pack_path: str | Path,
    *,
    dry_run: bool = False,
    confirm_publish: bool = False,
    allow_off_hours: bool = False,
    fix_video: bool = True,
    skip_upload: bool = False,
    verify_live_screen: bool = True,
    out_dir: str | None = None,
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
) -> dict[str, Any]:
    """End-to-end guarded staging orchestrator for a Post Pack.

    Always runs PC-side compliance lint + iOS-safe video preflight + Media Inbox + Clipboard stage first.
    With ``dry_run=True`` stops cleanly after PC-side validation/staging (never touches the phone).
    With live verification enabled, checks device health, blocking TCC modals, and current screen state,
    returning clear actionable telemetry for either 1-click Save Draft / Publish or safe abort.
    """
    t0 = time.monotonic()
    staged = run_ig_preflight_and_stage(
        base_url,
        pack_path,
        fix_video=fix_video,
        skip_upload=(dry_run or skip_upload),
        allow_off_hours=allow_off_hours,
        registry_path=registry_path,
    )
    if not staged.get("ok"):
        return {**staged, "elapsed_sec": round(time.monotonic() - t0, 2)}

    if dry_run:
        return {
            **staged,
            "dry_run": True,
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    if staged["mode"] == "publish" and not confirm_publish:
        return {
            "ok": False,
            "stage": "publish_guard",
            "staged": staged,
            "error": (
                "Post Pack has mode='publish' but --confirm-publish was not passed. "
                "Either set mode='draft' or pass --confirm-publish explicitly."
            ),
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    _, st = _http_json(base_url, "GET", "/status", timeout=10.0)
    if not st.get("ok"):
        return {
            "ok": False,
            "stage": "device_status",
            "staged": staged,
            "error": st.get("error", "Bridge /status failed"),
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    live_guard: dict[str, Any] | None = None
    if verify_live_screen and st.get("airplay_window"):
        _, live_guard = _http_json(base_url, "GET", "/guard/screen?fresh=1", timeout=20.0)
        if (live_guard.get("blocking_modal") or {}).get("blocked"):
            return {
                "ok": False,
                "stage": "live_blocking_modal",
                "staged": staged,
                "device_status": st,
                "live_guard": live_guard,
                "error": live_guard.get("error", "Blocking iOS system modal active on device"),
                "elapsed_sec": round(time.monotonic() - t0, 2),
            }

    return {
        "ok": True,
        "stage": "ready_on_device",
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "staged": staged,
        "device": {
            "device_name": st.get("device_name"),
            "mode": st.get("mode"),
            "airplay_window": st.get("airplay_window"),
            "hid_subscribed": st.get("hid_subscribed"),
            "hid_keyboard_subscribed": st.get("hid_keyboard_subscribed"),
            "capture_size": st.get("capture_size"),
        },
        "live_guard": {
            "blocking_modal": (live_guard or {}).get("blocking_modal"),
            "capture_size": (live_guard or {}).get("capture_size"),
            "ocr_line_count": len(((live_guard or {}).get("ocr") or {}).get("lines") or []),
        }
        if live_guard
        else None,
        "next_steps": [
            "1. Trigger 'Sync Media' Shortcut on device to save uploaded video + cover into Camera Roll.",
            "2. Open IG New Reel -> select video & 3:4 cover.",
            "3. Run 'ipad_ctl.py --node <id> ig_finalize <pack.json>' to auto-fill caption (if HID KB ready), set Add AI Label, open Preview, run HARD 9:16 + Account QA Gate, and Save Draft!",
        ],
    }


def run_ig_finalize_reel(
    base_url: str,
    pack_path: str | Path,
    *,
    skip_caption: bool = False,
    skip_ai_label: bool = False,
    confirm_publish: bool = False,
    allow_off_hours: bool = False,
    qa_out: str | None = None,
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Deterministic IG 'New reel' composer finalizer with HARD Preview 9:16 & Account Gate.

    Call this once IG is on the 'New reel' details screen (video & cover selected):
      1. Validates Post Pack compliance rules (Caption 2.0, forbidden words, golden hours).
      2. Checks for any blocking iOS TCC/Update modal.
      3. Inserts caption via fast_input_caption (~1.5s with HID Keyboard) unless --skip-caption.
      4. Scrolls to 'Add AI Label' and sets exact target state (on/off) idempotently.
      5. Taps 'Preview' -> waits settled -> runs HARD 9:16 Visual Shrink Gate + Account Identity Lock.
         ABORTS IMMEDIATELY if video is shrunk/letterboxed/blank or wrong account is active!
      6. Only after QA passes 100%, taps 'Save draft' (or 'Share' if mode='publish' AND --confirm-publish).
    """
    t0 = time.monotonic()
    pp = Path(pack_path).expanduser().resolve()
    if not pp.is_file():
        return {"ok": False, "error": f"Post Pack file not found: {pp}"}
    pack = json.loads(pp.read_text(encoding="utf-8-sig"))
    if allow_off_hours:
        pack["allow_off_hours"] = True

    val = validate_post_pack(pack, fix_video=False, check_video=False, registry_path=registry_path)
    if not val["ok"]:
        return {"ok": False, "stage": "pack_lint", "validation": val, "error": "; ".join(val["errors"])}

    mode = val["mode"]
    if mode == "publish" and not confirm_publish:
        return {
            "ok": False,
            "stage": "publish_guard",
            "error": "Refusing to publish without explicit --confirm-publish flag (use mode='draft' or pass --confirm-publish).",
        }

    trace: list[dict[str, Any]] = []

    # 1. Blocking modal pre-check
    _, guard0 = _http_json(base_url, "GET", "/guard/screen?fresh=1", timeout=timeout)
    if (guard0.get("blocking_modal") or {}).get("blocked"):
        return {
            "ok": False,
            "stage": "blocking_modal",
            "blocking_modal": guard0.get("blocking_modal"),
            "error": guard0.get("error", "Blocking system modal active"),
        }
    trace.append({"step": "pre_modal_check", "ok": True, "capture_size": guard0.get("capture_size")})

    # 2. Fast caption insertion (if not skipped)
    if not skip_caption:
        cap_res = fast_input_caption(base_url, val["formatted_caption"], timeout=timeout)
        trace.append({"step": "caption", **cap_res})
        if not cap_res.get("ok"):
            return {"ok": False, "stage": "caption", "trace": trace, "error": cap_res.get("error")}
        if cap_res.get("strategy") == "clipboard_staged_manual_shortcut":
            return {
                "ok": False,
                "stage": "caption_needs_hid_or_skip",
                "trace": trace,
                "error": (
                    "BLE HID Keyboard is not subscribed on this device yet. "
                    "Either paste via 'Sync Clipboard' Shortcut first and re-run with --skip-caption, "
                    "or enable enable_hid_keyboard=true + re-pair Bluetooth."
                ),
            }
        # Tap OK if Instagram opened full-screen Caption sheet
        _c_ok, ok_tap = _http_json(
            base_url,
            "POST",
            "/tap_text",
            {"text": "OK", "exact": True, "region": [0.75, 0.0, 1.0, 0.14], "timeout": 2.0},
            timeout=10.0,
        )
        if ok_tap.get("ok"):
            trace.append({"step": "close_caption_sheet", "ok": True})
            _http_json(base_url, "POST", "/wait_settled", {"timeout": 2.0, "stable_ms": 300}, timeout=10.0)

    # 3. Idempotent Add AI Label toggle (scrolls down if needed)
    if not skip_ai_label:
        want_ai = "on" if pack.get("add_ai_label") else "off"
        _cs, sc_res = _http_json(
            base_url,
            "POST",
            "/scroll_to_text",
            {"text": "Add AI Label", "direction": "down", "max_swipes": 5, "tap": False},
            timeout=35.0,
        )
        if not sc_res.get("ok"):
            return {
                "ok": False,
                "stage": "find_ai_label",
                "trace": trace,
                "error": sc_res.get("error", "Could not locate 'Add AI Label'"),
            }
        _ct, tg_res = _http_json(
            base_url,
            "POST",
            "/tap_toggle",
            {"label": "Add AI Label", "target_state": want_ai, "timeout": 5.0},
            timeout=20.0,
        )
        trace.append({"step": "add_ai_label", "target": want_ai, **tg_res})
        if not tg_res.get("ok") or not tg_res.get("matched_target", True):
            return {
                "ok": False,
                "stage": "toggle_ai_label",
                "trace": trace,
                "error": tg_res.get("error") or f"Add AI Label did not reach '{want_ai}' (got {tg_res.get('after')})",
            }

    # 4. MANDATORY Preview -> Visual 9:16 Shrink Gate + Account Identity Lock
    _cp, prev_tap = _http_json(
        base_url,
        "POST",
        "/tap_text",
        {"text": "Preview", "exact": True, "timeout": 5.0},
        timeout=15.0,
    )
    if not prev_tap.get("ok"):
        return {
            "ok": False,
            "stage": "open_preview",
            "trace": trace,
            "error": prev_tap.get("error", "Could not find 'Preview' button before Save/Share"),
        }
    trace.append({"step": "tap_preview", "ok": True})
    time.sleep(1.0)
    _http_json(base_url, "POST", "/wait_settled", {"timeout": 3.0, "stable_ms": 380}, timeout=12.0)

    qa = run_ig_guard_qa(
        base_url,
        val["account"],
        check_preview=True,
        out_path=qa_out,
        registry_path=registry_path,
        timeout=timeout,
    )
    trace.append({"step": "hard_preview_qa_gate", **qa})
    if not qa.get("pass_to_share"):
        return {
            "ok": False,
            "stage": "hard_preview_qa_aborted",
            "aborted_before_action": True,
            "qa": qa,
            "trace": trace,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "error": f"ABORTED BEFORE {mode.upper()}: {qa.get('error')}",
        }

    # 5. Execute final Save draft or Share ONLY AFTER all hard QA gates passed!
    action_label = "Share" if mode == "publish" else "Save draft"
    _ca, act_res = _http_json(
        base_url,
        "POST",
        "/tap_text",
        {"text": action_label, "exact": True, "region": [0.0, 0.70, 1.0, 1.0], "timeout": 5.0},
        timeout=15.0,
    )
    trace.append({"step": f"final_{mode}", "button": action_label, **act_res})
    return {
        "ok": bool(act_res.get("ok")),
        "stage": f"completed_{mode}" if act_res.get("ok") else f"failed_{mode}",
        "account": val["account"],
        "mode": mode,
        "qa": qa,
        "trace": trace,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "error": act_res.get("error"),
    }
