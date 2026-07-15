# NotebookLM API Auth Operations for VM

This runbook implements user-scoped NotebookLM auth without storing Google
username/password in your API.

## 1) Current VM auth mode

The VM API should receive either:

- `X-Myma-User-JWT`: preferred. The API validates the Supabase user JWT, loads
  the user's encrypted NotebookLM cookies from `notebook_user_credentials`, and
  creates a NotebookLM client for that request.
- `X-NotebookLM-Auth`: legacy fallback. The caller sends the compact auth
  payload returned by `POST /auth/validate-cookies`.

Required VM environment:

```bash
SUPABASE_URL=...
SUPABASE_KEY=...
NOTEBOOK_AUTH_ENCRYPTION_KEY=...
```

## 2) One-time bootstrap for stored credentials

Use the Myma NotebookLM browser extension or the credentials UI to validate
NotebookLM cookies. That stores an encrypted per-user payload in Supabase using
the same `NOTEBOOK_AUTH_ENCRYPTION_KEY` configured in the API.

## 3) Start API in VM

Ensure scripts are executable:

```bash
chmod +x /opt/notebooklm/ops/vm/*.sh
```

```bash
/opt/notebooklm/ops/vm/run_notebooklm_api.sh
```

For systemd, use:
- [`ops/vm/notebooklm-api.service.example`](ops/vm/notebooklm-api.service.example)

## 4) Continuous operation

- Service health does not require user auth:
  ```bash
  curl http://127.0.0.1:8000/health
  ```
- Auth checks require a request auth header:
  ```bash
  curl -H "X-Myma-User-JWT: $SUPABASE_ACCESS_TOKEN" \
    http://127.0.0.1:8000/auth/check
  ```

## 5) Rotation runbook (when cookies expire)

If API returns `401` with `detail.reauth_required=true`:

1. Re-sync NotebookLM cookies from the Myma UI or extension.
2. Re-check with the user's `X-Myma-User-JWT`.

## 6) Auth source modes

The API reports auth mode in both `GET /auth/check` and `POST /auth/refresh`:

- `"auth_source": "stored"`: resolved from `X-Myma-User-JWT` and Supabase.
- `"auth_source": "header"`: resolved from `X-NotebookLM-Auth`.

Also exposed:
- `"restart_required_on_rotation": true|false`

## 6) Security notes

- Never store Google username/password in code, env files, or scripts.
- Keep API private or behind an authenticated gateway.
- Restrict access to auth files and logs.
