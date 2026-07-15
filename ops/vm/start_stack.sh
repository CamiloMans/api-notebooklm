#!/usr/bin/env bash
set -euo pipefail

ROOT="${NOTEBOOKLM_ROOT:-/opt/api-notebooklm}"
export GCP_PROJECT_ID="${GCP_PROJECT_ID:-myma-496119}"
export NOTEBOOKLM_ENV_FILE="${NOTEBOOKLM_ENV_FILE:-/run/myma-secrets/api-notebooklm.env}"
export IMAGE_TAG="${IMAGE_TAG:?IMAGE_TAG is required}"

"$ROOT/ops/vm/render_runtime_env.sh"
docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.prod.yml" \
  up -d --no-build
