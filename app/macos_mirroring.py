"""Native macOS iPhone Mirroring (com.apple.ScreenContinuity) driver & humanized input engine.

Zero-cost, jailbreak-free, Xcode-free iPhone control on macOS 15+ (Sequoia / Tahoe):
  - Locates Apple's official 'iPhone Mirroring' window dynamically via Quartz CGWindowList.
  - Captures crisp content-only screenshots (stripping macOS titlebar/shadow).
  - Humanized pointer physics (subtle Gaussian micro-jitter, cubic Bezier glide curves,
    natural press duration & settle pauses) to avoid robotic teleport clicks.
  - Native macOS keyboard shortcuts (Cmd+1 Home, Cmd+2 App Switcher, Cmd+3 Spotlight)
    and full UTF-8 / Emoji paste via pbcopy + Cmd+V.
  - One-click macOS Accessibility & Screen Recording permission diagnostics/deep-links.
"""

from __future__ import annotations

import math
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image

MIRRORING_BUNDLE_ID = "com.apple.ScreenContinuity"
MIRRORING_APP_NAME = "iPhone Mirroring"
DEFAULT_TITLEBAR_PT = 28.0


# ---------------------------------------------------------------------------
# Pure, cross-platform testable geometry & humanization primitives
# ---------------------------------------------------------------------------


def compute_mirroring_content_rect(
    win_bounds: dict[str, float],
    *,
    titlebar_pt: float = DEFAULT_TITLEBAR_PT,
    bezel_pad_pt: float = 0.0,
) -> dict[str, float]:
    """Convert full macOS window bounds {x, y, w, h} into inner iPhone screen content bounds."""
    wx = float(win_bounds.get("x", 0.0))
    wy = float(win_bounds.get("y", 0.0))
    ww = max(1.0, float(win_bounds.get("w", 0.0)))
    wh = max(1.0, float(win_bounds.get("h", 0.0)))
    tb = max(0.0, min(titlebar_pt, wh * 0.15))
    pad = max(0.0, min(bezel_pad_pt, ww * 0.08))
    cx = wx + pad
    cy = wy + tb + pad
    cw = max(1.0, ww - 2.0 * pad)
    ch = max(1.0, wh - tb - 2.0 * pad)
    return {"x": cx, "y": cy, "w": cw, "h": ch}


def map_normalized_to_screen(
    u: float,
    v: float,
    content_rect: dict[str, float],
    *,
    humanize: bool = True,
    jitter_pt: float = 2.2,
    rng: random.Random | None = None,
) -> tuple[float, float]:
    """Map normalized (u, v) in [0..1] to global macOS screen points with optional human micro-jitter."""
    cu = max(0.0, min(1.0, float(u)))
    cv = max(0.0, min(1.0, float(v)))
    x = content_rect["x"] + cu * content_rect["w"]
    y = content_rect["y"] + cv * content_rect["h"]
    if humanize and jitter_pt > 0.0:
        r = rng or random
        dx = max(-jitter_pt * 1.6, min(jitter_pt * 1.6, r.gauss(0.0, jitter_pt * 0.65)))
        dy = max(-jitter_pt * 1.6, min(jitter_pt * 1.6, r.gauss(0.0, jitter_pt * 0.65)))
        x = max(content_rect["x"] + 2.0, min(content_rect["x"] + content_rect["w"] - 2.0, x + dx))
        y = max(content_rect["y"] + 2.0, min(content_rect["y"] + content_rect["h"] - 2.0, y + dy))
    return (round(x, 2), round(y, 2))


