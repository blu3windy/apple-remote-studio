"""Offline & loopback unit tests for apple-remote v3 upgrades:
  1. OCR line/word matching (exact, substring, word-span refinement, index, region, exact-line priority)
  2. iOS/Instagram toggle pill detection (synthetic green/blue/dark/light + real IG screenshots if present)
  3. Anti-inertia wait_settled_frames state machine (moving -> stable, timeout bound, error handling)
  4. Opt-in BLE HID Keyboard keycode/hotkey encoding + strict immutability of default 4-report descriptor
  5. /clipboard UTF-8 + emoji + Vietnamese roundtrip via MediaInbox & live HTTP Bridge/LAN servers
  6. Smart server-side /batch step dispatch (tap, swipe+settle, wait_settled, ocr, tap_text, tap_toggle, clipboard)
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
POC2_DIR = BASE_DIR / "IceScreenTouch" / "poc" / "poc2-ble-hid"
POC3_DIR = BASE_DIR / "IceScreenTouch" / "poc" / "poc3-integrated"

for _p in (str(APP_DIR), str(POC2_DIR), str(POC3_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backend  # noqa: E402
import ble_hid_poc as hidmod  # noqa: E402
import media_inbox  # noqa: E402
import ocr_engine  # noqa: E402
from ai_server import LocalAiServer  # noqa: E402
from config import AppConfig  # noqa: E402

REAL_AI_ON = Path(
    r"C:\Users\PC\.gemini\antigravity\brain\cf41fca8-51df-4e5b-afef-6804e5202813\scratch\s13_15_v17_ai_on.png"
)
REAL_AI_OFF = Path(
    r"C:\Users\PC\.gemini\antigravity\brain\cf41fca8-51df-4e5b-afef-6804e5202813\scratch\s13_11_v17_qc2.png"
)


def _draw_synthetic_toggle(
    *,
    bg: tuple[int, int, int],
    track: tuple[int, int, int],
    knob: tuple[int, int, int],
    knob_side: str = "right",
    outline: tuple[int, int, int] | None = None,
    size: tuple[int, int] = (500, 900),
    pill_cx: float = 0.86,
    pill_cy: float = 0.50,
) -> tuple[Image.Image, dict]:
    w, h = size
    im = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(im)
    pw, ph = int(w * 0.10), int(h * 0.032)
    x1 = int(w * pill_cx - pw / 2)
    y1 = int(h * pill_cy - ph / 2)
    x2 = x1 + pw
    y2 = y1 + ph
    r = ph // 2
    draw.rounded_rectangle([x1, y1, x2, y2], radius=r, fill=track, outline=outline, width=2 if outline else 0)
    pad = 3
    kr = ph - pad * 2
    if knob_side == "right":
        kx1, kx2 = x2 - pad - kr, x2 - pad
    else:
        kx1, kx2 = x1 + pad, x1 + pad + kr
    draw.ellipse([kx1, y1 + pad, kx2, y1 + pad + kr], fill=knob)
    label_box = {"x": 0.08, "y": pill_cy - 0.01, "w": 0.30, "h": 0.02, "cx": 0.23, "cy": pill_cy}
    return im, label_box


class TestOcrMatching(unittest.TestCase):
    def setUp(self) -> None:
        self.sample_ocr = {
            "ok": True,
            "engine": "mock",
            "width": 810,
            "height": 1080,
            "lines": [
                {
                    "text": "Don't Allow",
                    "x": 0.15, "y": 0.54, "w": 0.18, "h": 0.02, "cx": 0.24, "cy": 0.55,
                    "words": [
                        {"text": "Don't", "x": 0.15, "y": 0.54, "w": 0.08, "h": 0.02, "cx": 0.19, "cy": 0.55},
                        {"text": "Allow", "x": 0.24, "y": 0.54, "w": 0.09, "h": 0.02, "cx": 0.285, "cy": 0.55},
                    ],
                },
                {
                    "text": "Allow",
                    "x": 0.51, "y": 0.54, "w": 0.09, "h": 0.02, "cx": 0.555, "cy": 0.55,
                    "words": [
                        {"text": "Allow", "x": 0.51, "y": 0.54, "w": 0.09, "h": 0.02, "cx": 0.555, "cy": 0.55},
                    ],
                },
                {
                    "text": "Audience Everyone >",
                    "x": 0.25, "y": 0.58, "w": 0.52, "h": 0.02, "cx": 0.51, "cy": 0.59,
                    "words": [
                        {"text": "Audience", "x": 0.25, "y": 0.58, "w": 0.12, "h": 0.02, "cx": 0.31, "cy": 0.59},
                        {"text": "Everyone", "x": 0.65, "y": 0.58, "w": 0.10, "h": 0.02, "cx": 0.70, "cy": 0.59},
                        {"text": ">", "x": 0.76, "y": 0.58, "w": 0.01, "h": 0.02, "cx": 0.765, "cy": 0.59},
                    ],
                },
                {
                    "text": "Share",
                    "x": 0.55, "y": 0.94, "w": 0.16, "h": 0.03, "cx": 0.63, "cy": 0.955,
                    "words": [{"text": "Share", "x": 0.55, "y": 0.94, "w": 0.16, "h": 0.03, "cx": 0.63, "cy": 0.955}],
                },
            ],
        }

    def test_exact_line_prioritized_over_substring(self) -> None:
        # "Allow" should pick exact button "Allow" (0.555) BEFORE substring inside "Don't Allow" (0.285)!
        matches = ocr_engine.find_text_matches(self.sample_ocr, "Allow", exact=False)
        self.assertEqual(len(matches), 2)
        self.assertEqual(matches[0]["text"], "Allow")
        self.assertAlmostEqual(matches[0]["cx"], 0.555, places=3)

        exact_only = ocr_engine.find_text_matches(self.sample_ocr, "Allow", exact=True)
        self.assertEqual(len(exact_only), 1)
        self.assertEqual(exact_only[0]["text"], "Allow")

    def test_word_span_refinement_for_multicolumn_row(self) -> None:
        m = ocr_engine.find_text_matches(self.sample_ocr, "Everyone")
        self.assertEqual(len(m), 1)
        # Should target "Everyone" at x=0.70, NOT whole row center 0.51!
        self.assertAlmostEqual(m[0]["cx"], 0.70, places=3)

    def test_region_and_case_sensitivity(self) -> None:
        self.assertEqual(len(ocr_engine.find_text_matches(self.sample_ocr, "share", case_sensitive=True)), 0)
        self.assertEqual(len(ocr_engine.find_text_matches(self.sample_ocr, "Share", case_sensitive=True)), 1)
        bottom_only = ocr_engine.find_text_matches(self.sample_ocr, "Share", region=[0.4, 0.90, 0.9, 1.0])
        self.assertEqual(len(bottom_only), 1)
        top_only = ocr_engine.find_text_matches(self.sample_ocr, "Share", region=[0.0, 0.0, 1.0, 0.5])
        self.assertEqual(len(top_only), 0)


class TestToggleDetection(unittest.TestCase):
    def test_synthetic_ios_green_on_and_dark_off(self) -> None:
        im_on, lbl = _draw_synthetic_toggle(bg=(15, 15, 18), track=(52, 199, 89), knob=(255, 255, 255), knob_side="right")
        det_on = ocr_engine.detect_toggle_state(im_on, lbl)
        self.assertTrue(det_on["found"])
        self.assertEqual(det_on["state"], "on")
        self.assertAlmostEqual(det_on["cx"], 0.86, delta=0.02)

        im_off, lbl = _draw_synthetic_toggle(bg=(15, 15, 18), track=(57, 57, 61), knob=(255, 255, 255), knob_side="left")
        det_off = ocr_engine.detect_toggle_state(im_off, lbl)
        self.assertTrue(det_off["found"])
        self.assertEqual(det_off["state"], "off")

    def test_synthetic_ios_blue_on_and_light_mode(self) -> None:
        im_blue, lbl = _draw_synthetic_toggle(bg=(250, 250, 252), track=(0, 122, 255), knob=(255, 255, 255), knob_side="right")
        self.assertEqual(ocr_engine.detect_toggle_state(im_blue, lbl)["state"], "on")

        im_light_off, lbl = _draw_synthetic_toggle(bg=(255, 255, 255), track=(215, 215, 220), knob=(255, 255, 255), knob_side="left")
        self.assertEqual(ocr_engine.detect_toggle_state(im_light_off, lbl)["state"], "off")

        im_ig_light_on, lbl = _draw_synthetic_toggle(bg=(255, 255, 255), track=(20, 20, 24), knob=(250, 250, 250), knob_side="right")
        self.assertEqual(ocr_engine.detect_toggle_state(im_ig_light_on, lbl)["state"], "on")

    def test_synthetic_instagram_dark_mode_white_on_vs_gray_off(self) -> None:
        im_on, lbl = _draw_synthetic_toggle(bg=(15, 18, 22), track=(250, 250, 250), knob=(18, 20, 24), knob_side="right", pill_cx=0.75)
        det_on = ocr_engine.detect_toggle_state(im_on, lbl)
        self.assertTrue(det_on["found"])
        self.assertEqual(det_on["state"], "on")

        im_off, lbl = _draw_synthetic_toggle(bg=(15, 18, 22), track=(115, 118, 124), knob=(22, 24, 28), knob_side="left", pill_cx=0.75)
        det_off = ocr_engine.detect_toggle_state(im_off, lbl)
        self.assertTrue(det_off["found"])
        self.assertEqual(det_off["state"], "off")

    def test_real_instagram_ai_label_screenshots(self) -> None:
        if not (REAL_AI_ON.is_file() and REAL_AI_OFF.is_file()):
            self.skipTest("Real IG scratch screenshots not present on this host")
        lbl = {"x": 0.256, "y": 0.505, "w": 0.095, "h": 0.015, "cx": 0.304, "cy": 0.512}
        det_on = ocr_engine.detect_toggle_state(Image.open(REAL_AI_ON), lbl)
        det_off = ocr_engine.detect_toggle_state(Image.open(REAL_AI_OFF), lbl)
        self.assertTrue(det_on["found"])
        self.assertEqual(det_on["state"], "on")
        self.assertAlmostEqual(det_on["cx"], 0.752, delta=0.015)
        self.assertTrue(det_off["found"])
        self.assertEqual(det_off["state"], "off")
        self.assertAlmostEqual(det_off["cx"], 0.752, delta=0.015)


class TestWaitSettled(unittest.TestCase):
    def test_moving_then_stable_settles_cleanly(self) -> None:
        frames = [
            Image.new("RGB", (120, 160), (20, 20, 20)),
            Image.new("RGB", (120, 160), (80, 80, 80)),
            Image.new("RGB", (120, 160), (140, 140, 140)),
            Image.new("RGB", (120, 160), (200, 200, 200)),
            Image.new("RGB", (120, 160), (200, 200, 200)),
            Image.new("RGB", (120, 160), (200, 200, 200)),
            Image.new("RGB", (120, 160), (200, 200, 200)),
            Image.new("RGB", (120, 160), (200, 200, 200)),
        ]
        clock = [0.0]
        idx = [0]

        def cap():
            im = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return im, {}

        def slp(dt):
            clock[0] += dt

        res = backend.wait_settled_frames(
            cap,
            timeout=3.5,
            stable_ms=300,
            poll_ms=100,
            max_diff=0.004,
            sleep_fn=slp,
            clock_fn=lambda: clock[0],
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["settled"])
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["last_diff"], 0.0)
        self.assertGreaterEqual(res["frames"], 6)

    def test_never_hangs_past_timeout_on_continuous_video(self) -> None:
        clock = [0.0]
        step = [0]

        def cap():
            c = (step[0] * 37) % 255
            step[0] += 1
            return Image.new("RGB", (120, 160), (c, c, c)), {}

        def slp(dt):
            clock[0] += dt

        res = backend.wait_settled_frames(
            cap,
            timeout=1.2,
            stable_ms=400,
            poll_ms=100,
            max_diff=0.004,
            sleep_fn=slp,
            clock_fn=lambda: clock[0],
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["settled"])
        self.assertTrue(res["timed_out"])
        self.assertLessEqual(clock[0], 1.35)


class TestHidKeyboardSafetyAndEncoding(unittest.TestCase):
    def test_default_report_map_unchanged_and_opt_in_keyboard(self) -> None:
        # Default descriptor MUST stay strictly 4 reports (no 0x85 0x05 keyboard) to never break existing pairings!
        self.assertNotIn(bytes([0x85, 0x05]), hidmod.REPORT_MAP)
        self.assertIn(bytes([0x85, 0x05]), hidmod.REPORT_MAP_WITH_KEYBOARD)
        self.assertEqual(hidmod.REPORT_MAP_WITH_KEYBOARD, hidmod.REPORT_MAP + hidmod.KEYBOARD_DESC)
        self.assertFalse(AppConfig().enable_hid_keyboard)

    def test_ascii_and_hotkey_encoding(self) -> None:
        self.assertEqual(hidmod.encode_ascii_key("a"), (0x00, 0x04))
        self.assertEqual(hidmod.encode_ascii_key("A"), (hidmod.MOD_LSHIFT, 0x04))
        self.assertEqual(hidmod.encode_ascii_key("#"), (hidmod.MOD_LSHIFT, 0x20))
        self.assertEqual(hidmod.encode_ascii_key("@"), (hidmod.MOD_LSHIFT, 0x1F))
        self.assertEqual(hidmod.encode_ascii_key("\n"), (0x00, 0x28))
        self.assertIsNone(hidmod.encode_ascii_key("🏀"))

        self.assertEqual(hidmod.parse_hotkey("cmd+v"), (hidmod.MOD_LGUI, 0x19))
        self.assertEqual(hidmod.parse_hotkey(["cmd", "shift"], "a"), (hidmod.MOD_LGUI | hidmod.MOD_LSHIFT, 0x04))
        self.assertEqual(hidmod.parse_hotkey("enter"), (0x00, 0x28))
        self.assertEqual(hidmod.parse_hotkey("backspace"), (0x00, 0x2A))

        rep = hidmod.keyboard_report(hidmod.MOD_LGUI, [0x19])
        self.assertEqual(len(rep), 8)
        self.assertEqual(rep, bytes([0x08, 0x00, 0x19, 0, 0, 0, 0, 0]))


class TestClipboardAndBatch(unittest.TestCase):
    def test_clipboard_utf8_emoji_and_http_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inbox = media_inbox.MediaInbox(drop_dir=Path(td), default_lan_port=0)
            sample = "The concept vs real desk setup 🏀🙄🎄\nTiếng Việt chuẩn 100% #demoshop"
            res = inbox.set_clipboard(sample)
            self.assertTrue(res["ok"])
            self.assertEqual(res["length"], len(sample))
            got = inbox.get_clipboard()
            self.assertEqual(got["text"], sample)

            # Live loopback HTTP test on ephemeral ports (never touches production ports!)
            lan = media_inbox.LanMediaServer(inbox, preferred_ports=(0,))
            # Bind ephemeral port manually to test MediaHandler without port collisions
            cfg = AppConfig(ai_port=0, allow_tailscale_api=False)
            eng = backend.RemoteEngine(cfg)
            eng._ai_server.media_inbox = inbox
            # Direct server test via LocalAiServer on an ephemeral port
            srv = LocalAiServer(eng, port=0, allow_tailscale=False)
            srv.media_inbox = inbox
            srv.lan_media = media_inbox.LanMediaServer(inbox, preferred_ports=(39188, 39189))
            self.assertTrue(srv.start())
            try:
                api_port = srv._servers[0].server_address[1]
                lan_port = srv.lan_media.active_port
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                # POST /clipboard via Bridge API
                req = urllib.request.Request(
                    f"http://127.0.0.1:{api_port}/clipboard",
                    data=json.dumps({"text": sample}, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=5) as r:
                    post_res = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(post_res["ok"])

                # GET /clipboard plain-text via Bridge API
                with opener.open(f"http://127.0.0.1:{api_port}/clipboard", timeout=5) as r:
                    self.assertIn("text/plain", r.headers.get("Content-Type", ""))
                    self.assertEqual(r.read().decode("utf-8"), sample)

                # GET /clipboard plain-text via LAN Media Server
                with opener.open(f"http://127.0.0.1:{lan_port}/clipboard", timeout=5) as r:
                    self.assertIn("text/plain", r.headers.get("Content-Type", ""))
                    self.assertEqual(r.read().decode("utf-8"), sample)
            finally:
                srv.stop()
                eng.shutdown()

    def test_smart_batch_step_dispatch(self) -> None:
        cfg = AppConfig(allow_tailscale_api=False)
        eng = backend.RemoteEngine(cfg)
        try:
            with (
                mock.patch.object(eng, "ai_tap_sync", return_value=(True, "Tapped")) as m_tap,
                mock.patch.object(eng, "ai_swipe_sync", return_value=(True, "Swiped")) as m_swipe,
                mock.patch.object(eng, "ai_wait_settled_sync", return_value={"ok": True, "settled": True}) as m_settle,
                mock.patch.object(eng, "ai_tap_text_sync", return_value={"ok": True, "tapped": [0.5, 0.5]}) as m_tt,
                mock.patch.object(eng, "ai_tap_toggle_sync", return_value={"ok": True, "before": "off", "after": "on", "tapped": True}) as m_tg,
                mock.patch.object(eng, "ai_clipboard_set", return_value={"ok": True, "length": 4}) as m_cb,
            ):
                steps = [
                    ["clipboard", "hi 🏀"],
                    {"op": "swipe", "x1": 0.5, "y1": 0.7, "x2": 0.5, "y2": 0.3, "settle": True},
                    ["wait_settled", 1.5],
                    ["tap_text", "Next"],
                    ["tap_toggle", "Add AI Label", "on"],
                    ["tap", 0.5, 0.9],
                ]
                res = eng.ai_batch_sync(steps)
                self.assertTrue(res["ok"])
                self.assertEqual(res["executed"], 6)
                m_cb.assert_called_once_with("hi 🏀")
                m_swipe.assert_called_once()
                self.assertEqual(m_settle.call_count, 2)
                m_tt.assert_called_once()
                m_tg.assert_called_once()
                m_tap.assert_called_once()
        finally:
            eng.shutdown()

    def test_tap_text_offset_index_and_toggle_idempotency(self) -> None:
        cfg = AppConfig(allow_tailscale_api=False)
        eng = backend.RemoteEngine(cfg)
        try:
            fake_ocr = {
                "ok": True,
                "engine": "mock",
                "width": 500,
                "height": 900,
                "lines": [
                    {
                        "text": "Option A",
                        "x": 0.1, "y": 0.2, "w": 0.2, "h": 0.02, "cx": 0.2, "cy": 0.21,
                        "words": [{"text": "Option", "x": 0.1, "y": 0.2, "w": 0.1, "h": 0.02, "cx": 0.15, "cy": 0.21},
                                  {"text": "A", "x": 0.21, "y": 0.2, "w": 0.04, "h": 0.02, "cx": 0.23, "cy": 0.21}],
                    },
                    {
                        "text": "Option B",
                        "x": 0.1, "y": 0.5, "w": 0.2, "h": 0.02, "cx": 0.2, "cy": 0.51,
                        "words": [{"text": "Option", "x": 0.1, "y": 0.5, "w": 0.1, "h": 0.02, "cx": 0.15, "cy": 0.51},
                                  {"text": "B", "x": 0.21, "y": 0.5, "w": 0.04, "h": 0.02, "cx": 0.23, "cy": 0.51}],
                    },
                ],
            }
            with (
                mock.patch.object(eng, "ai_ocr_sync", return_value=fake_ocr),
                mock.patch.object(eng, "ai_wait_settled_sync", return_value={"ok": True, "settled": True, "frames": 2}),
                mock.patch.object(eng, "ai_tap_sync", return_value=(True, "Tapped")) as m_tap,
            ):
                res = eng.ai_tap_text_sync("Option", index=1, offset_x=0.05, offset_y=-0.01, settle=True)
                self.assertTrue(res["ok"])
                self.assertEqual(res["match"]["text"], "Option B")
                # word "Option" cx=0.15 + 0.05 = 0.20, cy=0.51 - 0.01 = 0.50
                self.assertAlmostEqual(res["x"], 0.20, places=3)
                self.assertAlmostEqual(res["y"], 0.50, places=3)
                m_tap.assert_called_once()

            # Toggle idempotency: already ON -> target_state="on" must NOT tap!
            im_on, _ = _draw_synthetic_toggle(bg=(15, 15, 18), track=(52, 199, 89), knob=(255, 255, 255), knob_side="right", pill_cy=0.51)
            with (
                mock.patch.object(eng, "capture_ipad_screenshot", return_value=(im_on, {})),
                mock.patch.object(eng._ocr, "recognize", return_value=fake_ocr),
                mock.patch.object(eng, "ai_tap_sync", return_value=(True, "Tapped")) as m_tap2,
            ):
                tg = eng.ai_tap_toggle_sync("Option B", target_state="on")
                self.assertTrue(tg["ok"])
                self.assertEqual(tg["before"], "on")
                self.assertEqual(tg["after"], "on")
                self.assertFalse(tg["tapped"])
                self.assertTrue(tg["matched_target"])
                m_tap2.assert_not_called()

            # Scroll to text: appears on 2nd swipe -> stops immediately and settles between swipes
            ocr_miss = {"ok": True, "engine": "mock", "lines": []}
            with (
                mock.patch.object(eng, "ai_ocr_sync", side_effect=[ocr_miss, ocr_miss, fake_ocr]),
                mock.patch.object(eng, "ai_swipe_sync", return_value=(True, "Swiped")) as m_sw,
                mock.patch.object(eng, "ai_wait_settled_sync", return_value={"ok": True, "settled": True}) as m_ws,
                mock.patch.object(eng, "ai_tap_sync", return_value=(True, "Tapped")) as m_tap3,
            ):
                sc = eng.ai_scroll_to_text_sync("Option B", max_swipes=5, tap=True)
                self.assertTrue(sc["ok"])
                self.assertEqual(sc["swipes"], 2)
                self.assertTrue(sc["tapped"])
                self.assertEqual(m_sw.call_count, 2)
                self.assertEqual(m_ws.call_count, 2)
                m_tap3.assert_called_once()
        finally:
            eng.shutdown()

    def test_live_winrt_ocr_on_synthetic_ui_image(self) -> None:
        if sys.platform != "win32":
            self.skipTest("WinRT OCR test runs on Windows")
        from PIL import ImageFont

        im = Image.new("RGB", (800, 400), (20, 22, 26))
        draw = ImageDraw.Draw(im)
        try:
            font = ImageFont.truetype("arial.ttf", 36)
        except Exception:
            font = ImageFont.load_default()
        draw.text((80, 90), "Add AI Label", fill=(245, 245, 245), font=font)
        draw.text((80, 240), "Save draft", fill=(245, 245, 245), font=font)
        draw.text((480, 240), "Share", fill=(245, 245, 245), font=font)

        ocr = ocr_engine.OcrEngine()
        try:
            # Verify 3 rapid back-to-back calls (catches Windows file-lock regressions)
            for _ in range(3):
                res = ocr.recognize(im)
                self.assertTrue(res["ok"], f"WinRT OCR failed: {res}")
                self.assertGreaterEqual(len(res["lines"]), 2)
                m_ai = ocr_engine.find_text_matches(res, "Add AI Label")
                m_share = ocr_engine.find_text_matches(res, "Share")
                self.assertTrue(m_ai, f"Expected 'Add AI Label' in {res['lines']}")
                self.assertTrue(m_share, f"Expected 'Share' in {res['lines']}")
                self.assertLess(m_ai[0]["cy"], m_share[0]["cy"])
        finally:
            ocr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
