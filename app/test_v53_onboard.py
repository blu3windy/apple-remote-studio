"""Offline unit tests for Apple Remote v5.3 1-Shot Onboarding, Hot Device Registration,
Watchdog Wake-Nudge, iOS 18 URL Keyboard Mapping, and Studio Hub Onboard/Shortcut APIs.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
for _p in (str(APP_DIR), str(BASE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backend  # noqa: E402
import ipad_ctl  # noqa: E402
import onboard_workflow as ow  # noqa: E402
from config import AppConfig, infer_profile_and_scale  # noqa: E402
from studio_hub import StudioHub  # noqa: E402


class TestHotDeviceInferenceAndWatchdog(unittest.TestCase):
    def test_infer_profile_and_scale_covers_all_apple_classes(self) -> None:
        xs = infer_profile_and_scale(model="iPhone11,6", video_size="500x1080")
        self.assertEqual(xs["profile"], "iphone")
        self.assertEqual(xs["abs_scale"], 1.0)
        self.assertEqual(xs["input_mode"], "abs_mouse")

        se = infer_profile_and_scale(model="iPhone12,8", video_size="608x1080")
        self.assertEqual(se["profile"], "iphone_se")
        self.assertEqual(se["abs_scale"], 1.0)

        p11 = infer_profile_and_scale(model="iPhone12,3", video_size="500x1080", ios_major=26)
        self.assertEqual(p11["profile"], "iphone")
        self.assertEqual(p11["abs_scale"], 0.93)

        p11_ios18 = infer_profile_and_scale(model="iPhone12,3", video_size="500x1080", ios_major=18)
        self.assertEqual(p11_ios18["abs_scale"], 1.0)

        ipad = infer_profile_and_scale(model="iPad8,5", video_size="810x1080")
        self.assertEqual(ipad["profile"], "ipad")
        self.assertEqual(ipad["input_mode"], "touch")

    def test_config_upsert_device_preserves_existing_devices(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            with mock.patch("config.CONFIG_PATH", cfg_path):
                cfg = AppConfig()
                orig_count = len(cfg.saved_devices)
                entry = cfg.upsert_device(
                    name="iPhone XS Max (Test)",
                    mac="aa:bb:cc:dd:ee:01",
                    model="iPhone11,6",
                    screen_size="500x1080",
                    select=True,
                )
                self.assertEqual(entry["profile"], "iphone")
                self.assertEqual(entry["abs_scale"], 1.0)
                self.assertEqual(cfg.ipad_bt_address, "aa:bb:cc:dd:ee:01")
                self.assertEqual(cfg.abs_scale_x, 1.0)
                self.assertEqual(len(cfg.saved_devices), orig_count + 1)

                # Updating same MAC updates in-place instead of duplicating
                entry2 = cfg.upsert_device(
                    name="iPhone XS Max (Updated)",
                    mac="AA:BB:CC:DD:EE:01",
                    model="iPhone11,6",
                    select=False,
                )
                self.assertEqual(len(cfg.saved_devices), orig_count + 1)
                self.assertEqual(entry2["name"], "iPhone XS Max (Updated)")

    def test_watchdog_initial_rtsp_wake_nudge_and_25s_grace(self) -> None:
        base = dict(
            mode="remote",
            ux_up=True,
            has_win=False,
            ux_had_window=False,
            ux_window_lost_ts=None,
            ux_zombie_since=100.0,
            ux_last_restart_ts=0.0,
            ux_ever_connected=False,
            ux_has_active_rtsp=True,
            ux_last_feedback_ts=0.0,
            ux_last_video_ts=0.0,
            ux_connection_lost_ts=0.0,
            ux_connection_lost_reason="",
            ux_missed_feedback_sec=0,
            ux_last_error_ts=0.0,
            ux_last_error_line="",
            reset_sec=12,
            last_frame_digest="",
            last_visual_change_ts=0.0,
            last_capture_ts=0.0,
            last_input_ts=0.0,
            same_frame_streak=0,
            post_input_unchanged_inputs=0,
            first_unchanged_input_ts=None,
        )
        # At 8s: triggers gentle BLE wake nudge instead of killing uxplay!
        h8 = backend.evaluate_airplay_health(now=108.0, **base)
        self.assertTrue(h8["wake_nudge_needed"])
        self.assertIsNone(h8["restart_reason"])

        # At 16s (old 15s premature kill): still alive during initial connect grace!
        h16 = backend.evaluate_airplay_health(now=116.0, **base)
        self.assertIsNone(h16["restart_reason"])

        # At 26s: truly wedged -> restarts uxplay cleanly
        h26 = backend.evaluate_airplay_health(now=126.0, **base)
        self.assertIsNotNone(h26["restart_reason"])
        self.assertIn(">25s", h26["restart_reason"])

    def test_is_apple_bt_device_excludes_non_apple_peripherals(self) -> None:
        saved = {"aa:bb:cc:dd:ee:01": "iPhone XS Max (Test)", "aa:bb:cc:dd:ee:ff": "Custom Name Phone"}
        self.assertTrue(backend.is_apple_bt_device("iPhone", "11:22:33:44:55:66", saved))
        self.assertTrue(backend.is_apple_bt_device("iPad Pro", "11:22:33:44:55:66", saved))
        self.assertTrue(backend.is_apple_bt_device("Custom Name", "AA:BB:CC:DD:EE:FF", saved))
        self.assertFalse(backend.is_apple_bt_device("M62", "41:42:ff:6a:3a:e3", saved))
        self.assertFalse(backend.is_apple_bt_device("MX Master 3S", "de:ad:be:ef:00:01", saved))


class TestIos18UrlKeyboardAndParsing(unittest.TestCase):
    def test_ios18_url_keyboard_map_has_exact_colon_dot_slash(self) -> None:
        kb = ipad_ctl._build_kb_maps("iphone_notch_ios18")
        self.assertEqual(kb["url_extra"]["."], (0.34, 0.885))
        self.assertEqual(kb["url_extra"]["/"], (0.50, 0.885))
        self.assertEqual(kb["url_123"][":"], (0.41, 0.825))
        self.assertEqual(kb["url_123"]["?"], (0.44, 0.760))
        self.assertEqual(kb["url_123"]["="], (0.66, 0.760))

    def test_extract_public_ipv4_and_ios_major(self) -> None:
        ocr = {
            "ok": True,
            "lines": [
                {"text": "192.168.1.10"},
                {"text": "100.64.0.20"},
                {"text": "198.51.100.42:49066"},
                {"text": "iOS Version 18.7.9"},
            ],
        }
        self.assertEqual(ow.extract_public_ipv4_from_ocr(ocr), "198.51.100.42")
        ver, maj = ow.parse_ios_major(ocr)
        self.assertEqual(ver, "18.7.9")
        self.assertEqual(maj, 18)


class TestOnboardWorkflowAndStudioIntegration(unittest.TestCase):
    def test_onboard_dry_run_persists_logs_and_aborts_on_bt_conflict(self) -> None:
        state_holder = {
            "conflicts": [],
            "hid_subscribed": 1,
            "airplay_window": True,
            "upserted": [],
        }

        class MockHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                pass

            def _send(self, code: int, obj: dict):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/status":
                    self._send(200, {
                        "ok": True,
                        "mode": "remote",
                        "api_port": 18768,
                        "media_port": 18766,
                        "device_name": "iPhone",
                        "device_profile": "iphone_se",
                        "ipad_model": "iPhone11,6",
                        "video_size": "500x1080",
                        "abs_scale_x": 1.0,
                        "hid_subscribed": state_holder["hid_subscribed"],
                        "hid_reports": {"1": state_holder["hid_subscribed"]},
                        "airplay_window": state_holder["airplay_window"],
                        "stream_state": "healthy" if state_holder["airplay_window"] else "idle",
                    })
                    return
                if self.path == "/diagnostics/bt":
                    self._send(200, {
                        "ok": True,
                        "usb_apple_count": 1,
                        "hid_subscribed": state_holder["hid_subscribed"],
                        "unregistered_classic_devices": [{"name": "iPhone", "mac": "aa:bb:cc:dd:ee:01"}],
                        "conflicts": state_holder["conflicts"],
                        "has_conflict": bool(state_holder["conflicts"]),
                    })
                    return
                if self.path == "/hub/api/state":
                    self._send(200, {"ok": True, "urls": {"phone_app": "http://192.0.2.10:18766/app"}})
                    return
                self._send(404, {"ok": False})

            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}") if ln else {}
                if self.path == "/devices/upsert":
                    state_holder["upserted"].append(body)
                    self._send(200, {"ok": True, "device": body})
                    return
                self._send(200, {"ok": True})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as td:
                logs_dir = Path(td) / "logs"
                links_path = Path(td) / "shortcut_links.json"
                ds_path = Path(td) / "device_setup.json"
                ow.save_shortcut_links({"sync_media_url": "https://www.icloud.com/shortcuts/test123"}, path=links_path)

                # 1. Clean dry-run onboard completes all 7 steps & writes latest.json
                res = ow.run_device_onboard(
                    base_url,
                    node="work-iphone",
                    platform="tiktok",
                    proxy_ip="198.51.100.42",
                    dry_run=True,
                    logs_dir=logs_dir,
                    shortcut_links_path=links_path,
                    device_setup_path=ds_path,
                    printer=None,
                    geo_lookup_fn=lambda ip: {
                        "ok": True,
                        "ip": ip,
                        "country_code": "US",
                        "region_name": "California",
                        "city": "San Jose",
                        "timezone": "America/Los_Angeles",
                    },
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["status"], "completed")
                self.assertEqual(res["device"]["model"], "iPhone11,6")
                self.assertEqual(res["device"]["abs_scale"], 1.0)
                self.assertEqual(res["network"]["us_city"], "San Jose")
                latest = ow.load_latest_onboard_log("work-iphone", logs_dir=logs_dir)
                self.assertIsNotNone(latest)
                self.assertEqual(latest["run_id"], res["run_id"])

                # 2. StudioHub exposes onboard_latest & shortcut_links cleanly
                hub = StudioHub(
                    None,
                    None,
                    queue_file=Path(td) / "q.json",
                    registry_path=Path(td) / "reg.json",
                    device_setup_path=ds_path,
                    onboard_logs_dir=logs_dir,
                    shortcut_links_path=links_path,
                )
                st_ob = hub.get_onboard_status("work-iphone")
                self.assertEqual(st_ob["latest"]["run_id"], res["run_id"])
                self.assertEqual(st_ob["shortcut_links"]["sync_media_url"], "https://www.icloud.com/shortcuts/test123")

                # 3. BT conflict aborts cleanly at step 1 with actionable message
                state_holder["conflicts"] = ["BLE HID đang có 2 subscriber cùng lúc"]
                res_bad = ow.run_device_onboard(
                    base_url,
                    node="work-iphone",
                    dry_run=True,
                    logs_dir=logs_dir,
                    shortcut_links_path=links_path,
                    device_setup_path=ds_path,
                    printer=None,
                )
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["status"], "needs_action")
                self.assertIn("2 subscriber", res_bad["action_required"])

                # 4. Async 1-click UI job runner (start_onboard_job / stop_onboard_job) + zero-CLI HTML check
                state_holder["conflicts"] = []
                with mock.patch.object(hub, "resolve_node_url", return_value=base_url):
                    st_run = hub.start_onboard_job({"node": "work-iphone", "platform": "tiktok", "dry_run": True})
                    self.assertTrue(st_run["ok"])
                    self.assertTrue(st_run["started"])
                    for _ in range(40):
                        if not hub.get_onboard_status("work-iphone")["running"]:
                            break
                        import time as _t
                        _t.sleep(0.05)
                    fin = hub.get_onboard_status("work-iphone")
                    self.assertFalse(fin["running"])
                    self.assertEqual(fin["latest"]["status"], "completed")
                    self.assertTrue(hub.stop_onboard_job()["ok"])

                html_src = hub.render_app_html(client_mode="pc").decode("utf-8")
                self.assertIn("startOnboardUI()", html_src)
                self.assertIn("stopOnboardUI()", html_src)
                self.assertNotIn("ipad_ctl.py", html_src)
        finally:
            srv.shutdown()
            srv.server_close()


class TestV55UsbHotswapAndBleIsolation(unittest.TestCase):
    def test_extract_apple_usb_serials_filters_composite_mi_interfaces(self) -> None:
        raw = [
            r"USB\VID_05AC&PID_12A8&MI_00\7&1867f6af&0&0000",
            r"USB\VID_05AC&PID_12A8\000080300001TESTSE200001",
            r"USB\VID_05AC&PID_12A8\000080200003TESTXSM00002",
            r"USB\VID_046D&PID_C52B\5&12345678&0&1",
        ]
        self.assertEqual(
            backend.extract_apple_usb_serials(raw),
            ["000080300001TESTSE200001", "000080200003TESTXSM00002"],
        )

    def test_usb_hotswap_state_machine_handles_unplug_swap_and_wireless(self) -> None:
        # 1. Wireless iPad (last_usb_serial == "") NEVER triggers unplug!
        w = backend.evaluate_usb_hotswap(
            now=100.0, current_serials=[], last_usb_serial="",
            unplug_since=None, pending_serial="", pending_since=None,
        )
        self.assertIsNone(w["action"])
        self.assertIsNone(w["next_unplug_since"])

        # 2. Unplugging SE 2 starts 3s grace timer; does NOT trigger at 1.5s, triggers at 3.1s
        u0 = backend.evaluate_usb_hotswap(
            now=200.0, current_serials=[], last_usb_serial="SER_SE2",
            unplug_since=None, pending_serial="", pending_since=None,
        )
        self.assertIsNone(u0["action"])
        self.assertEqual(u0["next_unplug_since"], 200.0)

        u1 = backend.evaluate_usb_hotswap(
            now=201.5, current_serials=[], last_usb_serial="SER_SE2",
            unplug_since=u0["next_unplug_since"], pending_serial="", pending_since=None,
        )
        self.assertIsNone(u1["action"])

        u2 = backend.evaluate_usb_hotswap(
            now=203.1, current_serials=[], last_usb_serial="SER_SE2",
            unplug_since=u1["next_unplug_since"], pending_serial="", pending_since=None,
        )
        self.assertEqual(u2["action"], "unplugged")
        self.assertEqual(u2["old_serial"], "SER_SE2")
        self.assertEqual(u2["next_last_usb_serial"], "")

        # 3. Plugging XS Max debounces 1.0s then fires "plugged"
        p0 = backend.evaluate_usb_hotswap(
            now=210.0, current_serials=["SER_XS"], last_usb_serial="",
            unplug_since=None, pending_serial="", pending_since=None,
        )
        self.assertIsNone(p0["action"])
        self.assertEqual(p0["next_pending_serial"], "SER_XS")

        p1 = backend.evaluate_usb_hotswap(
            now=211.2, current_serials=["SER_XS"], last_usb_serial="",
            unplug_since=None, pending_serial=p0["next_pending_serial"], pending_since=p0["next_pending_since"],
        )
        self.assertEqual(p1["action"], "plugged")
        self.assertEqual(p1["new_serial"], "SER_XS")
        self.assertEqual(p1["next_last_usb_serial"], "SER_XS")

    def test_per_client_ble_isolation_blocks_ghost_clicks_and_drops_closed_sessions(self) -> None:
        poc2_dir = str(BASE_DIR / "IceScreenTouch" / "poc" / "poc2-ble-hid")
        if poc2_dir not in sys.path:
            sys.path.insert(0, poc2_dir)
        import ble_hid_poc as hidmod  # noqa: E402

        class _FakeStatus:
            def __init__(self, name: str):
                self.name = name

        class _FakeDevId:
            def __init__(self, dev_id: str):
                self.id = dev_id

        class _FakeSess:
            def __init__(self, dev_id: str, st: str):
                self.device_id = _FakeDevId(dev_id)
                self.session_status = _FakeStatus(st)

        class _FakeClient:
            def __init__(self, dev_id: str, st: str = "ACTIVE"):
                self.session = _FakeSess(dev_id, st)

        c_se2 = _FakeClient("BluetoothLE#BluetoothLE11:22:33:44:55:66-aa:bb:cc:dd:ee:01", "ACTIVE")
        c_xs = _FakeClient("BluetoothLE#BluetoothLE11:22:33:44:55:66-aa:bb:cc:dd:ee:02", "ACTIVE")
        c_dead = _FakeClient("BluetoothLE#BluetoothLE11:22:33:44:55:66-aa:bb:cc:dd:ee:03", "CLOSED")

        # 1. Extract remote MAC (ignores local PC adapter MAC)
        self.assertEqual(hidmod.get_subscribed_client_ble_addr(c_se2), "aa:bb:cc:dd:ee:01")

        # 2. Target SE 2 while XS Max is ALSO active & dead client exists -> ONLY SE 2 selected!
        sel, iso = hidmod.select_target_subscribed_clients([c_se2, c_xs, c_dead], "aa:bb:cc:dd:ee:01")
        self.assertTrue(iso)
        self.assertEqual(sel, [c_se2])

        # 3. Target XS Max when only SE 2 is active -> returns [] (ZERO ghost clicks on SE 2!)
        sel2, iso2 = hidmod.select_target_subscribed_clients([c_se2, c_dead], "aa:bb:cc:dd:ee:02")
        self.assertTrue(iso2)
        self.assertEqual(sel2, [])

        # 4. No target set -> returns ONLY ACTIVE clients (drops CLOSED zombie client)
        sel3, iso3 = hidmod.select_target_subscribed_clients([c_se2, c_dead], "")
        self.assertFalse(iso3)
        self.assertEqual(sel3, [c_se2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