def generate_bezier_path(
    start_xy: tuple[float, float],
    end_xy: tuple[float, float],
    *,
    duration_ms: int = 160,
    steps: int | None = None,
    humanize: bool = True,
    rng: random.Random | None = None,
) -> list[tuple[float, float, float]]:
    """Generate an organic curved pointer trajectory [(x, y, sleep_sec), ...] with ease-in-out timing."""
    x0, y0 = float(start_xy[0]), float(start_xy[1])
    x3, y3 = float(end_xy[0]), float(end_xy[1])
    dist = math.hypot(x3 - x0, y3 - y0)
    if steps is None:
        steps = max(4, min(28, int(round(max(duration_ms / 14.0, dist / 24.0)))))
    if steps <= 1:
        return [(x3, y3, max(0.005, duration_ms / 1000.0))]

    r = rng or random
    # Control points bow gently perpendicular to line of travel (mimics wrist/finger arc)
    dx, dy = x3 - x0, y3 - y0
    nx, ny = (-dy, dx) if dist > 1e-3 else (0.0, 0.0)
    if dist > 1e-3:
        nx /= dist
        ny /= dist
    arc = min(22.0, dist * 0.12) * (r.uniform(-1.0, 1.0) if humanize else 0.0)
    c1x = x0 + dx * 0.30 + nx * arc
    c1y = y0 + dy * 0.30 + ny * arc
    c2x = x0 + dx * 0.72 + nx * (arc * 0.55)
    c2y = y0 + dy * 0.72 + ny * (arc * 0.55)

    total_s = max(0.03, float(duration_ms) / 1000.0)
    weights: list[float] = []
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        u = i / float(steps)
        # Smoothstep ease-in-out: accelerates smoothly then decelerates into target
        t = u * u * (3.0 - 2.0 * u)
        omt = 1.0 - t
        px = (omt**3) * x0 + 3 * (omt**2) * t * c1x + 3 * omt * (t**2) * c2x + (t**3) * x3
        py = (omt**3) * y0 + 3 * (omt**2) * t * c1y + 3 * omt * (t**2) * c2y + (t**3) * y3
        if humanize and i < steps:
            px += r.uniform(-0.8, 0.8)
            py += r.uniform(-0.8, 0.8)
        pts.append((round(px, 2), round(py, 2)))
        w = 1.0 + (0.35 * abs(u - 0.5)) + (r.uniform(-0.12, 0.12) if humanize else 0.0)
        weights.append(max(0.2, w))

    w_sum = sum(weights) or 1.0
    return [(px, py, round(total_s * (w / w_sum), 4)) for (px, py), w in zip(pts, weights)]


# ---------------------------------------------------------------------------
# macOS Permission & Live Window Driver
# ---------------------------------------------------------------------------


def check_macos_permissions() -> dict[str, Any]:
    """Check Accessibility & Screen Recording permissions on macOS without prompting unexpectedly."""
    if sys.platform != "darwin":
        return {
            "platform": sys.platform,
            "accessibility": False,
            "screen_recording": False,
            "ready": False,
            "hint": "macOS-only check",
        }
    acc_ok = False
    scr_ok = False
    try:
        from ApplicationServices import AXIsProcessTrusted  # type: ignore

        acc_ok = bool(AXIsProcessTrusted())
    except Exception:
        try:
            import ctypes

            lib = ctypes.cdll.LoadLibrary(
                "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
            )
            lib.AXIsProcessTrusted.restype = ctypes.c_bool
            acc_ok = bool(lib.AXIsProcessTrusted())
        except Exception:
            acc_ok = False

    try:
        import Quartz  # type: ignore

        if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
            scr_ok = bool(Quartz.CGPreflightScreenCaptureAccess())
        else:
            scr_ok = True
    except Exception:
        scr_ok = False

    missing = []
    if not acc_ok:
        missing.append("Accessibility (Trợ năng)")
    if not scr_ok:
        missing.append("Screen Recording (Ghi màn hình)")
    return {
        "platform": "darwin",
        "accessibility": acc_ok,
        "screen_recording": scr_ok,
        "ready": bool(acc_ok and scr_ok),
        "missing": missing,
        "hint": (
            "Đủ quyền macOS."
            if (acc_ok and scr_ok)
            else f"Cần bật quyền macOS: {', '.join(missing)} trong System Settings -> Privacy & Security."
        ),
    }


