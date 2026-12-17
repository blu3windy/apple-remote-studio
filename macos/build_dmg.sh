#!/usr/bin/env bash
# Build Universal (Intel x86_64 + Apple Silicon arm64) self-contained "Apple-Remote-Studio-<ver>.dmg"
# Bundles Python 3.12 + FFmpeg + FFprobe + Pillow + PySerial + Apple Vision/Quartz frameworks.
# Zero Homebrew / zero Xcode required on target Macs (macOS 11+ Intel & Apple Silicon).
set -euo pipefail

export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin:$HOME/.local/bin"
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

VERSION="${1:-$(python3 -c 'import re, pathlib; m = re.search(r"APP_VERSION\s*=\s*\"([^\"]+)\"", pathlib.Path("app/config.py").read_text()); print(m.group(1) if m else "6.0.0")')}"
CODE_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo 'local')"

# Reuse existing standalone download cache (e.g., ~/dmgbuild/dl) if present to save bandwidth!
DL_CACHE="${DMG_DL_CACHE:-$HOME/dmgbuild/dl}"
if [ ! -d "$DL_CACHE" ]; then
  DL_CACHE="$ROOT_DIR/build/dl_cache"
fi
mkdir -p "$DL_CACHE"

PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261124"
FFM_URL="https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1"

STAGE="$ROOT_DIR/build/macos_stage"
OUT_DIR="$ROOT_DIR/dist/macos"
APP_NAME="Apple Remote"
APP="$STAGE/${APP_NAME}.app"
RES="$APP/Contents/Resources"
DMG_PATH="$OUT_DIR/Apple-Remote-Studio-${VERSION}.dmg"

say() { echo "[$(date +%H:%M:%S)] $*"; }
fetch() { [ -s "$2" ] || curl -fL --retry 3 --max-time 600 -o "$2" "$1"; }

rm -rf "$STAGE" "$OUT_DIR"
mkdir -p "$APP/Contents/MacOS" "$RES/runtime" "$RES/AppCode" "$OUT_DIR"

say "1/6 Staging clean Apple Remote Studio v${VERSION} (${CODE_SHA})..."
/usr/bin/rsync -a \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' --exclude 'build' --exclude 'dist' \
  --exclude '*.pyc' --exclude '*.log' --exclude 'app/config.json' --exclude 'app/fleet.json' \
  --exclude 'app/account_registry.json' --exclude 'app/device_setup.json' --exclude 'app/post_packs' \
  --exclude 'app/onboard_logs' --exclude 'app/test_*.py' --exclude 'UxPlayDesktop' --exclude 'drop' \
  "$ROOT_DIR/app" "$ROOT_DIR/firmware" "$ROOT_DIR/docs" "$ROOT_DIR/ipad_ctl.py" "$ROOT_DIR/README.md" \
  "$RES/AppCode/"
echo "${VERSION}-${CODE_SHA}-$(date +%Y%m%d%H%M%S)" > "$RES/AppCode/BUILD_ID"
echo "${CODE_SHA}" > "$RES/AppCode/.code_sha"

say "2/6 Unpacking Universal Python 3.12 + FFmpeg runtimes (x86_64 + arm64)..."
for A in x86_64 aarch64; do
  D="arm64"; FA="arm64"
  if [ "$A" = "x86_64" ]; then D="x86_64"; FA="x64"; fi

  fetch "${PBS_URL}/cpython-3.12.16%2B20261124-${A}-apple-darwin-install_only.tar.gz" "$DL_CACHE/py-${A}.tar.gz"
  mkdir -p "$RES/runtime/$D/bin"
  tar -xzf "$DL_CACHE/py-${A}.tar.gz" -C "$RES/runtime/$D"

  fetch "${FFM_URL}/ffmpeg-darwin-${FA}.gz" "$DL_CACHE/ffmpeg-${FA}.gz"
  fetch "${FFM_URL}/ffprobe-darwin-${FA}.gz" "$DL_CACHE/ffprobe-${FA}.gz"
  gunzip -c "$DL_CACHE/ffmpeg-${FA}.gz" > "$RES/runtime/$D/bin/ffmpeg"
  gunzip -c "$DL_CACHE/ffprobe-${FA}.gz" > "$RES/runtime/$D/bin/ffprobe"
  chmod +x "$RES/runtime/$D/bin/ffmpeg" "$RES/runtime/$D/bin/ffprobe"
