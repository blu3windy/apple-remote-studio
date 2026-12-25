"""Modular AI Vision, Guardrail, HID Keyboard, Macro & Smart Batch controller mixin for RemoteEngine."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time

from core.capture import wait_settled_frames
from core.keyboard_macro import (
    run_server_clear_text,
    run_server_hold_drag,
    run_server_paste,
    run_server_type_text,
)
from ocr_engine import detect_toggle_state, find_text_matches
from safety_guards import (
    assert_account_handle,
    check_danger_tap,
    detect_system_blocking_modal,
    inspect_music_candidates,
    inspect_preview_frame,
    inspect_tiktok_environment,
)


class AiActionsMixin:
    """Separates high-level AI vision, OCR, guardrails, and batch orchestration from low-level BLE/UxPlay hardware."""

    def ai_clipboard_set(self, text: str) -> dict:
        res = self._ai_server.media_inbox.set_clipboard(text)  # type: ignore[attr-defined]
        self._log(f"[Clipboard] Đã nạp {res['length']} ký tự UTF-8 ({res['lan_url']}).")  # type: ignore[attr-defined]
        return res

    def ai_clipboard_get(self) -> dict:
        return self._ai_server.media_inbox.get_clipboard()  # type: ignore[attr-defined]

    def ai_wait_settled_sync(
        self,
        *,
        timeout: float = 3.5,
        stable_ms: int = 420,
        poll_ms: int = 110,
        max_diff: float = 0.004,
    ) -> dict:
        return wait_settled_frames(
            self.capture_ipad_screenshot,  # type: ignore[attr-defined]
            timeout=timeout,
            stable_ms=stable_ms,
            poll_ms=poll_ms,
            max_diff=max_diff,
        )

    def ai_ocr_sync(self, *, fresh: bool = True) -> dict:
        now = time.monotonic()
        if not fresh and self._last_ocr_result is not None and (now - self._last_ocr_ts) < 1.5:  # type: ignore[attr-defined]
            return dict(self._last_ocr_result, cached=True)  # type: ignore[attr-defined]
        img, meta = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
        if img is None:
            return {"ok": False, "error": meta.get("error", "No mirror window")}
        res = self._ocr.recognize(img)  # type: ignore[attr-defined]
        if res.get("ok"):
            self._last_ocr_result = res  # type: ignore[attr-defined]
            self._last_ocr_ts = time.monotonic()  # type: ignore[attr-defined]
        return res

    def ai_guard_screen_sync(self, *, include_preview: bool = False, fresh: bool = True) -> dict:
        img, meta = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
        if img is None:
            return {"ok": False, "error": meta.get("error", "No mirror window")}
        if not fresh and self._last_ocr_result is not None and (time.monotonic() - self._last_ocr_ts) < 1.5:  # type: ignore[attr-defined]
            ocr = dict(self._last_ocr_result, cached=True)  # type: ignore[attr-defined]
        else:
            ocr = self._ocr.recognize(img)  # type: ignore[attr-defined]
            if ocr.get("ok"):
                self._last_ocr_result = ocr  # type: ignore[attr-defined]
                self._last_ocr_ts = time.monotonic()  # type: ignore[attr-defined]
        modal = detect_system_blocking_modal(ocr)
        out: dict = {
            "ok": not modal.get("blocked", False),
            "capture_size": f"{img.width}x{img.height}",
            "stream_healthy": meta.get("stream_healthy"),
            "stream_state": meta.get("stream_state"),
            "blocking_modal": modal,
            "ocr": ocr,
        }
        if include_preview:
            out["preview_qa"] = inspect_preview_frame(img)
            if out["preview_qa"].get("shrunk"):
                out["ok"] = False
        if modal.get("blocked"):
            out["error"] = f"BLOCKING_MODAL ({modal.get('kind')}): {modal.get('hint')}"
            self._log(f"[Guard] Phát hiện popup chặn hệ thống ({modal.get('kind')}): {modal.get('title')}")  # type: ignore[attr-defined]
        return out

    def ai_check_preview_sync(self, *, save_path: str | None = None) -> dict:
        img, meta = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
        if img is None:
            return {"ok": False, "shrunk": False, "error": meta.get("error", "No mirror window")}
        qa = inspect_preview_frame(img)
        qa["capture_size"] = f"{img.width}x{img.height}"
        qa["stream_healthy"] = meta.get("stream_healthy")
        if save_path:
            out_p = Path(save_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_p, format="PNG")
            qa["saved_path"] = str(out_p)
        if qa.get("shrunk"):
            self._log(f"[Guard] CẢNH BÁO PREVIEW LỖI ({qa.get('kind')}): {qa.get('reason')}")  # type: ignore[attr-defined]
        else:
            self._log(  # type: ignore[attr-defined]
                f"[Guard] Preview 9:16 OK ({qa.get('content_width_ratio')}w x {qa.get('content_height_ratio')}h, "
                f"border={qa.get('border_uniformity')})."
            )
        return qa

    def ai_assert_account_sync(
        self,
        expected_handle: str,
        *,
        known_other_handles: list[str] | None = None,
        fresh: bool = True,
    ) -> dict:
        ocr = self.ai_ocr_sync(fresh=fresh)
        if not ocr.get("ok"):
            return {"ok": False, "matched": False, "error": ocr.get("error", "OCR failed")}
        modal = detect_system_blocking_modal(ocr)
        if modal.get("blocked"):
            return {
                "ok": False,
                "matched": False,
                "blocking_modal": modal,
                "error": f"BLOCKING_MODAL ({modal.get('kind')}): {modal.get('hint')}",
            }
        res = assert_account_handle(ocr, expected_handle, known_other_handles=known_other_handles)
        if not res.get("ok"):
            self._log(f"[Guard] Xác minh kênh thất bại: {res.get('error')}")  # type: ignore[attr-defined]
        return res

    def ai_check_music_sync(
        self,
        *,
        query: str = "",
        forbidden_words: list[str] | None = None,
        fresh: bool = True,
    ) -> dict:
        ocr = self.ai_ocr_sync(fresh=fresh)
        if not ocr.get("ok"):
            return {"ok": False, "error": ocr.get("error", "OCR failed"), "safe_candidates": [], "rejected": []}
        return inspect_music_candidates(ocr, query=query, forbidden_words=forbidden_words)

    def ai_check_tiktok_env_sync(self, *, fresh: bool = True) -> dict:
        img, meta = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
        if img is None:
            return {"ok": False, "error": meta.get("error", "No mirror window")}
        if not fresh and self._last_ocr_result is not None and (time.monotonic() - self._last_ocr_ts) < 1.5:  # type: ignore[attr-defined]
            ocr = dict(self._last_ocr_result, cached=True)  # type: ignore[attr-defined]
        else:
            ocr = self._ocr.recognize(img)  # type: ignore[attr-defined]
            if ocr.get("ok"):
                self._last_ocr_result = ocr  # type: ignore[attr-defined]
                self._last_ocr_ts = time.monotonic()  # type: ignore[attr-defined]
        modal = detect_system_blocking_modal(ocr)
        tt_env = inspect_tiktok_environment(ocr)
        ok = (not modal.get("blocked", False)) and bool(tt_env.get("ok"))
        err = None
        if modal.get("blocked"):
            err = f"BLOCKING_MODAL ({modal.get('kind')}): {modal.get('hint')}"
        elif not tt_env.get("ok"):
            err = tt_env.get("error")
        return {
            "ok": ok,
            "capture_size": f"{img.width}x{img.height}",
            "stream_state": meta.get("stream_state"),
            "blocking_modal": modal,
            "tiktok_env": tt_env,
            "error": err,
        }

    def ai_safe_tap_sync(
        self,
        u: float,
        v: float,
        *,
        hold_ms: int = 85,
        count: int = 1,
        force: bool = False,
        check_modal: bool = True,
        extra_danger_labels: list[str] | None = None,
        fresh_ocr: bool = False,
    ) -> dict:
        if not force:
            ocr = self.ai_ocr_sync(fresh=fresh_ocr)
            if ocr.get("ok"):
                if check_modal:
                    modal = detect_system_blocking_modal(ocr)
                    if modal.get("blocked"):
                        self._log(f"[Guard] Chặn tap ({u:.3f},{v:.3f}) vì popup hệ thống ({modal.get('kind')}).")  # type: ignore[attr-defined]
                        return {
                            "ok": False,
                            "blocked": True,
                            "block_type": "blocking_modal",
                            "blocking_modal": modal,
                            "error": f"BLOCKED_BY_SYSTEM_MODAL ({modal.get('kind')}): {modal.get('hint')}",
                        }
                danger = check_danger_tap(ocr, u, v, extra_danger_labels=extra_danger_labels)
                if danger.get("blocked"):
                    self._log(f"[Guard] Chặn tap nguy hiểm ({u:.3f},{v:.3f}) trúng '{danger.get('label')}'.")  # type: ignore[attr-defined]
                    return {
                        "ok": False,
                        "blocked": True,
                        "block_type": "danger_zone",
                        "danger": danger,
                        "error": f"BLOCKED_DANGER_TAP ({danger.get('label')}): {danger.get('reason')}",
                    }
        ok, msg = self.ai_tap_sync(u, v, hold_ms=hold_ms, count=count)  # type: ignore[attr-defined]
        return {"ok": ok, "blocked": False, "x": u, "y": v, "message": msg}

    def ai_wait_for_text_sync(
        self,
        text: str,
        *,
        timeout: float = 10.0,
        interval: float = 0.45,
        gone: bool = False,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
    ) -> dict:
        query = str(text or "").strip()
        if not query:
            return {"ok": False, "error": "text is required"}
        timeout_s = max(0.2, min(60.0, float(timeout)))
        poll_s = max(0.12, min(5.0, float(interval)))
        t0 = time.monotonic()
        deadline = t0 + timeout_s
        last_err = ""
        scans = 0

        while True:
            scans += 1
            ocr = self.ai_ocr_sync(fresh=True)
            if not ocr.get("ok"):
                last_err = str(ocr.get("error") or "OCR failed")
            else:
                matches = find_text_matches(
                    ocr,
                    query,
                    exact=exact,
                    case_sensitive=case_sensitive,
                    region=region,
                )
                elapsed = round(time.monotonic() - t0, 3)
                if gone and not matches:
                    return {
                        "ok": True,
                        "gone": True,
                        "text": query,
                        "elapsed_sec": elapsed,
                        "scans": scans,
                    }
                if (not gone) and matches:
                    return {
                        "ok": True,
                        "found": True,
                        "text": query,
                        "match": matches[0],
                        "matches": matches,
                        "elapsed_sec": elapsed,
                        "scans": scans,
                        "engine": ocr.get("engine"),
                    }
            rem = deadline - time.monotonic()
            if rem <= 0:
                return {
                    "ok": False,
                    "found": False if not gone else True,
                    "gone": False if gone else None,
                    "text": query,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                    "scans": scans,
                    "error": last_err
                    or (
                        f"Text {query!r} did not disappear within {timeout_s:.1f}s"
                        if gone
                        else f"Text {query!r} not found within {timeout_s:.1f}s"
                    ),
                }
            time.sleep(min(poll_s, rem))

    def ai_tap_text_sync(
        self,
        text: str,
        *,
        index: int = 0,
        exact: bool = False,
        case_sensitive: bool = False,
        timeout: float = 5.0,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        region: list[float] | None = None,
        settle: bool = True,
        hold_ms: int = 85,
        count: int = 1,
    ) -> dict:
        query = str(text or "").strip()
        if not query:
            return {"ok": False, "error": "text is required"}
        idx = max(0, int(index))
        t0 = time.monotonic()
        wait_res = self.ai_wait_for_text_sync(
            query,
            timeout=timeout,
            interval=0.35,
            gone=False,
            exact=exact,
            case_sensitive=case_sensitive,
            region=region,
        )
        if not wait_res.get("ok"):
            return wait_res
        matches = wait_res.get("matches") or []
        if idx >= len(matches):
            return {
                "ok": False,
                "error": f"Only {len(matches)} match(es) for {query!r}, requested index={idx}",
                "matches": matches,
            }
        chosen = matches[idx]
        settle_info = None
        if settle:
            settle_info = self.ai_wait_settled_sync(timeout=1.6, stable_ms=260, poll_ms=90)
            if settle_info.get("ok") and int(settle_info.get("frames", 0)) > 4:
                ocr2 = self.ai_ocr_sync(fresh=True)
                if ocr2.get("ok"):
                    m2 = find_text_matches(ocr2, query, exact=exact, case_sensitive=case_sensitive, region=region)
                    if idx < len(m2):
                        chosen = m2[idx]
                        matches = m2

        tx = max(0.005, min(0.995, round(float(chosen["cx"]) + float(offset_x), 4)))
        ty = max(0.005, min(0.995, round(float(chosen["cy"]) + float(offset_y), 4)))
        ok, msg = self.ai_tap_sync(tx, ty, hold_ms=hold_ms, count=count)  # type: ignore[attr-defined]
        return {
            "ok": ok,
            "tapped": [tx, ty],
            "x": tx,
            "y": ty,
            "match": chosen,
            "matches_count": len(matches),
            "settled": settle_info,
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "message": msg,
        }

    def ai_tap_toggle_sync(
        self,
        label: str,
        *,
        target_state: str | None = None,
        toggle_x: float | None = None,
        timeout: float = 5.0,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
    ) -> dict:
        query = str(label or "").strip()
        if not query:
            return {"ok": False, "error": "label is required"}
        wanted: str | None = None
        if target_state is not None and str(target_state).strip() != "":
            wanted = str(target_state).strip().lower()
            if wanted in ("true", "1", "enable", "enabled"):
                wanted = "on"
            elif wanted in ("false", "0", "disable", "disabled"):
                wanted = "off"
            if wanted not in ("on", "off"):
                return {"ok": False, "error": f"target_state must be 'on', 'off', or null (got {target_state!r})"}

        t0 = time.monotonic()
        deadline = t0 + max(0.2, min(30.0, float(timeout)))
        chosen = None
        img = None
        last_err = ""

        while True:
            cap_img, meta = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
            if cap_img is None:
                last_err = meta.get("error", "No mirror window")
            else:
                ocr = self._ocr.recognize(cap_img)  # type: ignore[attr-defined]
                if not ocr.get("ok"):
                    last_err = str(ocr.get("error") or "OCR failed")
                else:
                    matches = find_text_matches(ocr, query, exact=exact, case_sensitive=case_sensitive, region=region)
                    if matches:
                        chosen = matches[0]
                        img = cap_img
                        break
            rem = deadline - time.monotonic()
            if rem <= 0:
                return {"ok": False, "error": last_err or f"Toggle label {query!r} not found within {timeout:.1f}s"}
            time.sleep(min(0.35, rem))

        assert img is not None and chosen is not None
        det = detect_toggle_state(img, chosen, toggle_x=toggle_x)
        if not det.get("found"):
            return {"ok": False, "label": query, "match": chosen, "error": det.get("error", "Toggle pill not detected")}

        before = str(det["state"])
        tx = float(det["cx"])
        ty = float(det["cy"])

        if wanted is not None and before == wanted:
            self._log(f"[AI] Toggle '{query}' đã ở trạng thái {before.upper()} (không cần bấm).")  # type: ignore[attr-defined]
            return {
                "ok": True,
                "label": query,
                "before": before,
                "after": before,
                "tapped": False,
                "changed": False,
                "matched_target": True,
                "x": tx,
                "y": ty,
                "confidence": det.get("confidence"),
                "match": chosen,
                "metrics": det.get("metrics"),
            }

        ok, msg = self.ai_tap_sync(tx, ty, hold_ms=85, count=1)  # type: ignore[attr-defined]
        if not ok:
            return {"ok": False, "label": query, "before": before, "tapped": False, "x": tx, "y": ty, "error": msg}

        time.sleep(0.45)
        self.ai_wait_settled_sync(timeout=1.5, stable_ms=260, poll_ms=90)
        img2, _meta2 = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
        det2 = detect_toggle_state(img2, chosen, toggle_x=tx) if img2 is not None else {"found": False, "state": "unknown"}
        after = str(det2.get("state", "unknown"))
        matched_target = True if wanted is None else (after == wanted)
        self._log(f"[AI] Toggle '{query}' ({tx:.3f},{ty:.3f}): {before} -> {after} (target={wanted or 'flip'})")  # type: ignore[attr-defined]
        return {
            "ok": True,
            "label": query,
            "before": before,
            "after": after,
            "tapped": True,
            "changed": after != before,
            "matched_target": matched_target,
            "x": tx,
            "y": ty,
            "match": chosen,
            "before_metrics": det.get("metrics"),
            "after_metrics": det2.get("metrics"),
            "message": msg,
        }

    def ai_scroll_to_text_sync(
        self,
        text: str,
        *,
        direction: str = "down",
        max_swipes: int = 8,
        swipe_distance: float = 0.28,
        x: float = 0.5,
        y_start: float | None = None,
        y_end: float | None = None,
        tap: bool = False,
        exact: bool = False,
        case_sensitive: bool = False,
        region: list[float] | None = None,
        settle_timeout: float = 2.5,
        ms: int = 340,
    ) -> dict:
        query = str(text or "").strip()
        if not query:
            return {"ok": False, "error": "text is required"}
        n_max = max(0, min(25, int(max_swipes)))
        dist = max(0.08, min(0.65, float(swipe_distance)))
        dir_low = str(direction or "down").strip().lower()
        t0 = time.monotonic()

        if y_start is not None and y_end is not None:
            sx1, sy1, sx2, sy2 = float(x), float(y_start), float(x), float(y_end)
        elif dir_low == "down":
            sy1 = min(0.80, 0.50 + dist / 2.0)
            sy2 = max(0.20, 0.50 - dist / 2.0)
            sx1 = sx2 = max(0.10, min(0.90, float(x)))
        elif dir_low == "up":
            sy1 = max(0.20, 0.50 - dist / 2.0)
            sy2 = min(0.80, 0.50 + dist / 2.0)
            sx1 = sx2 = max(0.10, min(0.90, float(x)))
        elif dir_low == "right":
            sx1 = min(0.85, 0.50 + dist / 2.0)
            sx2 = max(0.15, 0.50 - dist / 2.0)
            sy1 = sy2 = 0.50
        elif dir_low == "left":
            sx1 = max(0.15, 0.50 - dist / 2.0)
            sx2 = min(0.85, 0.50 + dist / 2.0)
            sy1 = sy2 = 0.50
        else:
            return {"ok": False, "error": f"Invalid direction: {direction!r} (use down|up|left|right)"}

        for attempt in range(n_max + 1):
            ocr = self.ai_ocr_sync(fresh=True)
            if not ocr.get("ok"):
                return {"ok": False, "found": False, "swipes": attempt, "error": ocr.get("error", "OCR failed")}
            matches = find_text_matches(ocr, query, exact=exact, case_sensitive=case_sensitive, region=region)
            if matches:
                chosen = matches[0]
                tap_res = None
                if tap:
                    ok_t, msg_t = self.ai_tap_sync(chosen["cx"], chosen["cy"], hold_ms=85, count=1)  # type: ignore[attr-defined]
                    tap_res = {"ok": ok_t, "x": chosen["cx"], "y": chosen["cy"], "message": msg_t}
                return {
                    "ok": True,
                    "found": True,
                    "swipes": attempt,
                    "match": chosen,
                    "matches_count": len(matches),
                    "tapped": bool(tap),
                    "tap_result": tap_res,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                }
            if attempt >= n_max:
                break
            ok_s, msg_s = self.ai_swipe_sync(sx1, sy1, sx2, sy2, ms=ms)  # type: ignore[attr-defined]
            if not ok_s:
                return {"ok": False, "found": False, "swipes": attempt, "error": msg_s}
            self.ai_wait_settled_sync(timeout=settle_timeout, stable_ms=420, poll_ms=110)

        return {
            "ok": False,
            "found": False,
            "swipes": n_max,
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "error": f"Text {query!r} not found after {n_max} {dir_low} swipe(s)",
        }

    def ai_hid_type_sync(self, text: str, delay_ms: int = 25, press_enter: bool = False) -> dict:
        if not self._loop or self._closing:  # type: ignore[attr-defined]
            return {"ok": False, "error": "Engine loop is not running"}
        timeout_s = max(10.0, len(str(text or "")) * max(25, int(delay_ms)) * 2.5 / 1000.0 + 6.0)
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._ai_hid_type_async(text, delay_ms=delay_ms, press_enter=press_enter),  # type: ignore[attr-defined]
                self._loop,  # type: ignore[attr-defined]
            )
            return fut.result(timeout=timeout_s)
        except Exception as exc:
            return {"ok": False, "error": f"hid_type error: {exc}"}

    def ai_hid_hotkey_sync(self, modifiers, key: str = "", hold_ms: int = 45) -> dict:
        if not self._loop or self._closing:  # type: ignore[attr-defined]
            return {"ok": False, "error": "Engine loop is not running"}
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._ai_hid_hotkey_async(modifiers, key=key, hold_ms=hold_ms),  # type: ignore[attr-defined]
                self._loop,  # type: ignore[attr-defined]
            )
            return fut.result(timeout=8.0)
        except Exception as exc:
            return {"ok": False, "error": f"hid_hotkey error: {exc}"}

    def ai_type_text_sync(
        self,
        text: str,
        *,
        url_keyboard: bool = False,
        telex: bool = True,
        delay_ms: int = 260,
        hold_ms: int = 80,
        layout: str = "auto",
        prefer_hid: bool = True,
    ) -> dict:
        return run_server_type_text(
            self,  # type: ignore[arg-type]
            text,
            url_keyboard=url_keyboard,
            telex=telex,
            delay_ms=delay_ms,
            hold_ms=hold_ms,
            layout=layout,
            prefer_hid=prefer_hid,
        )

    def ai_clear_text_sync(self, *, hold_ms: int = 1800, layout: str = "auto") -> dict:
        return run_server_clear_text(self, hold_ms=hold_ms, layout=layout)  # type: ignore[arg-type]

    def ai_paste_sync(self, x: float, y: float, *, offset_y: float = 0.055, wait_ms: int = 460) -> dict:
        return run_server_paste(self, x, y, offset_y=offset_y, wait_ms=wait_ms)  # type: ignore[arg-type]

    def ai_hold_drag_sync(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        button: int = 3,
        ms: int = 600,
        steps: int = 16,
        settle_ms: int = 200,
    ) -> dict:
        return run_server_hold_drag(
            self,  # type: ignore[arg-type]
            x1,
            y1,
            x2,
            y2,
            button=button,
            ms=ms,
            steps=steps,
            settle_ms=settle_ms,
        )

    def ai_batch_sync(self, steps: list) -> dict:
        """Execute a smart server-side batch macro mixing touch, settle, OCR, toggle, scroll, clipboard, and macros."""
        if not isinstance(steps, list):
            return {"ok": False, "error": "steps must be a JSON array"}
        results: list[dict] = []
        t0 = time.monotonic()

        for idx, step in enumerate(steps):
            if isinstance(step, list):
                if not step:
                    return {"ok": False, "failed_step": idx, "error": "Empty step list", "results": results}
                op = str(step[0]).strip().lower()
                sargs = step[1:]
                kw: dict = {}
            elif isinstance(step, dict):
                op = str(step.get("op") or step.get("action") or "").strip().lower()
                sargs = []
                kw = step
            else:
                return {"ok": False, "failed_step": idx, "error": f"Invalid step #{idx}", "results": results}

            cont = bool(kw.get("continue_on_error", False))
            try:
                res = self._exec_batch_step(op, sargs, kw)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            entry = {"step": idx, "op": op, **res}
            results.append(entry)
            if not res.get("ok", True) and not cont:
                return {
                    "ok": False,
                    "executed": len(results),
                    "failed_step": idx,
                    "error": res.get("error") or res.get("message") or f"Step #{idx} ({op}) failed",
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                    "results": results,
                }

        return {
            "ok": True,
            "executed": len(results),
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "results": results,
        }

    def _exec_batch_step(self, op: str, sargs: list, kw: dict) -> dict:
        if op == "sleep":
            if sargs:
                sec = float(sargs[0])
            elif kw.get("ms") is not None and kw.get("sec") is None:
                sec = float(kw["ms"]) / 1000.0
            else:
                sec = float(kw.get("sec", 0.5))
            sec = max(0.0, min(60.0, sec))
            time.sleep(sec)
            return {"ok": True, "sec": round(sec, 4)}
        if op == "tap":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 85))
            count = int(sargs[3] if len(sargs) > 3 else kw.get("count", 1))
            if kw.get("safe_guard"):
                return self.ai_safe_tap_sync(
                    x,
                    y,
                    hold_ms=hold,
                    count=count,
                    force=bool(kw.get("force", False)),
                    check_modal=bool(kw.get("check_modal", True)),
                    extra_danger_labels=kw.get("danger_labels"),
                    fresh_ocr=bool(kw.get("fresh_ocr", False)),
                )
            ok, msg = self.ai_tap_sync(x, y, hold_ms=hold, count=count)  # type: ignore[attr-defined]
            return {"ok": ok, "message": msg}
        if op == "safe_tap":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 85))
            count = int(sargs[3] if len(sargs) > 3 else kw.get("count", 1))
            return self.ai_safe_tap_sync(
                x,
                y,
                hold_ms=hold,
                count=count,
                force=bool(kw.get("force", False)),
                check_modal=bool(kw.get("check_modal", True)),
                extra_danger_labels=kw.get("danger_labels"),
                fresh_ocr=bool(kw.get("fresh_ocr", True)),
            )
        if op in ("type", "type_text"):
            txt = str(sargs[0] if sargs else kw.get("text", ""))
            return self.ai_type_text_sync(
                txt,
                url_keyboard=bool(kw.get("url_keyboard", False)),
                telex=bool(kw.get("telex", True)),
                delay_ms=int(kw.get("delay_ms", 260)),
                hold_ms=int(kw.get("hold_ms", 80)),
                layout=str(kw.get("layout", "auto")),
                prefer_hid=bool(kw.get("prefer_hid", True)),
            )
        if op == "clear_text":
            hold = int(sargs[0] if sargs else kw.get("hold_ms", 1800))
            return self.ai_clear_text_sync(hold_ms=hold, layout=str(kw.get("layout", "auto")))
        if op == "paste":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            return self.ai_paste_sync(
                x,
                y,
                offset_y=float(kw.get("offset_y", 0.055)),
                wait_ms=int(kw.get("wait_ms", 460)),
            )
        if op == "hold_drag":
            if len(sargs) >= 4:
                x1, y1, x2, y2 = (float(sargs[i]) for i in range(4))
            else:
                x1, y1, x2, y2 = float(kw["x1"]), float(kw["y1"]), float(kw["x2"]), float(kw["y2"])
            return self.ai_hold_drag_sync(
                x1,
                y1,
                x2,
                y2,
                button=int(kw.get("button", 3)),
                ms=int(kw.get("ms", 600)),
                steps=int(kw.get("steps", 16)),
                settle_ms=int(kw.get("settle_ms", 200)),
            )
        if op == "check_preview":
            return self.ai_check_preview_sync(save_path=kw.get("out"))
        if op == "check_modal":
            return self.ai_guard_screen_sync(include_preview=False, fresh=bool(kw.get("fresh", True)))
        if op == "assert_account":
            exp = str(sargs[0] if sargs else kw.get("expected", kw.get("account", "")))
            return self.ai_assert_account_sync(
                exp,
                known_other_handles=kw.get("known_other_handles"),
                fresh=bool(kw.get("fresh", True)),
            )
        if op == "check_music":
            q = str(sargs[0] if sargs else kw.get("query", ""))
            return self.ai_check_music_sync(
                query=q,
                forbidden_words=kw.get("forbidden_words"),
                fresh=bool(kw.get("fresh", True)),
            )
        if op == "check_tiktok_env":
            return self.ai_check_tiktok_env_sync(fresh=bool(kw.get("fresh", True)))
        if op == "long_press":
            x = float(sargs[0] if len(sargs) > 0 else kw["x"])
            y = float(sargs[1] if len(sargs) > 1 else kw["y"])
            hold = int(sargs[2] if len(sargs) > 2 else kw.get("hold_ms", 700))
            ok, msg = self.ai_tap_sync(x, y, hold_ms=hold, count=1)  # type: ignore[attr-defined]
            return {"ok": ok, "message": msg}
        if op == "swipe":
            if len(sargs) >= 4:
                x1, y1, x2, y2 = (float(sargs[i]) for i in range(4))
                ms = int(sargs[4]) if len(sargs) > 4 else int(kw.get("ms", 300))
            else:
                x1, y1, x2, y2 = float(kw["x1"]), float(kw["y1"]), float(kw["x2"]), float(kw["y2"])
                ms = int(kw.get("ms", 300))
            ok, msg = self.ai_swipe_sync(x1, y1, x2, y2, ms=ms)  # type: ignore[attr-defined]
            out: dict = {"ok": ok, "message": msg}
            if ok and kw.get("settle"):
                out["settled"] = self.ai_wait_settled_sync(timeout=float(kw.get("settle_timeout", 2.5)))
            return out
        if op == "scroll":
            wheel = int(sargs[0] if len(sargs) > 0 else kw["wheel"])
            steps = int(sargs[1] if len(sargs) > 1 else kw.get("steps", 6))
            ok, msg = self.ai_scroll_sync(  # type: ignore[attr-defined]
                float(kw.get("x", 0.5)),
                float(kw.get("y", 0.5)),
                wheel=wheel,
                steps=steps,
                delay_ms=int(kw.get("delay_ms", 35)),
            )
            return {"ok": ok, "message": msg}
        if op == "pinch":
            ok, msg = self.ai_pinch_sync(  # type: ignore[attr-defined]
                float(kw.get("cx", 0.5)),
                float(kw.get("cy", 0.5)),
                float(kw.get("r1", 0.12)),
                float(kw.get("r2", 0.35)),
                ms=int(kw.get("ms", 350)),
            )
            return {"ok": ok, "message": msg}
        if op == "button":
            btn = int(sargs[0] if len(sargs) > 0 else kw.get("button", 2))
            ok, msg = self.ai_button_sync(  # type: ignore[attr-defined]
                btn,
                u=float(kw["x"]) if kw.get("x") is not None else None,
                v=float(kw["y"]) if kw.get("y") is not None else None,
                report=str(kw.get("report", "abs")),
                hold_ms=int(kw.get("hold_ms", 85)),
            )
            return {"ok": ok, "message": msg}
        if op == "home":
            ok, msg = self.ai_home_sync(method=str(kw.get("method", "auto")))  # type: ignore[attr-defined]
            return {"ok": ok, "message": msg}
        if op == "wake":
            ok, msg = self._run_ai_coro(self._wake_screen_async())  # type: ignore[attr-defined]
            return {"ok": ok, "message": msg}
        if op == "unlock":
            pin = str(sargs[0] if sargs else kw.get("pin", ""))
            ok, msg = self._run_ai_coro(self._unlock_async(pin), timeout=15.0)  # type: ignore[attr-defined]
            return {"ok": ok, "message": msg}
        if op == "wait_settled":
            return self.ai_wait_settled_sync(
                timeout=float(sargs[0] if sargs else kw.get("timeout", 3.5)),
                stable_ms=int(kw.get("stable_ms", 420)),
                poll_ms=int(kw.get("poll_ms", 110)),
                max_diff=float(kw.get("max_diff", 0.004)),
            )
        if op == "ocr":
            return self.ai_ocr_sync(fresh=bool(kw.get("fresh", True)))
        if op == "tap_text":
            txt = str(sargs[0] if sargs else (kw.get("text") or kw.get("query") or ""))
            return self.ai_tap_text_sync(
                txt,
                index=int(kw.get("index", 0)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                timeout=float(kw.get("timeout", 5.0)),
                offset_x=float(kw.get("offset_x", 0.0)),
                offset_y=float(kw.get("offset_y", 0.0)),
                region=kw.get("region"),
                settle=bool(kw.get("settle", True)),
                hold_ms=int(kw.get("hold_ms", 85)),
                count=int(kw.get("count", 1)),
            )
        if op == "tap_toggle":
            lbl = str(sargs[0] if len(sargs) > 0 else (kw.get("label") or kw.get("text") or ""))
            tgt = sargs[1] if len(sargs) > 1 else kw.get("target_state", kw.get("state"))
            return self.ai_tap_toggle_sync(
                lbl,
                target_state=tgt,
                toggle_x=float(kw["toggle_x"]) if kw.get("toggle_x") is not None else None,
                timeout=float(kw.get("timeout", 5.0)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                region=kw.get("region"),
            )
        if op == "wait_for_text":
            txt = str(sargs[0] if sargs else (kw.get("text") or kw.get("query") or ""))
            return self.ai_wait_for_text_sync(
                txt,
                timeout=float(kw.get("timeout", 10.0)),
                interval=float(kw.get("interval", 0.45)),
                gone=bool(kw.get("gone", False)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                region=kw.get("region"),
            )
        if op == "scroll_to_text":
            txt = str(sargs[0] if sargs else (kw.get("text") or kw.get("query") or ""))
            return self.ai_scroll_to_text_sync(
                txt,
                direction=str(kw.get("direction", "down")),
                max_swipes=int(kw.get("max_swipes", 8)),
                swipe_distance=float(kw.get("swipe_distance", 0.28)),
                x=float(kw.get("x", 0.5)),
                y_start=float(kw["y_start"]) if kw.get("y_start") is not None else None,
                y_end=float(kw["y_end"]) if kw.get("y_end") is not None else None,
                tap=bool(kw.get("tap", False)),
                exact=bool(kw.get("exact", False)),
                case_sensitive=bool(kw.get("case_sensitive", False)),
                region=kw.get("region"),
                settle_timeout=float(kw.get("settle_timeout", 2.5)),
                ms=int(kw.get("ms", 340)),
            )
        if op == "hid_type":
            txt = str(sargs[0] if sargs else kw["text"])
            return self.ai_hid_type_sync(
                txt,
                delay_ms=int(kw.get("delay_ms", 25)),
                press_enter=bool(kw.get("press_enter", kw.get("enter", False))),
            )
        if op == "hid_hotkey":
            if sargs:
                mods = sargs[0]
                key = str(sargs[1]) if len(sargs) > 1 else ""
            else:
                mods = kw.get("combo") or kw.get("modifiers") or ""
                key = str(kw.get("key", ""))
            return self.ai_hid_hotkey_sync(mods, key=key, hold_ms=int(kw.get("hold_ms", 45)))
        if op == "clipboard":
            txt = str(sargs[0] if sargs else kw.get("text", ""))
            return self.ai_clipboard_set(txt)
        if op == "screenshot":
            img, meta = self.capture_ipad_screenshot()  # type: ignore[attr-defined]
            if img is None:
                return {"ok": False, "error": meta.get("error", "No mirror window")}
            from ai_server import LAST_SCREEN_PATH

            out_path = Path(str(sargs[0] if sargs else kw.get("out", LAST_SCREEN_PATH)))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if out_path.suffix.lower() in (".jpg", ".jpeg"):
                img.convert("RGB").save(out_path, format="JPEG", quality=int(kw.get("quality", 82)))
            else:
                img.save(out_path, format="PNG")
            return {"ok": True, "path": str(out_path), "width": img.width, "height": img.height}
        return {"ok": False, "error": f"Unsupported batch op: {op!r}"}
