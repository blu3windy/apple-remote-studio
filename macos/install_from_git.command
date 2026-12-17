#!/usr/bin/env bash
# Double-clickable 1-step macOS source setup & auto-update launcher (alternative to .dmg).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

echo "=========================================="
echo "  Apple Remote Studio — macOS Quick Setup"
echo "=========================================="

if [ -d ".git" ] && command -v git >/dev/null 2>&1; then
  echo "-> Checking latest updates from GitHub..."
  git pull --ff-only origin main || true
fi

if [ ! -d ".venv" ]; then
  echo "-> Creating Python virtual environment (.venv)..."
  python3 -m venv .venv
fi

source .venv/bin/activate
echo "-> Installing macOS dependencies..."
python -m pip install --upgrade pip >/dev/null
python -m pip install -r requirements-macos.txt

echo "-> Launching Apple Remote Studio..."
exec python -X utf8 app/main.py --mode bridge
