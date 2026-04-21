#!/usr/bin/env bash
set -euo pipefail

API_BASE_URL="${API_BASE_URL:-http://127.0.0.1:8000}"
CURL_TIMEOUT="${CURL_TIMEOUT:-20}"

response_file="$(mktemp)"
code_file="$(mktemp)"
trap 'rm -f "$response_file" "$code_file"' EXIT

curl -sS -m "$CURL_TIMEOUT" \
  -o "$response_file" \
  -w "%{http_code}" \
  "$API_BASE_URL/auth/check" > "$code_file"

http_code="$(cat "$code_file")"
body="$(cat "$response_file")"

if [[ "$http_code" == "200" ]]; then
  echo "[ok] auth/check healthy"
  echo "$body"
  exit 0
fi

if [[ "$http_code" == "401" ]]; then
  reauth_required="$(
    BODY="$body" python - <<'PY'
import json
import os

try:
    payload = json.loads(os.environ.get("BODY", "{}"))
except Exception:
    payload = {}

print(str(payload.get("detail", {}).get("reauth_required", False)).lower())
PY
  )"

  if [[ "$reauth_required" == "true" ]]; then
    echo "[warn] reauth required (cookies expired)."
    echo "$body"
    exit 10
  fi
fi

echo "[error] auth/check failed with HTTP $http_code"
echo "$body"
exit 1
