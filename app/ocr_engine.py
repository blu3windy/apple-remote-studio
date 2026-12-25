"""Local Windows WinRT OCR engine, normalized text matcher, and iOS/IG toggle pill state detector.

Works out-of-the-box on Windows 10/11 with ZERO heavy pip dependencies:
  1. Prefers native Python ``winrt.windows.media.ocr`` if installed.
  2. Otherwise runs a persistent background PowerShell WinRT ``Windows.Media.Ocr.OcrEngine``
     worker (~55-90ms/frame after one-time ~300ms warm-up, works on Python 3.10 & 3.12).
  3. Optional fallback to ``rapidocr_onnxruntime`` if Windows OCR is unavailable.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter

_PS_OCR_WORKER = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.FileAccessMode, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRt($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$engine = $null
try {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('en-US'))
} catch {}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    $avail = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    if ($avail -and $avail.Count -gt 0) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($avail[0])
    }
}

[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if ($null -eq $engine) {
    [Console]::Out.WriteLine('INIT_ERROR:No Windows OCR language pack available')
    [Console]::Out.Flush()
    exit 2
}

$langTag = $engine.RecognizerLanguage.LanguageTag
[Console]::Out.WriteLine("READY:$langTag")
[Console]::Out.Flush()

while ($null -ne ($line = [Console]::In.ReadLine())) {
    $path = $line.Trim()
    if (-not $path) { continue }
    if ($path -eq 'QUIT') { break }
    try {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bmp = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            try {
                $ocr = Await-WinRt ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
                $w = [double]$bmp.PixelWidth
                $h = [double]$bmp.PixelHeight
                $linesOut = New-Object System.Collections.ArrayList
                foreach ($ol in $ocr.Lines) {
                    $wordsOut = New-Object System.Collections.ArrayList
                    $minX = 1e9; $minY = 1e9; $maxX = 0.0; $maxY = 0.0
                    foreach ($ow in $ol.Words) {
                        $r = $ow.BoundingRect
                        if ($r.X -lt $minX) { $minX = $r.X }
                        if ($r.Y -lt $minY) { $minY = $r.Y }
                        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
                        [void]$wordsOut.Add(@{
                            text = $ow.Text
                            x = [math]::Round($r.X / $w, 4)
                            y = [math]::Round($r.Y / $h, 4)
                            w = [math]::Round($r.Width / $w, 4)
                            h = [math]::Round($r.Height / $h, 4)
                            cx = [math]::Round(($r.X + $r.Width / 2.0) / $w, 4)
                            cy = [math]::Round(($r.Y + $r.Height / 2.0) / $h, 4)
                        })
                    }
                    $lw = [math]::Max(0.0, $maxX - $minX)
                    $lh = [math]::Max(0.0, $maxY - $minY)
                    [void]$linesOut.Add(@{
                        text = $ol.Text
                        x = [math]::Round($minX / $w, 4)
                        y = [math]::Round($minY / $h, 4)
                        w = [math]::Round($lw / $w, 4)
                        h = [math]::Round($lh / $h, 4)
                        cx = [math]::Round(($minX + $lw / 2.0) / $w, 4)
                        cy = [math]::Round(($minY + $lh / 2.0) / $h, 4)
                        words = $wordsOut
                    })
                }
            } finally {
                if ($bmp) { $bmp.Dispose() }
            }
        } finally {
            if ($stream) { $stream.Dispose() }
        }
        $sw.Stop()
        $payload = @{
            ok = $true
            engine = "winrt_ps"
            language = $langTag
            elapsed_ms = [int]$sw.ElapsedMilliseconds
            lines = $linesOut
        } | ConvertTo-Json -Depth 7 -Compress
        [Console]::Out.WriteLine($payload)
        [Console]::Out.Flush()
    } catch {
        $err = @{ ok = $false; engine = "winrt_ps"; error = $_.Exception.Message } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($err)
        [Console]::Out.Flush()
    }
}
"""


def compute_frame_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    """Fast (<0.5ms) mean absolute pixel difference on 64x64 grayscale frames, normalized to 0.0..1.0."""
    a = img_a.resize((64, 64)).convert("L").tobytes()
    b = img_b.resize((64, 64)).convert("L").tobytes()
    if len(a) != len(b) or not a:
        return 1.0
    total = sum(abs(x - y) for x, y in zip(a, b))
    return total / (255.0 * len(a))


def _prepare_ocr_image(img: Image.Image) -> tuple[Image.Image, float]:
    """Fast upscale of small mirror captures (<1000px max dim) so WinRT OCR reads small UI text cleanly."""
    rgb = img.convert("RGB")
    max_dim = max(rgb.width, rgb.height)
    if max_dim <= 0:
        return rgb, 1.0
    if max_dim < 1000:
        target = 1180.0 if max_dim >= 760 else 1320.0
        scale = min(2.6, max(1.25, target / float(max_dim)))
        nw = max(1, int(round(rgb.width * scale)))
        nh = max(1, int(round(rgb.height * scale)))
        resample = Image.Resampling.BILINEAR if max_dim >= 760 else Image.Resampling.BICUBIC
        up = rgb.resize((nw, nh), resample)
        if max_dim < 760:
            up = up.filter(ImageFilter.UnsharpMask(radius=1.0, percent=110, threshold=2))
        return up, scale
    return rgb, 1.0