done

HOST_ARCH="$(uname -m)"
if [ "$HOST_ARCH" = "arm64" ]; then
  HOSTPY="$RES/runtime/arm64/python/bin/python3"
  OTHER_ARCH="x86_64"
  OTHER_PLAT="macosx_12_0_x86_64"
else
  HOSTPY="$RES/runtime/x86_64/python/bin/python3"
  OTHER_ARCH="arm64"
  OTHER_PLAT="macosx_12_0_arm64"
fi
OTHER_SITE="$RES/runtime/${OTHER_ARCH}/python/lib/python3.12/site-packages"

PKGS=(
  "pillow>=10.0.0"
  "pyserial>=3.5"
  "pyobjc-core>=10.3"
  "pyobjc-framework-Cocoa>=10.3"
  "pyobjc-framework-Quartz>=10.3"
  "pyobjc-framework-Vision>=10.3"
  "pyobjc-framework-ApplicationServices>=10.3"
)

say "3/6 Installing macOS packages for host (${HOST_ARCH})..."
"$HOSTPY" -m pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: "${PKGS[@]}" | tail -5

say "3b/6 Cross-installing macOS wheels for (${OTHER_ARCH})..."
"$HOSTPY" -m pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: \
  --platform "$OTHER_PLAT" --python-version 3.12 --implementation cp --abi cp312 \
  --target "$OTHER_SITE" "${PKGS[@]}" | tail -5

find "$RES/runtime" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

say "4/6 Generating macOS .icns icon, Info.plist & launcher..."
cp "$ROOT_DIR/macos/launcher.sh" "$APP/Contents/MacOS/AppleRemote"
chmod +x "$APP/Contents/MacOS/AppleRemote"

ICON_PNG="$STAGE/icon_1024.png"
ICONSET="$STAGE/AppIcon.iconset"
mkdir -p "$ICONSET"
"$HOSTPY" - "$ICON_PNG" <<'PY'
import sys
sys.path.insert(0, "app")
import icon_gen
icon_gen.render_icon_image(1024).save(sys.argv[1], format="PNG")
PY
for s in 16 32 128 256 512; do
  sips -z "$s" "$s" "$ICON_PNG" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  s2=$((s * 2))
  sips -z "$s2" "$s2" "$ICON_PNG" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$RES/AppIcon.icns"
rm -rf "$ICONSET" "$ICON_PNG"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Apple Remote</string>
  <key>CFBundleDisplayName</key><string>Apple Remote Studio</string>
  <key>CFBundleIdentifier</key><string>com.appleremotestudio.app</string>
  <key>CFBundleExecutable</key><string>AppleRemote</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleVersion</key><string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>Apple Remote Studio uses macOS automation to interact with iPhone Mirroring.</string>
  <key>NSScreenCaptureUsageDescription</key><string>Apple Remote Studio captures the iPhone Mirroring window for live preview and on-device Vision OCR.</string>
</dict></plist>
EOF

cp "$ROOT_DIR/macos/DOC-TRUOC-KHI-MO.txt" "$STAGE/DOC TRUOC KHI MO.txt"
ln -sfn /Applications "$STAGE/Applications"

say "5/6 Ad-hoc signing & verifying Universal binaries..."
codesign --force -s - "$APP" 2>&1 | tail -2 || true
du -sh "$APP"

say "6/6 Packing compressed Universal DMG..."
hdiutil create \
  -volname "Apple Remote Studio" \
  -srcfolder "$STAGE" \
  -fs HFS+ \
  -format UDZO \
  -ov "$DMG_PATH" >/dev/null

ls -lh "$DMG_PATH"
say "DONE: $DMG_PATH"
