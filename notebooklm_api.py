#!/usr/bin/env python3
"""REST API wrapper for notebooklm-py.

This service exposes NotebookLM operations over HTTP so you can integrate
from any client without using Streamlit directly.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from supabase import Client, create_client

from notebooklm import (
    AuthError,
    ChatError,
    ChatGoal,
    ChatMode,
    ChatResponseParseError,
    ChatResponseLength,
    NetworkError,
    NotebookLMClient,
    NotebookLMError,
    RPCError,
    SharePermission,
    ShareViewLevel,
    SourceProcessingError,
    SourceTimeoutError,
)
from notebooklm.auth import MINIMUM_REQUIRED_COOKIES, _is_allowed_auth_domain
from notebooklm._chat import api as notebooklm_chat_api
from notebooklm.paths import get_storage_path
from notebooklm.types import source_status_to_str
from notebook_auth_runtime import auth_tokens_from_payload, auth_tokens_from_storage_state
from notebook_auth_store import (
    decrypt_payload,
    load_credentials,
    mark_credentials_status,
    store_credentials,
    touch_last_used,
)


NOTEBOOK_AUTH_HEADER = "X-NotebookLM-Auth"
NOTEBOOK_USER_JWT_HEADER = "X-Myma-User-JWT"
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = (
    os.getenv("SUPABASE_KEY", "").strip()
    or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
)
_SUPABASE_CLIENT: Client | None = None
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

CHAT_EMPTY_ANSWER_RECOVERY_DELAYS_SECONDS = (0.0, 0.75, 1.5)

_ORIGINAL_PARSE_STREAMING_CHAT_RESPONSE = notebooklm_chat_api.parse_streaming_chat_response
_SAFE_FRAME_TAG_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


def _safe_frame_tag(value: Any) -> str:
    """Return protocol frame tag when safe, otherwise a generic label."""
    if isinstance(value, str) and _SAFE_FRAME_TAG_PATTERN.fullmatch(value):
        return value
    return "other"


def _shape_name(value: Any) -> str:
    """Return content-free JSON shape name."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return "other"


def _summarize_stream_response_structure(response_text: str) -> dict[str, Any]:
    """Return content-free structural diagnostics for a streamed chat response."""
    normalized = response_text or ""
    has_anti_xssi_prefix = normalized.startswith(")]}'")
    if has_anti_xssi_prefix:
        normalized = normalized[4:]

    lines = normalized.strip().splitlines() if normalized.strip() else []
    line_types = {
        "empty": 0,
        "length_prefix": 0,
        "json_list": 0,
        "json_object": 0,
        "json_scalar": 0,
        "non_json": 0,
    }
    frame_types = {"wrb.fr": 0, "er": 0, "other": 0}
    frame_tag_counts: dict[str, int] = {}
    null_wrb_frame_shapes: list[list[str]] = []
    inner_payload_types = {
        "json_list": 0,
        "json_other": 0,
        "non_json": 0,
        "null": 0,
        "other": 0,
    }

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            line_types["empty"] += 1
            continue
        if line.isdigit():
            line_types["length_prefix"] += 1
            continue

        try:
            decoded = json.loads(line)
        except json.JSONDecodeError:
            line_types["non_json"] += 1
            continue

        if isinstance(decoded, list):
            line_types["json_list"] += 1
            for frame in decoded:
                if not isinstance(frame, list) or not frame:
                    continue
                tag = frame[0]
                safe_tag = _safe_frame_tag(tag)
                frame_tag_counts[safe_tag] = frame_tag_counts.get(safe_tag, 0) + 1
                if tag == "wrb.fr":
                    frame_types["wrb.fr"] += 1
                    inner_payload = frame[2] if len(frame) > 2 else None
                    if inner_payload is None:
                        inner_payload_types["null"] += 1
                        null_wrb_frame_shapes.append([_shape_name(item) for item in frame[:8]])
                    elif isinstance(inner_payload, str):
                        try:
                            inner_decoded = json.loads(inner_payload)
                        except json.JSONDecodeError:
                            inner_payload_types["non_json"] += 1
                        else:
                            inner_type = "json_list" if isinstance(inner_decoded, list) else "json_other"
                            inner_payload_types[inner_type] += 1
                    else:
                        inner_payload_types["other"] += 1
                elif tag == "er":
                    frame_types["er"] += 1
                else:
                    frame_types["other"] += 1
        elif isinstance(decoded, dict):
            line_types["json_object"] += 1
        else:
            line_types["json_scalar"] += 1

    return {
        "total_characters": len(response_text or ""),
        "total_lines": len(lines),
        "has_anti_xssi_prefix": has_anti_xssi_prefix,
        "line_types": line_types,
        "frame_types": frame_types,
        "frame_tag_counts": frame_tag_counts,
        "inner_payload_types": inner_payload_types,
        "null_wrb_frame_shapes": null_wrb_frame_shapes,
    }


def _parse_streaming_chat_response_with_diagnostics(response_text: str) -> Any:
    """Attach safe wire diagnostics when notebooklm-py cannot parse a stream."""
    try:
        return _ORIGINAL_PARSE_STREAMING_CHAT_RESPONSE(response_text)
    except ChatResponseParseError as exc:
        diagnostics = _summarize_stream_response_structure(response_text)
        setattr(exc, "stream_diagnostics", diagnostics)
        logger.error(
            "NotebookLM chat stream parse failure: %s",
            json.dumps(diagnostics, sort_keys=True),
        )
        raise


notebooklm_chat_api.parse_streaming_chat_response = _parse_streaming_chat_response_with_diagnostics


