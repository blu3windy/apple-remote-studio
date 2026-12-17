"""Cross-platform 1-Click GitHub Auto-Updater (macOS .app/.dmg & Git / Windows).

Checks GitHub Releases (and falls back to latest 'main' branch commit when running from git)
so non-developer users can update Apple Remote Studio with 1 click right inside the App UI.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from config import APP_VERSION, BASE_DIR, DEFAULT_GITHUB_REPO

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse_semver(version_str: str) -> tuple[int, ...]:
    """Parse 'v6.0.1', '6.1', '6.0.0-beta' -> comparable integer tuple."""
    cleaned = re.sub(r"^v+", "", (version_str or "").strip(), flags=re.I)
    nums = [int(x) for x in re.findall(r"\d+", cleaned)[:4]]
    return tuple(nums) if nums else (0,)


def is_newer_version(remote_ver: str, local_ver: str = APP_VERSION) -> bool:
    r = parse_semver(remote_ver)
    l = parse_semver(local_ver)
    n = max(len(r), len(l))
    r_pad = r + (0,) * (n - len(r))
    l_pad = l + (0,) * (n - len(l))
    return r_pad > l_pad


def select_best_release_asset(
    assets: list[dict[str, Any]],
    *,
    plat: str | None = None,
    machine: str | None = None,
) -> dict[str, Any] | None:
    """Pick the most suitable release binary (.dmg for macOS arm64/x64, .zip/.exe for Windows)."""
    p = (plat or sys.platform).lower()
    arch = (machine or platform.machine() or "").lower()
    is_arm = ("arm" in arch) or ("aarch64" in arch)

    if p == "darwin":
        dmgs = [a for a in assets if str(a.get("name") or "").lower().endswith(".dmg")]
        if not dmgs:
            return None
        for a in dmgs:
            nm = str(a.get("name") or "").lower()
            if is_arm and any(k in nm for k in ("arm64", "apple-silicon", "universal")):
                return a
            if (not is_arm) and any(k in nm for k in ("x64", "x86_64", "intel", "universal")):
                return a
        return dmgs[0]

    if p == "win32":
        wins = [
            a
            for a in assets
            if any(str(a.get("name") or "").lower().endswith(ext) for ext in (".exe", ".zip"))
            and "macos" not in str(a.get("name") or "").lower()
        ]
        return wins[0] if wins else None

    return assets[0] if assets else None


def _is_git_checkout(root: Path = BASE_DIR) -> bool:
    return (root / ".git").exists() and shutil.which("git") is not None


def _local_git_sha(root: Path = BASE_DIR) -> str:
    if not _is_git_checkout(root):
        return ""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=3.0,
            creationflags=flags,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _http_get_json(url: str, timeout: float = 6.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"AppleRemoteStudio/{APP_VERSION}",
        },
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        return e.code, {"error": f"HTTP {e.code}"}
    except Exception as exc:
        return 0, {"error": str(exc)}


def check_for_updates(
    repo: str = DEFAULT_GITHUB_REPO,
    *,
    current_version: str = APP_VERSION,
    timeout: float = 6.0,
    root: Path = BASE_DIR,
) -> dict[str, Any]:
    """Check GitHub Releases (and fallback to main branch commit for git installs)."""
    clean_repo = (repo or DEFAULT_GITHUB_REPO).strip().strip("/")
    is_git = _is_git_checkout(root)
    local_sha = _local_git_sha(root)

    code, data = _http_get_json(f"https://api.github.com/repos/{clean_repo}/releases/latest", timeout=timeout)
    if code == 200 and isinstance(data, dict) and data.get("tag_name"):
        tag = str(data.get("tag_name") or "").strip()
        assets = data.get("assets") or []
        best = select_best_release_asset(assets)
        has_update = is_newer_version(tag, current_version)
        return {
            "ok": True,
            "source": "github_release",
            "repo": clean_repo,
            "current_version": current_version,
            "latest_version": tag.lstrip("vV"),
            "tag_name": tag,
            "has_update": has_update,
            "release_url": str(data.get("html_url") or f"https://github.com/{clean_repo}/releases"),
            "download_url": str(best.get("browser_download_url") or "") if best else "",
            "asset_name": str(best.get("name") or "") if best else "",
            "notes": str(data.get("body") or "")[:600],
            "is_git_checkout": is_git,
            "local_sha": local_sha,
            "apply_mode": "git_pull" if is_git else ("download_dmg" if (sys.platform == "darwin" and best) else "open_release"),
        }

    # Fallback: check latest commit on main branch
    c2, commit_data = _http_get_json(f"https://api.github.com/repos/{clean_repo}/commits/main", timeout=timeout)
    if c2 == 200 and isinstance(commit_data, dict) and commit_data.get("sha"):
        remote_sha = str(commit_data.get("sha") or "")[:7]
        msg = str((commit_data.get("commit") or {}).get("message") or "").splitlines()[0]
        has_upd = bool(is_git and local_sha and remote_sha and not remote_sha.startswith(local_sha))
        return {
            "ok": True,
            "source": "github_main",
            "repo": clean_repo,
            "current_version": current_version,
            "latest_version": current_version,
            "remote_sha": remote_sha,
            "local_sha": local_sha,
            "has_update": has_upd,
            "release_url": f"https://github.com/{clean_repo}",
            "download_url": "",
            "asset_name": "",
            "notes": msg,
            "is_git_checkout": is_git,
            "apply_mode": "git_pull" if is_git else "open_release",
        }

    return {
        "ok": False,
        "repo": clean_repo,
        "current_version": current_version,
        "has_update": False,
        "error": data.get("error") or commit_data.get("error") or "Không kiểm tra được bản cập nhật từ GitHub",
        "is_git_checkout": is_git,
        "local_sha": local_sha,
    }


def apply_update(
    repo: str = DEFAULT_GITHUB_REPO,
    *,
    root: Path = BASE_DIR,
    download_dir: Path | None = None,
) -> dict[str, Any]:
    """Apply latest update automatically: git pull --ff-only for git installs, or download & open .dmg on macOS."""
    info = check_for_updates(repo=repo, root=root)
    if _is_git_checkout(root):
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            p1 = subprocess.run(
                ["git", "pull", "--ff-only", "origin", "main"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=45.0,
                creationflags=flags,
            )
            if p1.returncode == 0:
                out = (p1.stdout or "").strip() or "Already up to date."
                changed = "already up to date" not in out.lower()
                return {
                    "ok": True,
                    "mode": "git_pull",
                    "updated": changed,
                    "restart_required": changed,
                    "message": "Đã cập nhật bản mới từ Git! Hãy mở lại App." if changed else "Bạn đang dùng bản mới nhất rồi.",
                    "detail": out,
                    "local_sha": _local_git_sha(root),
                }
            return {
                "ok": False,
                "mode": "git_pull",
                "error": (p1.stderr or p1.stdout or "git pull failed").strip(),
            }
        except Exception as exc:
            return {"ok": False, "mode": "git_pull", "error": str(exc)}

    dl_url = str(info.get("download_url") or "")
    asset_name = str(info.get("asset_name") or "AppleRemote-Update.dmg")
    if dl_url and sys.platform == "darwin":
        dest_dir = download_dir or (Path.home() / "Downloads")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / asset_name
        try:
            req = urllib.request.Request(dl_url, headers={"User-Agent": f"AppleRemoteStudio/{APP_VERSION}"})
            with _OPENER.open(req, timeout=120.0) as resp, open(dest_file, "wb") as fp:
                shutil.copyfileobj(resp, fp)
            subprocess.Popen(["open", str(dest_file)])
            return {
                "ok": True,
                "mode": "download_dmg",
                "updated": True,
                "restart_required": True,
                "file": str(dest_file),
                "message": f"Đã tải & mở {asset_name} — kéo đè vào Applications để hoàn tất cập nhật!",
            }
        except Exception as exc:
            return {"ok": False, "mode": "download_dmg", "error": f"Tải file cập nhật thất bại: {exc}"}

    return {
        "ok": True,
        "mode": "open_release",
        "updated": False,
        "release_url": info.get("release_url") or f"https://github.com/{repo}/releases",
        "message": "Mở trang GitHub Releases để tải bản cài mới nhất.",
    }