class _PowerShellWinRtOcrWorker:
    """Persistent Windows PowerShell WinRT OCR worker (zero pip deps, ~55-90ms per frame)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._language: str = ""
        self._temp_dir = Path(tempfile.mkdtemp(prefix="apple_remote_ocr_"))
        self._seq: int = 0
        self._recent_files: deque[Path] = deque()
        self._init_error: str = ""

    def _start_locked(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._stop_locked()
        b64 = base64.b64encode(_PS_OCR_WORKER.encode("utf-16le")).decode("ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", b64],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
            )
            assert self._proc.stdout is not None
            banner = self._proc.stdout.readline().strip()
            if banner.startswith("READY"):
                self._language = banner.split(":", 1)[1].strip() if ":" in banner else "en-US"
                self._init_error = ""
                return True
            self._init_error = banner or "PowerShell WinRT OCR worker failed to start"
            self._stop_locked()
            return False
        except Exception as exc:
            self._init_error = str(exc)
            self._stop_locked()
            return False

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin and proc.poll() is None:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def recognize(self, img: Image.Image) -> dict[str, Any]:
        orig_w, orig_h = img.size
        t0 = time.perf_counter()
        prepared, scale = _prepare_ocr_image(img)
        with self._lock:
            if not self._start_locked():
                return {"ok": False, "engine": "winrt_ps", "error": self._init_error or "WinRT OCR unavailable"}
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            try:
                # Write each frame to a fresh filename so WinRT StorageFile/BitmapDecoder
                # async GC handles on Windows never lock the previous file during rapid OCR polling.
                self._seq += 1
                frame_path = self._temp_dir / f"f_{self._seq}.bmp"
                prepared.save(frame_path, format="BMP")
                self._recent_files.append(frame_path)
                while len(self._recent_files) > 4:
                    old = self._recent_files.popleft()
                    try:
                        old.unlink()
                    except OSError:
                        pass
                self._proc.stdin.write(str(frame_path) + "\n")
                self._proc.stdin.flush()
                raw = self._proc.stdout.readline()
                if not raw:
                    # Worker died unexpectedly; restart once and retry
                    self._stop_locked()
                    if not self._start_locked():
                        return {"ok": False, "engine": "winrt_ps", "error": "WinRT OCR worker restarted and failed"}
                    assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
                    self._proc.stdin.write(str(frame_path) + "\n")
                    self._proc.stdin.flush()
                    raw = self._proc.stdout.readline()
                data = json.loads(raw)
            except Exception as exc:
                self._stop_locked()
                return {"ok": False, "engine": "winrt_ps", "error": f"WinRT OCR worker error: {exc}"}

        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        if not data.get("ok"):
            return {
                "ok": False,
                "engine": "winrt_ps",
                "elapsed_ms": elapsed_ms,
                "error": data.get("error", "OCR failed"),
            }
        lines = data.get("lines")
        if isinstance(lines, dict):
            lines = [lines]
        elif not isinstance(lines, list):
            lines = []
        # Normalize single-word dicts that PowerShell ConvertTo-Json collapses to dict
        for ln in lines:
            w = ln.get("words")
            if isinstance(w, dict):
                ln["words"] = [w]
            elif not isinstance(w, list):
                ln["words"] = []
        return {
            "ok": True,
            "engine": "winrt_ps",
            "language": data.get("language") or self._language,
            "elapsed_ms": elapsed_ms,
            "scale": round(scale, 2),
            "width": orig_w,
            "height": orig_h,
            "lines": lines,
        }

    def close(self) -> None:
        with self._lock:
            self._stop_locked()
            self._recent_files.clear()
            shutil.rmtree(self._temp_dir, ignore_errors=True)


class OcrEngine:
    """Unified local OCR facade: prefers native Python WinRT -> persistent PS WinRT -> RapidOCR."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._backend: str | None = None
        self._ps_worker: _PowerShellWinRtOcrWorker | None = None
        self._rapid = None
        self._native_available: bool | None = None
        self._vision_available: bool | None = None
        self._win_ocr_engine: Any = None
        self._win_loop: Any = None
        self._win_thread: threading.Thread | None = None

    def _has_macos_vision_ocr(self) -> bool:
        if sys.platform != "darwin":
            return False
        if self._vision_available is None:
            try:
                import Foundation  # noqa: F401
                import Quartz  # noqa: F401
                import Vision  # noqa: F401

                self._vision_available = True
            except Exception:
                self._vision_available = False
        return self._vision_available

    def _recognize_macos_vision(self, img: Image.Image) -> dict[str, Any]:
        """Run offline Apple Vision VNRecognizeTextRequest (Neural Engine) on macOS."""
        import io
        import Foundation
        import Quartz
        import Vision

        orig_w, orig_h = img.size
        t0 = time.perf_counter()
        rgb = img.convert("RGB")
        max_dim = max(rgb.width, rgb.height)
        scale = 1.0
        if max_dim > 1080:
            scale = 1080.0 / float(max_dim)
            prepared = rgb.resize(
                (max(1, int(round(rgb.width * scale))), max(1, int(round(rgb.height * scale)))),
                Image.BILINEAR,
            )
        elif max_dim < 700 and max_dim > 0:
            prepared, scale = _prepare_ocr_image(rgb)
        else:
            prepared = rgb
        buf = io.BytesIO()
        # Uncompressed BMP avoids slow zlib PNG compression (~10ms vs ~180ms)
        prepared.save(buf, format="BMP")
        raw_bmp = buf.getvalue()
        ns_data = Foundation.NSData.dataWithBytes_length_(raw_bmp, len(raw_bmp))
        src = Quartz.CGImageSourceCreateWithData(ns_data, None)
        cg_img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None) if src else None
        if cg_img is None:
            return {"ok": False, "engine": "macos_vision", "error": "Failed to decode CGImage"}

        lines_out: list[dict[str, Any]] = []
        req = Vision.VNRecognizeTextRequest.alloc().init()
        try:
            req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
            req.setUsesLanguageCorrection_(True)
            req.setRecognitionLanguages_(["en-US", "vi-VN", "es-ES"])
        except Exception:
            pass

        handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_img, {})
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            return {"ok": False, "engine": "macos_vision", "error": str(err or "Vision request failed")}

        for obs in req.results() or []:
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            cand = cands[0]
            text = str(cand.string() or "").strip()
            if not text:
                continue
            bb = obs.boundingBox()
            # Vision origin is bottom-left; convert to normalized top-left [0..1]
            lx = max(0.0, min(1.0, float(bb.origin.x)))
            lw = max(0.0, min(1.0 - lx, float(bb.size.width)))
            lh = max(0.0, min(1.0, float(bb.size.height)))
            ly = max(0.0, min(1.0 - lh, 1.0 - float(bb.origin.y) - lh))

            words_out: list[dict[str, Any]] = []
            for m in re.finditer(r"\S+", text):
                w_txt = m.group(0)
                wx, wy, ww, wh = lx, ly, lw, lh
                try:
                    rng = Foundation.NSMakeRange(m.start(), m.end() - m.start())
                    wb_obs, _werr = cand.boundingBoxForRange_error_(rng, None)
                    if wb_obs is not None:
                        wbb = wb_obs.boundingBox()
                        wx = max(0.0, min(1.0, float(wbb.origin.x)))
                        ww = max(0.0, min(1.0 - wx, float(wbb.size.width)))
                        wh = max(0.0, min(1.0, float(wbb.size.height)))
                        wy = max(0.0, min(1.0 - wh, 1.0 - float(wbb.origin.y) - wh))
                except Exception:
                    frac_s = m.start() / max(1, len(text))
                    frac_e = m.end() / max(1, len(text))
                    wx = lx + lw * frac_s
                    ww = max(0.005, lw * (frac_e - frac_s))
                words_out.append(
                    {
                        "text": w_txt,
                        "x": round(wx, 4),
                        "y": round(wy, 4),
                        "w": round(ww, 4),
                        "h": round(wh, 4),
                        "cx": round(wx + ww / 2.0, 4),
                        "cy": round(wy + wh / 2.0, 4),
                    }
                )
            lines_out.append(
                {
                    "text": text,
                    "x": round(lx, 4),
                    "y": round(ly, 4),
                    "w": round(lw, 4),
                    "h": round(lh, 4),
                    "cx": round(lx + lw / 2.0, 4),
                    "cy": round(ly + lh / 2.0, 4),
                    "words": words_out,
                }
            )
        lines_out.sort(key=lambda it: (it["y"], it["x"]))
        return {
            "ok": True,
            "engine": "macos_vision",
            "language": "en-US",
            "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
            "scale": round(scale, 2),
            "width": orig_w,
            "height": orig_h,
            "lines": lines_out,
        }

    def _has_native_winrt_ocr(self) -> bool:
        if self._native_available is None:
            try:
                import winrt.windows.graphics.imaging  # noqa: F401
                import winrt.windows.media.ocr  # noqa: F401

                self._native_available = True
            except Exception:
                self._native_available = False
        return self._native_available

    def _ensure_native_runtime(self):
        import asyncio
        from winrt.windows.media.ocr import OcrEngine as WinOcrEngine

        with self._lock:
            if self._win_ocr_engine is None:
                eng = None
                try:
                    from winrt.windows.globalization import Language

                    eng = WinOcrEngine.try_create_from_language(Language("en-US"))
                except Exception:
                    eng = None
                if eng is None:
                    eng = WinOcrEngine.try_create_from_user_profile_languages()
                self._win_ocr_engine = eng
            if self._win_loop is None and self._win_ocr_engine is not None:
                loop = asyncio.new_event_loop()
                th = threading.Thread(target=loop.run_forever, name="winrt-ram-ocr", daemon=True)
                th.start()
                self._win_loop = loop
                self._win_thread = th
            return self._win_ocr_engine, self._win_loop

    def _recognize_native_winrt(self, img: Image.Image) -> dict[str, Any]:
        import asyncio
        import io
        from winrt.windows.graphics.imaging import BitmapDecoder, BitmapPixelFormat, SoftwareBitmap

        engine, loop = self._ensure_native_runtime()
        if engine is None or loop is None:
            return {"ok": False, "engine": "winrt_native", "error": "No WinRT OCR language pack"}

        orig_w, orig_h = img.size
        t0 = time.perf_counter()
        prepared, scale = _prepare_ocr_image(img)

        sbmp_direct = None
        try:
            from winrt.windows.security.cryptography import CryptographicBuffer

            rgba = prepared.convert("RGBA")
            ibuf = CryptographicBuffer.create_from_byte_array(rgba.tobytes())
            sbmp_direct = SoftwareBitmap.create_copy_from_buffer(
                ibuf,
                BitmapPixelFormat.RGBA8,
                rgba.width,
                rgba.height,
            )
        except Exception:
            sbmp_direct = None

        raw_bmp = None
        if sbmp_direct is None:
            buf = io.BytesIO()
            prepared.save(buf, format="BMP")
            raw_bmp = buf.getvalue()

        async def _run():
            bmp = sbmp_direct
            if bmp is None:
                from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

                stream = InMemoryRandomAccessStream()
                writer = DataWriter(stream.get_output_stream_at(0))
                writer.write_bytes(raw_bmp)
                await writer.store_async()
                await writer.flush_async()
                stream.seek(0)
                decoder = await BitmapDecoder.create_async(stream)
                bmp = await decoder.get_software_bitmap_async()
            res = await engine.recognize_async(bmp)
            w = float(bmp.pixel_width)
            h = float(bmp.pixel_height)
            lines_out = []
            for ol in res.lines:
                words_out = []
                min_x, min_y, max_x, max_y = 1e9, 1e9, 0.0, 0.0
                for ow in ol.words:
                    r = ow.bounding_rect
                    min_x = min(min_x, r.x)
                    min_y = min(min_y, r.y)
                    max_x = max(max_x, r.x + r.width)
                    max_y = max(max_y, r.y + r.height)
                    words_out.append(
                        {
                            "text": ow.text,
                            "x": round(r.x / w, 4),
                            "y": round(r.y / h, 4),
                            "w": round(r.width / w, 4),
                            "h": round(r.height / h, 4),
                            "cx": round((r.x + r.width / 2.0) / w, 4),
                            "cy": round((r.y + r.height / 2.0) / h, 4),
                        }
                    )
                lw = max(0.0, max_x - min_x)
                lh = max(0.0, max_y - min_y)
                lines_out.append(
                    {
                        "text": ol.text,
                        "x": round(min_x / w, 4),
                        "y": round(min_y / h, 4),
                        "w": round(lw / w, 4),
                        "h": round(lh / h, 4),
                        "cx": round((min_x + lw / 2.0) / w, 4),
                        "cy": round((min_y + lh / 2.0) / h, 4),
                        "words": words_out,
                    }
                )
            return {
                "ok": True,
                "engine": "winrt_native",
                "language": engine.recognizer_language.language_tag,
                "scale": round(scale, 2),
                "width": orig_w,
                "height": orig_h,
                "lines": lines_out,
            }

        fut = asyncio.run_coroutine_threadsafe(_run(), loop)
        out = fut.result(timeout=6.0)
        out["elapsed_ms"] = int(round((time.perf_counter() - t0) * 1000))
        return out

    def _recognize_rapidocr(self, img: Image.Image) -> dict[str, Any]:
        orig_w, orig_h = img.size
        t0 = time.perf_counter()
        import numpy as np  # optional fallback only
        if self._rapid is None:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            self._rapid = RapidOCR()
        arr = np.array(img.convert("RGB"))
        result, _ = self._rapid(arr)
        lines_out = []
        for item in result or []:
            box, text, _score = item
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
            lw, lh = max(0.0, x2 - x1), max(0.0, y2 - y1)
            nx, ny = round(x1 / orig_w, 4), round(y1 / orig_h, 4)
            nw, nh = round(lw / orig_w, 4), round(lh / orig_h, 4)
            ncx, ncy = round((x1 + lw / 2.0) / orig_w, 4), round((y1 + lh / 2.0) / orig_h, 4)
            lines_out.append(
                {
                    "text": str(text),
                    "x": nx,
                    "y": ny,
                    "w": nw,
                    "h": nh,
                    "cx": ncx,
                    "cy": ncy,
                    "words": [{"text": str(text), "x": nx, "y": ny, "w": nw, "h": nh, "cx": ncx, "cy": ncy}],
                }
            )
        return {
            "ok": True,
            "engine": "rapidocr",
            "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
            "width": orig_w,
            "height": orig_h,
            "lines": lines_out,
        }

    def recognize(self, img: Image.Image) -> dict[str, Any]:
        if sys.platform == "darwin" and self._has_macos_vision_ocr():
            res = self._recognize_macos_vision(img)
            if res.get("ok"):
                return res

        if self._has_native_winrt_ocr():
            res = self._recognize_native_winrt(img)
            if res.get("ok"):
                return res

        if os.name == "nt":
            with self._lock:
                if self._ps_worker is None:
                    self._ps_worker = _PowerShellWinRtOcrWorker()
                worker = self._ps_worker
            res = worker.recognize(img)
            if res.get("ok"):
                return res
            winrt_err = res.get("error", "WinRT OCR failed")
        else:
            winrt_err = "Not running on Windows"

        try:
            return self._recognize_rapidocr(img)
        except Exception as exc:
            return {"ok": False, "engine": "none", "error": f"WinRT OCR failed ({winrt_err}); fallback failed ({exc})"}

    def close(self) -> None:
        with self._lock:
            if self._ps_worker is not None:
                self._ps_worker.close()
                self._ps_worker = None
            if self._win_loop is not None:
                try:
                    self._win_loop.call_soon_threadsafe(self._win_loop.stop)
                except Exception:
                    pass
                self._win_loop = None