def _tagged_section_characters(text: str, tag: str) -> int:
    """Count characters inside a simple XML-like section without logging content."""
    start_marker = f"<{tag}>"
    end_marker = f"</{tag}>"
    _, separator, remainder = text.partition(start_marker)
    if not separator:
        return 0
    section, separator, _ = remainder.partition(end_marker)
    if not separator:
        return 0
    return len(section.strip())


def _build_chat_request_metrics(question: str) -> dict[str, int]:
    """Build safe character-count metrics for chat requests from the Adenda flow."""
    return {
        "question_characters": len(question),
        "requerimiento_characters": _tagged_section_characters(question, "REQUERIMIENTO"),
        "encuadre_characters": _tagged_section_characters(question, "ENCUADRE"),
    }


class CreateNotebookRequest(BaseModel):
    """Input payload to create a notebook."""

    title: str = Field(min_length=1, description="Notebook title")


class AddUrlRequest(BaseModel):
    """Input payload to add URL source."""

    url: str = Field(min_length=1, description="Source URL")
    wait_timeout: float = Field(default=300.0, gt=0)
    wait_for_processing: bool = True


class ValidateCookiesRequest(BaseModel):
    """Input payload to validate pasted NotebookLM/Google cookies."""

    cookies_text: str = Field(min_length=1, description="Raw Netscape cookie text or Playwright storage JSON")


class AskRequest(BaseModel):
    """Input payload for notebook chat."""

    question: str | None = Field(default=None, min_length=1)
    prompt: str | None = Field(default=None, min_length=1)
    conversation_id: str | None = None
    conversationId: str | None = None

    def resolved_question(self) -> str:
        """Return chat question supporting legacy payload aliases."""
        candidate = self.question or self.prompt or ""
        final_question = candidate.strip()
        if not final_question:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": "validation_error",
                    "message": "Debes enviar 'question' (o alias legacy 'prompt').",
                },
            )
        return final_question

    def resolved_conversation_id(self) -> str | None:
        """Normalize conversation id aliases from different clients."""
        return self.conversation_id or self.conversationId


class ShareSetPublicRequest(BaseModel):
    """Input payload to enable/disable public notebook sharing."""

    public: bool


class ShareSetViewLevelRequest(BaseModel):
    """Input payload to define what viewers can access."""

    view_level: Literal["full_notebook", "chat_only"] = Field(
        description="Viewer scope for shared notebooks."
    )


class ShareAddUserRequest(BaseModel):
    """Input payload to share notebook with a specific user."""

    email: str = Field(min_length=3, description="Target user email")
    permission: Literal["viewer", "editor"] = Field(default="viewer")
    notify: bool = True
    welcome_message: str = ""


class ShareUpdateUserRequest(BaseModel):
    """Input payload to update an existing shared user's permission."""

    permission: Literal["viewer", "editor"]


class CustomizeNotebookRequest(BaseModel):
    """Input payload to customize notebook chat behavior."""

    mode: Literal["default", "learning_guide", "learning-guide", "concise", "detailed"] | None = (
        Field(
            default=None,
            description="Predefined chat mode for the notebook.",
        )
    )
    persona: str | None = Field(
        default=None,
        min_length=1,
        max_length=10000,
        description="Custom chat persona/instructions.",
    )
    custom_prompt: str | None = Field(
        default=None,
        min_length=1,
        max_length=10000,
        description="Alias for persona.",
    )
    instructions: str | None = Field(
        default=None,
        min_length=1,
        max_length=10000,
        description="Alias for persona.",
    )
    response_length: Literal["default", "longer", "shorter"] | None = Field(
        default=None,
        description="Notebook chat response verbosity.",
    )

    def resolved_persona(self) -> str | None:
        """Normalize supported persona aliases."""
        candidates = [
            value.strip()
            for value in (self.persona, self.custom_prompt, self.instructions)
            if value is not None and value.strip()
        ]
        if len(set(candidates)) > 1:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": "validation_error",
                    "message": "Usa solo una instruccion personalizada: persona, custom_prompt o instructions.",
                },
            )
        return candidates[0] if candidates else None

    def ensure_has_changes(self) -> None:
        """Reject requests that do not change any customization setting."""
        if self.mode or self.response_length or self.resolved_persona():
            return
        raise HTTPException(
            status_code=422,
            detail={
                "error_type": "validation_error",
                "message": "Debes enviar mode, response_length o persona.",
            },
        )


