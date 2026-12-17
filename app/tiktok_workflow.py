"""Deterministic Guarded TikTok US Organic Posting Workflow (Apple Remote v5).

Supports standalone TikTok US posting AND dual-platform (IG + TikTok) posting from the same
clean, watermark-free original MP4:
  1. ``run_tiktok_check_env``: Live US-locale & anti-VN-leak audit (Shop / $ / US state / VPN / no warnings).
  2. ``run_tiktok_stage``: PC-side TikTok rule lint + iOS-safe MP4 preflight + Media Inbox upload +
     UTF-8 TikTok caption staged to /clipboard + live blocking modal check.
  3. ``run_tiktok_finalize``: Deterministic TikTok Post composer finalizer — fast caption input,
     opens 'More options' -> toggles 'AI-generated content' = ON idempotently -> returns to Post ->
     runs blocking modal + VN-leak guard + QA screenshot -> saves 'Drafts' (or 'Post' with --confirm-publish).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ig_workflow import _http_json, _http_upload_file, fast_input_caption
from post_pack import ACCOUNT_REGISTRY_PATH, load_account_registry, norm_handle, validate_post_pack


def run_tiktok_check_env(
    base_url: str,
    *,
    expected_account: str = "",
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Audit active TikTok screen for clean US environment, blocking modals, and optional handle match."""
    code, res = _http_json(base_url, "GET", "/guard/tiktok_env?fresh=1", timeout=timeout)
    if code == 0:
        return {"ok": False, "error": res.get("error", "Bridge unreachable")}

    modal = res.get("blocking_modal") or {}
    if modal.get("blocked"):
        return {
            "ok": False,
            "gate_failed": "blocking_modal",
            "blocking_modal": modal,
            "tiktok_env": res.get("tiktok_env"),
            "error": res.get("error", "Blocking system modal active"),
        }

    acct_res = None
    if expected_account:
        exp = norm_handle(expected_account)
        others = [h for h in load_account_registry(registry_path).keys() if h != exp]
        _ca, acct_res = _http_json(
            base_url,
            "POST",
            "/guard/assert_account",
            {"expected": exp, "known_other_handles": others, "fresh": False},
            timeout=timeout,
        )
        if not acct_res.get("ok"):
            return {
                "ok": False,
                "gate_failed": "account_identity",
                "tiktok_env": res.get("tiktok_env"),
                "account_check": acct_res,
                "error": acct_res.get("error"),
            }

    env = res.get("tiktok_env") or {}
    return {
        "ok": bool(env.get("ok")),
        "clean_us": bool(env.get("clean_us")),
        "capture_size": res.get("capture_size"),
        "stream_state": res.get("stream_state"),
        "blocking_modal": modal,
        "tiktok_env": env,
        "account_check": acct_res,
        "error": env.get("error"),
    }