# ---------------------------------------------------------------------------
# Pure, unit-testable text matching (with word-span refinement)
# ---------------------------------------------------------------------------


def _in_region(cx: float, cy: float, region: list[float] | tuple[float, ...] | None) -> bool:
    if not region or len(region) != 4:
        return True
    x1, y1, x2, y2 = (float(v) for v in region)
    return (x1 <= cx <= x2) and (y1 <= cy <= y2)


def _norm_box(x1: float, y1: float, x2: float, y2: float) -> dict[str, float]:
    w = max(0.0, x2 - x1)
    h = max(0.0, y2 - y1)
    return {
        "x": round(x1, 4),
        "y": round(y1, 4),
        "w": round(w, 4),
        "h": round(h, 4),
        "cx": round(x1 + w / 2.0, 4),
        "cy": round(y1 + h / 2.0, 4),
    }


def _ocr_fold(text: str) -> str:
    """Fold common sans-serif OCR homoglyphs (I/l/| and letter-adjacent 1 -> l, curly quotes -> straight)."""
    out = (
        text.lower()
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("|", "l")
        .replace("i", "l")
    )
    out = re.sub(r"(?<=[a-z])1|1(?=[a-z])", "l", out)
    return " ".join(out.split())


def _refine_word_span(
    line: dict[str, Any],
    query: str,
    *,
    exact: bool,
    case_sensitive: bool,
    fuzzy_homoglyph: bool = False,
) -> dict[str, float] | None:
    """Locate the tightest contiguous word span inside an OCR line matching query."""
    words = line.get("words") or []
    if not words:
        return None
    if fuzzy_homoglyph:
        q = _ocr_fold(query)
    else:
        q = query.strip() if case_sensitive else query.strip().lower()
    if not q:
        return None

    # Exact/substring match on contiguous word slices (prefers shortest matching span)
    n = len(words)
    best_span: tuple[int, int] | None = None
    best_len = 10**9
    for i in range(n):
        joined = ""
        for j in range(i, n):
            w_txt = str(words[j].get("text") or "")
            joined = f"{joined} {w_txt}".strip() if joined else w_txt
            if fuzzy_homoglyph:
                cmp_text = _ocr_fold(joined)
            else:
                cmp_text = joined if case_sensitive else joined.lower()
            matched = (cmp_text == q) if exact else (q in cmp_text)
            if matched:
                span_len = j - i + 1
                if span_len < best_len:
                    best_len = span_len
                    best_span = (i, j)
                break
    if best_span is None:
        return None
    i, j = best_span
    xs1 = [float(words[k]["x"]) for k in range(i, j + 1)]
    ys1 = [float(words[k]["y"]) for k in range(i, j + 1)]
    xs2 = [float(words[k]["x"]) + float(words[k]["w"]) for k in range(i, j + 1)]
    ys2 = [float(words[k]["y"]) + float(words[k]["h"]) for k in range(i, j + 1)]
    return _norm_box(min(xs1), min(ys1), max(xs2), max(ys2))