app = FastAPI(
    title="NotebookLM Local API",
    version="1.3.0",
    description="HTTP API around notebooklm-py for notebooks, sources, chat, and sharing.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _source_payload(source: Any) -> dict[str, Any]:
    """Convert notebooklm Source object to JSON payload."""
    return {
        "id": source.id,
        "title": source.title,
        "kind": str(source.kind),
        "status": int(source.status),
        "status_text": source_status_to_str(source.status),
    }


def _auth_source(notebook_auth: dict[str, Any] | None = None) -> str:
    """Detect the auth source used by this request."""
    if _is_stored_notebook_credentials_payload(notebook_auth):
        return "stored"
    if notebook_auth:
        return "header"
    if os.environ.get("NOTEBOOKLM_AUTH_JSON", "").strip():
        return "env"
    return "file"


def _auth_error_detail(message: str) -> dict[str, Any]:
    """Standard auth error response to drive client-side re-login flow."""
    return {
        "error_type": "authentication_error",
        "reauth_required": True,
        "message": message,
        "next_step": f"Envia {NOTEBOOK_USER_JWT_HEADER} con credenciales sincronizadas o valida cookies NotebookLM para obtener {NOTEBOOK_AUTH_HEADER}.",
    }


def _looks_like_auth_error(message: str) -> bool:
    """Detect auth-related errors raised as generic exceptions."""
    lower = message.lower()
    auth_markers = (
        "auth",
        "unauthorized",
        "login",
        "storage_state.json",
        "401",
        "redirect",
        "session expired",
    )
    return any(marker in lower for marker in auth_markers)


def _looks_like_permission_error(message: str) -> bool:
    """Detect permission/authorization errors unrelated to login validity."""
    lower = message.lower()
    permission_markers = (
        "forbidden",
        "permission",
        "not allowed",
        "not permitted",
        "access denied",
        "workspace enterprise",
        "workspace for education",
        "public sharing is only enabled",
        "disabled",
        "403",
    )
    return any(marker in lower for marker in permission_markers)


def _parse_share_permission(value: str) -> SharePermission:
    """Map API payload permission string to notebooklm enum."""
    mapping = {
        "viewer": SharePermission.VIEWER,
        "editor": SharePermission.EDITOR,
    }
    return mapping[value]


def _parse_share_view_level(value: str) -> ShareViewLevel:
    """Map API payload view level string to notebooklm enum."""
    mapping = {
        "full_notebook": ShareViewLevel.FULL_NOTEBOOK,
        "chat_only": ShareViewLevel.CHAT_ONLY,
    }
    return mapping[value]


def _parse_chat_mode(value: str) -> ChatMode:
    """Map API payload chat mode string to notebooklm enum."""
    mapping = {
        "default": ChatMode.DEFAULT,
        "learning_guide": ChatMode.LEARNING_GUIDE,
        "learning-guide": ChatMode.LEARNING_GUIDE,
        "concise": ChatMode.CONCISE,
        "detailed": ChatMode.DETAILED,
    }
    return mapping[value]


def _chat_mode_defaults(mode: ChatMode | None) -> tuple[ChatGoal | None, ChatResponseLength | None]:
    """Return goal and length implied by a predefined chat mode."""
    if mode is None:
        return None, None

    mapping = {
        ChatMode.DEFAULT: (ChatGoal.DEFAULT, ChatResponseLength.DEFAULT),
        ChatMode.LEARNING_GUIDE: (ChatGoal.LEARNING_GUIDE, ChatResponseLength.LONGER),
        ChatMode.CONCISE: (ChatGoal.DEFAULT, ChatResponseLength.SHORTER),
        ChatMode.DETAILED: (ChatGoal.DEFAULT, ChatResponseLength.LONGER),
    }
    return mapping[mode]


def _parse_response_length(value: str | None) -> ChatResponseLength | None:
    """Map API payload response length string to notebooklm enum."""
    if value is None:
        return None
    mapping = {
        "default": ChatResponseLength.DEFAULT,
        "longer": ChatResponseLength.LONGER,
        "shorter": ChatResponseLength.SHORTER,
    }
    return mapping[value]


def _validate_email(email: str) -> str:
    """Basic email format validation without extra dependencies."""
    cleaned = email.strip()
    if "@" not in cleaned:
        raise HTTPException(
            status_code=400,
            detail={
                "error_type": "validation_error",
                "message": "email debe tener formato valido (ej: usuario@dominio.com).",
            },
        )
    local, _, domain = cleaned.partition("@")
    if not local or "." not in domain:
        raise HTTPException(
            status_code=400,
            detail={
                "error_type": "validation_error",
                "message": "email debe tener formato valido (ej: usuario@dominio.com).",
            },
        )
    return cleaned


def _share_status_payload(status: Any) -> dict[str, Any]:
    """Convert notebooklm ShareStatus object to JSON payload."""
    users = [
        {
            "email": user.email,
            "permission": user.permission.name.lower(),
            "display_name": user.display_name,
            "avatar_url": user.avatar_url,
        }
        for user in status.shared_users
    ]
    return {
        "notebook_id": status.notebook_id,
        "is_public": status.is_public,
        "access": status.access.name.lower(),
        "view_level": status.view_level.name.lower(),
        "share_url": status.share_url,
        "shared_users": users,
    }


def _base64url_decode_to_json(value: str) -> dict[str, Any]:
    """Decode a base64url JSON payload."""
    normalized_value = value.strip()
    if not normalized_value:
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} no puede venir vacio.")

    padding = "=" * (-len(normalized_value) % 4)
    try:
        decoded = base64.urlsafe_b64decode(f"{normalized_value}{padding}".encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} no tiene un base64url valido.") from exc

    try:
        payload = json.loads(decoded.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} no contiene un JSON valido.") from exc

    if not isinstance(payload, dict):
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} debe contener un objeto JSON.")
    return payload


