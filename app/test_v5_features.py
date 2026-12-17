"""Offline & loopback unit tests for apple-remote v5 upgrades:
  1. TikTok US environment inspector (clean US Shop/$ vs VN geo-leak vs restriction warning)
  2. Dual-platform (instagram / tiktok / dual) Post Pack formatting & linting
  3. PostQueueStore persistence + 2-way checklist toggle + active pack switching
  4. PWA manifest, PNG icons (180/512) & iOS .mobileconfig Web Clip plist validation
  5. Loopback HTTP tests for PC Studio Hub API, Phone-safe LAN PWA routes (ensuring zero HID control on LAN),
     and deterministic tiktok_finalize (More options -> AI-generated content ON -> Drafts, plus VN-leak abort)
"""

from __future__ import annotations

import datetime as dt
import io
import json
import plistlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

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
import media_inbox  # noqa: E402
import post_pack  # noqa: E402
import safety_guards  # noqa: E402
import studio_hub  # noqa: E402
import tiktok_workflow  # noqa: E402
from ai_server import LocalAiServer  # noqa: E402
from config import AppConfig  # noqa: E402


class TestTikTokEnvAndDualPack(unittest.TestCase):
    def test_tiktok_us_clean_vs_vn_leak_vs_warning(self) -> None:
        ocr_us = {
            "ok": True,
            "lines": [
                {"text": "NO SIM VPN", "cx": 0.15, "cy": 0.02},
                {"text": "Texas   Shop   Following   For You", "cx": 0.50, "cy": 0.06},
                {"text": "Creator labeled as AI-generated", "cx": 0.40, "cy": 0.78},
                {"text": "$29.99", "cx": 0.25, "cy": 0.85},
            ],
        }
        res_us = safety_guards.inspect_tiktok_environment(ocr_us)
        self.assertTrue(res_us["ok"])
        self.assertTrue(res_us["clean_us"])
        self.assertTrue(res_us["ai_labeled"])
        self.assertIn("shop", res_us["us_signals"])
        self.assertIn("$", res_us["us_signals"])
        self.assertEqual(res_us["vn_leaks"], [])

        ocr_vn = {
            "ok": True,
            "lines": [
                {"text": "Đang follow   Dành cho bạn", "cx": 0.50, "cy": 0.06},
                {"text": "Cửa hàng 199.000₫", "cx": 0.30, "cy": 0.82},
            ],
        }
        res_vn = safety_guards.inspect_tiktok_environment(ocr_vn)
        self.assertFalse(res_vn["ok"])
        self.assertFalse(res_vn["clean_us"])
        self.assertTrue(len(res_vn["vn_leaks"]) >= 2)

        ocr_warn = {
            "ok": True,
            "lines": [
                {"text": "For You", "cx": 0.5, "cy": 0.06},
                {"text": "Not eligible for the For You feed", "cx": 0.5, "cy": 0.40},
            ],
        }
        res_warn = safety_guards.inspect_tiktok_environment(ocr_warn)
        self.assertFalse(res_warn["ok"])
        self.assertTrue(len(res_warn["warnings"]) >= 1)

    def test_dual_platform_post_pack_formats_both_ig_and_tiktok(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "clean.mp4"
            v.write_bytes(b"mp4")
            reg = Path(td) / "acct.json"

            pack = post_pack.build_post_pack(
                account="demo_shop",
                video=str(v),
                platform="dual",
                caption_line1="Best desk setup upgrade yet",
                hashtags="#demoshop #workspace #desksetup",
                mode="draft",
                add_ai_label=True,
            )
            gold_utc = dt.datetime(2026, 12, 16, 0, 15, tzinfo=dt.timezone.utc)
            val = post_pack.validate_post_pack(pack, check_video=False, now_utc=gold_utc, registry_path=reg)
            self.assertTrue(val["ok"], f"Dual pack failed: {val['errors']}")
            # IG caption has 3 dot separator lines
            self.assertIn("\n.\n.\n.\n#demoshop", val["formatted_caption"])
            # TikTok caption is clean inline without IG dot lines
            self.assertEqual(
                val["formatted_tiktok_caption"],
                "Best desk setup upgrade yet #demoshop #workspace #desksetup",
            )

            # Broad forbidden tag '#generic' rejected on TikTok
            bad_tt = post_pack.build_post_pack(
                account="demo_shop",
                video=str(v),
                platform="tiktok",
                caption_line1="The concept vs real setup",
                hashtags="#demoshop #generic #workspace",
                mode="draft",
            )
            val_bad = post_pack.validate_post_pack(bad_tt, check_video=False, now_utc=gold_utc, registry_path=reg)
            self.assertFalse(val_bad["ok"])
            self.assertIn("#generic", " ".join(val_bad["errors"]).lower())


class TestStudioHubQueueAndPwaAssets(unittest.TestCase):
    def test_queue_persistence_checklist_and_pwa_mobileconfig(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            qf = Path(td) / "queue.json"
            store = studio_hub.PostQueueStore(queue_file=qf)
            r1 = store.upsert_pack({
                "title": "Dual Test Pack",
                "platform": "dual",
                "account": "demo_shop",
                "node": "local-device",
                "caption_line1": "Minimal desk setup upgrade",
                "hashtags": "#demoshop #workspace #desksetup",
            })
            self.assertTrue(r1["ok"])
            pid = r1["pack"]["id"]
            self.assertTrue(any(c["id"] == "tt_ai" for c in r1["pack"]["checklist"]))
            self.assertTrue(any(c["id"] == "ig_preview" for c in r1["pack"]["checklist"]))

            # Toggle checklist item & verify reload persistence
            tog = store.toggle_checklist(pid, "tt_ai", True)
            self.assertTrue(tog["ok"])
            self.assertTrue(tog["item"]["done"])

            store2 = studio_hub.PostQueueStore(queue_file=qf)
            reloaded = store2.get_pack(pid)
            assert reloaded is not None
            self.assertTrue(next(c for c in reloaded["checklist"] if c["id"] == "tt_ai")["done"])

            # Delete pack cleanly
            dl = store2.delete_pack(pid)
            self.assertTrue(dl["ok"])
            self.assertEqual(store2.list_packs()["count"], 0)

        # PWA icon PNG + manifest + Apple .mobileconfig plist validation
        png180 = studio_hub.generate_pwa_icon_png(180)
        im = Image.open(io.BytesIO(png180))
        self.assertEqual(im.size, (180, 180))

        man = json.loads(studio_hub.render_pwa_manifest().decode("utf-8"))
        self.assertEqual(man["display"], "standalone")
        self.assertEqual(man["start_url"], "/app")
        self.assertGreaterEqual(len(man["icons"]), 3)

        mc_bytes = studio_hub.render_ios_mobileconfig("http://192.0.2.10:18766/app", label="Remote Studio")
        plist = plistlib.loads(mc_bytes)
        self.assertEqual(plist["PayloadType"], "Configuration")
        clip = plist["PayloadContent"][0]
        self.assertEqual(clip["PayloadType"], "com.apple.webClip.managed")
        self.assertEqual(clip["URL"], "http://192.0.2.10:18766/app")
        self.assertTrue(clip["FullScreen"])
        self.assertTrue(clip["IsRemovable"])
        self.assertGreater(len(clip["Icon"]), 200)


class TestStudioHttpAndTikTokFinalize(unittest.TestCase):
    def test_studio_http_pc_and_phone_plus_tiktok_finalize_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg = AppConfig(ai_port=0, allow_tailscale_api=False)
            eng = backend.RemoteEngine(cfg)

            # Synthetic dark screen with OFF toggle on right for 'AI-generated content'
            def _make_toggle_img(is_on: bool) -> Image.Image:
                im = Image.new("RGB", (500, 900), (15, 18, 22))
                d = ImageDraw.Draw(im)
                x1, y1, x2, y2 = 405, 435, 455, 465
                track = (52, 199, 89) if is_on else (57, 57, 61)
                d.rounded_rectangle([x1, y1, x2, y2], radius=15, fill=track)
                kx1 = x2 - 26 if is_on else x1 + 4
                d.ellipse([kx1, y1 + 3, kx1 + 22, y2 - 3], fill=(255, 255, 255))
                return im

            screen_state = {"stage": "post", "ai_on": False, "vn_leak": False}
            tapped: list[tuple[float, float]] = []

            def fake_cap():
                return _make_toggle_img(screen_state["ai_on"]), {"stream_healthy": True, "stream_state": "healthy"}

            def fake_ocr(_img):
                if screen_state["vn_leak"]:
                    return {"ok": True, "engine": "mock", "lines": [{"text": "Dành cho bạn Cửa hàng ₫", "cx": 0.5, "cy": 0.1, "x": 0.1, "y": 0.08, "w": 0.8, "h": 0.03, "words": []}]}
                if screen_state["stage"] == "more":
                    return {
                        "ok": True,
                        "engine": "mock",
                        "lines": [
                            {
                                "text": "AI-generated content",
                                "x": 0.08, "y": 0.49, "w": 0.40, "h": 0.024, "cx": 0.28, "cy": 0.50,
                                "words": [{"text": "AI-generated", "x": 0.08, "y": 0.49, "w": 0.22, "h": 0.024, "cx": 0.19, "cy": 0.50}],
                            }
                        ],
                    }
                return {
                    "ok": True,
                    "engine": "mock",
                    "lines": [
                        {"text": "NO SIM VPN", "x": 0.05, "y": 0.01, "w": 0.2, "h": 0.02, "cx": 0.15, "cy": 0.02, "words": []},
                        {"text": "Texas Shop", "x": 0.3, "y": 0.05, "w": 0.3, "h": 0.02, "cx": 0.45, "cy": 0.06, "words": []},
                        {"text": "More options", "x": 0.08, "y": 0.62, "w": 0.3, "h": 0.03, "cx": 0.23, "cy": 0.635,
                         "words": [{"text": "More", "x": 0.08, "y": 0.62, "w": 0.12, "h": 0.03, "cx": 0.14, "cy": 0.635}]},
                        {"text": "Drafts", "x": 0.08, "y": 0.88, "w": 0.34, "h": 0.05, "cx": 0.25, "cy": 0.905,
                         "words": [{"text": "Drafts", "x": 0.08, "y": 0.88, "w": 0.34, "h": 0.05, "cx": 0.25, "cy": 0.905}]},
                        {"text": "Post", "x": 0.54, "y": 0.88, "w": 0.36, "h": 0.05, "cx": 0.72, "cy": 0.905,
                         "words": [{"text": "Post", "x": 0.54, "y": 0.88, "w": 0.36, "h": 0.05, "cx": 0.72, "cy": 0.905}]},
                    ],
                }

            def fake_tap(u, v, hold_ms=85, count=1):
                tapped.append((u, v))
                if screen_state["stage"] == "post" and 0.60 <= v <= 0.67:
                    screen_state["stage"] = "more"
                elif screen_state["stage"] == "more" and u >= 0.75 and 0.45 <= v <= 0.55:
                    screen_state["ai_on"] = True
                elif screen_state["stage"] == "more" and v <= 0.20:
                    screen_state["stage"] = "post"
                return True, f"Tapped ({u:.3f},{v:.3f})"

            eng.capture_ipad_screenshot = fake_cap  # type: ignore[method-assign]
            eng._ocr.recognize = fake_ocr  # type: ignore[method-assign]
            eng.ai_tap_sync = fake_tap  # type: ignore[method-assign]

            # Bind ephemeral LocalAiServer & separate isolated StudioHub files
            srv = LocalAiServer(eng, port=0, allow_tailscale=False)
            srv.media_inbox = media_inbox.MediaInbox(drop_dir=td_p / "drop", default_lan_port=0)
            srv.studio_hub = studio_hub.StudioHub(
                eng,
                srv.media_inbox,
                queue_file=td_p / "queue.json",
                registry_path=td_p / "accounts.json",
                device_setup_path=td_p / "device_setup.json",
                previews_dir=td_p / "previews",
            )
            srv.lan_media = media_inbox.LanMediaServer(
                srv.media_inbox,
                preferred_ports=(0,),
                studio_hub=srv.studio_hub,
            )
            self.assertTrue(srv.start())
            pc_port = srv._servers[0].server_address[1]
            pc_base = f"http://127.0.0.1:{pc_port}"
            lan_port = srv.lan_media._server.server_address[1] if srv.lan_media._server else 0
            lan_base = f"http://127.0.0.1:{lan_port}"

            try:
                # 1. PC Studio Mini App HTML + API roundtrip
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                html_pc = opener.open(f"{pc_base}/app", timeout=5).read().decode("utf-8")
                self.assertIn('"client_mode": "pc"', html_pc)
                self.assertIn("Apple Remote Studio", html_pc)

                c_q, r_q = ig_workflow._http_json(pc_base, "POST", "/hub/api/queue", {
                    "title": "TT Test",
                    "platform": "dual",
                    "account": "demo_shop",
                    "caption_line1": "Best desk setup upgrade yet",
                    "hashtags": "#demoshop #workspace #desksetup",
                    "add_ai_label": True,
                })
                self.assertEqual(c_q, 200)
                pid = r_q["pack"]["id"]

                # 2. Phone LAN PWA serves client_mode="phone", phone_state, checklist toggle, AND blocks /tap!
                if lan_port:
                    html_ph = opener.open(f"{lan_base}/app", timeout=5).read().decode("utf-8")
                    self.assertIn('"client_mode": "phone"', html_ph)
                    c_ps, r_ps = ig_workflow._http_json(lan_base, "GET", "/hub/api/phone_state")
                    self.assertEqual(c_ps, 200)
                    self.assertEqual(r_ps["active_pack"]["id"], pid)
                    self.assertIn("#demoshop", r_ps["tt_caption"])

                    c_tg, r_tg = ig_workflow._http_json(lan_base, "POST", "/hub/api/checklist_toggle", {"pack_id": pid, "item_id": "tt_ai", "done": True})
                    self.assertEqual(c_tg, 200)
                    self.assertTrue(r_tg["item"]["done"])

                    # Security: remote control endpoints must NOT be exposed on Phone LAN server!
                    c_sec, _ = ig_workflow._http_json(lan_base, "POST", "/tap", {"x": 0.5, "y": 0.5})
                    self.assertEqual(c_sec, 404)

                # 3. Deterministic tiktok_finalize opens More options -> toggles AI-generated content ON -> taps Drafts!
                dummy_vid = td_p / "clean.mp4"
                dummy_vid.write_bytes(b"mp4")
                pfile = td_p / "tt_pack.json"
                pfile.write_text(json.dumps(post_pack.build_post_pack(
                    account="demo_shop",
                    video=str(dummy_vid),
                    platform="tiktok",
                    caption_line1="Best desk setup upgrade yet",
                    hashtags="#demoshop #workspace #desksetup",
                    mode="draft",
                    add_ai_label=True,
                )), encoding="utf-8")

                tapped.clear()
                res_tt = tiktok_workflow.run_tiktok_finalize(
                    pc_base,
                    pfile,
                    skip_caption=True,
                    allow_off_hours=True,
                    registry_path=td_p / "accounts.json",
                )
                self.assertTrue(res_tt["ok"], f"Expected tiktok_finalize to succeed: {res_tt}")
                self.assertEqual(res_tt["stage"], "tiktok_completed_draft")
                self.assertTrue(screen_state["ai_on"])

                # 4. VN locale leak MUST ABORT tiktok_finalize before tapping Drafts/Post!
                screen_state["vn_leak"] = True
                tapped.clear()
                res_vn = tiktok_workflow.run_tiktok_finalize(
                    pc_base,
                    pfile,
                    skip_caption=True,
                    skip_ai_label=True,
                    allow_off_hours=True,
                    registry_path=td_p / "accounts.json",
                )
                self.assertFalse(res_vn["ok"])
                self.assertEqual(res_vn["stage"], "vn_locale_leak")
                self.assertEqual(len(tapped), 0)

                # 5. v5.2 Bulk pack_progress + auto-checklist + preview proof image + multi-pack switch + device setup + traffic/story/bio
                proof_png = td_p / "preview_proof.png"
                Image.new("RGB", (540, 960), (20, 120, 200)).save(proof_png)
                c_pp, r_pp = ig_workflow._http_json(pc_base, "POST", "/hub/api/pack_progress", {
                    "pack_id": pid,
                    "updates": {
                        "stage": "draft_saved",
                        "audio_source": "platform_added",
                        "audio_track": "Brenda Lee - Rockin Around",
                        "title_status": "pasted_in_draft",
                        "cover_set": True,
                        "preview_9x16_ok": True,
                        "preview_image_path": str(proof_png),
                        "ai_label_applied": True,
                        "draft_location": "IG Drafts",
                        "scheduled_time_vn": "12:20 VN",
                        "handoff_note": "Đã lưu Draft + gắn nhạc chuẩn, chỉ đợi 12:20 VN Share",
                        "story_status": "posted_with_link",
                        "story_link": "https://example.com/shop",
                        "traffic": {"views": 2450, "likes": 112, "link_clicks": 19, "us_pct": 88.5, "status": "us_clean"},
                        "account_verified": True,
                        "vpn_us_verified": True,
                    },
                })
                self.assertEqual(c_pp, 200, f"pack_progress failed: {r_pp}")
                pk = r_pp["pack"]
                self.assertEqual(pk["stage"], "draft_saved")
                self.assertEqual(pk["audio_source"], "platform_added")
                self.assertEqual(pk["story_status"], "posted_with_link")
                self.assertEqual(pk["traffic"]["views"], 2450)
                self.assertEqual(pk["traffic"]["us_pct"], 88.5)
                self.assertTrue(pk["preview_image"].endswith("_preview.jpg"))
                # Verify auto-checklist ticked multiple boxes in 1 call!
                chk_map = {c["id"]: c["done"] for c in pk["checklist"]}
                for auto_id in ("ios_safe", "ig_preview", "ig_cover", "ig_ai", "tt_ai", "account_match", "vpn_us"):
                    self.assertTrue(chk_map.get(auto_id), f"Expected auto-checklist '{auto_id}' to be True")

                # Verify preview proof image served on BOTH PC & Phone LAN, and Phone quick-update & device_setup toggle work!
                if lan_port:
                    c_ps2, r_ps2 = ig_workflow._http_json(lan_base, "GET", "/hub/api/phone_state")
                    self.assertEqual(c_ps2, 200)
                    self.assertTrue(str(r_ps2["version"]).startswith(("5.", "6.")))
                    self.assertGreaterEqual(len(r_ps2["packs"]), 1)
                    self.assertEqual(r_ps2["active_pack"]["audio_track"], "Brenda Lee - Rockin Around")
                    self.assertIn("device_setup", r_ps2)
                    self.assertGreaterEqual(len(r_ps2["device_setup"]["items"]), 7)
                    prev_url = r_ps2["active_pack"]["preview_url"]
                    self.assertTrue(prev_url.startswith("/hub/api/preview/"))
                    prev_bytes = opener.open(f"{lan_base}{prev_url}", timeout=5).read()
                    self.assertGreater(len(prev_bytes), 500)

                    # Phone LAN quick-update (security boundary: preview_image_path stripped, stage updated!)
                    c_ql, r_ql = ig_workflow._http_json(lan_base, "POST", "/hub/api/pack_progress", {
                        "pack_id": pid,
                        "updates": {"stage": "published", "preview_image_path": str(proof_png)},
                    })
                    self.assertEqual(c_ql, 200)
                    self.assertEqual(r_ql["pack"]["stage"], "published")

                    # Phone LAN device_setup toggle persists to device_setup.json
                    c_ds, r_ds = ig_workflow._http_json(lan_base, "POST", "/hub/api/device_setup_toggle", {
                        "node": "work-iphone",
                        "item_id": "ios_tcc_pregranted",
                        "done": True,
                    })
                    self.assertEqual(c_ds, 200)
                    self.assertTrue(next(i for i in r_ds["device_setup"]["items"] if i["id"] == "ios_tcc_pregranted")["done"])
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