def find_text_matches(
    ocr_result: dict[str, Any],
    query: str,
    *,
    exact: bool = False,
    case_sensitive: bool = False,
    region: list[float] | tuple[float, ...] | None = None,
) -> list[dict[str, Any]]:
    """Find all OCR lines/word-spans matching ``query`` sorted by match quality then top-to-bottom.

    When ``case_sensitive=False``, falls back cleanly to sans-serif OCR homoglyph folding
    (so ``Add AI Label`` reliably matches WinRT OCR reading SF Pro/Arial as ``Add Al Label``).
    """
    q_raw = str(query or "").strip()
    if not q_raw:
        return []
    q = q_raw if case_sensitive else q_raw.lower()
    q_fold = _ocr_fold(q_raw)
    matches: list[dict[str, Any]] = []

    for line in ocr_result.get("lines") or []:
        l_text = str(line.get("text") or "").strip()
        if not l_text:
            continue
        cmp_line = l_text if case_sensitive else l_text.lower()
        is_exact_line = cmp_line == q
        line_ok = is_exact_line if exact else (q in cmp_line)
        used_homoglyph = False

        if exact:
            if not line_ok and not case_sensitive and _ocr_fold(l_text) == q_fold:
                line_ok = True
                is_exact_line = True
                used_homoglyph = True
            if not line_ok:
                continue
            refined = None
        else:
            refined = _refine_word_span(line, q_raw, exact=False, case_sensitive=case_sensitive, fuzzy_homoglyph=False)
            if not line_ok and refined is None and not case_sensitive:
                if q_fold in _ocr_fold(l_text):
                    line_ok = True
                    used_homoglyph = True
                    refined = _refine_word_span(line, q_raw, exact=False, case_sensitive=False, fuzzy_homoglyph=True)
            if not line_ok and refined is None:
                continue

        box = refined if refined is not None else {
            "x": float(line.get("x", 0.0)),
            "y": float(line.get("y", 0.0)),
            "w": float(line.get("w", 0.0)),
            "h": float(line.get("h", 0.0)),
            "cx": float(line.get("cx", 0.0)),
            "cy": float(line.get("cy", 0.0)),
        }
        if not _in_region(box["cx"], box["cy"], region):
            continue

        # Tier: 0 = exact direct, 1 = exact homoglyph, 2 = substring direct, 3 = substring homoglyph
        if is_exact_line and not used_homoglyph:
            tier = 0
        elif is_exact_line and used_homoglyph:
            tier = 1
        elif not used_homoglyph:
            tier = 2
        else:
            tier = 3

        matches.append(
            {
                "text": l_text,
                "matched_query": q_raw,
                "exact_match": is_exact_line,
                "homoglyph_match": used_homoglyph,
                "_tier": tier,
                "x": box["x"],
                "y": box["y"],
                "w": box["w"],
                "h": box["h"],
                "cx": box["cx"],
                "cy": box["cy"],
                "line_x": float(line.get("x", box["x"])),
                "line_y": float(line.get("y", box["y"])),
                "line_w": float(line.get("w", box["w"])),
                "line_h": float(line.get("h", box["h"])),
            }
        )

    matches.sort(key=lambda m: (m["_tier"], round(m["cy"], 3), round(m["cx"], 3)))
    for m in matches:
        m.pop("_tier", None)
    return matches


