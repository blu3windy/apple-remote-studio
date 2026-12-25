"""Unit tests for Apple Remote Studio v6.0 (macOS Mirroring, ESP32-S3 HID, Auto-Updater & Zero-Leak Privacy Guard)."""

from __future__ import annotations

import json
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import esp32_hid  # noqa: E402
import ig_workflow  # noqa: E402
import macos_backend  # noqa: E402
import macos_mirroring  # noqa: E402
import models  # noqa: E402
import updater  # noqa: E402
from ai_server import LocalAiServer  # noqa: E402
from config import AppConfig  # noqa: E402


class TestMacosMirroringAndHumanize(unittest.TestCase):
    def test_content_rect_and_humanized_mapping(self) -> None:
        win = {"x": 100.0, "y": 50.0, "w": 360.0, "h": 780.0}
        content = macos_mirroring.compute_mirroring_content_rect(win, titlebar_pt=28.0)
        self.assertEqual(content["x"], 100.0)
        self.assertEqual(content["y"], 78.0)
        self.assertEqual(content["w"], 360.0)
        self.assertEqual(content["h"], 752.0)

        # Deterministic exact vs humanized micro-jitter
        exact_pt = macos_mirroring.map_normalized_to_screen(0.5, 0.5, content, humanize=False)
        self.assertEqual(exact_pt, (280.0, 454.0))

        rng = random.Random(42)
        p1 = macos_mirroring.map_normalized_to_screen(0.5, 0.5, content, humanize=True, jitter_pt=2.5, rng=rng)
        p2 = macos_mirroring.map_normalized_to_screen(0.5, 0.5, content, humanize=True, jitter_pt=2.5, rng=rng)
        self.assertNotEqual(p1, p2)
        self.assertLessEqual(abs(p1[0] - 280.0), 5.0)
        self.assertLessEqual(abs(p1[1] - 454.0), 5.0)

    def test_bezier_glide_path_is_smooth_and_reaches_target(self) -> None:
        rng = random.Random(7)
        path = macos_mirroring.generate_bezier_path(
            (120.0, 200.0),
            (320.0, 620.0),
            duration_ms=220,
            humanize=True,
            rng=rng,
        )
        self.assertGreaterEqual(len(path), 6)
        self.assertAlmostEqual(path[-1][0], 320.0, delta=0.5)
        self.assertAlmostEqual(path[-1][1], 620.0, delta=0.5)
        total_s = sum(step[2] for step in path)
        self.assertAlmostEqual(total_s, 0.22, delta=0.03)


class TestEsp32HidProtocolAndMacUsb(unittest.TestCase):
    def test_esp32_frame_encode_decode_and_crc_reject(self) -> None:
        payload = b"\x01\x10\x20\x30\x40"
        frame = esp32_hid.encode_hid_frame(3, payload)
        self.assertTrue(frame.startswith(b"\xaa\x55"))
        decoded = esp32_hid.decode_hid_frame(frame)
        self.assertEqual(decoded, (3, payload))

        # Corrupted byte must be rejected by CRC-8
        bad = bytearray(frame)
        bad[-2] ^= 0xFF
        self.assertIsNone(esp32_hid.decode_hid_frame(bytes(bad)))

        # Firmware Arduino sketch must exist in repo
        self.assertTrue(esp32_hid.get_firmware_sketch_path().is_file())

    def test_extract_macos_apple_usb_serials(self) -> None:
        sample = {
            "SPUSBDataType": [
                {
                    "_name": "USB31Bus",
                    "_items": [
                        {
                            "_name": "iPhone",
                            "vendor_id": "0x05ac (Apple Inc.)",
                            "serial_num": "00008110000A111122223333",
                        },
                        {
                            "_name": "USB Hub",
                            "_items": [
                                {
                                    "_name": "iPad",
                                    "vendor_id": "apple_vendor_id",
                                    "serial_num": "00008027000B444455556666",
                                },
                                {
                                    "_name": "Keyboard",
                                    "vendor_id": "0x046d",
                                    "serial_num": "LOGI12345678",
                                },
                            ],
                        },
                    ],
                }
            ]
        }
        serials = macos_backend.extract_macos_apple_usb_serials(sample)
        self.assertEqual(serials, ["00008110000A111122223333", "00008027000B444455556666"])


