#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-myma-496119}"
TARGET="${NOTEBOOKLM_ENV_FILE:-/run/myma-secrets/api-notebooklm.env}"
TARGET_DIR="$(dirname "$TARGET")"
TMP_FILE="$(mktemp)"
export CLOUDSDK_CONFIG="${CLOUDSDK_CONFIG:-/run/gcloud-api-notebooklm}"

umask 077
trap 'rm -f "$TMP_FILE"' EXIT
install -d -m 700 "$TARGET_DIR"
install -d -m 700 "$CLOUDSDK_CONFIG"

secret() {
  gcloud secrets versions access latest --project "$PROJECT_ID" --secret "$1"
}

{
  printf 'SUPABASE_URL=%s\n' "$(secret api-notebooklm-supabase-url)"
  printf 'SUPABASE_KEY=%s\n' "$(secret api-notebooklm-supabase-key)"
  printf 'NOTEBOOK_AUTH_ENCRYPTION_KEY=%s\n' "$(secret api-notebooklm-auth-encryption-key)"
} > "$TMP_FILE"

chmod 600 "$TMP_FILE"
mv -f "$TMP_FILE" "$TARGET"
trap - EXIT
