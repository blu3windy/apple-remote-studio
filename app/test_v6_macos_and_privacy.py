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
            eng._last_frame = Image.new("RGB", (360, 780), (40, 80, 140))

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
