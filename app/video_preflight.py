"""Auto Video Preflight & iOS-Safe Transcode Gate for Apple Remote Mesh v4.

Prevents the iOS Instagram Reels 1/3-scale shrink bug caused by hyperframes/nvenc
renders (single ref-frame, >8-10 Mbps bursts, non-44.1kHz audio, missing faststart,
or hyperframes encoder metadata) BEFORE the video ever enters Media Inbox.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def _has_faststart_moov_before_mdat(path: Path) -> bool:
    """Inspect top-level MP4/MOV boxes cleanly to verify 'moov' appears before 'mdat'."""
    try:
        file_size = path.stat().st_size
        pos = 0
        with path.open("rb") as f:
            for _ in range(64):
                if pos + 8 > file_size:
                    break
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size = int.from_bytes(hdr[:4], "big")
                box_type = hdr[4:8]
                if box_type == b"moov":
                    return True
                if box_type == b"mdat":
                    return False
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = int.from_bytes(ext, "big")
                elif size == 0:
                    break
                if size < 8:
                    break
                pos += size
    except Exception:
        pass
    return False


def _parse_fps(rate_str: str) -> float:
    try:
        if "/" in rate_str:
            a, b = rate_str.split("/", 1)
            den = float(b)
            return round(float(a) / den, 2) if den > 0 else 0.0
        return round(float(rate_str), 2)
    except Exception:
        return 0.0


def probe_video(path: str | Path) -> dict[str, Any]:
    """Run ffprobe on a local video file and return structured codec/metadata telemetry."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {"ok": False, "error": f"Video file not found: {p}"}
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return {"ok": False, "error": "ffprobe not found in PATH", "ffprobe_available": False}

    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-show_streams",
        "-show_format",
        "-of", "json",
        str(p),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_creationflags(),
            timeout=20,
        )
    except Exception as exc:
        return {"ok": False, "error": f"ffprobe failed: {exc}"}

    if proc.returncode != 0:
        return {"ok": False, "error": f"ffprobe rc={proc.returncode}: {proc.stderr.strip()[:300]}"}

    try:
        data = json.loads(proc.stdout)
    except Exception as exc:
        return {"ok": False, "error": f"ffprobe JSON parse error: {exc}"}

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not vstream:
        return {"ok": False, "error": "No video stream found in file"}

    w = int(vstream.get("width") or 0)
    h = int(vstream.get("height") or 0)
    rotation = 0
    for sd in vstream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                rotation = int(round(float(sd["rotation"])))
            except Exception:
                pass
    if rotation == 0 and isinstance(vstream.get("tags"), dict) and "rotate" in vstream["tags"]:
        try:
            rotation = int(round(float(vstream["tags"]["rotate"])))
        except Exception:
            pass

    size_bytes = int(fmt.get("size") or p.stat().st_size)
    duration_sec = float(fmt.get("duration") or vstream.get("duration") or 0.0)
    v_br_raw = vstream.get("bit_rate") or fmt.get("bit_rate")
    if v_br_raw:
        v_br_mbps = round(float(v_br_raw) / 1_000_000.0, 2)
    elif duration_sec > 0:
        v_br_mbps = round((size_bytes * 8.0 / duration_sec) / 1_000_000.0, 2)
    else:
        v_br_mbps = 0.0

    # Collect all metadata tags across format & streams to spot hyperframes/encoder signatures
    all_tags: dict[str, str] = {}
    for src in (fmt.get("tags") or {}, vstream.get("tags") or {}, (astream or {}).get("tags") or {}):
        if isinstance(src, dict):
            for k, v in src.items():
                all_tags[str(k).lower()] = str(v)

    return {
        "ok": True,
        "path": str(p),
        "filename": p.name,
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "duration_sec": round(duration_sec, 2),
        "width": w,
        "height": h,
        "rotation": rotation,
        "sar": str(vstream.get("sample_aspect_ratio") or "1:1"),
        "dar": str(vstream.get("display_aspect_ratio") or ""),
        "codec_name": str(vstream.get("codec_name") or "").lower(),
        "profile": str(vstream.get("profile") or ""),
        "level": int(vstream.get("level") or 0),
        "pix_fmt": str(vstream.get("pix_fmt") or "").lower(),
        "refs": int(vstream.get("refs") or 0),
        "fps": _parse_fps(str(vstream.get("avg_frame_rate") or vstream.get("r_frame_rate") or "0")),
        "video_bitrate_mbps": v_br_mbps,
        "has_audio": astream is not None,
        "audio_codec": str((astream or {}).get("codec_name") or "").lower(),
        "audio_sample_rate": int((astream or {}).get("sample_rate") or 0),
        "has_faststart": _has_faststart_moov_before_mdat(p),
        "tags": all_tags,
    }


