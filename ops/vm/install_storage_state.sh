#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "Usage: $0 <storage_state.json> [notebooklm_home]" >&2
  exit 2
fi

SOURCE_FILE="$1"
NOTEBOOKLM_HOME_DIR="${2:-${NOTEBOOKLM_HOME:-$HOME/.notebooklm}}"
TARGET_FILE="$NOTEBOOKLM_HOME_DIR/storage_state.json"
NOTEBOOKLM_BIN="${NOTEBOOKLM_BIN:-notebooklm}"
umask 077

if [[ ! -f "$SOURCE_FILE" ]]; then
  echo "[error] File not found: $SOURCE_FILE" >&2
  exit 1
fi

mkdir -p "$NOTEBOOKLM_HOME_DIR"
chmod 700 "$NOTEBOOKLM_HOME_DIR"
install -m 600 "$SOURCE_FILE" "$TARGET_FILE"

echo "[ok] Installed auth file: $TARGET_FILE"

if command -v "$NOTEBOOKLM_BIN" >/dev/null 2>&1; then
  echo "[info] Running auth validation..."
  NOTEBOOKLM_HOME="$NOTEBOOKLM_HOME_DIR" "$NOTEBOOKLM_BIN" auth check --test --json
else
  echo "[warn] 'notebooklm' not found in PATH. Skipping validation." >&2
fi
