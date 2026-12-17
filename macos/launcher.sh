#!/bin/bash
# Apple Remote Studio — self-contained macOS .app launcher (Universal Intel + Apple Silicon).
# Bundled Python 3.12 + FFmpeg + Apple Vision OCR + 1-click GitHub Auto-Update (zero Homebrew needed).
set -euo pipefail

CONTENTS="$(cd "$(dirname "$0")/.." && pwd)"
RES="$CONTENTS/Resources"
case "$(uname -m)" in arm64) RT="arm64" ;; *) RT="x86_64" ;; esac

SUP="$HOME/Library/Application Support/Apple Remote Studio"
RUN="$SUP/code"
DATA="$SUP/data"
LOG="$SUP/agent.log"
PORT="${APPLE_REMOTE_PORT:-18765}"

PY="$RES/runtime/$RT/python/bin/python3"
export PATH="$RES/runtime/$RT/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONNOUSERSITE=1
export APPLE_REMOTE_HOME="$SUP"
export APPLE_REMOTE_DATA_DIR="$DATA"
export APPLE_REMOTE_RUN_DIR="$RUN"
export APPLE_REMOTE_PORT="$PORT"

alert() {
  /usr/bin/osascript -e "display dialog \"$1\" buttons {\"OK\"} default button 1 with title \"Apple Remote Studio\" with icon caution" >/dev/null 2>&1 || true
}

agent_up() {
  /usr/bin/curl -fsS --max-time 2 "http://127.0.0.1:$PORT/status" 2>/dev/null | /usr/bin/grep -q '"v6_macos"'
}

mkdir -p "$DATA" "$RUN"
[ -x "$PY" ] || { alert "Không tìm thấy Python đi kèm cho chip $RT. Hãy tải lại file DMG."; exit 1; }

# 1. Sync bundled code into writable Application Support folder whenever .app version upgrades
VER="$(cat "$RES/AppCode/BUILD_ID" 2>/dev/null || echo 0)"
if [ ! -f "$RUN/.build_id" ] || [ "$(cat "$RUN/.build_id")" != "$VER" ]; then
  if [ -f "$SUP/agent.pid" ]; then
    /bin/kill "$(cat "$SUP/agent.pid")" 2>/dev/null || true
    /bin/sleep 1
  fi
  /usr/bin/rsync -a --delete --exclude data --exclude '.code_sha' "$RES/AppCode/" "$RUN/" || { alert "Không giải nén được dữ liệu ứng dụng."; exit 1; }
  echo "$VER" > "$RUN/.build_id"
  if [ -f "$RES/AppCode/.code_sha" ]; then
    cp "$RES/AppCode/.code_sha" "$RUN/.code_sha"
  fi
fi

# 2. Start local Apple Remote macOS server if not already running
if ! agent_up; then
  if /usr/sbin/lsof -ti "tcp:$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    PORT=18775
    export APPLE_REMOTE_PORT="$PORT"
  fi
  cd "$RUN"
  nohup "$PY" -X utf8 "$RUN/app/macos_headless.py" > "$LOG" 2>&1 < /dev/null &
  echo $! > "$SUP/agent.pid"
  for _ in $(seq 1 40); do
    agent_up && break
    /bin/sleep 0.35
  done
  if ! agent_up; then
    alert "Apple Remote không khởi động được. Xem nhật ký lỗi tại: $LOG"
    exit 1
  fi
fi

# 3. Open Remote Studio UI cleanly (standalone Chrome --app window if Chrome installed, else default browser)
[ -n "${APPLE_REMOTE_NO_OPEN:-}" ] && exit 0
URL="http://127.0.0.1:$PORT/app"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
if [ -x "$CHROME" ]; then
  PROFILE="$SUP/chrome_app_profile"
  mkdir -p "$PROFILE"
  nohup "$CHROME" --app="$URL" --user-data-dir="$PROFILE" --window-size=1220,840 >/dev/null 2>&1 &
else
  /usr/bin/open "$URL"
fi
exit 0