def check_ios_reel_safety(
    probe: dict[str, Any],
    *,
    require_portrait_9x16: bool = True,
    max_bitrate_mbps: float = 9.0,
) -> dict[str, Any]:
    """Evaluate ffprobe telemetry against verified iOS 26 Instagram Reels upload constraints."""
    if not probe.get("ok"):
        return {"safe": False, "issues": [probe.get("error", "Probe failed")], "warnings": []}

    issues: list[str] = []
    warnings: list[str] = []

    w = int(probe.get("width") or 0)
    h = int(probe.get("height") or 0)
    rot = abs(int(probe.get("rotation") or 0)) % 360
    eff_w, eff_h = (h, w) if rot in (90, 270) else (w, h)
    codec = str(probe.get("codec_name") or "").lower()
    pix_fmt = str(probe.get("pix_fmt") or "").lower()
    refs = int(probe.get("refs") or 0)
    br = float(probe.get("video_bitrate_mbps") or 0.0)
    sar = str(probe.get("sar") or "1:1")
    tags = probe.get("tags") or {}
    tag_blob = " ".join(f"{k}={v}" for k, v in tags.items()).lower()

    if "hyperframes" in tag_blob:
        issues.append("Contains 'hyperframes' metadata tag (known trigger of iOS IG Reels 1/3 shrink bug)")

    if codec != "h264":
        issues.append(f"Video codec is '{codec}' instead of 'h264'")

    if pix_fmt and pix_fmt != "yuv420p":
        issues.append(f"Pixel format is '{pix_fmt}' instead of 'yuv420p'")

    if rot != 0:
        issues.append(f"Non-zero display rotation ({rot} deg) can mis-scale in iOS Reels editor")

    if sar not in ("", "1:1", "0:1", "N/A"):
        issues.append(f"Non-square pixel aspect ratio SAR={sar}")

    if refs == 1 and br > 7.5:
        issues.append(f"Single ref-frame (refs=1) + high bitrate ({br:.1f} Mbps) matches NVENC iOS Reels shrink signature")
    elif br > max_bitrate_mbps:
        issues.append(f"Video bitrate {br:.1f} Mbps exceeds safe iOS IG threshold ({max_bitrate_mbps:.1f} Mbps)")

    if not probe.get("has_faststart"):
        issues.append("Missing MP4 +faststart (moov atom is not before mdat)")

    if probe.get("has_audio"):
        acodec = str(probe.get("audio_codec") or "")
        asr = int(probe.get("audio_sample_rate") or 0)
        if acodec != "aac":
            issues.append(f"Audio codec is '{acodec}' instead of 'aac'")
        if asr and asr != 44100:
            # 48kHz audio paired with high-bitrate NVENC was part of the hyperframes mismatch;
            # normalize to 44.1kHz AAC for guaranteed iOS Reels compatibility.
            issues.append(f"Audio sample rate is {asr} Hz instead of iOS-safe 44100 Hz")

    if require_portrait_9x16 and eff_w > 0 and eff_h > 0:
        ratio = eff_w / float(eff_h)
        if not (0.52 <= ratio <= 0.60):
            warnings.append(f"Aspect ratio {eff_w}x{eff_h} ({ratio:.3f}) is not standard 9:16 (0.5625)")

    if eff_w > 1080 or eff_h > 1920:
        issues.append(f"Resolution {eff_w}x{eff_h} exceeds 1080x1920 (iOS IG downscales >1080p inconsistently)")

    return {
        "safe": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "effective_size": [eff_w, eff_h],
    }


