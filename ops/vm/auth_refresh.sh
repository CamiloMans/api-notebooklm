#!/usr/bin/env bash
set -euo pipefail

API_BASE_URL="${API_BASE_URL:-http://127.0.0.1:8000}"
CURL_TIMEOUT="${CURL_TIMEOUT:-20}"

response_file="$(mktemp)"
code_file="$(mktemp)"
trap 'rm -f "$response_file" "$code_file"' EXIT

curl -sS -m "$CURL_TIMEOUT" \
  -X POST \
  -o "$response_file" \
  -w "%{http_code}" \
  "$API_BASE_URL/auth/refresh" > "$code_file"

http_code="$(cat "$code_file")"
body="$(cat "$response_file")"

if [[ "$http_code" == "200" ]]; then
  echo "[ok] auth/refresh succeeded"
  echo "$body"
  exit 0
fi

if [[ "$http_code" == "401" ]]; then
  echo "[warn] refresh failed, reauth required"
  echo "$body"
  exit 10
fi

echo "[error] auth/refresh failed with HTTP $http_code"
echo "$body"
exit 1
