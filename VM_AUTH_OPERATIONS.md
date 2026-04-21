# NotebookLM API Auth Operations for VM

This runbook implements secure re-login without storing Google username/password in your API.

## 1) One-time bootstrap

1. On a trusted machine with browser access, run interactive login:
   ```bash
   notebooklm login
   notebooklm auth check --test --json
   ```
2. Copy the resulting `storage_state.json` to your VM.
3. Install the auth file on VM with strict permissions:
   ```bash
   /opt/notebooklm/ops/vm/install_storage_state.sh /tmp/storage_state.json
   ```
   This enforces:
   - `~/.notebooklm` with mode `700`
   - `~/.notebooklm/storage_state.json` with mode `600`

## 2) Start API in VM

Ensure scripts are executable:

```bash
chmod +x /opt/notebooklm/ops/vm/*.sh
```

```bash
/opt/notebooklm/ops/vm/run_notebooklm_api.sh
```

For systemd, use:
- [`ops/vm/notebooklm-api.service.example`](ops/vm/notebooklm-api.service.example)

## 3) Continuous operation

- Health monitor every few minutes:
  ```bash
  API_BASE_URL=http://127.0.0.1:8000 /opt/notebooklm/ops/vm/auth_monitor.sh
  ```
- Preventive token refresh every few hours:
  ```bash
  API_BASE_URL=http://127.0.0.1:8000 /opt/notebooklm/ops/vm/auth_refresh.sh
  ```

Cron examples:
- [`ops/vm/cron.example`](ops/vm/cron.example)

Exit codes:
- `0`: healthy/success
- `10`: re-auth required (expired cookies)
- `1`: other failure

## 4) Rotation runbook (when cookies expire)

If API returns `401` with `detail.reauth_required=true`:

1. On trusted machine: run `notebooklm login` again.
2. Copy the new `storage_state.json` to VM.
3. Rotate and validate:
   ```bash
   API_BASE_URL=http://127.0.0.1:8000 /opt/notebooklm/ops/vm/rotate_storage_state.sh /tmp/new_storage_state.json
   ```
4. Re-check:
   - `GET /auth/check` should return `200`.

## 5) Auth source modes

The API reports auth mode in both `GET /auth/check` and `POST /auth/refresh`:

- `"auth_source": "file"`:
  - Reads from `~/.notebooklm/storage_state.json`
  - Rotation works without API restart.
- `"auth_source": "env"`:
  - Using `NOTEBOOKLM_AUTH_JSON`
  - Rotation typically needs process restart after secret update.
  - If you run under systemd, restart with `sudo systemctl restart notebooklm-api`.

Also exposed:
- `"restart_required_on_rotation": true|false`

## 6) Security notes

- Never store Google username/password in code, env files, or scripts.
- Keep API private or behind an authenticated gateway.
- Restrict access to auth files and logs.
