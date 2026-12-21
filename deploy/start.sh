#!/usr/bin/env sh
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export OFFICE_CONFIG="${OFFICE_CONFIG:-$ROOT/config.json}"
export OFFICE_DATA_DIR="${OFFICE_DATA_DIR:-$ROOT/data}"
if [ ! -f "$OFFICE_CONFIG" ]; then
  cp "$ROOT/config.example.json" "$OFFICE_CONFIG"
  echo "[INFO] Created $OFFICE_CONFIG from config.example.json. Review it anytime."
fi
mkdir -p "$OFFICE_DATA_DIR"
exec python3 "$ROOT/hub/office_hub.py"