class TestUpdaterAndMacEngineHttp(unittest.TestCase):
    def test_semver_and_asset_selection(self) -> None:
        self.assertTrue(updater.is_newer_version("v6.0.1", "6.0.0"))
        self.assertTrue(updater.is_newer_version("6.1.0", "6.0.9"))
        self.assertFalse(updater.is_newer_version("v6.0.0", "6.0.0"))
        self.assertFalse(updater.is_newer_version("5.9.9", "6.0.0"))

        assets = [
            {"name": "AppleRemote-macOS-arm64.dmg", "browser_download_url": "https://example.com/arm64.dmg"},
            {"name": "AppleRemote-macOS-x64.dmg", "browser_download_url": "https://example.com/x64.dmg"},
            {"name": "AppleRemote-Windows.zip", "browser_download_url": "https://example.com/win.zip"},
        ]
        a_arm = updater.select_best_release_asset(assets, plat="darwin", machine="arm64")
        a_x64 = updater.select_best_release_asset(assets, plat="darwin", machine="x86_64")
        a_win = updater.select_best_release_asset(assets, plat="win32", machine="AMD64")
        assert a_arm and a_x64 and a_win
        self.assertEqual(a_arm["name"], "AppleRemote-macOS-arm64.dmg")
        self.assertEqual(a_x64["name"], "AppleRemote-macOS-x64.dmg")
        self.assertEqual(a_win["name"], "AppleRemote-Windows.zip")

    def test_mac_remote_engine_http_loopback_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(ai_port=0, allow_tailscale_api=False, macos_control_mode="mirroring")
            eng = macos_backend.MacRemoteEngine(cfg)
            from PIL import ImageDraw

            frame = Image.new("RGB", (360, 780), (40, 80, 140))
            dr = ImageDraw.Draw(frame)
            for y_i in range(0, 780, 12):
                dr.rectangle([0, y_i, 360, y_i + 12], fill=((y_i * 7) % 240, (y_i * 3 + 50) % 240, (255 - (y_i % 200))))
            eng._last_frame = frame

            tapped: list[tuple[float, float]] = []
            eng._mirror.tap = lambda u, v, **kw: (tapped.append((u, v)) or True, "ok")  # type: ignore[method-assign]
            eng._mirror.capture_image = lambda: (eng._last_frame, {"ok": True, "video_size": "360x780"})  # type: ignore[method-assign]

            srv = LocalAiServer(eng, port=0, allow_tailscale=False)  # type: ignore[arg-type]
            eng._ai_server = srv
            self.assertTrue(srv.start())
            port = srv._servers[0].server_address[1]
            base = f"http://127.0.0.1:{port}"
            try:
                c_st, st = ig_workflow._http_json(base, "GET", "/status")
                self.assertEqual(c_st, 200)
                self.assertTrue(st["v6_macos"])
                self.assertEqual(st["macos_control_mode"], "mirroring")
                self.assertGreater(int(st["media_port"]), 0)

                c_hub, hub_st = ig_workflow._http_json(base, "GET", "/hub/api/state")
                self.assertEqual(c_hub, 200)
                self.assertTrue(hub_st["ok"])

                c_tap, r_tap = ig_workflow._http_json(base, "POST", "/tap", {"x": 0.42, "y": 0.65})
                self.assertEqual(c_tap, 200)
                self.assertTrue(r_tap["ok"])
                self.assertEqual(tapped, [(0.42, 0.65)])

                # Full v6.0.4 macOS API parity across OCR, guards, scroll, hotkeys, clipboard & batch
                fake_ocr_data = {
                    "ok": True,
                    "engine": "mock_vision",
                    "lines": [
                        {"text": "Next", "x": 0.78, "y": 0.08, "w": 0.14, "h": 0.04, "cx": 0.85, "cy": 0.10, "words": [{"text": "Next", "x": 0.78, "y": 0.08, "w": 0.14, "h": 0.04, "cx": 0.85, "cy": 0.10}]},
                        {"text": "Add AI Label", "x": 0.08, "y": 0.48, "w": 0.40, "h": 0.04, "cx": 0.28, "cy": 0.50, "words": [{"text": "Add", "x": 0.08, "y": 0.48, "w": 0.10, "h": 0.04, "cx": 0.13, "cy": 0.50}]},
                        {"text": "NO SIM VPN Utah Shop $19", "x": 0.05, "y": 0.02, "w": 0.60, "h": 0.03, "cx": 0.35, "cy": 0.035, "words": []},
                    ],
                }
                eng._ocr.recognize = lambda _im: dict(fake_ocr_data)  # type: ignore[method-assign]
                eng._mirror.scroll = lambda d, **kw: (True, f"scrolled {d}")  # type: ignore[method-assign]
                eng._mirror.home = lambda: (True, "home")  # type: ignore[method-assign]
                eng._mirror.paste_text = lambda t, **kw: (True, f"pasted {len(t)}")  # type: ignore[method-assign]
                eng._mirror.type_text = lambda t, **kw: (True, f"typed {len(t)}")  # type: ignore[method-assign]
                eng._mirror.open_app = lambda n: (True, f"opened {n}")  # type: ignore[method-assign]
                eng._mirror.find_window = lambda **kw: {"window_id": 1, "pid": 1, "bounds": {"x": 0, "y": 0, "w": 330, "h": 705}, "content": {"x": 0, "y": 28, "w": 330, "h": 677}, "setup_dialog": False}  # type: ignore[method-assign]
                eng._mirror._send_cmd_key = lambda kc, **kw: (True, f"cmd+{kc}")  # type: ignore[method-assign]
                eng._mirror._send_key = lambda kc, **kw: (True, f"key+{kc}")  # type: ignore[method-assign]

                c_ht_ascii, r_ht_ascii = ig_workflow._http_json(base, "POST", "/hid_type", {"text": "Facebook", "press_enter": True})
                self.assertEqual(c_ht_ascii, 200)
                self.assertEqual(r_ht_ascii.get("method"), "macos_keys")

                c_ht_vi, r_ht_vi = ig_workflow._http_json(base, "POST", "/hid_type", {"text": "Tiếng Việt 🚀"})
                self.assertEqual(c_ht_vi, 200)
                self.assertEqual(r_ht_vi.get("method"), "macos_clipboard")

                c_oa, r_oa = ig_workflow._http_json(base, "POST", "/open_app", {"name": "Facebook", "wait_sec": 0.4, "observe": True})
                self.assertEqual(c_oa, 200, f"open_app failed: {r_oa}")
                self.assertTrue(r_oa["ok"])
                self.assertIn("ocr", r_oa)

                c_aw, r_aw = ig_workflow._http_json(base, "POST", "/guard/ensure_awake", {})
                self.assertEqual(c_aw, 200, f"ensure_awake failed: {r_aw}")
                self.assertTrue(r_aw["ok"])

                c_obs, r_obs = ig_workflow._http_json(base, "POST", "/tap", {"x": 0.5, "y": 0.5, "observe": True, "stable_ms": 100})
                self.assertEqual(c_obs, 200, f"tap+observe failed: {r_obs}")
                self.assertIn("ocr", r_obs)

                c_st2, r_st2 = ig_workflow._http_json(base, "POST", "/safe_tap", {"x": 0.50, "y": 0.50, "check_modal": True, "fresh_ocr": True})
                self.assertEqual(c_st2, 200, f"safe_tap failed: {r_st2}")
                self.assertTrue(r_st2["ok"])

                c_scr, r_scr = ig_workflow._http_json(base, "POST", "/scroll", {"x": 0.5, "y": 0.5, "wheel": -4, "steps": 3, "delay_ms": 20})
                self.assertEqual(c_scr, 200, f"scroll failed: {r_scr}")

                c_btn, r_btn = ig_workflow._http_json(base, "POST", "/button", {"button": 2, "report": "abs", "hold_ms": 60})
                self.assertEqual(c_btn, 200, f"button failed: {r_btn}")

                c_ws, r_ws = ig_workflow._http_json(base, "POST", "/wait_settled", {"timeout": 1.0, "stable_ms": 150, "poll_ms": 50, "max_diff": 0.004})
                self.assertEqual(c_ws, 200, f"wait_settled failed: {r_ws}")

                c_ht, r_ht = ig_workflow._http_json(base, "POST", "/hid_type", {"text": "Hello Mac", "press_enter": True})
                self.assertEqual(c_ht, 200, f"hid_type failed: {r_ht}")
                self.assertTrue(r_ht["ok"])

                c_hk, r_hk = ig_workflow._http_json(base, "POST", "/hid_hotkey", {"combo": "cmd+v", "hold_ms": 40})
                self.assertEqual(c_hk, 200, f"hid_hotkey failed: {r_hk}")
                self.assertTrue(r_hk["ok"])

                c_tt, r_tt = ig_workflow._http_json(base, "POST", "/tap_text", {"text": "Next", "exact": True, "timeout": 1.0, "settle": False})
                self.assertEqual(c_tt, 200, f"tap_text failed: {r_tt}")
                self.assertTrue(r_tt["ok"])

                c_tg, r_tg = ig_workflow._http_json(base, "POST", "/tap_toggle", {"label": "Add AI Label", "state": "on", "timeout": 1.0})
                self.assertEqual(c_tg, 200, f"tap_toggle failed: {r_tg}")

                c_wf, r_wf = ig_workflow._http_json(base, "POST", "/wait_for_text", {"text": "Next", "timeout": 1.0, "gone": False})
                self.assertEqual(c_wf, 200, f"wait_for_text failed: {r_wf}")

                c_s2t, r_s2t = ig_workflow._http_json(base, "POST", "/scroll_to_text", {"text": "Next", "max_swipes": 1, "tap": False})
                self.assertEqual(c_s2t, 200, f"scroll_to_text failed: {r_s2t}")

                c_gs, r_gs = ig_workflow._http_json(base, "GET", "/guard/screen?fresh=1&preview=1")
                self.assertEqual(c_gs, 200, f"guard/screen failed: {r_gs}")
                self.assertIn("blocking_modal", r_gs)

                c_cp, r_cp = ig_workflow._http_json(base, "POST", "/guard/check_preview", {})
                self.assertIn(c_cp, (200, 409))
                self.assertIn("ok", r_cp)

                c_tk, r_tk = ig_workflow._http_json(base, "GET", "/guard/tiktok_env?fresh=1")
                self.assertEqual(c_tk, 200, f"tiktok_env failed: {r_tk}")
                self.assertIn("tiktok_env", r_tk)

                c_ba, r_ba = ig_workflow._http_json(base, "POST", "/batch", {"steps": [{"action": "sleep", "ms": 20}, {"action": "tap_text", "text": "Next"}, {"action": "home"}]})
                self.assertEqual(c_ba, 200, f"batch failed: {r_ba}")
                self.assertEqual(r_ba["executed"], 3)

                # Tailscale IPv4 parser handles macOS ifconfig utun output cleanly
                self.assertEqual(models.parse_tailscale_ipv4_from_text("utun3: inet 100.64.12.34 --> 100.64.12.34"), "100.64.12.34")
                self.assertEqual(models.parse_tailscale_ipv4_from_text("en0: inet 192.168.0.50 netmask 0xffffff00"), "")

                # Updater checks main branch SHA even when latest Release tag is older than current_version
                def _fake_gh(url: str, timeout: float = 6.0):
                    if url.endswith("/releases/latest"):
                        return 200, {"tag_name": "v6.0.2", "assets": [], "html_url": "https://github.com/example/repo/releases/tag/v6.0.2"}
                    if url.endswith("/commits/main"):
                        return 200, {"sha": "abcdef1234567890", "commit": {"message": "v6.0.4 macOS fixes"}}
                    return 404, {}

                with mock.patch.object(updater, "_http_get_json", side_effect=_fake_gh), \
                     mock.patch.object(updater, "_is_git_checkout", return_value=False), \
                     mock.patch.object(updater, "_run_dir_override", return_value=Path(td)), \
                     mock.patch.object(updater, "_local_code_sha", return_value="1111111"):
                    upd_info = updater.check_for_updates(repo="example/repo", current_version="6.0.3")
                    self.assertTrue(upd_info["ok"])
                    self.assertTrue(upd_info["has_update"])
                    self.assertEqual(upd_info["source"], "github_main")
                    self.assertEqual(upd_info["remote_sha"], "abcdef1")

                with mock.patch.object(AppConfig, "save", return_value=None):
                    c_m, r_m = ig_workflow._http_json(base, "POST", "/hub/api/macos/mode", {"mode": "esp32_hid", "humanize": True})
                    self.assertEqual(c_m, 200)
                    self.assertEqual(r_m["macos_control_mode"], "esp32_hid")

                with mock.patch.object(
                    updater,
                    "check_for_updates",
                    return_value={"ok": True, "has_update": True, "latest_version": "6.1.0"},
                ):
                    c_u, r_u = ig_workflow._http_json(base, "GET", "/hub/api/update/check")
                    self.assertEqual(c_u, 200)
                    self.assertTrue(r_u["has_update"])
            finally:
                srv.stop()

    def test_late_tailscale_ip_hot_binds_automatically(self) -> None:
        """Regression guard: if Tailscale comes up AFTER LocalAiServer.start(), watchdog binds it without restart."""
        import ai_server as ai_srv

        cfg = AppConfig(ai_port=0, allow_tailscale_api=True, macos_control_mode="mirroring")
        eng = macos_backend.MacRemoteEngine(cfg)
        calls = {"n": 0}

        def _late_ts() -> str:
            calls["n"] += 1
            return "" if calls["n"] == 1 else "127.0.0.2"

        with mock.patch.object(ai_srv, "detect_tailscale_ipv4", side_effect=_late_ts):
            srv = LocalAiServer(eng, port=0, allow_tailscale=True)  # type: ignore[arg-type]
            # Speed up watchdog wait for unit test via short timeout patch
            orig_wait = srv._ts_stop.wait
            srv._ts_stop.wait = lambda _t=None: orig_wait(0.05)  # type: ignore[method-assign]
            self.assertTrue(srv.start())
            try:
                self.assertEqual(srv.bound_hosts, ["127.0.0.1"])
                import time as _t

                deadline = _t.monotonic() + 1.5
                while _t.monotonic() < deadline and "127.0.0.2" not in srv.bound_hosts:
                    _t.sleep(0.05)
                self.assertIn("127.0.0.2", srv.bound_hosts)
                self.assertEqual(eng._status.tailscale_ip, "127.0.0.2")
            finally:
                srv.stop()