# ---------------------------------------------------------------------------
# Pure, unit-testable iOS / Instagram Toggle Pill Detector (pure PIL + stdlib, zero numpy)
# ---------------------------------------------------------------------------


def _is_cyan_grid(r: int, g: int, b: int) -> bool:
    return r < 30 and g > 180 and b > 200


def _connected_bboxes(mask: list[bytearray], merge_gap: int = 2) -> list[tuple[int, int, int, int, int]]:
    """Fast pure-Python 4-connected component bounding boxes on a small binary mask (returns x1, y1, x2, y2, count)."""
    h = len(mask)
    if h == 0:
        return []
    w = len(mask[0])
    if w == 0:
        return []

    def _dilate_once(grid: list[bytearray]) -> list[bytearray]:
        out = [bytearray(row) for row in grid]
        for y in range(h):
            row = grid[y]
            out_row = out[y]
            for x in range(w):
                if row[x]:
                    if y > 0:
                        out[y - 1][x] = 1
                    if y + 1 < h:
                        out[y + 1][x] = 1
                    if x > 0:
                        out_row[x - 1] = 1
                    if x + 1 < w:
                        out_row[x + 1] = 1
        return out

    dil = mask
    for _ in range(max(0, merge_gap)):
        dil = _dilate_once(dil)

    visited = [bytearray(w) for _ in range(h)]
    boxes: list[tuple[int, int, int, int, int]] = []
    for sy in range(h):
        drow = dil[sy]
        vrow = visited[sy]
        for sx in range(w):
            if not drow[sx] or vrow[sx]:
                continue
            q: deque[tuple[int, int]] = deque([(sy, sx)])
            vrow[sx] = 1
            min_x = max_x = sx
            min_y = max_y = sy
            fg_count = 0
            while q:
                cy, cx = q.popleft()
                if mask[cy][cx]:
                    fg_count += 1
                    if cx < min_x:
                        min_x = cx
                    if cx > max_x:
                        max_x = cx
                    if cy < min_y:
                        min_y = cy
                    if cy > max_y:
                        max_y = cy
                if cy > 0 and dil[cy - 1][cx] and not visited[cy - 1][cx]:
                    visited[cy - 1][cx] = 1
                    q.append((cy - 1, cx))
                if cy + 1 < h and dil[cy + 1][cx] and not visited[cy + 1][cx]:
                    visited[cy + 1][cx] = 1
                    q.append((cy + 1, cx))
                if cx > 0 and dil[cy][cx - 1] and not visited[cy][cx - 1]:
                    visited[cy][cx - 1] = 1
                    q.append((cy, cx - 1))
                if cx + 1 < w and dil[cy][cx + 1] and not visited[cy][cx + 1]:
                    visited[cy][cx + 1] = 1
                    q.append((cy, cx + 1))
            if fg_count > 0:
                boxes.append((min_x, min_y, max_x, max_y, fg_count))
    return boxes


