"""Comprehensive offline & loopback unit tests for Apple Remote Studio v4 guards:
  1. Visual 9:16 Preview Shrink Detector (synthetic shrunk matte, letterbox, pillarbox, blank, and full 9:16)
  2. Blocking iOS TCC / Software Update modal detector (synthetic via native OS OCR)
  3. Danger-Zone tap guard ('Voice' button/icon, 'Discard', 'Delete', 'Remove' vs safe buttons)
  4. Account Identity Lock & Music Karaoke/Instrumental filter
  5. Auto Video Preflight & iOS-Safe Transcode Gate (real ffmpeg/ffprobe test on synthetic 48kHz MP4)
  6. Post Pack Linter (Caption 2.0 <=42 chars, 3 dot lines, compliance words, US golden hours VN UTC+7, Account Registry)
  7. v3 bug fixes (/batch accepts array & {steps:[...]}, sleep supports ms & sec) + HTTP v4 endpoints + ig_finalize abort gate
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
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
import ig_workflow  # noqa: E402
import ocr_engine  # noqa: E402
import post_pack  # noqa: E402
import safety_guards  # noqa: E402
import video_preflight  # noqa: E402
from ai_server import LocalAiServer  # noqa: E402
from config import AppConfig  # noqa: E402


def _draw_full_9x16_scene(size: tuple[int, int] = (450, 800), dark: bool = False) -> Image.Image:
    """Create a realistic full-bleed 9:16 synthetic reel preview (varied edges, gradient, objects)."""
    w, h = size
    im = Image.new("RGB", (w, h), (18, 22, 28) if dark else (200, 195, 185))
    draw = ImageDraw.Draw(im)
    # Wall/background gradient & room structure reaching all 4 edges
    for y in range(h):
        t = y / float(h)
        if dark:
            c = (int(16 + 45 * t), int(20 + 35 * (1 - t)), int(30 + 50 * t))
        else:
            c = (int(215 - 65 * t), int(205 - 55 * t), int(190 - 70 * t))
        draw.line([(0, y), (w, y)], fill=c)
    # Door frame, hoop, furniture touching left/right/top/bottom edges
    draw.rectangle([0, int(h * 0.08), int(w * 0.24), int(h * 0.85)], fill=(110, 82, 62) if not dark else (45, 58, 78))
    draw.rectangle([int(w * 0.72), int(h * 0.12), w, int(h * 0.78)], fill=(155, 130, 110) if not dark else (62, 48, 65))
    draw.ellipse([int(w * 0.28), int(h * 0.22), int(w * 0.72), int(h * 0.62)], fill=(215, 120, 60))
    draw.rectangle([0, int(h * 0.64), w, int(h * 0.82)], fill=(95, 75, 65) if not dark else (38, 42, 52))
    # Bottom IG Save draft / Share bar
    draw.rectangle([0, int(h * 0.84), w, h], fill=(12, 14, 18))
    return im


def _draw_shrunk_preview(size: tuple[int, int] = (450, 800), matte: tuple[int, int, int] = (68, 57, 56)) -> Image.Image:
    """Create a shrunk 1/3-scale preview centered inside a uniform matte canvas (like hyperframes bug)."""
    w, h = size
    im = Image.new("RGB", (w, h), matte)
    draw = ImageDraw.Draw(im)
    # Tiny centered video rectangle (~34% width x ~38% height)
    x1, y1, x2, y2 = int(w * 0.33), int(h * 0.24), int(w * 0.67), int(h * 0.58)
    for y in range(y1, y2):
        draw.line([(x1, y), (x2, y)], fill=(210, int(120 + (y - y1) * 0.4) % 255, 140))
    draw.rectangle([x1 + 10, y1 + 30, x2 - 10, y1 + 80], fill=(255, 255, 255))
    # Bottom IG bar
    draw.rectangle([0, int(h * 0.84), w, h], fill=(14, 16, 20))
    return im


class TestVisualPreviewShrinkDetector(unittest.TestCase):
    def test_synthetic_shrunk_letterbox_pillarbox_blank_vs_full(self) -> None:
        self.assertTrue(safety_guards.inspect_preview_frame(_draw_shrunk_preview())["shrunk"])
        self.assertFalse(safety_guards.inspect_preview_frame(_draw_full_9x16_scene(dark=False))["shrunk"])
        self.assertFalse(safety_guards.inspect_preview_frame(_draw_full_9x16_scene(dark=True))["shrunk"])

        # Blank uniform frame
        blank = Image.new("RGB", (450, 800), (12, 12, 12))
        b_res = safety_guards.inspect_preview_frame(blank)
        self.assertTrue(b_res["shrunk"])
        self.assertEqual(b_res["kind"], "blank_frame")

        # Letterboxed 16:9 video with solid black top & bottom bars
        lb = Image.new("RGB", (450, 800), (5, 5, 5))
        d = ImageDraw.Draw(lb)
        for y in range(280, 440):
            d.line([(0, y), (450, y)], fill=(int((y * 3) % 240), 140, 200))
        lb_res = safety_guards.inspect_preview_frame(lb)
        self.assertTrue(lb_res["shrunk"], f"Expected letterboxed video to fail, got: {lb_res}")

        # Pillarboxed narrow video with solid left & right bars
        pb = Image.new("RGB", (450, 800), (10, 10, 10))
        dp = ImageDraw.Draw(pb)
        for x in range(150, 300):
            dp.line([(x, 0), (x, 800)], fill=(200, int((x * 2) % 230), 90))
        pb_res = safety_guards.inspect_preview_frame(pb)
        self.assertTrue(pb_res["shrunk"], f"Expected pillarboxed video to fail, got: {pb_res}")


class TestModalDangerAccountMusicGuards(unittest.TestCase):
    def test_tcc_mic_modal_and_voice_danger_zone_via_live_winrt_ocr(self) -> None:
        # Render a crisp clean iOS 26 TCC Microphone alert + IG Editor bottom toolbar (no --grid lines slicing letters)
        from PIL import ImageFont

        im = Image.new("RGB", (608, 1080), (16, 18, 22))
        d = ImageDraw.Draw(im)
        font_candidates = [
            ("C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/segoeui.ttf"),
            ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/Helvetica.ttc"),
            ("/System/Library/Fonts/SFNS.ttf", "/System/Library/Fonts/SFNS.ttf"),
        ]
        f_title = f_body = None
        for ft, fb in font_candidates:
            try:
                f_title = ImageFont.truetype(ft, 28)
                f_body = ImageFont.truetype(fb, 22)
                break
            except Exception:
                continue
        if f_title is None or f_body is None:
            f_title = ImageFont.load_default()
            f_body = ImageFont.load_default()
        d.rounded_rectangle([48, 280, 560, 620], radius=24, fill=(36, 38, 44))
        d.text((76, 330), '"Instagram" would like to access', fill=(245, 245, 245), font=f_title)
        d.text((76, 368), "the Microphone.", fill=(245, 245, 245), font=f_title)
        d.text((110, 540), "Don't Allow", fill=(230, 230, 230), font=f_body)
        d.text((385, 540), "Allow", fill=(230, 230, 230), font=f_body)
        # IG Editor bottom toolbar
        d.text((40, 820), "Audio", fill=(235, 235, 235), font=f_body)
        d.text((155, 820), "Text", fill=(235, 235, 235), font=f_body)
        d.text((260, 820), "Voice", fill=(235, 235, 235), font=f_body)
        d.text((370, 820), "Captions", fill=(235, 235, 235), font=f_body)

        eng = ocr_engine.OcrEngine()
        ocr = eng.recognize(im)
        if not ocr.get("ok") and sys.platform not in ("win32", "darwin"):
            self.skipTest(f"Native OCR unavailable on {sys.platform}: {ocr}")
        self.assertTrue(ocr.get("ok"), f"Native OCR failed: {ocr}")

        modal = safety_guards.detect_system_blocking_modal(ocr)
        self.assertTrue(modal["blocked"], f"Expected TCC mic modal to be blocked, got: {modal}")
        self.assertEqual(modal["kind"], "tcc_permission")

        voice_words = [
            w
            for ln in ocr.get("lines") or []
            for w in ln.get("words") or []
            if str(w.get("text", "")).strip().lower() == "voice"
        ]
        self.assertTrue(voice_words, f"Expected WinRT OCR to read 'Voice', got: {ocr.get('lines')}")
        vw = voice_words[0]
        self.assertTrue(safety_guards.check_danger_tap(ocr, vw["cx"], vw["cy"])["blocked"])
        self.assertTrue(safety_guards.check_danger_tap(ocr, vw["cx"], vw["cy"] - 0.035)["blocked"])
        self.assertFalse(safety_guards.check_danger_tap(ocr, 0.10, 0.76)["blocked"])

    def test_ios_update_modal_and_danger_labels(self) -> None:
        upd_ocr = {
            "ok": True,
            "lines": [
                {"text": "Software Update", "x": 0.25, "y": 0.35, "w": 0.5, "h": 0.04, "cx": 0.5, "cy": 0.37, "words": []},
                {"text": "iOS 26.2 is ready to install.", "x": 0.15, "y": 0.42, "w": 0.7, "h": 0.03, "cx": 0.5, "cy": 0.435, "words": []},
                {"text": "Install Tonight", "x": 0.30, "y": 0.52, "w": 0.4, "h": 0.03, "cx": 0.5, "cy": 0.535, "words": []},
                {"text": "Remind Me Later", "x": 0.30, "y": 0.58, "w": 0.4, "h": 0.03, "cx": 0.5, "cy": 0.595, "words": []},
            ],
        }
        m = safety_guards.detect_system_blocking_modal(upd_ocr)
        self.assertTrue(m["blocked"])
        self.assertEqual(m["kind"], "ios_update")

        # Discard / Delete danger zone
        ed_ocr = {
            "ok": True,
            "lines": [
                {
                    "text": "Discard draft",
                    "x": 0.30, "y": 0.55, "w": 0.40, "h": 0.04, "cx": 0.50, "cy": 0.57,
                    "words": [{"text": "Discard", "x": 0.30, "y": 0.55, "w": 0.18, "h": 0.04, "cx": 0.39, "cy": 0.57}],
                }
            ],
        }
        self.assertTrue(safety_guards.check_danger_tap(ed_ocr, 0.48, 0.57)["blocked"])
        self.assertFalse(safety_guards.check_danger_tap(ed_ocr, 0.50, 0.20)["blocked"])

    def test_account_identity_lock_and_music_karaoke_filter(self) -> None:
        ocr_alt = {
            "ok": True,
            "lines": [
                {"text": "demo_alt_channel", "cx": 0.32, "cy": 0.07},
                {"text": "Edit profile", "cx": 0.25, "cy": 0.30},
            ],
        }
        wrong = safety_guards.assert_account_handle(
            ocr_alt,
            "demo_skincare",
            known_other_handles=["demo_alt_channel", "demo_shop"],
        )
        self.assertFalse(wrong["ok"])
        self.assertTrue(wrong["wrong_account"])
        self.assertEqual(wrong["detected_other"], "demo_alt_channel")

        right = safety_guards.assert_account_handle(
            ocr_alt,
            "@demo_alt_channel",
            known_other_handles=["demo_skincare"],
        )
        self.assertTrue(right["ok"])
        self.assertTrue(right["matched"])

        music_ocr = {
            "ok": True,
            "lines": [
                {"text": "Rockin Around The Christmas Tree (Karaoke Version)", "cx": 0.45, "cy": 0.30},
                {"text": "Rockin' Around The Christmas Tree - Brenda Lee", "cx": 0.45, "cy": 0.42},
                {"text": "Christmas Tree Instrumental Tribute", "cx": 0.45, "cy": 0.54},
            ],
        }
        mres = safety_guards.inspect_music_candidates(music_ocr, query="Rockin Around The Christmas Tree")
        self.assertTrue(mres["ok"])
        self.assertEqual(len(mres["rejected"]), 2)
        self.assertIn("Brenda Lee", mres["best"]["text"])


class TestVideoPreflightAndPostPack(unittest.TestCase):
    def test_video_preflight_detects_hyperframes_and_auto_transcodes(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not (ffmpeg and ffprobe):
            self.skipTest("ffmpeg/ffprobe not installed")

        with tempfile.TemporaryDirectory() as td:
            raw_mp4 = Path(td) / "unsafe_hyperframes.mp4"
            # Generate 1s portrait MP4 with hyperframes metadata tag, 48kHz audio, and NO faststart
            cmd = [
                ffmpeg, "-y",
                "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30:duration=1",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
                "-c:v", "h264_mf", "-b:v", "4M", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "48000", "-b:a", "128k",
                "-movflags", "use_metadata_tags",
                "-metadata", "hyperframes_renderer=hyperframes",
                str(raw_mp4),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if proc.returncode != 0:
                self.skipTest(f"Synthetic ffmpeg generation failed: {proc.stderr[-200:]}")

            pr = video_preflight.probe_video(raw_mp4)
            self.assertTrue(pr["ok"])
            sf = video_preflight.check_ios_reel_safety(pr)
            self.assertFalse(sf["safe"])
            joined = " ".join(sf["issues"]).lower()
            self.assertIn("hyperframes", joined)
            self.assertIn("48000", joined)

            fixed = video_preflight.ensure_ios_safe_video(raw_mp4, output_dir=Path(td))
            self.assertTrue(fixed["ok"], f"Auto-transcode failed: {fixed}")
            self.assertTrue(fixed["transcoded"])
            self.assertTrue(fixed["probe"]["has_faststart"])
            self.assertEqual(fixed["probe"]["audio_sample_rate"], 44100)
            self.assertNotIn("hyperframes", json.dumps(fixed["probe"]["tags"]).lower())

    def test_post_pack_linter_and_account_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dummy_vid = Path(td) / "clip.mp4"
            dummy_vid.write_bytes(b"fake")
            reg_path = Path(td) / "acct.json"

            # 1. Violating compliance pack: long Line 1 + medical claim word 'cure' + price '$'
            bad_pack = post_pack.build_post_pack(
                account="demo_skincare",
                video=str(dummy_vid),
                caption_line1="This amazing cream will cure your skin bumps permanently for $29 today!",
                hashtags="#skincare #fyp #promo",
                mode="publish",
            )
            # Test at 19:45 VN (12:45 UTC) -> outside US golden window!
            off_utc = dt.datetime(2026, 12, 16, 12, 45, tzinfo=dt.timezone.utc)
            res_bad = post_pack.validate_post_pack(bad_pack, check_video=False, now_utc=off_utc, registry_path=reg_path)
            self.assertFalse(res_bad["ok"])
            err_blob = " | ".join(res_bad["errors"]).lower()
            self.assertIn("line 1 too long", err_blob)
            self.assertIn("cure", err_blob)
            self.assertIn("$", err_blob)
            self.assertIn("#fyp", err_blob)
            self.assertIn("outside us golden window", err_blob)

            # 2. Clean shop pack at 07:15 VN (00:15 UTC) -> inside US golden window!
            good_pack = post_pack.build_post_pack(
                account="demo_shop",
                video=str(dummy_vid),
                caption_line1="Best desk setup upgrade yet",
                hashtags="#demoshop #desksetup #workspace",
                mode="publish",
            )
            gold_utc = dt.datetime(2026, 12, 16, 0, 15, tzinfo=dt.timezone.utc)
            res_good = post_pack.validate_post_pack(good_pack, check_video=False, now_utc=gold_utc, registry_path=reg_path)
            self.assertTrue(res_good["ok"], f"Expected clean pack to pass: {res_good['errors']}")
            self.assertIn("\n.\n.\n.\n#demoshop", res_good["formatted_caption"])

            # 3. Account registry check -> flags demo_skincare highest_quality_on=False initially, passes after set
            chk0 = post_pack.check_account_readiness("demo_skincare", path=reg_path)
            self.assertFalse(chk0["ready"])
            post_pack.update_account_record("demo_skincare", {"highest_quality_on": True}, path=reg_path)
            chk1 = post_pack.check_account_readiness("demo_skincare", path=reg_path)
            self.assertTrue(chk1["ready"])


class TestV4ServerEndpointsAndBatchFixes(unittest.TestCase):
    def test_v3_batch_ms_and_array_fix_plus_v4_http_guards_and_finalize_abort(self) -> None:
        cfg = AppConfig(ai_port=0, allow_tailscale_api=False)
        eng = backend.RemoteEngine(cfg)

        # Fake screen state (can flip between shrunk preview, good preview, and voice toolbar)
        state = {"img": _draw_shrunk_preview(), "ocr_mode": "preview"}
        tapped: list[tuple[float, float]] = []

        def fake_cap():
            return state["img"], {"stream_healthy": True, "stream_state": "healthy"}

        def fake_ocr(img):
            if state["ocr_mode"] == "toolbar":
                return {
                    "ok": True,
                    "engine": "mock",
                    "lines": [
                        {
                            "text": "Voice",
                            "x": 0.34, "y": 0.74, "w": 0.08, "h": 0.025, "cx": 0.38, "cy": 0.752,
                            "words": [{"text": "Voice", "x": 0.34, "y": 0.74, "w": 0.08, "h": 0.025, "cx": 0.38, "cy": 0.752}],
                        },
                        {
                            "text": "Next",
                            "x": 0.80, "y": 0.90, "w": 0.12, "h": 0.03, "cx": 0.86, "cy": 0.915,
                            "words": [{"text": "Next", "x": 0.80, "y": 0.90, "w": 0.12, "h": 0.03, "cx": 0.86, "cy": 0.915}],
                        },
                    ],
                }
            return {
                "ok": True,
                "engine": "mock",
                "lines": [
                    {"text": "Preview", "x": 0.35, "y": 0.05, "w": 0.2, "h": 0.03, "cx": 0.45, "cy": 0.065,
                     "words": [{"text": "Preview", "x": 0.35, "y": 0.05, "w": 0.2, "h": 0.03, "cx": 0.45, "cy": 0.065}]},
                    {"text": "demo_skincare", "x": 0.12, "y": 0.62, "w": 0.3, "h": 0.03, "cx": 0.27, "cy": 0.635, "words": []},
                    {"text": "Save draft", "x": 0.05, "y": 0.88, "w": 0.35, "h": 0.05, "cx": 0.22, "cy": 0.905,
                     "words": [{"text": "Save", "x": 0.05, "y": 0.88, "w": 0.15, "h": 0.05, "cx": 0.12, "cy": 0.905}]},
                    {"text": "Share", "x": 0.55, "y": 0.88, "w": 0.35, "h": 0.05, "cx": 0.72, "cy": 0.905,
                     "words": [{"text": "Share", "x": 0.55, "y": 0.88, "w": 0.35, "h": 0.05, "cx": 0.72, "cy": 0.905}]},
                ],
            }

        def fake_tap(u, v, hold_ms=85, count=1):
            tapped.append((u, v))
            return True, f"Tapped ({u:.3f},{v:.3f})"

        eng.capture_ipad_screenshot = fake_cap  # type: ignore[method-assign]
        eng._ocr.recognize = fake_ocr  # type: ignore[method-assign]
        eng.ai_tap_sync = fake_tap  # type: ignore[method-assign]

        # Start ephemeral loopback LocalAiServer
        srv_wrap = LocalAiServer(eng, port=0, allow_tailscale=False)
        self.assertTrue(srv_wrap.start())
        port = srv_wrap._servers[0].server_address[1]
        base = f"http://127.0.0.1:{port}"

        try:
            # 1. Batch sleep with ms=80 must sleep 0.08s (NOT 0.5s!) AND raw JSON array must be accepted!
            code, bres = ig_workflow._http_json(base, "POST", "/batch", [{"action": "sleep", "ms": 80}])
            self.assertEqual(code, 200)
            self.assertAlmostEqual(bres["results"][0]["sec"], 0.08, places=3)

            # 2. /safe_tap MUST block tapping 'Voice' button (HTTP 409), allow with force=True (HTTP 200)
            state["ocr_mode"] = "toolbar"
            c_blk, r_blk = ig_workflow._http_json(base, "POST", "/safe_tap", {"x": 0.38, "y": 0.75})
            self.assertEqual(c_blk, 409)
            self.assertTrue(r_blk["blocked"])
            self.assertEqual(len(tapped), 0)

            c_ok, r_ok = ig_workflow._http_json(base, "POST", "/safe_tap", {"x": 0.86, "y": 0.915})
            self.assertEqual(c_ok, 200)
            self.assertFalse(r_ok["blocked"])
            self.assertEqual(len(tapped), 1)

            # 3. /guard/check_preview returns 409 on shrunk frame, 200 on full 9:16 frame
            state["ocr_mode"] = "preview"
            state["img"] = _draw_shrunk_preview()
            c_sh, r_sh = ig_workflow._http_json(base, "POST", "/guard/check_preview", {})
            self.assertEqual(c_sh, 409)
            self.assertTrue(r_sh["shrunk"])

            # 4. ig_finalize MUST ABORT BEFORE tapping 'Save draft' when video preview is shrunk!
            with tempfile.TemporaryDirectory() as td:
                dummy_vid = Path(td) / "v.mp4"
                dummy_vid.write_bytes(b"ok")
                pack_file = Path(td) / "p.json"
                pack_file.write_text(
                    json.dumps(
                        post_pack.build_post_pack(
                            account="demo_skincare",
                            video=str(dummy_vid),
                            caption_line1="Gentle daily routine explained",
                            hashtags="#skincare #routine #dailycare",
                            mode="draft",
                        )
                    ),
                    encoding="utf-8",
                )
                tapped.clear()
                res_abort = ig_workflow.run_ig_finalize_reel(
                    base,
                    pack_file,
                    skip_caption=True,
                    skip_ai_label=True,
                    allow_off_hours=True,
                )
                self.assertFalse(res_abort["ok"])
                self.assertEqual(res_abort["stage"], "hard_preview_qa_aborted")
                # Only Preview was tapped — Save draft (0.22, 0.905) was NEVER tapped!
                self.assertEqual(len(tapped), 1)
                self.assertAlmostEqual(tapped[0][1], 0.065, places=2)

                # Now switch to healthy full 9:16 preview -> ig_finalize PASSES and taps Save draft!
                state["img"] = _draw_full_9x16_scene()
                tapped.clear()
                res_pass = ig_workflow.run_ig_finalize_reel(
                    base,
                    pack_file,
                    skip_caption=True,
                    skip_ai_label=True,
                    allow_off_hours=True,
                )
                self.assertTrue(res_pass["ok"], f"Expected ig_finalize to pass on full 9:16: {res_pass}")
                self.assertEqual(res_pass["stage"], "completed_draft")
                self.assertEqual(len(tapped), 2)
        finally:
            srv_wrap.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