def run_tiktok_stage(
    base_url: str,
    pack_path: str | Path,
    *,
    dry_run: bool = False,
    confirm_publish: bool = False,
    allow_off_hours: bool = False,
    fix_video: bool = True,
    skip_upload: bool = False,
    verify_live_screen: bool = True,
    registry_path: Path = ACCOUNT_REGISTRY_PATH,
) -> dict[str, Any]:
    """Phase 1 (PC-side): Lint Post Pack for TikTok US -> Auto iOS-Safe MP4 -> Upload + Clipboard Stage."""
    t0 = time.monotonic()
    pp = Path(pack_path).expanduser().resolve()
    if not pp.is_file():
        return {"ok": False, "error": f"Post Pack file not found: {pp}"}
    try:
        pack = json.loads(pp.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {"ok": False, "error": f"Invalid Post Pack JSON: {exc}"}

    if allow_off_hours:
        pack["allow_off_hours"] = True

    val = validate_post_pack(
        pack,
        fix_video=fix_video,
        check_video=True,
        target_platform="tiktok",
        registry_path=registry_path,
    )
    if not val["ok"]:
        return {
            "ok": False,
            "stage": "tiktok_preflight_lint",
            "validation": val,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "error": "; ".join(val["errors"]),
        }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "stage": "tiktok_staged_dry_run",
            "account": val["account"],
            "node": val["node"],
            "mode": val["mode"],
            "formatted_tiktok_caption": val["formatted_tiktok_caption"],
            "resolved_video": val["resolved_video"],
            "add_ai_label": bool(pack.get("add_ai_label", True)),
            "validation": val,
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    if val["mode"] == "publish" and not confirm_publish:
        return {
            "ok": False,
            "stage": "publish_guard",
            "error": "Post Pack has mode='publish' but --confirm-publish was not passed.",
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    uploaded: list[dict[str, Any]] = []
    clipboard_res: dict[str, Any] | None = None
    if not skip_upload:
        files_to_push: list[Path] = [Path(val["resolved_video"])]
        if pack.get("cover"):
            files_to_push.append(Path(str(pack["cover"])).expanduser().resolve())
        for idx, fp in enumerate(files_to_push):
            code, ures = _http_upload_file(base_url, fp, clear=(idx == 0))
            if code != 200 or not ures.get("ok"):
                return {
                    "ok": False,
                    "stage": "media_upload",
                    "file": str(fp),
                    "error": ures.get("error", f"Upload failed HTTP {code}"),
                }
            uploaded.append({"filename": ures.get("filename"), "size": ures.get("size")})

        code, clipboard_res = _http_json(
            base_url,
            "POST",
            "/clipboard",
            {"text": val["formatted_tiktok_caption"]},
        )
        if code != 200 or not clipboard_res.get("ok"):
            return {
                "ok": False,
                "stage": "clipboard_stage",
                "uploaded": uploaded,
                "error": (clipboard_res or {}).get("error", f"Clipboard stage failed HTTP {code}"),
            }

    _, st = _http_json(base_url, "GET", "/status", timeout=10.0)
    live_env = None
    if verify_live_screen and st.get("airplay_window"):
        _, live_env = _http_json(base_url, "GET", "/guard/tiktok_env?fresh=1", timeout=20.0)
        if (live_env.get("blocking_modal") or {}).get("blocked"):
            return {
                "ok": False,
                "stage": "live_blocking_modal",
                "live_env": live_env,
                "error": live_env.get("error", "Blocking system modal active on device"),
            }
        if (live_env.get("tiktok_env") or {}).get("vn_leaks"):
            return {
                "ok": False,
                "stage": "vn_locale_leak",
                "live_env": live_env,
                "error": live_env["tiktok_env"].get("error", "VN locale leak detected on TikTok"),
            }

    return {
        "ok": True,
        "stage": "tiktok_ready_on_device",
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "account": val["account"],
        "node": val["node"],
        "mode": val["mode"],
        "formatted_tiktok_caption": val["formatted_tiktok_caption"],
        "resolved_video": val["resolved_video"],
        "add_ai_label": bool(pack.get("add_ai_label", True)),
        "uploaded": uploaded,
        "clipboard": clipboard_res,
        "device": {
            "device_name": st.get("device_name"),
            "mode": st.get("mode"),
            "airplay_window": st.get("airplay_window"),
            "hid_subscribed": st.get("hid_subscribed"),
            "hid_keyboard_subscribed": st.get("hid_keyboard_subscribed"),
            "capture_size": st.get("capture_size"),
        },
        "live_env": live_env,
        "validation": val,
        "next_steps": [
            "1. Tap 'Sync Media' / 'Get media' Shortcut so clean MP4 enters Camera Roll (never re-download watermarked TikTok videos!).",
            "2. Open TikTok -> '+' -> Upload clean MP4 -> Next (optional Select cover).",
            "3. Run 'ipad_ctl.py --node <id> tiktok_finalize <pack.json>' to paste caption, toggle 'AI-generated content = ON', check US env, and save Drafts / Post.",
        ],
    }


def run_tiktok_finalize(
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
    """Deterministic TikTok Post composer finalizer with mandatory AI-generated toggle & US Env Guard.

    Call once TikTok is on the 'Post' details screen (video selected):
      1. Lints Post Pack for TikTok rules + golden hours.
      2. Checks blocking TCC modal & zero VN-locale leak.
      3. Inserts TikTok caption via fast_input_caption (~1.5s with HID KB) unless --skip-caption.
      4. Opens 'More options' -> toggles 'AI-generated content' ON/OFF idempotently -> closes sheet.
      5. Captures final QA proof screenshot & re-verifies no blocking modal / VN leak.
      6. Taps 'Drafts' (default safe mode) or 'Post' (ONLY if mode='publish' AND --confirm-publish).
    """
    t0 = time.monotonic()
    pp = Path(pack_path).expanduser().resolve()
    if not pp.is_file():
        return {"ok": False, "error": f"Post Pack file not found: {pp}"}
    pack = json.loads(pp.read_text(encoding="utf-8-sig"))
    if allow_off_hours:
        pack["allow_off_hours"] = True

    val = validate_post_pack(
        pack,
        fix_video=False,
        check_video=False,
        target_platform="tiktok",
        registry_path=registry_path,
    )
    if not val["ok"]:
        return {"ok": False, "stage": "tiktok_pack_lint", "validation": val, "error": "; ".join(val["errors"])}

    mode = val["mode"]
    if mode == "publish" and not confirm_publish:
        return {
            "ok": False,
            "stage": "publish_guard",
            "error": "Refusing to publish to TikTok without explicit --confirm-publish flag.",
        }

    trace: list[dict[str, Any]] = []

    # 1. Blocking modal + VN leak pre-check
    _, env0 = _http_json(base_url, "GET", "/guard/tiktok_env?fresh=1", timeout=timeout)
    if (env0.get("blocking_modal") or {}).get("blocked"):
        return {
            "ok": False,
            "stage": "blocking_modal",
            "blocking_modal": env0.get("blocking_modal"),
            "error": env0.get("error", "Blocking modal active"),
        }
    if (env0.get("tiktok_env") or {}).get("vn_leaks"):
        return {
            "ok": False,
            "stage": "vn_locale_leak",
            "tiktok_env": env0.get("tiktok_env"),
            "error": env0["tiktok_env"].get("error", "VN locale leak detected"),
        }
    trace.append({"step": "pre_tiktok_env", "ok": True, "capture_size": env0.get("capture_size")})

    # 2. Fast caption insertion
    if not skip_caption:
        cap_res = fast_input_caption(base_url, val["formatted_tiktok_caption"], timeout=timeout)
        trace.append({"step": "caption", **cap_res})
        if not cap_res.get("ok"):
            return {"ok": False, "stage": "caption", "trace": trace, "error": cap_res.get("error")}
        if cap_res.get("strategy") == "clipboard_staged_manual_shortcut":
            return {
                "ok": False,
                "stage": "caption_needs_hid_or_skip",
                "trace": trace,
                "error": (
                    "BLE HID Keyboard not subscribed. Paste via 'Sync Clipboard' Shortcut (or Phone Mini App Copy) "
                    "then re-run with --skip-caption."
                ),
            }
        # Dismiss keyboard if Done button is visible
        _cd, _done = _http_json(
            base_url,
            "POST",
            "/tap_text",
            {"text": "Done", "exact": True, "region": [0.70, 0.45, 1.0, 0.75], "timeout": 1.5},
            timeout=8.0,
        )

    # 3. Mandatory TikTok 'AI-generated content' toggle inside 'More options'
    if not skip_ai_label:
        want_ai = "on" if pack.get("add_ai_label", True) else "off"
        # Open 'More options' if 'AI-generated content' isn't already visible
        _cm, more_res = _http_json(
            base_url,
            "POST",
            "/scroll_to_text",
            {"text": "More options", "direction": "down", "max_swipes": 4, "tap": True},
            timeout=30.0,
        )
        opened_more = bool(more_res.get("ok"))
        if opened_more:
            trace.append({"step": "open_more_options", "ok": True})
            _http_json(base_url, "POST", "/wait_settled", {"timeout": 2.5, "stable_ms": 340}, timeout=10.0)

        _cs, sc_ai = _http_json(
            base_url,
            "POST",
            "/scroll_to_text",
            {"text": "AI-generated content", "direction": "down", "max_swipes": 5, "tap": False},
            timeout=35.0,
        )
        if not sc_ai.get("ok"):
            return {
                "ok": False,
                "stage": "find_tiktok_ai_label",
                "trace": trace,
                "error": sc_ai.get("error", "Could not locate 'AI-generated content' toggle"),
            }
        _ct, tg_res = _http_json(
            base_url,
            "POST",
            "/tap_toggle",
            {"label": "AI-generated content", "target_state": want_ai, "timeout": 5.0},
            timeout=20.0,
        )
        trace.append({"step": "tiktok_ai_label", "target": want_ai, **tg_res})
        if not tg_res.get("ok") or not tg_res.get("matched_target", True):
            return {
                "ok": False,
                "stage": "toggle_tiktok_ai_label",
                "trace": trace,
                "error": tg_res.get("error") or f"AI-generated content did not reach '{want_ai}'",
            }
        if opened_more:
            # Close More options bottom sheet (tap top neutral dimmer or swipe down)
            _http_json(base_url, "POST", "/safe_tap", {"x": 0.50, "y": 0.14}, timeout=12.0)
            _http_json(base_url, "POST", "/wait_settled", {"timeout": 2.5, "stable_ms": 340}, timeout=10.0)

    # 4. Final QA screenshot + modal/leak gate
    if qa_out:
        _http_json(base_url, "POST", "/batch", [{"op": "screenshot", "out": qa_out}], timeout=15.0)
    _, env_final = _http_json(base_url, "GET", "/guard/tiktok_env?fresh=1", timeout=timeout)
    trace.append({"step": "final_tiktok_guard", "ok": bool(env_final.get("ok")), "tiktok_env": env_final.get("tiktok_env")})
    if not env_final.get("ok"):
        return {
            "ok": False,
            "stage": "final_tiktok_guard_aborted",
            "aborted_before_action": True,
            "trace": trace,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "error": f"ABORTED BEFORE TIKTOK {mode.upper()}: {env_final.get('error')}",
        }

    # 5. Execute Drafts or Post
    action_label = "Post" if mode == "publish" else "Drafts"
    _ca, act_res = _http_json(
        base_url,
        "POST",
        "/tap_text",
        {"text": action_label, "exact": True, "region": [0.0, 0.78, 1.0, 1.0], "timeout": 5.0},
        timeout=15.0,
    )
    trace.append({"step": f"final_tiktok_{mode}", "button": action_label, **act_res})
    return {
        "ok": bool(act_res.get("ok")),
        "stage": f"tiktok_completed_{mode}" if act_res.get("ok") else f"tiktok_failed_{mode}",
        "account": val["account"],
        "mode": mode,
        "trace": trace,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "error": act_res.get("error"),
    }