def _select_h264_encoder(ffmpeg_bin: str) -> list[str]:
    """Pick the fastest working H.264 encoder available in this ffmpeg build (prefers Windows h264_mf)."""
    try:
        out = subprocess.check_output(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_creationflags(),
            timeout=8,
        )
    except Exception:
        out = ""

    if " h264_mf " in out:
        return ["-c:v", "h264_mf", "-b:v", "5M", "-maxrate", "6M", "-bufsize", "12M"]
    if " libx264 " in out:
        return ["-c:v", "libx264", "-profile:v", "high", "-level", "4.0", "-crf", "20", "-maxrate", "6M", "-bufsize", "12M"]
    if " libopenh264 " in out:
        return ["-c:v", "libopenh264", "-b:v", "5M"]
    return ["-c:v", "h264_mf", "-b:v", "5M"]


def ensure_ios_safe_video(
    src_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    out_path: str | Path | None = None,
    force_transcode: bool = False,
    require_portrait_9x16: bool = True,
) -> dict[str, Any]:
    """Preflight a video file and auto-transcode to iOS-safe H.264/AAC/+faststart if any risk is detected.

    Returns ``{"ok": True, "path": <safe_path>, "transcoded": bool, "before": ..., "safety": ...}``.
    """
    src = Path(src_path).expanduser().resolve()
    if not src.is_file():
        return {"ok": False, "error": f"File not found: {src}"}
    if src.suffix.lower() not in VIDEO_EXTENSIONS:
        return {
            "ok": True,
            "path": str(src),
            "transcoded": False,
            "skipped": True,
            "reason": "Not a video file",
        }

    probe = probe_video(src)
    if not probe.get("ok"):
        # If ffprobe is missing on a remote/minimal client, do not silently break uploads; surface error clearly
        return {"ok": False, "path": str(src), "error": probe.get("error", "ffprobe failed"), "probe": probe}

    safety = check_ios_reel_safety(probe, require_portrait_9x16=require_portrait_9x16)
    if safety["safe"] and not force_transcode:
        return {
            "ok": True,
            "path": str(src),
            "transcoded": False,
            "probe": probe,
            "safety": safety,
        }

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {
            "ok": False,
            "path": str(src),
            "transcoded": False,
            "probe": probe,
            "safety": safety,
            "error": "Video failed iOS-safe preflight and ffmpeg is not in PATH to auto-transcode",
        }

    if out_path is not None:
        dst = Path(out_path).expanduser().resolve()
    else:
        target_dir = Path(output_dir).expanduser().resolve() if output_dir else src.parent
        target_dir.mkdir(parents=True, exist_ok=True)
        stem = src.stem
        if not stem.endswith("_IOS_SAFE"):
            stem += "_IOS_SAFE"
        dst = target_dir / f"{stem}.mp4"

    dst.parent.mkdir(parents=True, exist_ok=True)
    enc_args = _select_h264_encoder(ffmpeg_bin)
    vf_args: list[str] = []
    eff_w, eff_h = safety.get("effective_size") or [probe["width"], probe["height"]]
    if eff_w > 1080 or eff_h > 1920:
        vf_args = ["-vf", "scale='min(1080,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2"]

    audio_args = ["-c:a", "aac", "-ar", "44100", "-b:a", "128k"] if probe.get("has_audio") else ["-an"]

    cmd = [
        ffmpeg_bin,
        "-y",
        "-i", str(src),
        *vf_args,
        *enc_args,
        "-pix_fmt", "yuv420p",
        "-r", "30",
        *audio_args,
        "-movflags", "+faststart",
        "-map_metadata", "-1",
        str(dst),
    ]

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_creationflags(),
            timeout=180,
        )
    except Exception as exc:
        return {"ok": False, "path": str(src), "error": f"ffmpeg transcode failed: {exc}", "safety": safety}
    elapsed = round(time.perf_counter() - t0, 2)

    if proc.returncode != 0 or not dst.is_file():
        return {
            "ok": False,
            "path": str(src),
            "error": f"ffmpeg rc={proc.returncode}: {proc.stderr[-400:].strip()}",
            "safety": safety,
        }

    after_probe = probe_video(dst)
    after_safety = check_ios_reel_safety(after_probe, require_portrait_9x16=require_portrait_9x16)
    return {
        "ok": bool(after_safety["safe"]),
        "path": str(dst),
        "source_path": str(src),
        "transcoded": True,
        "elapsed_sec": elapsed,
        "before_issues": safety["issues"],
        "before_probe": probe,
        "probe": after_probe,
        "safety": after_safety,
        "error": None if after_safety["safe"] else f"Post-transcode check still flagged: {after_safety['issues']}",
    }
