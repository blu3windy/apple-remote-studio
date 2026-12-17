#!/usr/bin/env bash
# Build Apple Remote Studio macOS .app bundle + drag-and-drop .dmg installer.
# Usage:
#   chmod +x macos/build_dmg.sh
#   ./macos/build_dmg.sh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

APP_NAME="Apple Remote"
BUNDLE_ID="com.appleremotestudio.app"
VERSION="$(python3 -c 'import sys; sys.path.insert(0, "app"); import config; print(config.APP_VERSION)')"
ARCH="$(uname -m)"
if [ "$ARCH" = "x86_64" ]; then
  ARCH_TAG="x64"
else
  ARCH_TAG="$ARCH"
fi

echo "==> Building ${APP_NAME} v${VERSION} for macOS (${ARCH_TAG})..."

BUILD_DIR="$ROOT_DIR/build/macos"
DIST_DIR="$ROOT_DIR/dist/macos"
ICONSET_DIR="$BUILD_DIR/AppIcon.iconset"
ICNS_PATH="$BUILD_DIR/AppIcon.icns"
DMG_STAGING="$BUILD_DIR/dmg_staging"
DMG_NAME="AppleRemote-macOS-${ARCH_TAG}.dmg"
DMG_PATH="$DIST_DIR/${DMG_NAME}"

rm -rf "$BUILD_DIR" "$DIST_DIR"
mkdir -p "$ICONSET_DIR" "$DIST_DIR" "$DMG_STAGING"

# 1. Generate multi-resolution macOS .icns icon from app/icon_gen.py
python3 - <<'PY' "$ICONSET_DIR"
import sys
from pathlib import Path
from PIL import Image
sys.path.insert(0, "app")
import icon_gen

out_dir = Path(sys.argv[1])
base = icon_gen.render_icon_image(1024)
sizes = [16, 32, 64, 128, 256, 512]
for sz in sizes:
    base.resize((sz, sz), Image.Resampling.LANCZOS).save(out_dir / f"icon_{sz}x{sz}.png")
    sz2 = sz * 2
    base.resize((sz2, sz2), Image.Resampling.LANCZOS).save(out_dir / f"icon_{sz}x{sz}@2x.png")
PY

if command -v iconutil >/dev/null 2>&1; then
  iconutil -c icns "$ICONSET_DIR" -o "$ICNS_PATH"
  ICON_FLAG=(--icon "$ICNS_PATH")
else
  ICON_FLAG=()
fi

# 2. Bundle with PyInstaller (.app onedir bundle, fast launch & clean macOS permissions)
CTK_DIR="$(python3 -c 'import customtkinter, pathlib; print(pathlib.Path(customtkinter.__file__).parent)')"

pyinstaller \
  --noconfirm \
  --clean \
  --windowed \
  --onedir \
  --name "$APP_NAME" \
  --osx-bundle-identifier "$BUNDLE_ID" \
  --distpath "$DIST_DIR" \
  --workpath "$BUILD_DIR/work" \
  --specpath "$BUILD_DIR/spec" \
  --paths "$ROOT_DIR/app" \
  --add-data "$CTK_DIR:customtkinter" \
  --add-data "$ROOT_DIR/app/studio_app.html:app" \
  --add-data "$ROOT_DIR/app/fleet.example.json:app" \
  --add-data "$ROOT_DIR/app/config.bridge.example.json:app" \
  --add-data "$ROOT_DIR/firmware/esp32_s3_hid/esp32_s3_hid.ino:firmware/esp32_s3_hid" \
  --hidden-import "PIL._tkinter_finder" \
  --hidden-import "objc" \
  --hidden-import "Cocoa" \
  --hidden-import "Foundation" \
  --hidden-import "Quartz" \
  --hidden-import "Vision" \
  --hidden-import "ApplicationServices" \
  --hidden-import "serial" \
  --hidden-import "serial.tools.list_ports" \
  --hidden-import "macos_backend" \
  --hidden-import "macos_mirroring" \
  --hidden-import "esp32_hid" \
  --hidden-import "updater" \
  "${ICON_FLAG[@]}" \
  "$ROOT_DIR/app/main.py"

APP_BUNDLE="$DIST_DIR/${APP_NAME}.app"
PLIST="$APP_BUNDLE/Contents/Info.plist"

# 3. Enrich Info.plist with macOS permission descriptions & version metadata
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString ${VERSION}" "$PLIST" 2>/dev/null || \
  /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string ${VERSION}" "$PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion ${VERSION}" "$PLIST" 2>/dev/null || \
  /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string ${VERSION}" "$PLIST"
/usr/libexec/PlistBuddy -c "Add :LSMinimumSystemVersion string 14.0" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSHighResolutionCapable bool true" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSAppleEventsUsageDescription string Apple Remote Studio uses macOS automation to interact with iPhone Mirroring." "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSScreenCaptureUsageDescription string Apple Remote Studio captures the iPhone Mirroring window for live preview and on-device OCR." "$PLIST" 2>/dev/null || true

# 4. Ad-hoc sign so Apple Silicon macOS launches cleanly
codesign --force --deep --sign - "$APP_BUNDLE" || true

# 5. Create polished drag-and-drop DMG with /Applications symlink
cp -R "$APP_BUNDLE" "$DMG_STAGING/${APP_NAME}.app"
ln -s /Applications "$DMG_STAGING/Applications"
cat > "$DMG_STAGING/READ_ME_FIRST.txt" <<EOF
Apple Remote Studio v${VERSION} for macOS (${ARCH_TAG})
========================================================
1. Drag "Apple Remote.app" into "Applications".
2. First launch on macOS: right-click "Apple Remote.app" -> Open (or System Settings -> Privacy & Security -> Open Anyway).
3. Grant Accessibility + Screen Recording permissions when prompted (1-click buttons inside the App).
4. Inside the App, click "⬆️ Update" anytime to pull new versions directly from GitHub!
EOF

hdiutil create \
  -volname "Apple Remote Studio v${VERSION}" \
  -srcfolder "$DMG_STAGING" \
  -ov \
  -format UDZO \
  "$DMG_PATH"

echo "==> SUCCESS: Built $DMG_PATH"
ls -lh "$DMG_PATH"
