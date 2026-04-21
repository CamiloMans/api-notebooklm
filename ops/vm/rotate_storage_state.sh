#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "Usage: $0 <new_storage_state.json> [notebooklm_home]" >&2
  exit 2
fi

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_FILE="$1"
NOTEBOOKLM_HOME_DIR="${2:-${NOTEBOOKLM_HOME:-$HOME/.notebooklm}}"
API_BASE_URL="${API_BASE_URL:-http://127.0.0.1:8000}"

"$ROOT_DIR/install_storage_state.sh" "$SOURCE_FILE" "$NOTEBOOKLM_HOME_DIR"

echo "[info] Re-validating API auth/check..."
response_file="$(mktemp)"
code_file="$(mktemp)"
trap 'rm -f "$response_file" "$code_file"' EXIT

curl -sS -o "$response_file" -w "%{http_code}" "$API_BASE_URL/auth/check" > "$code_file"
status_code="$(cat "$code_file")"
cat "$response_file"

if [[ "$status_code" != "200" ]]; then
  echo "[error] API still unhealthy after rotation (HTTP $status_code)." >&2
  exit 1
fi

echo "[ok] Rotation completed and API is healthy."