def request_macos_permission(kind: str = "accessibility") -> bool:
    """Prompt macOS to register this app in Accessibility or Screen Recording Privacy list."""
    if sys.platform != "darwin":
        return False
    k = (kind or "accessibility").strip().lower()
    if k in ("screen", "screen_recording"):
        try:
            import Quartz  # type: ignore

            if hasattr(Quartz, "CGRequestScreenCaptureAccess"):
                return bool(Quartz.CGRequestScreenCaptureAccess())
        except Exception:
            return False
        return False
    try:
        import ApplicationServices  # type: ignore

        opts = {ApplicationServices.kAXTrustedCheckOptionPrompt: True}
        ok_ax = bool(ApplicationServices.AXIsProcessTrustedWithOptions(opts))
        try:
            import Quartz  # type: ignore

            if hasattr(Quartz, "CGRequestPostEventAccess"):
                Quartz.CGRequestPostEventAccess()
        except Exception:
            pass
        return ok_ax
    except Exception:
        return False


def open_macos_permission_pane(kind: str = "accessibility") -> bool:
    """Register app in macOS TCC list and open the exact System Settings privacy pane in 1 click."""
    if sys.platform != "darwin":
        return False
    request_macos_permission(kind)
    url = (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
        if kind in ("screen", "screen_recording")
        else "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    )
    try:
        subprocess.Popen(["open", url])
        return True
    except Exception:
        return False


class MacMirroringDriver:
    """Live controller targeting Apple's native iPhone Mirroring window on macOS 15+."""

    def __init__(self, *, humanize: bool = True) -> None:
        self.humanize = bool(humanize)
        self._last_cursor: tuple[float, float] | None = None
        self._last_window: dict[str, Any] | None = None
        self._last_window_ts: float = 0.0
        self._last_capture_method: str = ""
        self._quartz_mem_ok: bool | None = None

    def launch_app(self) -> tuple[bool, str]:
        if sys.platform != "darwin":
            return False, "iPhone Mirroring only runs on macOS 15+."
        try:
            subprocess.Popen(["open", "-a", MIRRORING_APP_NAME])
            return True, "Launched iPhone Mirroring"
        except Exception as exc:
            return False, f"Cannot launch iPhone Mirroring: {exc}"

    def find_window(self, *, use_cache: bool = True, cache_ttl: float = 1.5) -> dict[str, Any] | None:
        """Locate active com.apple.ScreenContinuity window dynamically (with short 1.5s TTL cache)."""
        if sys.platform != "darwin":
            return None
        now = time.monotonic()
        if use_cache and self._last_window is not None and (now - self._last_window_ts) < cache_ttl:
            return self._last_window
        try:
            import Cocoa  # type: ignore
            import Quartz  # type: ignore
        except Exception:
            return None

        apps = Cocoa.NSRunningApplication.runningApplicationsWithBundleIdentifier_(MIRRORING_BUNDLE_ID)
        if not apps:
            return None
        pid = int(apps[0].processIdentifier())
        opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
        wlist = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or []

        best: dict[str, Any] | None = None
        best_area = 0.0
        for item in wlist:
            if int(item.get("kCGWindowOwnerPID", -1)) != pid:
                continue
            b = item.get("kCGWindowBounds") or {}
            w = float(b.get("Width", 0.0))
            h = float(b.get("Height", 0.0))
            if w < 180.0 or h < 320.0:
                continue
            area = w * h
            if area > best_area:
                best_area = area
                raw_bounds = {
                    "x": float(b.get("X", 0.0)),
                    "y": float(b.get("Y", 0.0)),
                    "w": w,
                    "h": h,
                }
                content = compute_mirroring_content_rect(raw_bounds)
                aspect = w / max(1.0, h)
                best = {
                    "window_id": int(item.get("kCGWindowNumber", 0)),
                    "pid": pid,
                    "title": str(item.get("kCGWindowName") or MIRRORING_APP_NAME),
                    "bounds": raw_bounds,
                    "content": content,
                    "setup_dialog": bool(aspect > 0.72),
                }
        self._last_window = best
        self._last_window_ts = time.monotonic()
        return best

    def _activate_window(self, pid: int) -> None:
        try:
            import Cocoa  # type: ignore

            ws = Cocoa.NSWorkspace.sharedWorkspace()
            front = ws.frontmostApplication() if ws is not None else None
            if front is not None and int(front.processIdentifier()) == int(pid):
                return
            app = Cocoa.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app is not None:
                app.activateWithOptions_(Cocoa.NSApplicationActivateIgnoringOtherApps)
                time.sleep(0.05)
        except Exception:
            pass

    def _crop_titlebar(self, im: Image.Image, bounds: dict[str, float], content: dict[str, float]) -> Image.Image:
        scale_y = im.height / max(1.0, bounds["h"])
        crop_top = int(round((content["y"] - bounds["y"]) * scale_y))
        if 0 < crop_top < im.height - 60:
            return im.crop((0, crop_top, im.width, im.height))
        return im

    @staticmethod
    def _is_mostly_blank(im: Image.Image) -> bool:
        try:
            small = im.resize((24, 24)).convert("RGB")
            ext = small.getextrema()
            return all((hi - lo) <= 3 for lo, hi in ext)
        except Exception:
            return False

    def _capture_quartz_in_memory(self, wid: int, bounds: dict[str, float], content: dict[str, float]) -> Image.Image | None:
        """Ultra-fast (~15-30ms) in-memory Quartz window capture (zero subprocess, zero disk I/O)."""
        if self._quartz_mem_ok is False:
            return None
        try:
            import Quartz  # type: ignore

            cgimg = Quartz.CGWindowListCreateImage(
                Quartz.CGRectNull,
                Quartz.kCGWindowListOptionIncludingWindow,
                int(wid),
                Quartz.kCGWindowImageBoundsIgnoreFraming | Quartz.kCGWindowImageNominalResolution,
            )
            if cgimg is None:
                self._quartz_mem_ok = False
                return None
            w = int(Quartz.CGImageGetWidth(cgimg))
            h = int(Quartz.CGImageGetHeight(cgimg))
            if w < 100 or h < 180:
                return None
            bpr = int(Quartz.CGImageGetBytesPerRow(cgimg))
            prov = Quartz.CGImageGetDataProvider(cgimg)
            data = Quartz.CGDataProviderCopyData(prov)
            if not data:
                return None
            raw = bytes(data)
            im = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", bpr, 1).convert("RGB")
            im = self._crop_titlebar(im, bounds, content)
            if self._is_mostly_blank(im):
                return None
            self._quartz_mem_ok = True
            return im
        except Exception:
            self._quartz_mem_ok = False
            return None

    def capture_image(self) -> tuple[Image.Image | None, dict[str, Any]]:
        """Capture clean iPhone content frame (in-memory Quartz fast path -> fast screencapture JPG fallback)."""
        win = self.find_window(use_cache=True)
        if not win:
            return None, {"ok": False, "error": "iPhone Mirroring window not open or not visible"}
        wid = int(win["window_id"])
        bounds = win["bounds"]
        content = win["content"]

        # Method 1: Ultra-fast in-memory Quartz capture (~15-30ms)
        mem_im = self._capture_quartz_in_memory(wid, bounds, content)
        if mem_im is not None:
            self._last_capture_method = "quartz_mem"
            return mem_im, {
                "ok": True,
                "window_id": wid,
                "capture_method": "quartz_mem",
                "width": mem_im.width,
                "height": mem_im.height,
                "video_size": f"{mem_im.width}x{mem_im.height}",
            }

        # Method 2: Native screencapture -t jpg (compatible with macOS 15+ ScreenCaptureKit, ~2-3x faster than PNG)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix="ar_mirror_", suffix=".jpg", delete=False) as tf:
                tmp_path = Path(tf.name)
            proc = subprocess.run(
                ["screencapture", "-l", str(wid), "-x", "-o", "-t", "jpg", str(tmp_path)],
                capture_output=True,
                timeout=4.0,
            )
            if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 200:
                with Image.open(tmp_path) as raw_im:
                    im = raw_im.convert("RGB")
                im = self._crop_titlebar(im, bounds, content)
                self._last_capture_method = "screencapture_jpg"
                return im, {
                    "ok": True,
                    "window_id": wid,
                    "capture_method": "screencapture_jpg",
                    "width": im.width,
                    "height": im.height,
                    "video_size": f"{im.width}x{im.height}",
                }
        except Exception as exc:
            return None, {"ok": False, "error": f"Screen capture error: {exc}"}
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        # Window may have changed ID; invalidate cache once
        self._last_window = None
        return None, {"ok": False, "error": "Screen Recording permission required or Mirroring window minimized"}

    def _post_mouse(self, event_type: int, x: float, y: float, button: int = 0) -> None:
        import Quartz  # type: ignore

        ev = Quartz.CGEventCreateMouseEvent(None, event_type, (float(x), float(y)), button)
        if ev is not None:
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def _glide_to(self, target_xy: tuple[float, float], *, duration_ms: int = 120) -> None:
        import Quartz  # type: ignore

        start = self._last_cursor
        if start is None:
            try:
                loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                start = (float(loc.x), float(loc.y))
            except Exception:
                start = (target_xy[0] - 25.0, target_xy[1] - 18.0)

        if self.humanize:
            path = generate_bezier_path(start, target_xy, duration_ms=duration_ms, humanize=True)
            for px, py, delay in path:
                self._post_mouse(Quartz.kCGEventMouseMoved, px, py)
                time.sleep(delay)
        else:
            self._post_mouse(Quartz.kCGEventMouseMoved, target_xy[0], target_xy[1])
            time.sleep(0.015)
        self._last_cursor = target_xy

    def tap(self, u: float, v: float, *, hold_ms: int = 85, count: int = 1) -> tuple[bool, str]:
        win = self.find_window()
        if not win:
            return False, "iPhone Mirroring window not found"
        self._activate_window(win["pid"])
        import Quartz  # type: ignore

        tx, ty = map_normalized_to_screen(u, v, win["content"], humanize=self.humanize)
        self._glide_to((tx, ty), duration_ms=random.randint(90, 165) if self.humanize else 30)

        for idx in range(max(1, int(count))):
            actual_hold = hold_ms + (random.randint(-14, 24) if self.humanize else 0)
            actual_hold = max(35, actual_hold)
            self._post_mouse(Quartz.kCGEventLeftMouseDown, tx, ty, Quartz.kCGMouseButtonLeft)
            time.sleep(actual_hold / 1000.0)
            self._post_mouse(Quartz.kCGEventLeftMouseUp, tx, ty, Quartz.kCGMouseButtonLeft)
            if idx + 1 < count:
                time.sleep(random.uniform(0.075, 0.13) if self.humanize else 0.08)
        return True, f"Mirroring tapped ({u:.3f}, {v:.3f}) -> ({tx:.1f}, {ty:.1f})"

    def swipe(
        self,
        u1: float,
        v1: float,
        u2: float,
        v2: float,
        *,
        duration_ms: int = 320,
    ) -> tuple[bool, str]:
        """Translate normalized finger swipe (u1,v1)->(u2,v2) into Apple iPhone Mirroring scroll-wheel events.

        On macOS 15+ Sequoia, iPhone Mirroring ignores left-mouse-drag for feed scrolling and instead
        expects smooth multi-step CGEventCreateScrollWheelEvent (pixel units, 2-axis vertical + horizontal).
        Finger swipe UP (v2 < v1) scrolls feed DOWN (negative wheel dy); swipe LEFT (u2 < u1) scrolls RIGHT (negative dx).
        """
        win = self.find_window()
        if not win:
            return False, "iPhone Mirroring window not found"
        self._activate_window(win["pid"])
        import Quartz  # type: ignore

        c = win["content"]
        mid_u = (float(u1) + float(u2)) * 0.5
        mid_v = (float(v1) + float(v2)) * 0.5
        anchor = map_normalized_to_screen(mid_u, mid_v, c, humanize=self.humanize)
        self._glide_to(anchor, duration_ms=random.randint(70, 120) if self.humanize else 25)

        total_dx = (float(u2) - float(u1)) * float(c["w"])
        total_dy = (float(v2) - float(v1)) * float(c["h"])
        steps = max(6, min(24, int(round(max(120, int(duration_ms)) / 24.0))))
        step_sleep = max(0.012, (max(120, int(duration_ms)) / 1000.0) / steps)

        # Bell-shaped ease-in-out weights so scroll accelerates & coasts naturally like a real thumb
        raw_w = [math.sin(math.pi * (i + 0.5) / steps) for i in range(steps)]
        w_sum = sum(raw_w) or 1.0
        for w in raw_w:
            frac = w / w_sum
            sdy = int(round(total_dy * frac * 1.35))
            sdx = int(round(total_dx * frac * 1.35))
            if sdy == 0 and abs(total_dy) > 12:
                sdy = -1 if total_dy < 0 else 1
            if sdx == 0 and abs(total_dx) > 12:
                sdx = -1 if total_dx < 0 else 1
            ev = Quartz.CGEventCreateScrollWheelEvent(
                None,
                Quartz.kCGScrollEventUnitPixel,
                2,
                sdy,
                sdx,
            )
            if ev is not None:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            jitter = random.uniform(0.85, 1.15) if self.humanize else 1.0
            time.sleep(step_sleep * jitter)
        return True, f"Mirroring swiped ({u1:.2f},{v1:.2f}) -> ({u2:.2f},{v2:.2f}) via scroll-wheel ({steps} steps)"

    def scroll(self, delta: int, *, u: float = 0.5, v: float = 0.5, steps: int = 4) -> tuple[bool, str]:
        win = self.find_window()
        if not win:
            return False, "iPhone Mirroring window not found"
        self._activate_window(win["pid"])
        import Quartz  # type: ignore

        tx, ty = map_normalized_to_screen(u, v, win["content"], humanize=self.humanize)
        self._glide_to((tx, ty), duration_ms=80)
        n = max(1, int(steps))
        for _ in range(n):
            ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, int(delta))
            if ev is not None:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(random.uniform(0.045, 0.085) if self.humanize else 0.04)
        return True, f"Mirroring scrolled delta={delta} x{n}"

    def _send_key(self, keycode: int, *, flags: int = 0, hold_ms: int = 40) -> tuple[bool, str]:
        win = self.find_window()
        if not win:
            return False, "iPhone Mirroring window not found"
        self._activate_window(win["pid"])
        import Quartz  # type: ignore

        ev_down = Quartz.CGEventCreateKeyboardEvent(None, int(keycode), True)
        ev_up = Quartz.CGEventCreateKeyboardEvent(None, int(keycode), False)
        if flags:
            Quartz.CGEventSetFlags(ev_down, int(flags))
            Quartz.CGEventSetFlags(ev_up, int(flags))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
        time.sleep(max(0.015, float(hold_ms) / 1000.0))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
        return True, f"Sent keycode({keycode}, flags={flags})"

    def _send_cmd_key(self, keycode: int, *, hold_ms: int = 40) -> tuple[bool, str]:
        """Send real physical Command(55) down -> key -> Command(55) up (required by iPhone Mirroring)."""
        win = self.find_window(use_cache=True)
        if not win:
            return False, "iPhone Mirroring window not found"
        self._activate_window(win["pid"])
        import Quartz  # type: ignore

        cmd_mask = int(Quartz.kCGEventFlagMaskCommand)
        cmd_dn = Quartz.CGEventCreateKeyboardEvent(None, 55, True)
        Quartz.CGEventSetFlags(cmd_dn, cmd_mask)
        k_dn = Quartz.CGEventCreateKeyboardEvent(None, int(keycode), True)
        Quartz.CGEventSetFlags(k_dn, cmd_mask)
        k_up = Quartz.CGEventCreateKeyboardEvent(None, int(keycode), False)
        Quartz.CGEventSetFlags(k_up, cmd_mask)
        cmd_up = Quartz.CGEventCreateKeyboardEvent(None, 55, False)
        Quartz.CGEventSetFlags(cmd_up, 0)

        Quartz.CGEventPost(Quartz.kCGHIDEventTap, cmd_dn)
        time.sleep(0.03)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, k_dn)
        time.sleep(max(0.015, float(hold_ms) / 1000.0))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, k_up)
        time.sleep(0.03)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, cmd_up)
        return True, f"Sent Cmd+keycode({keycode})"

    def home(self) -> tuple[bool, str]:
        # macOS iPhone Mirroring shortcut: Cmd+1 = Home Screen
        return self._send_cmd_key(18)  # kVK_ANSI_1 = 18

    def app_switcher(self) -> tuple[bool, str]:
        return self._send_cmd_key(19)  # kVK_ANSI_2 = 19

    def spotlight(self) -> tuple[bool, str]:
        return self._send_cmd_key(20)  # kVK_ANSI_3 = 20

    _ANSI_KEYMAP: dict[str, tuple[int, bool]] = {
        "a": (0, False), "s": (1, False), "d": (2, False), "f": (3, False), "h": (4, False),
        "g": (5, False), "z": (6, False), "x": (7, False), "c": (8, False), "v": (9, False),
        "b": (11, False), "q": (12, False), "w": (13, False), "e": (14, False), "r": (15, False),
        "y": (16, False), "t": (17, False), "1": (18, False), "2": (19, False), "3": (20, False),
        "4": (21, False), "6": (22, False), "5": (23, False), "=": (24, False), "9": (25, False),
        "7": (26, False), "-": (27, False), "8": (28, False), "0": (29, False), "]": (30, False),
        "o": (31, False), "u": (32, False), "[": (33, False), "i": (34, False), "p": (35, False),
        "l": (37, False), "j": (38, False), "'": (39, False), "k": (40, False), ";": (41, False),
        "\\": (42, False), ",": (43, False), "/": (44, False), "n": (45, False), "m": (46, False),
        ".": (47, False), " ": (49, False), "`": (50, False),
        "!": (18, True), "@": (19, True), "#": (20, True), "$": (21, True), "%": (23, True),
        "^": (22, True), "&": (26, True), "*": (28, True), "(": (25, True), ")": (29, True),
        "_": (27, True), "+": (24, True), "{": (33, True), "}": (30, True), "|": (42, True),
        ":": (41, True), '"': (39, True), "<": (43, True), ">": (47, True), "?": (44, True),
        "~": (50, True),
    }

    def type_text(self, text: str, *, delay_ms: int = 28, press_enter: bool = False) -> tuple[bool, str]:
        """Send real macOS hardware virtual keycodes (works 100% in iPhone Mirroring Spotlight & text fields)."""
        win = self.find_window(use_cache=True)
        if not win:
            return False, "iPhone Mirroring window not found"
        self._activate_window(win["pid"])
        import Quartz  # type: ignore

        shift_mask = int(Quartz.kCGEventFlagMaskShift)
        txt = str(text or "")
        per_char = max(0.010, float(delay_ms) / 1000.0)
        for ch in txt:
            if ch == "\n":
                self._send_key(36, flags=0, hold_ms=28)
            else:
                low = ch.lower()
                mapped = self._ANSI_KEYMAP.get(ch)
                if mapped is None and low in self._ANSI_KEYMAP:
                    mapped = (self._ANSI_KEYMAP[low][0], ch.isupper())
                if mapped is not None:
                    kc, need_shift = mapped
                    if need_shift:
                        sh_dn = Quartz.CGEventCreateKeyboardEvent(None, 56, True)
                        Quartz.CGEventSetFlags(sh_dn, shift_mask)
                        k_dn = Quartz.CGEventCreateKeyboardEvent(None, kc, True)
                        Quartz.CGEventSetFlags(k_dn, shift_mask)
                        k_up = Quartz.CGEventCreateKeyboardEvent(None, kc, False)
                        Quartz.CGEventSetFlags(k_up, shift_mask)
                        sh_up = Quartz.CGEventCreateKeyboardEvent(None, 56, False)
                        Quartz.CGEventSetFlags(sh_up, 0)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, sh_dn)
                        time.sleep(0.012)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, k_dn)
                        time.sleep(0.016)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, k_up)
                        time.sleep(0.012)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, sh_up)
                        time.sleep(0.025)
                    else:
                        k_dn = Quartz.CGEventCreateKeyboardEvent(None, kc, True)
                        k_up = Quartz.CGEventCreateKeyboardEvent(None, kc, False)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, k_dn)
                        time.sleep(0.016)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, k_up)
                else:
                    ev_down = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
                    ev_up = Quartz.CGEventCreateKeyboardEvent(None, 0, False)
                    Quartz.CGEventKeyboardSetUnicodeString(ev_down, len(ch), ch)
                    Quartz.CGEventKeyboardSetUnicodeString(ev_up, len(ch), ch)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
                    time.sleep(0.014)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
            time.sleep(per_char * (random.uniform(0.8, 1.25) if self.humanize else 1.0))
        if press_enter:
            time.sleep(0.08)
            self._send_key(36, flags=0, hold_ms=40)
        return True, f"Typed {len(txt)} chars via hardware macOS keycodes"

    def open_app(self, app_name: str) -> tuple[bool, str]:
        """Launch any iOS app deterministically via Cmd+3 Spotlight + native keyboard typing + Enter."""
        name = str(app_name or "").strip()
        if not name:
            return False, "app_name is required"
        ok_sp, msg_sp = self.spotlight()
        if not ok_sp:
            return False, msg_sp
        time.sleep(0.38)
        # Clear any leftover Spotlight search text with Cmd+A + Backspace
        self._send_cmd_key(0, hold_ms=30)  # Cmd+A
        time.sleep(0.04)
        self._send_key(51, flags=0, hold_ms=30)  # Backspace
        time.sleep(0.06)
        ok_t, msg_t = self.type_text(name, delay_ms=28, press_enter=False)
        if not ok_t:
            return False, msg_t
        time.sleep(0.45)
        self._send_key(36, flags=0, hold_ms=40)  # Enter -> launches Top Hit
        return True, f"Opened '{name}' via Spotlight ({msg_t})"

    def set_clipboard_native(self, text: str) -> bool:
        """Set macOS Aqua generalPasteboard via AppKit (broadcasts to Universal Clipboard) + UTF-8 pbcopy."""
        if sys.platform != "darwin":
            return False
        ok = False
        try:
            import AppKit  # type: ignore

            pb = AppKit.NSPasteboard.generalPasteboard()
            pb.clearContents()
            ok = bool(pb.setString_forType_(str(text or ""), AppKit.NSPasteboardTypeString))
        except Exception:
            ok = False
        if not ok:
            try:
                import os as _os

                env = dict(_os.environ, LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")
                subprocess.run(["pbcopy"], input=str(text or "").encode("utf-8"), env=env, check=True, timeout=3.0)
                ok = True
            except Exception:
                ok = False
        return ok

    def paste_text(self, text: str, *, press_enter: bool = False) -> tuple[bool, str]:
        """Set macOS Aqua clipboard (Universal Clipboard sync) & press physical Cmd(55)+V."""
        if sys.platform != "darwin":
            return False, "macOS only"
        if not self.set_clipboard_native(text):
            return False, "Failed to write macOS pasteboard"
        time.sleep(0.35)
        ok, msg = self._send_cmd_key(9)  # kVK_ANSI_V = 9
        if ok and press_enter:
            time.sleep(0.10)
            self._send_key(36, flags=0, hold_ms=40)
        return ok, f"Pasted {len(text)} chars via Aqua clipboard ({msg})"
