"""Offline unit tests for AirPlay arg builder, UxPlay log parser, visual freeze tracking, and watchdog."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
POC3_DIR = BASE_DIR / "IceScreenTouch" / "poc" / "poc3-integrated"

for _p in (str(APP_DIR), str(POC3_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backend  # noqa: E402
from config import AppConfig  # noqa: E402
from geometry import parse_uxplay_line  # noqa: E402
import mirror_touch as mt  # noqa: E402


def _make_base_health_kwargs(**overrides) -> dict:
    base = dict(
        mode="remote",
        now=1000.0,
        ux_up=True,
        has_win=True,
        ux_had_window=True,
        ux_window_lost_ts=None,
        ux_zombie_since=None,
        ux_last_restart_ts=500.0,
        ux_ever_connected=True,
        ux_has_active_rtsp=True,
        ux_last_feedback_ts=998.5,
        ux_last_video_ts=999.0,
        ux_connection_lost_ts=0.0,
        ux_connection_lost_reason="",
        ux_missed_feedback_sec=0,
        ux_last_error_ts=0.0,
        ux_last_error_line="",
        reset_sec=12,
        last_frame_digest="abc123",
        last_visual_change_ts=990.0,
        last_capture_ts=999.0,
        last_input_ts=0.0,
        same_frame_streak=0,
        post_input_unchanged_inputs=0,
        first_unchanged_input_ts=None,
    )
    base.update(overrides)
    return base


class TestAirPlayFix(unittest.TestCase):
    def test_geometry_parses_codec_fallback_line(self) -> None:
        line = "*** codec is h264: geometry is (w,h)=(810,1080) (source); (x,y)=(555,0); (w,h)=(810,1080)"
        self.assertEqual(parse_uxplay_line(line), {"video_size": (810.0, 1080.0)})

    def test_uxplay_command_uses_d_1_by_default(self) -> None:
        ux = mt.UxPlayProcess(Path("uxplay.exe"), "iPadMirror", "d3d11videosink", ["-reset", "12", "-nofreeze", "-p"], None)
        cmd = ux.build_command()
        self.assertIn("-d", cmd)
        idx = cmd.index("-d")
        self.assertEqual(cmd[idx + 1], "1")
        self.assertIn("-vsync", cmd)

    def test_uxplay_ingest_tracks_live_disconnect_and_ignores_lan_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "uxplay.log"
            ux = mt.UxPlayProcess(Path("uxplay.exe"), "iPadMirror", "d3d11videosink", [], log_path)
            ux._log = open(log_path, "w", encoding="utf-8")
            try:
                # BLE discovery probe before mirroring should NOT mark ever_connected
                ux._ingest_line("connection 0 type 1 socket 7648 RAOP ACTIVE CONNECTION", now=10.0)
                ux._ingest_line("removing connection type RAOP socket 7648", now=10.1)
                ux._ingest_line("Open connections: 0", now=10.1)
                self.assertFalse(ux.ever_connected)
                self.assertEqual(ux.connection_lost_ts, 0.0)

                # Real mirror connection starts
                ux._ingest_line("raop_rtp_mirror accepting client", now=20.0)
                ux._ingest_line(
                    "*** codec is h264: geometry is (w,h)=(810,1080) (source); (x,y)=(555,0); (w,h)=(810,1080)",
                    now=20.1,
                )
                ux._ingest_line("POST /feedback RTSP/1.0", now=22.0)
                self.assertTrue(ux.ever_connected)
                self.assertTrue(ux.has_active_rtsp)
                self.assertEqual(ux.video_size, (810.0, 1080.0))
                self.assertEqual(ux.last_feedback_ts, 22.0)

                # Other Apple device on LAN rejected -> must NOT clear active RTSP or set connection_lost
                ux._ingest_line("*** WARNING: rejecting new connection request from 192.168.3.62", now=25.0)
                ux._ingest_line("removing connection type Unknown socket 4540", now=25.0)
                ux._ingest_line("Destroying connection", now=25.0)
                ux._ingest_line("Open connections: 1", now=25.0)
                ux._ingest_line("Connection closed on socket 4540", now=25.0)
                self.assertTrue(ux.has_active_rtsp)
                self.assertEqual(ux.connection_lost_ts, 0.0)

                # Audio-only teardown (IG Reel pause) must NOT mark video disconnected
                ux._ingest_line("TEARDOWN request,  96=1, 110=0", now=26.0)
                self.assertTrue(ux.has_active_rtsp)
                self.assertEqual(ux.audio_teardown_count, 1)
                self.assertEqual(ux.connection_lost_ts, 0.0)

                # NTP timeout counted for diagnostics, not a fatal error
                ux._ingest_line("raop_ntp received timeout (request sent ...)", now=27.0)
                self.assertEqual(ux.ntp_timeout_count, 1)
                self.assertEqual(ux.last_error_ts, 0.0)

                # Missed feedback escalation + real disconnect (exact 21:56:48 trace)
                ux._ingest_line("*** ERROR:  11 seconds since last client feedback request", now=38.0)
                self.assertEqual(ux.missed_feedback_sec, 11)
                ux._ingest_line("***ERROR lost connection with client (network problem?)", now=39.0)
                ux._ingest_line("Open connections: 0", now=39.2)
                self.assertFalse(ux.has_active_rtsp)
                self.assertEqual(ux.connection_lost_ts, 39.0)
                self.assertEqual(ux.connection_lost_reason, "lost connection with client")
            finally:
                ux._log.close()
                ux._log = None

    def test_build_uxplay_args_d3d11_download_and_avdec_fallback(self) -> None:
        cfg = AppConfig(airplay_decoder="auto", low_latency_gpu=True, audio_off=True, fps=60, airplay_reset_sec=12)
        eng = backend.RemoteEngine(cfg)
        with mock.patch.object(backend, "get_lan_ipv4", return_value="192.0.2.10"):
            args, lan, dec = eng._build_uxplay_args()
            self.assertEqual(lan, "192.0.2.10")
            self.assertEqual(dec, "d3d11")
            self.assertIn("-vd", args)
            self.assertIn("d3d11h264dec compliance=flexible", args)
            self.assertIn("-vc", args)
            self.assertIn("d3d11convert ! d3d11download", args)
            self.assertIn("-as", args)
            self.assertIn("0", args)

            # 1st D3D11 fault stays on d3d11; 2nd within 30 min switches auto mode to avdec
            self.assertFalse(eng._record_d3d11_freeze(1000.0))
            self.assertTrue(eng._record_d3d11_freeze(1200.0))
            args2, _lan2, dec2 = eng._build_uxplay_args()
            self.assertEqual(dec2, "avdec")
            self.assertIn("-avdec", args2)
            self.assertNotIn("-vd", args2)

            # Explicit d3d11 override resets auto fallback flag
            args3, _lan3, dec3 = eng._build_uxplay_args(decoder_override="d3d11")
            self.assertEqual(dec3, "d3d11")
            self.assertFalse(eng._ux_auto_fallback_avdec)
            self.assertIn("-vd", args3)

    def test_watchdog_healthy_static_idle_never_false_triggers(self) -> None:
        # Static screen untouched for 2 hours, 0 inputs, live /feedback every 2s -> HEALTHY!
        h = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=9000.0,
                ux_last_feedback_ts=8998.5,
                ux_last_video_ts=8999.0,
                last_visual_change_ts=1800.0,
                last_capture_ts=8995.0,
                same_frame_streak=500,
                post_input_unchanged_inputs=0,
                first_unchanged_input_ts=None,
            )
        )
        self.assertTrue(h["stream_healthy"])
        self.assertEqual(h["stream_state"], "healthy")
        self.assertIsNone(h["restart_reason"])

    def test_watchdog_catches_lingering_frozen_window_after_disconnect(self) -> None:
        # Exact 21:56:48 bug: UxPlay logged lost connection & Open connections: 0,
        # yet d3d11videosink kept window open -> must trigger after 4s, not 105s!
        h_early = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1002.0,
                has_win=True,
                ux_has_active_rtsp=False,
                ux_connection_lost_ts=1000.0,
                ux_connection_lost_reason="lost connection with client",
            )
        )
        self.assertFalse(h_early["stream_healthy"])
        self.assertEqual(h_early["stream_state"], "stalled")
        self.assertIsNone(h_early["restart_reason"])

        h_fire = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1004.5,
                has_win=True,
                ux_has_active_rtsp=False,
                ux_connection_lost_ts=1000.0,
                ux_connection_lost_reason="lost connection with client",
            )
        )
        self.assertFalse(h_fire["stream_healthy"])
        self.assertEqual(h_fire["stream_state"], "disconnected")
        self.assertIsNotNone(h_fire["restart_reason"])
        self.assertTrue(h_fire["counts_as_freeze"])
        self.assertFalse(h_fire["counts_as_d3d11_fault"])

    def test_watchdog_catches_silent_visual_freeze_21_42_scenario(self) -> None:
        # Exact 21:42 Reel #03 bug: RTSP /feedback still alive, window open,
        # 3 taps over 80s with bit-identical frames -> triggers freeze & counts as D3D11 fault!
        h = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1100.0,
                has_win=True,
                ux_last_feedback_ts=1098.5,
                last_frame_digest="frozen_digest",
                last_visual_change_ts=1020.0,  # 80s unchanged
                first_unchanged_input_ts=1025.0,  # 75s since 1st unchanged tap
                last_input_ts=1095.0,
                last_capture_ts=1099.0,  # captured AFTER latest input
                same_frame_streak=4,
                post_input_unchanged_inputs=3,
            )
        )
        self.assertFalse(h["stream_healthy"])
        self.assertEqual(h["stream_state"], "frozen")
        self.assertIsNotNone(h["restart_reason"])
        self.assertTrue(h["counts_as_freeze"])
        self.assertTrue(h["counts_as_d3d11_fault"])

    def test_watchdog_catches_gstreamer_error_even_with_open_window(self) -> None:
        h = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1005.0,
                has_win=True,
                ux_last_error_ts=1002.0,
                ux_last_error_line="GStreamer error: not-negotiated on d3d11h264dec0",
            )
        )
        self.assertFalse(h["stream_healthy"])
        self.assertEqual(h["stream_state"], "error")
        self.assertIsNotNone(h["restart_reason"])
        self.assertTrue(h["counts_as_d3d11_fault"])

    def test_visual_frame_tracking_resets_when_pixels_change(self) -> None:
        cfg = AppConfig()
        eng = backend.RemoteEngine(cfg)
        img1 = Image.new("RGB", (200, 300), (20, 20, 20))
        img2 = Image.new("RGB", (200, 300), (20, 20, 20))
        img3 = Image.new("RGB", (200, 300), (20, 20, 20))
        ImageDraw.Draw(img3).rectangle([40, 40, 160, 160], fill=(240, 240, 240))

        r1 = eng._record_visual_frame(img1, now=100.0)
        self.assertEqual(r1["same_frame_streak"], 0)
        eng._record_input_activity(now=105.0)
        r2 = eng._record_visual_frame(img2, now=110.0)
        self.assertEqual(r2["same_frame_streak"], 1)
        self.assertEqual(r2["post_input_unchanged_gestures"], 1)

        # New frame arrives -> streak & unchanged inputs reset to 0
        r3 = eng._record_visual_frame(img3, now=112.0)
        self.assertEqual(r3["same_frame_streak"], 0)
        self.assertEqual(r3["post_input_unchanged_gestures"], 0)

    def test_watchdog_feedback_heartbeat_timeout_and_cooldown(self) -> None:
        # Feedback silent for 20s (>= reset_sec + 6 = 18s) with open window -> frozen & restarts
        h_dead = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1025.0,
                ux_last_feedback_ts=1005.0,
                ux_last_restart_ts=500.0,
            )
        )
        self.assertFalse(h_dead["stream_healthy"])
        self.assertEqual(h_dead["stream_state"], "frozen")
        self.assertIsNotNone(h_dead["restart_reason"])
        self.assertTrue(h_dead["counts_as_freeze"])

        # Same condition during 10s restart cooldown -> reports frozen, suppresses rapid restart loop
        h_cool = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1025.0,
                ux_last_feedback_ts=1005.0,
                ux_last_restart_ts=1020.0,
            )
        )
        self.assertEqual(h_cool["stream_state"], "frozen")
        self.assertIsNone(h_cool["restart_reason"])

        # If no /feedback was ever logged yet (ux_last_feedback_ts=0), never false-trigger
        h_nofb = backend.evaluate_airplay_health(
            **_make_base_health_kwargs(
                now=1025.0,
                ux_last_feedback_ts=0.0,
                ux_missed_feedback_sec=0,
            )
        )
        self.assertTrue(h_nofb["stream_healthy"])
        self.assertIsNone(h_nofb["restart_reason"])

    def test_uxplay_log_rotation_caps_file_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "uxplay.log"
            ux = mt.UxPlayProcess(Path("uxplay.exe"), "iPadMirror", "d3d11videosink", [], log_path)
            ux._log = open(log_path, "w", encoding="utf-8")
            try:
                ux._write_log("first line", force_flush=True)
                ux._log_bytes = mt._LOG_MAX_BYTES + 1
                ux._write_log("after rotation", force_flush=True)
                backup = log_path.with_suffix(".log.1")
                self.assertTrue(backup.exists())
                self.assertIn("first line", backup.read_text(encoding="utf-8"))
                self.assertIn("after rotation", log_path.read_text(encoding="utf-8"))
            finally:
                if ux._log:
                    ux._log.close()
                    ux._log = None

    def test_uxplay_ready_ts_and_client_probe_radar_ignore_gstreamer_noise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "uxplay.log"
            ux = mt.UxPlayProcess(Path("uxplay.exe"), "iPadMirror", "d3d11videosink", [], log_path)
            ux._log = open(log_path, "w", encoding="utf-8")
            try:
                ux._ingest_line("GStreamer h264 bus message pipeline0 state-changed NULL READY", now=1.0)
                self.assertEqual(ux.ready_ts, 0.0)
                self.assertEqual(ux.last_client_ts, 0.0)

                ux._ingest_line('register_dnssd: advertised AirPlay service with "Features" code = 0x527FFEE6', now=2.0)
                self.assertEqual(ux.ready_ts, 2.0)
                self.assertEqual(ux.last_client_ts, 0.0)

                ux._ingest_line("Accepted IPv4 client on socket 1404, port 7000", now=5.5)
                ux._ingest_line("response to Bluetooth LE beacon advertisement received)", now=5.6)
                self.assertEqual(ux.last_client_ts, 5.6)
            finally:
                ux._log.close()
                ux._log = None

    def test_ipad_auto_mirror_unlocks_lockscreen_serializes_and_heals_rtsp_zombie(self) -> None:
        import asyncio

        async def _run() -> None:
            cfg = AppConfig(device_profile="ipad", input_mode="touch", airplay_name="iPadMirror")
            eng = backend.RemoteEngine(cfg)
            eng._status.mode = "remote"
            eng._hid = mock.MagicMock()
            eng._hid.subscribed.side_effect = lambda rid: 1
            eng._hid.report_chars = {1: 1, 2: 1, 3: 1, 4: 1, 5: 1}
            eng._hid.keyboard_press = mock.AsyncMock(return_value=True)

            ux = mock.MagicMock()
            ux.alive.return_value = True
            ux.ready_ts = 1.0
            ux.started_ts = 0.5
            ux.last_client_ts = 0.0
            ux.has_active_rtsp = False
            window_open = {"val": False}
            ux.find_window.side_effect = lambda: 12345 if window_open["val"] else None
            eng._ux = ux

            actions: list[tuple] = []
            restarts: list[str] = []

            async def fake_wake():
                actions.append(("wake",))
                return True, "ok"

            async def fake_swipe(u1, v1, u2, v2, ms=240):
                actions.append(("swipe", round(u1, 2), round(v1, 2), round(u2, 2), round(v2, 2)))
                return True, "ok"

            async def fake_tap(u, v, hold_ms=90, count=1):
                actions.append(("tap", round(u, 2), round(v, 2)))
                if (round(u, 2), round(v, 2)) == (0.74, 0.24):
                    ux.last_client_ts += 10.0
                elif (round(u, 2), round(v, 2)) == (0.73, 0.20):
                    if not restarts:
                        # 1st attempt simulates Lock Screen RTSP zombie (active RTSP, no window)
                        ux.has_active_rtsp = True
                    else:
                        # 2nd attempt after self-heal restart opens window cleanly
                        window_open["val"] = True
                return True, "ok"

            async def fake_restart(reason="", **_kw):
                restarts.append(reason)
                ux.has_active_rtsp = False
                ux.ready_ts = 2.0
                return True, "restarted"

            eng._wake_screen_async = fake_wake  # type: ignore[method-assign]
            eng._ai_swipe_async = fake_swipe  # type: ignore[method-assign]
            eng._ai_tap_async = fake_tap  # type: ignore[method-assign]
            eng._restart_airplay_async = fake_restart  # type: ignore[method-assign]
            eng._ensure_ble_beacon_healthy = lambda: True  # type: ignore[method-assign]
            ocr_calls = {"n": 0}

            def fake_ocr(fresh=True):
                ocr_calls["n"] += 1
                if ocr_calls["n"] == 1:
                    return {"ok": True, "lines": [{"text": "Press home to open"}]}
                return {"ok": True, "lines": [{"text": "Home", "cx": 0.50, "cy": 0.70, "x1": 0.45, "y1": 0.68, "x2": 0.55, "y2": 0.72}]}

            eng.ai_ocr_sync = fake_ocr  # type: ignore[method-assign]
            eng.capture_ipad_screenshot = lambda: (Image.new("RGB", (300, 400), (0, 0, 0)), {})  # type: ignore[method-assign]

            async def fast_sleep(_s):
                await real_sleep(0)

            real_sleep = asyncio.sleep
            with mock.patch("backend.asyncio.sleep", new=fast_sleep):
                r1, r2 = await asyncio.gather(
                    eng._auto_mirror_async(wait_for_bt=False),
                    eng._auto_mirror_async(wait_for_bt=False),
                )

            self.assertEqual(r1, (True, "Auto-mirror connected"))
            self.assertEqual(r2, (True, "Already mirroring"))
            # Verified RTSP zombie self-heal triggered exactly 1 restart and recovered
            self.assertEqual(len(restarts), 1)
            self.assertIn("RTSP zombie", restarts[0])
            # Verified Post-Connect Lock Screen Guard tapped AssistiveTouch dot -> Home!
            self.assertIn(("tap", 0.96, 0.6), actions)
            self.assertTrue(any(a[0] == "tap" and a[1] == 0.5 and 0.66 <= a[2] <= 0.69 for a in actions))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