class TestPublicRepoPrivacyAudit(unittest.TestCase):
    """Hard CI guard: fails immediately if private project brands, IPs, or personal MACs appear in source."""

    def test_zero_private_project_leaks(self) -> None:
        # Constructed indirectly so this test file itself never matches the leak pattern
        banned_tokens = [
            "ford" + "yce",
            "bela" + "ni",
            "abe" + "ra",
            "seb" + "um",
            "basketball" + "hamper",
            "aber" + "li",
            "desktop-" + "k8666mu",
            "dropship" + "ing",
            "100.101." + "118.",
            "100.80." + "187.",
            "108.165." + "18.",
            "168.158." + "213.",
            "216.173." + "116.",
            "192.168." + "1.59",
            "192.168." + "3.19",
            "dc:a4:" + "ca:ae",
            "84:ab:" + "1a:34",
            "f0:99:" + "b6:64",
            "c4:91:" + "0c:a3",
            "51:35:" + "d0:f0",
            "76:0f:" + "8b:f6",
            "54:2e:" + "07:4f",
        ]
        pat = re.compile("|".join(re.escape(t) for t in banned_tokens), re.I)
        leaks: list[str] = []
        for p in sorted(BASE_DIR.rglob("*")):
            if any(part in (".git", ".venv", "__pycache__", "build", "dist", "post_packs", "onboard_logs", "drop") for part in p.parts):
                continue
            if not p.is_file() or p.suffix.lower() in (".ico", ".png", ".jpg", ".dmg", ".exe", ".log"):
                continue
            if p.name in ("config.json", "fleet.json", "account_registry.json", "device_setup.json", "shortcut_links.json"):
                continue
            try:
                txt = p.read_text(encoding="utf-8")
            except Exception:
                continue
            m = pat.search(txt)
            if m:
                leaks.append(f"{p.relative_to(BASE_DIR)}: matched {m.group(0)!r}")
        self.assertEqual(leaks, [], f"Private data leak detected in public repo: {leaks}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