def classify_toggle_pill(pill_img: Image.Image, bg_luma: float) -> tuple[str, float, dict[str, float]]:
    """Classify a cropped iOS/Instagram toggle pill RGB image as 'on', 'off', or 'unknown'.

    Handles:
      - Standard iOS Green / Blue ON switches (both Light & Dark Mode)
      - Instagram Dark Mode solid-white-track + dark-right-knob ON vs mid-gray-hollow OFF
      - Standard iOS Dark Mode gray-track + white-left-knob OFF vs monochrome white ON
      - Instagram / iOS Light Mode dark-track ON vs light-gray-track + white-left-knob OFF
    """
    rgb = pill_img.convert("RGB")
    pw, ph = rgb.size
    if ph < 4 or pw < 6:
        return "unknown", 0.0, {}

    raw = rgb.tobytes()
    mid_x = max(1, pw // 2)

    n_valid = 0
    green_cnt = 0
    blue_cnt = 0
    bright_cnt = 0
    mid_cnt = 0
    luma_sum = 0.0

    l_cnt = 0
    l_sum = 0.0
    l_bright = 0
    r_cnt = 0
    r_sum = 0.0
    r_bright = 0
    r_dark = 0

    for y in range(ph):
        row_off = y * pw * 3
        for x in range(pw):
            idx = row_off + x * 3
            r = raw[idx]
            g = raw[idx + 1]
            b = raw[idx + 2]
            if _is_cyan_grid(r, g, b):
                continue
            n_valid += 1
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            luma_sum += lum
            if g > 110 and (g - r) > 30 and (g - b) > 20:
                green_cnt += 1
            if b > 125 and (b - r) > 30 and (b - g) > 5:
                blue_cnt += 1
            if lum > 180.0:
                bright_cnt += 1
            elif lum >= 90.0:
                mid_cnt += 1

            if x < mid_x:
                l_cnt += 1
                l_sum += lum
                if lum > 180.0:
                    l_bright += 1
            else:
                r_cnt += 1
                r_sum += lum
                if lum > 180.0:
                    r_bright += 1
                if lum < 45.0:
                    r_dark += 1

    if n_valid == 0:
        return "unknown", 0.0, {}

    inv_n = 1.0 / float(n_valid)
    green_frac = green_cnt * inv_n
    blue_frac = blue_cnt * inv_n
    bright_frac = bright_cnt * inv_n
    mid_frac = mid_cnt * inv_n
    mean_all = luma_sum * inv_n

    left_mean = (l_sum / l_cnt) if l_cnt else 0.0
    right_mean = (r_sum / r_cnt) if r_cnt else 0.0
    left_bright = (l_bright / l_cnt) if l_cnt else 0.0
    right_bright = (r_bright / r_cnt) if r_cnt else 0.0
    right_dark = (r_dark / r_cnt) if r_cnt else 0.0

    metrics = {
        "bg_luma": round(float(bg_luma), 1),
        "mean_all": round(mean_all, 1),
        "green_frac": round(green_frac, 3),
        "blue_frac": round(blue_frac, 3),
        "bright_frac": round(bright_frac, 3),
        "mid_frac": round(mid_frac, 3),
        "left_mean": round(left_mean, 1),
        "right_mean": round(right_mean, 1),
        "left_bright": round(left_bright, 3),
        "right_bright": round(right_bright, 3),
        "right_dark": round(right_dark, 3),
    }

    # 1. Colored ON switches (iOS green #34C759, blue #007AFF / IG accent blue)
    if green_frac >= 0.14 or blue_frac >= 0.14:
        return "on", round(min(0.99, 0.75 + max(green_frac, blue_frac)), 2), metrics

    # 2. Dark Mode achromatic toggles (bg_luma < 90)
    if bg_luma < 90.0:
        if bright_frac >= 0.25:
            # Standard iOS Dark Mode OFF: bright white knob on LEFT + dark gray track on RIGHT (zero white rim on right)
            if left_bright >= 0.35 and right_bright < 0.10 and right_mean < 105.0:
                return "off", 0.90, metrics
            # Instagram Dark Mode ON: bright white track on left + white outer rim around dark right knob
            if left_bright >= 0.45 and right_bright >= 0.12:
                return "on", 0.95, metrics
            # High-contrast monochrome Dark Mode ON: bright white knob on right
            if right_bright > left_bright + 0.10:
                return "on", 0.90, metrics
            if bright_frac >= 0.42:
                return "on", 0.85, metrics
            return "off", 0.70, metrics
        # Low bright pixels on dark background (e.g. IG Dark Mode OFF: mid-gray pill, bright_frac ~0.0)
        return "off", 0.94, metrics

    # 3. Light Mode achromatic toggles (bg_luma >= 90)
    if left_mean < 95.0 and right_mean > left_mean + 25.0:
        return "on", 0.93, metrics
    if right_mean > left_mean + 18.0 and left_mean < 160.0:
        return "on", 0.82, metrics
    return "off", 0.88, metrics


def _fast_channel_median(vals: list[int]) -> int:
    if not vals:
        return 0
    s = sorted(vals)
    return s[len(s) // 2]


def detect_toggle_state(
    img: Image.Image,
    label_box: dict[str, float],
    *,
    toggle_x: float | None = None,
) -> dict[str, Any]:
    """Locate the iOS/Instagram toggle pill on the same row to the right of ``label_box`` and detect ON/OFF."""
    rgb = img.convert("RGB")
    w, h = rgb.size

    lx = float(label_box.get("line_x", label_box.get("x", 0.2)))
    ly = float(label_box.get("line_y", label_box.get("y", 0.5)))
    lw = float(label_box.get("line_w", label_box.get("w", 0.2)))
    lh = float(label_box.get("line_h", label_box.get("h", 0.02)))

    # Vertical search band accommodates single-line rows AND multi-line rows with subtitles (e.g. Add AI Label)
    y1 = max(0, int(round((ly - max(0.014, lh * 0.65)) * h)))
    y2 = min(h, int(round((ly + max(lh, 0.022) + 0.036) * h)))

    if toggle_x is not None:
        tx = max(0.05, min(0.95, float(toggle_x)))
        x1 = max(0, int(round((tx - 0.085) * w)))
        x2 = min(w, int(round((tx + 0.085) * w)))
    else:
        x1 = max(int(round(0.54 * w)), int(round((lx + lw + 0.03) * w)))
        x2 = min(w, int(round(0.975 * w)))

    rw = x2 - x1
    rh = y2 - y1
    if rw < 12 or rh < 8:
        return {"found": False, "state": "unknown", "error": "Search ROI too small"}

    roi_img = rgb.crop((x1, y1, x2, y2))
    raw = roi_img.tobytes()

    # Sample background RGB median (stride 2 is plenty for a solid row background and 4x faster)
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    for y in range(0, rh, 2):
        row_off = y * rw * 3
        for x in range(0, rw, 2):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if not _is_cyan_grid(r, g, b):
                rs.append(r)
                gs.append(g)
                bs.append(b)
    if not rs:
        return {"found": False, "state": "unknown", "error": "Empty ROI"}

    bg_r = _fast_channel_median(rs)
    bg_g = _fast_channel_median(gs)
    bg_b = _fast_channel_median(bs)
    bg_luma = 0.299 * bg_r + 0.587 * bg_g + 0.114 * bg_b

    fg_mask = [bytearray(rw) for _ in range(rh)]
    for y in range(rh):
        row_off = y * rw * 3
        mrow = fg_mask[y]
        for x in range(rw):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if _is_cyan_grid(r, g, b):
                continue
            dr = r - bg_r
            if dr < 0:
                dr = -dr
            dg = g - bg_g
            if dg < 0:
                dg = -dg
            db = b - bg_b
            if db < 0:
                db = -db
            if dr > 28 or dg > 28 or db > 28:
                mrow[x] = 1

    boxes = _connected_bboxes(fg_mask, merge_gap=2)
    min_pw = max(14, int(round(0.032 * w)))
    max_pw = max(min_pw + 10, int(round(0.18 * w)))
    min_ph = max(8, int(round(0.013 * h)))
    max_ph = max(min_ph + 6, int(round(0.068 * h)))

    candidates: list[tuple[float, tuple[int, int, int, int]]] = []
    for bx1, by1, bx2, by2, fg_cnt in boxes:
        pw = bx2 - bx1 + 1
        ph = by2 - by1 + 1
        if not (min_pw <= pw <= max_pw and min_ph <= ph <= max_ph):
            continue
        ar = pw / float(ph)
        if not (1.20 <= ar <= 2.45):
            continue
        fill = fg_cnt / float(pw * ph)
        if fill < 0.25:
            continue
        norm_cx = (x1 + (bx1 + bx2) / 2.0) / float(w)
        ar_penalty = abs(ar - 1.62)
        if toggle_x is not None:
            pos_penalty = abs(norm_cx - float(toggle_x)) * 4.0
        else:
            pos_penalty = (1.0 - norm_cx) * 0.5
        score = ar_penalty + pos_penalty
        candidates.append((score, (bx1, by1, bx2, by2)))

    if not candidates:
        if toggle_x is not None:
            tx = max(0.05, min(0.95, float(toggle_x)))
            cy = min(0.98, ly + max(lh * 0.5, 0.012))
            pw_fb = max(20, int(round(0.065 * w)))
            ph_fb = max(12, int(round(0.025 * h)))
            px1 = max(0, int(round(tx * w - pw_fb / 2)))
            py1 = max(0, int(round(cy * h - ph_fb / 2)))
            px2 = min(w, px1 + pw_fb)
            py2 = min(h, py1 + ph_fb)
            state, conf, metrics = classify_toggle_pill(rgb.crop((px1, py1, px2, py2)), bg_luma)
            return {
                "found": True,
                "fallback": True,
                "state": state,
                "confidence": conf,
                "cx": round(tx, 4),
                "cy": round(cy, 4),
                "bbox": [round(px1 / w, 4), round(py1 / h, 4), round((px2 - px1) / w, 4), round((py2 - py1) / h, 4)],
                "metrics": metrics,
            }
        return {"found": False, "state": "unknown", "error": "No toggle pill found to the right of label"}

    candidates.sort(key=lambda item: item[0])
    bx1, by1, bx2, by2 = candidates[0][1]
    pill = roi_img.crop((bx1, by1, bx2 + 1, by2 + 1))
    state, conf, metrics = classify_toggle_pill(pill, bg_luma)
    abs_x1 = x1 + bx1
    abs_y1 = y1 + by1
    pw = bx2 - bx1 + 1
    ph = by2 - by1 + 1
    return {
        "found": True,
        "state": state,
        "confidence": conf,
        "cx": round((abs_x1 + pw / 2.0) / float(w), 4),
        "cy": round((abs_y1 + ph / 2.0) / float(h), 4),
        "bbox": [round(abs_x1 / w, 4), round(abs_y1 / h, 4), round(pw / w, 4), round(ph / h, 4)],
        "metrics": metrics,
    }
