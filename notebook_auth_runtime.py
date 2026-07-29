from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path
from typing import Any

from notebooklm import AuthTokens


def storage_state_from_auth_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return domain-aware storage state, including support for legacy v1 payloads."""
    raw_storage_state = payload.get("storage_state")
    if isinstance(raw_storage_state, dict) and isinstance(
        raw_storage_state.get("cookies"), list
    ):
        return copy.deepcopy(raw_storage_state)

    raw_cookies = payload.get("cookies")
    cookies: list[dict[str, Any]] = []
    if isinstance(raw_cookies, dict):
        for raw_name, raw_value in raw_cookies.items():
            name = str(raw_name).strip()
            value = str(raw_value or "")
            if not name or not value:
                continue
            cookies.append(
                {
                    "name": name,
                    "value": value,
                    "domain": ".google.com",
                    "path": "/",
                    "expires": -1,
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                }
            )
    return {"cookies": cookies, "origins": []}


async def auth_tokens_from_storage_state(
    storage_state: dict[str, Any],
    *,
    account_email: str | None = None,
) -> AuthTokens:
    """Load NotebookLM tokens without losing cookie domain/path information."""
    normalized_state = copy.deepcopy(storage_state)
    normalized_state.setdefault("origins", [])
    normalized_email = (account_email or "").strip() or None
    if normalized_email:
        normalized_state["notebooklm"] = {
            "account": {
                "authuser": 0,
                "email": normalized_email,
            }
        }

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            encoding="utf-8",
            delete=False,
        ) as handle:
            json.dump(normalized_state, handle, ensure_ascii=False)
            temp_path = Path(handle.name)

        auth = await AuthTokens.from_storage(temp_path)
        auth.storage_path = None
        return auth
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


async def auth_tokens_from_payload(payload: dict[str, Any]) -> AuthTokens:
    """Create NotebookLM tokens from either a compact v1 or domain-aware v2 payload."""
    return await auth_tokens_from_storage_state(
        storage_state_from_auth_payload(payload),
        account_email=str(payload.get("account_email") or "").strip() or None,
    )