def _normalize_compact_auth_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate v1/v2 auth payloads received from headers or encrypted storage."""
    version = payload.get("version")
    if version not in (1, 2):
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} debe tener version=1 o version=2.")

    raw_cookies = payload.get("cookies")
    if not isinstance(raw_cookies, dict):
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} debe incluir un objeto 'cookies'.")

    cookies: dict[str, str] = {}
    for raw_name, raw_value in raw_cookies.items():
        name = str(raw_name).strip()
        value = str(raw_value).strip()
        if name and value:
            cookies[name] = value

    missing_required = sorted(MINIMUM_REQUIRED_COOKIES - set(cookies.keys()))
    if missing_required:
        raise ValueError(
            f"{NOTEBOOK_AUTH_HEADER} no incluye cookies obligatorias: {', '.join(missing_required)}."
        )

    cookie_names = [
        str(name).strip()
        for name in payload.get("cookie_names", [])
        if str(name).strip()
    ]
    cookie_domains = [
        str(domain).strip()
        for domain in payload.get("cookie_domains", [])
        if str(domain).strip()
    ]

    if not cookie_names:
        cookie_names = sorted(cookies.keys())

    normalized_payload: dict[str, Any] = {
        "version": version,
        "cookies": cookies,
        "cookie_names": cookie_names,
        "cookie_domains": sorted(set(cookie_domains)),
    }

    if version == 2:
        raw_storage_state = payload.get("storage_state")
        if not isinstance(raw_storage_state, dict) or not isinstance(
            raw_storage_state.get("cookies"), list
        ):
            raise ValueError(
                f"{NOTEBOOK_AUTH_HEADER} version=2 debe incluir storage_state.cookies."
            )

        storage_cookies = [
            dict(cookie)
            for cookie in raw_storage_state["cookies"]
            if isinstance(cookie, dict)
            and str(cookie.get("name") or "").strip()
            and str(cookie.get("value") or "")
        ]
        storage_cookie_names = {
            str(cookie.get("name") or "").strip() for cookie in storage_cookies
        }
        missing_storage_cookies = sorted(
            MINIMUM_REQUIRED_COOKIES - storage_cookie_names
        )
        if missing_storage_cookies:
            raise ValueError(
                f"{NOTEBOOK_AUTH_HEADER} storage_state no incluye cookies obligatorias: "
                + ", ".join(missing_storage_cookies)
                + "."
            )

        raw_origins = raw_storage_state.get("origins")
        normalized_payload["storage_state"] = {
            "cookies": storage_cookies,
            "origins": list(raw_origins) if isinstance(raw_origins, list) else [],
        }
        normalized_payload["account_email"] = (
            str(payload.get("account_email") or "").strip() or None
        )

    return normalized_payload


def _parse_netscape_cookies_text(raw_text: str) -> dict[str, Any]:
    """Parse Netscape cookie text into Playwright-like storage state."""
    cookies: list[dict[str, Any]] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue

        parts = line.split("\t")
        if len(parts) != 7:
            continue

        domain, include_subdomains, cookie_path, secure_flag, expires, name, value = parts
        normalized_domain = domain.strip()
        if not normalized_domain or not str(name).strip():
            continue

        try:
            expires_value = int(str(expires).strip())
        except (TypeError, ValueError):
            expires_value = -1

        cookies.append(
            {
                "name": str(name).strip(),
                "value": str(value),
                "domain": normalized_domain,
                "path": cookie_path.strip() or "/",
                "expires": expires_value,
                "httpOnly": http_only,
                "secure": secure_flag.strip().upper() == "TRUE",
                "sameSite": "Lax",
                "includeSubdomains": include_subdomains.strip().upper() == "TRUE",
            }
        )

    return {"cookies": cookies, "origins": []}


def _normalize_storage_state_from_text(raw_text: str) -> tuple[dict[str, Any], str]:
    """Detect cookie format and normalize it to Playwright storage state."""
    cleaned_text = raw_text.strip()
    if not cleaned_text:
        raise ValueError("Debes pegar cookies antes de validarlas.")

    try:
        parsed_json = json.loads(cleaned_text)
    except json.JSONDecodeError:
        storage_state = _parse_netscape_cookies_text(cleaned_text)
        if not storage_state["cookies"]:
            raise ValueError(
                "No se pudo interpretar el texto pegado como cookies Netscape ni como storage JSON."
            ) from None
        return storage_state, "netscape_text"

    if isinstance(parsed_json, dict) and isinstance(parsed_json.get("cookies"), list):
        return {
            "cookies": list(parsed_json.get("cookies") or []),
            "origins": list(parsed_json.get("origins") or []),
        }, "playwright_storage_json"

    raise ValueError(
        "El JSON pegado no tiene formato valido. Se esperaba un storage state con la clave 'cookies'."
    )


def _select_auth_cookies_from_storage(storage_state: dict[str, Any]) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Select effective auth cookies using notebooklm-py domain rules."""
    cookies: dict[str, str] = {}
    cookie_domains: dict[str, str] = {}

    for cookie in storage_state.get("cookies", []):
        if not isinstance(cookie, dict):
            continue

        domain = str(cookie.get("domain", "")).strip()
        name = str(cookie.get("name", "")).strip()
        value = str(cookie.get("value", ""))
        if not _is_allowed_auth_domain(domain) or not name or not value:
            continue

        is_base_domain = domain == ".google.com"
        if name not in cookies or is_base_domain:
            cookies[name] = value
            cookie_domains[name] = domain

    missing_required = sorted(MINIMUM_REQUIRED_COOKIES - set(cookies.keys()))
    return cookies, cookie_domains, missing_required


def _allowed_cookie_domains_from_storage(storage_state: dict[str, Any]) -> list[str]:
    """Return unique allowed Google cookie domains present in the pasted input."""
    domains = {
        str(cookie.get("domain", "")).strip()
        for cookie in storage_state.get("cookies", [])
        if isinstance(cookie, dict) and _is_allowed_auth_domain(str(cookie.get("domain", "")).strip())
    }
    return sorted(domain for domain in domains if domain)


def _build_compact_auth_payload_from_storage(storage_state: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Build compact auth payload and return any missing required cookies."""
    cookies, cookie_domains_by_name, missing_required = _select_auth_cookies_from_storage(storage_state)
    payload = {
        "version": 1,
        "cookies": cookies,
        "cookie_names": sorted(cookies.keys()),
        "cookie_domains": sorted(set(cookie_domains_by_name.values())),
    }
    return payload, missing_required


def get_supabase_client() -> Client:
    """Return a singleton Supabase client for user-scoped NotebookLM credentials."""
    global _SUPABASE_CLIENT
    if _SUPABASE_CLIENT is None:
        if not SUPABASE_URL or not SUPABASE_KEY:
            raise RuntimeError("SUPABASE_URL/SUPABASE_KEY no configurados.")
        _SUPABASE_CLIENT = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _SUPABASE_CLIENT


def _resolve_user_id_from_jwt(
    raw_jwt: str | None,
    *,
    raise_if_missing: bool,
) -> str | None:
    """Validate a Myma Supabase JWT and return its user id."""
    normalized_jwt = (raw_jwt or "").strip()
    if normalized_jwt.lower().startswith("bearer "):
        normalized_jwt = normalized_jwt.split(" ", 1)[1].strip()

    if not normalized_jwt:
        if raise_if_missing:
            raise HTTPException(
                status_code=401,
                detail=f"Falta header {NOTEBOOK_USER_JWT_HEADER} valido.",
            )
        return None

    try:
        user_response = get_supabase_client().auth.get_user(normalized_jwt)
        user = getattr(user_response, "user", None)
        user_id = str(getattr(user, "id", "") or "").strip()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=401,
            detail="No fue posible validar la sesion del usuario.",
        ) from exc

    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="No fue posible identificar al usuario autenticado.",
        )
    return user_id


def _is_stored_notebook_credentials_payload(notebook_auth: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(notebook_auth, dict)
        and str(notebook_auth.get("_credentials_source") or "").strip() == "stored"
        and str(notebook_auth.get("_credentials_user_id") or "").strip()
    )


def _stored_notebook_credentials_user_id(notebook_auth: dict[str, Any] | None) -> str:
    if not _is_stored_notebook_credentials_payload(notebook_auth):
        return ""
    return str(notebook_auth.get("_credentials_user_id") or "").strip()


def _touch_stored_notebook_credentials(notebook_auth: dict[str, Any] | None) -> None:
    user_id = _stored_notebook_credentials_user_id(notebook_auth)
    if not user_id:
        return
    try:
        touch_last_used(get_supabase_client(), user_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[notebook-auth] No se pudo actualizar last_used_at para {user_id}: {exc}")


def _is_notebook_auth_failure(exc: Exception) -> bool:
    if isinstance(exc, AuthError):
        return True

    message = str(exc).strip().lower()
    if not message:
        return False

    auth_markers = (
        "accounts.google.com",
        "auth notebooklm",
        "cookie sid",
        "cookies notebooklm",
        "expirada",
        "expired",
        "failed to fetch tokens",
        "invalid notebooklm credentials",
        "login",
        "no fue posible validar la sesion",
        "no incluye la cookie sid",
        "sesion notebooklm",
        "unauthorized",
    )
    return any(marker in message for marker in auth_markers)


def _mark_stored_notebook_credentials_failure(
    notebook_auth: dict[str, Any] | None,
    exc: Exception,
) -> None:
    user_id = _stored_notebook_credentials_user_id(notebook_auth)
    if not user_id:
        return

    message = str(exc).strip() or exc.__class__.__name__
    next_status = "expired" if _is_notebook_auth_failure(exc) else "valid"
    try:
        mark_credentials_status(
            get_supabase_client(),
            user_id,
            status=next_status,
            last_error=message,
            increment_failure=True,
            event_type="operation_failure",
            event_source="notebook_operation",
            event_ok=False,
        )
    except Exception as mark_exc:  # noqa: BLE001
        print(f"[notebook-auth] No se pudo actualizar estado de credenciales para {user_id}: {mark_exc}")


def _decode_stored_notebook_auth_payload(row: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Decrypt a stored NotebookLM credential row and tag it as user-scoped auth."""
    payload = decrypt_payload(str(row.get("payload_enc") or ""))
    if not isinstance(payload, dict):
        raise ValueError("Las credenciales NotebookLM guardadas tienen un formato invalido.")
    normalized_payload = _normalize_compact_auth_payload(payload)
    normalized_payload["_credentials_source"] = "stored"
    normalized_payload["_credentials_user_id"] = user_id
    return normalized_payload


def get_notebook_auth_payload(
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
    x_myma_user_jwt: str | None = Header(default=None, alias=NOTEBOOK_USER_JWT_HEADER),
) -> dict[str, Any] | None:
    """Resolve NotebookLM auth, preferring stored credentials for the Myma user JWT."""
    has_explicit_auth = bool(x_notebooklm_auth and x_notebooklm_auth.strip())
    user_id: str | None = None

    if x_myma_user_jwt and x_myma_user_jwt.strip():
        try:
            user_id = _resolve_user_id_from_jwt(x_myma_user_jwt, raise_if_missing=False)
        except HTTPException:
            if not has_explicit_auth:
                raise

    if user_id:
        try:
            credentials_row = load_credentials(get_supabase_client(), user_id)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=500,
                detail=f"No se pudieron cargar las credenciales NotebookLM del usuario: {exc}",
            ) from exc

        if credentials_row and str(credentials_row.get("status") or "").strip() == "valid":
            try:
                return _decode_stored_notebook_auth_payload(credentials_row, user_id)
            except ValueError as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"No se pudieron decodificar las credenciales NotebookLM guardadas: {exc}",
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500,
                    detail=f"No se pudo abrir el almacenamiento cifrado de NotebookLM: {exc}",
                ) from exc

    if has_explicit_auth:
        try:
            return _normalize_compact_auth_payload(_base64url_decode_to_json(x_notebooklm_auth or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return None


async def _create_client_from_notebook_auth(
    notebook_auth: dict[str, Any] | None,
    timeout: float | None = None,
) -> NotebookLMClient:
    """Create NotebookLM client from per-request auth. Server-side file storage disabled."""
    resolved_timeout = timeout if timeout is not None else 30.0
    if not notebook_auth:
        raise HTTPException(
            status_code=401,
            detail=_auth_error_detail(
                f"Falta {NOTEBOOK_USER_JWT_HEADER} con credenciales sincronizadas o header {NOTEBOOK_AUTH_HEADER}."
            ),
        )

    try:
        auth_payload = _normalize_compact_auth_payload(notebook_auth)
        auth = await auth_tokens_from_payload(auth_payload)
        _touch_stored_notebook_credentials(notebook_auth)
    except Exception as exc:  # noqa: BLE001
        _mark_stored_notebook_credentials_failure(notebook_auth, exc)
        raise

    return NotebookLMClient(auth, timeout=resolved_timeout)


async def _create_client_from_header_auth(
    header_auth: str | None,
    timeout: float | None = None,
) -> NotebookLMClient:
    """Backward-compatible helper for tests and legacy callers."""
    if not (header_auth and header_auth.strip()):
        return await _create_client_from_notebook_auth(None, timeout=timeout)
    auth_payload = _normalize_compact_auth_payload(_base64url_decode_to_json(header_auth))
    return await _create_client_from_notebook_auth(auth_payload, timeout=timeout)


def _to_http_error(exc: Exception) -> HTTPException:
    """Map notebooklm errors to consistent HTTP errors."""
    if isinstance(exc, HTTPException):
        return exc

    message = str(exc).strip() or exc.__class__.__name__
    lower = message.lower()

    if isinstance(exc, FileNotFoundError):
        if "storage_state.json" in lower or "notebooklm login" in lower:
            return HTTPException(
                status_code=401,
                detail=_auth_error_detail(
                    "No hay sesion autenticada. Sincroniza cookies NotebookLM y vuelve a intentar."
                ),
            )
        return HTTPException(
            status_code=404,
            detail={"error_type": "file_not_found", "message": message},
        )

    if isinstance(exc, AuthError):
        return HTTPException(
            status_code=401,
            detail=_auth_error_detail(
                "La sesion de NotebookLM expiro o no es valida. Vuelve a sincronizar cookies NotebookLM."
            ),
        )

    if isinstance(exc, SourceTimeoutError):
        return HTTPException(
            status_code=504,
            detail={
                "error_type": "source_timeout",
                "message": "La fuente demoro demasiado en procesar.",
            },
        )

    if isinstance(exc, SourceProcessingError):
        return HTTPException(
            status_code=422,
            detail={
                "error_type": "source_processing_error",
                "message": "NotebookLM no pudo procesar la fuente.",
            },
        )

    if isinstance(exc, ChatResponseParseError):
        detail: dict[str, Any] = {
            "error_type": "chat_response_parse_error",
            "message": message,
            "retryable": True,
        }
        stream_diagnostics = getattr(exc, "stream_diagnostics", None)
        if isinstance(stream_diagnostics, dict):
            detail["stream_diagnostics"] = stream_diagnostics
        return HTTPException(
            status_code=502,
            detail=detail,
        )

    if isinstance(exc, ChatError):
        if _looks_like_auth_error(message):
            return HTTPException(
                status_code=401,
                detail=_auth_error_detail(message),
            )
        if "rate limit" in lower or "too many requests" in lower:
            return HTTPException(
                status_code=429,
                detail={
                    "error_type": "chat_rate_limited",
                    "message": message,
                    "retryable": True,
                },
                headers={"Retry-After": "5"},
            )
        return HTTPException(
            status_code=502,
            detail={
                "error_type": "chat_error",
                "message": message,
                "retryable": True,
            },
        )

    if isinstance(exc, NetworkError):
        return HTTPException(
            status_code=503,
            detail={
                "error_type": "notebooklm_network_error",
                "message": message,
                "retryable": True,
            },
        )

    if isinstance(exc, RPCError):
        if _looks_like_auth_error(message):
            return HTTPException(
                status_code=401,
                detail=_auth_error_detail(message),
            )
        if _looks_like_permission_error(message):
            return HTTPException(
                status_code=403,
                detail={"error_type": "permission_error", "message": message},
            )
        return HTTPException(
            status_code=502,
            detail={"error_type": "rpc_error", "message": message},
        )

    if isinstance(exc, ValueError):
        if _looks_like_auth_error(message):
            return HTTPException(
                status_code=401,
                detail=_auth_error_detail(message),
            )
        return HTTPException(
            status_code=400,
            detail={"error_type": "configuration_error", "message": message},
        )

    if isinstance(exc, NotebookLMError):
        return HTTPException(
            status_code=502,
            detail={
                "error_type": "notebooklm_error",
                "message": message,
                "retryable": True,
            },
        )

    return HTTPException(
        status_code=500,
        detail={"error_type": "unexpected_error", "message": message},
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    """Health endpoint for container/service checks."""
    return {"ok": True, "service": "notebooklm-api"}


@app.post("/auth/validate-cookies")
async def validate_cookies(
    body: ValidateCookiesRequest,
    x_myma_user_jwt: str | None = Header(default=None, alias=NOTEBOOK_USER_JWT_HEADER),
) -> dict[str, Any]:
    """Validate pasted cookies and return compact auth payload for future requests."""
    try:
        storage_state, format_detected = _normalize_storage_state_from_text(body.cookies_text)
        auth_payload, missing_required = _build_compact_auth_payload_from_storage(storage_state)
        cookie_domains = _allowed_cookie_domains_from_storage(storage_state)

        if missing_required:
            return {
                "ok": False,
                "message": (
                    "Faltan cookies obligatorias para autenticar en NotebookLM: "
                    + ", ".join(missing_required)
                ),
                "format_detected": format_detected,
                "cookie_domains": cookie_domains,
                "selected_cookie_names": auth_payload["cookie_names"],
                "missing_required_cookies": missing_required,
                "token_fetch_ok": False,
                "auth_payload": None,
            }

        await auth_tokens_from_storage_state(storage_state)
        credentials_stored = False
        if x_myma_user_jwt and x_myma_user_jwt.strip():
            user_id = _resolve_user_id_from_jwt(x_myma_user_jwt, raise_if_missing=True)
            if user_id:
                store_credentials(get_supabase_client(), user_id, auth_payload, status="valid")
                credentials_stored = True

        return {
            "ok": True,
            "message": "Cookies validas para NotebookLM.",
            "format_detected": format_detected,
            "cookie_domains": cookie_domains,
            "selected_cookie_names": auth_payload["cookie_names"],
            "missing_required_cookies": [],
            "token_fetch_ok": True,
            "credentials_stored": credentials_stored,
            "auth_payload": auth_payload,
        }
    except Exception as exc:  # noqa: BLE001
        message = str(exc).strip() or "No se pudieron validar las cookies."
        return {
            "ok": False,
            "message": message,
            "format_detected": "unknown",
            "cookie_domains": [],
            "selected_cookie_names": [],
            "missing_required_cookies": [],
            "token_fetch_ok": False,
            "auth_payload": None,
        }


@app.get("/auth/check")
async def auth_check(
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Validate authentication and connectivity."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            notebooks = await client.notebooks.list()

        auth_source = _auth_source(notebook_auth)
        return {
            "ok": True,
            "auth_source": auth_source,
            "storage_path": str(get_storage_path()),
            "restart_required_on_rotation": auth_source == "env",
            "notebooks_count": len(notebooks),
        }
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/auth/refresh")
async def auth_refresh(
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Refresh CSRF/session tokens without re-running browser login."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            tokens = await client.refresh_auth()

        auth_source = _auth_source(notebook_auth)
        return {
            "ok": True,
            "refreshed": True,
            "auth_source": auth_source,
            "restart_required_on_rotation": auth_source == "env",
            "csrf_token_length": len(tokens.csrf_token),
            "session_id_length": len(tokens.session_id),
        }
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.get("/notebooks")
async def list_notebooks(
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """List notebooks available in the authenticated account."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            notebooks = await client.notebooks.list()

        payload = [{"id": nb.id, "title": nb.title} for nb in notebooks]
        return {"ok": True, "items": payload}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks")
async def create_notebook(
    body: CreateNotebookRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Create a new notebook."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            notebook = await client.notebooks.create(body.title)

        return {
            "ok": True,
            "item": {"id": notebook.id, "title": notebook.title},
        }
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.get("/notebooks/{notebook_id}/sources")
async def list_sources(
    notebook_id: str,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """List notebook sources."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            sources = await client.sources.list(notebook_id)

        return {"ok": True, "items": [_source_payload(src) for src in sources]}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/sources/url")
async def add_source_url(
    notebook_id: str,
    body: AddUrlRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Add URL source to a notebook."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            source = await client.sources.add_url(
                notebook_id,
                body.url,
                wait=body.wait_for_processing,
                wait_timeout=body.wait_timeout,
            )

        return {"ok": True, "item": _source_payload(source)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/sources/file")
async def add_source_file(
    notebook_id: str,
    file: UploadFile = File(...),
    wait_timeout: float = Form(300.0),
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Upload and add file source to a notebook."""
    if wait_timeout <= 0:
        raise HTTPException(
            status_code=400,
            detail={
                "error_type": "validation_error",
                "message": "wait_timeout debe ser mayor que 0.",
            },
        )

    temp_dir: Path | None = None
    temp_path: Path | None = None
    try:
        original_name = Path((file.filename or "").strip()).name
        if not original_name or original_name in {".", ".."}:
            original_name = "upload.bin"

        temp_dir = Path(tempfile.mkdtemp(prefix="notebooklm-upload-"))
        temp_path = temp_dir / original_name

        with temp_path.open("wb") as temp_file:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                temp_file.write(chunk)

        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            source = await client.sources.add_file(
                notebook_id,
                temp_path,
                wait=True,
                wait_timeout=wait_timeout,
            )

        return {"ok": True, "item": _source_payload(source)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc
    finally:
        await file.close()
        if temp_dir and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


def _normalize_chat_question(value: str) -> str:
    """Normalize a chat question for exact history matching."""
    return " ".join(value.split()).casefold()


async def _recover_chat_answer_from_history(
    client: NotebookLMClient,
    *,
    notebook_id: str,
    question: str,
    conversation_id: str | None,
) -> str:
    """Recover an answer that was persisted despite an empty streamed response.

    NotebookLM can record a completed turn while its streamed response contains
    no extractable answer. Polling the same conversation avoids submitting the
    question again and therefore avoids duplicate turns.
    """
    normalized_conversation_id = str(conversation_id or "").strip()
    if not normalized_conversation_id:
        return ""

    normalized_question = _normalize_chat_question(question)
    for delay_seconds in CHAT_EMPTY_ANSWER_RECOVERY_DELAYS_SECONDS:
        if delay_seconds:
            await asyncio.sleep(delay_seconds)

        try:
            history = await client.chat.get_history(
                notebook_id,
                limit=4,
                conversation_id=normalized_conversation_id,
            )
        except NotebookLMError as exc:
            logger.warning(
                "No se pudo consultar el historial para recuperar una respuesta vacia: %s",
                exc,
            )
            continue

        for history_question, history_answer in reversed(history):
            if _normalize_chat_question(str(history_question)) != normalized_question:
                continue
            answer = str(history_answer or "").strip()
            if answer:
                logger.info(
                    "Respuesta de chat recuperada desde el historial (notebook=%s)",
                    notebook_id,
                )
                return answer

    return ""


async def _recover_chat_answer_after_parse_error(
    client: NotebookLMClient,
    *,
    notebook_id: str,
    question: str,
    conversation_id: str | None,
) -> tuple[str, str | None]:
    """Recover a server-persisted answer after streamed response parsing failed."""
    resolved_conversation_id = str(conversation_id or "").strip() or None
    if resolved_conversation_id is None:
        try:
            resolved_conversation_id = await client.chat.get_conversation_id(notebook_id)
        except NotebookLMError as exc:
            logger.warning(
                "No se pudo resolver conversation_id tras error de parseo: %s",
                exc,
            )
            return "", None

    answer = await _recover_chat_answer_from_history(
        client,
        notebook_id=notebook_id,
        question=question,
        conversation_id=resolved_conversation_id,
    )
    return answer, resolved_conversation_id


@app.post("/notebooks/{notebook_id}/chat")
async def ask(
    notebook_id: str,
    body: AskRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Ask a question against a notebook and optional conversation."""
    try:
        final_question = body.resolved_question()
        final_conversation_id = body.resolved_conversation_id()
        request_metrics = _build_chat_request_metrics(final_question)
        logger.info(
            "NotebookLM chat request metrics: %s",
            json.dumps(
                {
                    **request_metrics,
                    "has_conversation_id": bool(final_conversation_id),
                },
                sort_keys=True,
            ),
        )
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            result = None
            resolved_conversation_id = final_conversation_id
            try:
                result = await client.chat.ask(
                    notebook_id,
                    final_question,
                    conversation_id=final_conversation_id,
                )
            except ChatResponseParseError:
                answer, resolved_conversation_id = await _recover_chat_answer_after_parse_error(
                    client,
                    notebook_id=notebook_id,
                    question=final_question,
                    conversation_id=final_conversation_id,
                )
                if not answer:
                    raise
                logger.warning(
                    "Respuesta recuperada desde historial tras error de parseo (notebook=%s)",
                    notebook_id,
                )
            else:
                resolved_conversation_id = result.conversation_id
                answer = str(result.answer or "").strip()
                if not answer:
                    answer = await _recover_chat_answer_from_history(
                        client,
                        notebook_id=notebook_id,
                        question=final_question,
                        conversation_id=result.conversation_id,
                    )

        if not answer:
            raise HTTPException(
                status_code=502,
                detail={
                    "error_type": "notebooklm_empty_answer",
                    "message": "NotebookLM no genero una respuesta utilizable.",
                    "retryable": True,
                },
            )

        references = [
            {
                "citation_number": ref.citation_number,
                "source_id": ref.source_id,
            }
            for ref in (result.references if result is not None else [])
        ]
        logger.info(
            "NotebookLM chat response metrics: %s",
            json.dumps(
                {
                    **request_metrics,
                    "answer_characters": len(answer),
                    "reference_count": len(references),
                },
                sort_keys=True,
            ),
        )
        return {
            "ok": True,
            "answer": answer,
            "conversation_id": resolved_conversation_id,
            "references": references,
        }
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/customize")
async def customize_notebook(
    notebook_id: str,
    body: CustomizeNotebookRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Customize notebook chat mode, persona, and response length."""
    try:
        body.ensure_has_changes()
        persona = body.resolved_persona()
        mode = _parse_chat_mode(body.mode) if body.mode else None
        response_length = _parse_response_length(body.response_length)
        logger.info(
            "NotebookLM customize request metrics: %s",
            json.dumps(
                {
                    "instructions_characters": len(persona or ""),
                    "mode": body.mode,
                    "response_length": body.response_length,
                },
                sort_keys=True,
            ),
        )

        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            if persona or response_length is not None:
                goal, implied_length = _chat_mode_defaults(mode)
                if persona:
                    goal = ChatGoal.CUSTOM
                await client.chat.configure(
                    notebook_id,
                    goal=goal,
                    response_length=response_length or implied_length,
                    custom_prompt=persona,
                )
            elif mode:
                await client.chat.set_mode(notebook_id, mode)

        return {
            "ok": True,
            "item": {
                "notebook_id": notebook_id,
                "mode": mode.value if mode else None,
                "response_length": body.response_length,
                "persona": persona,
            },
        }
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.get("/notebooks/{notebook_id}/share")
async def get_share_status(
    notebook_id: str,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Get sharing configuration and collaborators for a notebook."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            status = await client.sharing.get_status(notebook_id)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/share/public")
async def set_public_share(
    notebook_id: str,
    body: ShareSetPublicRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Enable or disable public sharing for a notebook."""
    try:
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            status = await client.sharing.set_public(notebook_id, body.public)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/share/view-level")
async def set_share_view_level(
    notebook_id: str,
    body: ShareSetViewLevelRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Set viewer scope (full notebook or chat-only) for shared access."""
    try:
        view_level = _parse_share_view_level(body.view_level)
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            status = await client.sharing.set_view_level(notebook_id, view_level)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/share/users")
async def add_share_user(
    notebook_id: str,
    body: ShareAddUserRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Share notebook with a user as viewer/editor."""
    try:
        email = _validate_email(body.email)
        permission = _parse_share_permission(body.permission)
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            status = await client.sharing.add_user(
                notebook_id,
                email,
                permission=permission,
                notify=body.notify,
                welcome_message=body.welcome_message,
            )

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.patch("/notebooks/{notebook_id}/share/users/{email}")
async def update_share_user(
    notebook_id: str,
    email: str,
    body: ShareUpdateUserRequest,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Update an already shared user's permission."""
    try:
        valid_email = _validate_email(email)
        permission = _parse_share_permission(body.permission)
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            status = await client.sharing.update_user(
                notebook_id,
                valid_email,
                permission=permission,
            )

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.delete("/notebooks/{notebook_id}/share/users/{email}")
async def remove_share_user(
    notebook_id: str,
    email: str,
    notebook_auth: dict[str, Any] | None = Depends(get_notebook_auth_payload),
) -> dict[str, Any]:
    """Remove shared access for a user."""
    try:
        valid_email = _validate_email(email)
        async with await _create_client_from_notebook_auth(notebook_auth) as client:
            status = await client.sharing.remove_user(notebook_id, valid_email)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc
