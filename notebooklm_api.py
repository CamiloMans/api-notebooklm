#!/usr/bin/env python3
"""REST API wrapper for notebooklm-py.

This service exposes NotebookLM operations over HTTP so you can integrate
from any client without using Streamlit directly.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from notebooklm import (
    AuthError,
    AuthTokens,
    ChatGoal,
    ChatMode,
    ChatResponseLength,
    NotebookLMClient,
    RPCError,
    SharePermission,
    ShareViewLevel,
    SourceProcessingError,
    SourceTimeoutError,
)
from notebooklm.auth import MINIMUM_REQUIRED_COOKIES, _is_allowed_auth_domain, fetch_tokens
from notebooklm.paths import get_storage_path
from notebooklm.types import source_status_to_str


NOTEBOOK_AUTH_HEADER = "X-NotebookLM-Auth"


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


def _auth_source(header_auth: str | None = None) -> str:
    """Detect current auth source used by notebooklm-py precedence."""
    if header_auth and header_auth.strip():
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
        "next_step": "Run '.\\run_notebooklm_login.ps1' (or '.\\.venv\\Scripts\\notebooklm.exe login') and complete browser login.",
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
    """Validate and normalize compact auth payload received from header/frontend."""
    if payload.get("version") != 1:
        raise ValueError(f"{NOTEBOOK_AUTH_HEADER} debe tener version=1.")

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

    return {
        "version": 1,
        "cookies": cookies,
        "cookie_names": cookie_names,
        "cookie_domains": sorted(set(cookie_domains)),
    }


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


async def _create_client_from_header_auth(
    header_auth: str | None,
    timeout: float | None = None,
) -> NotebookLMClient:
    """Create NotebookLM client from per-request header auth. Server-side storage disabled."""
    resolved_timeout = timeout if timeout is not None else 30.0
    if not (header_auth and header_auth.strip()):
        raise HTTPException(
            status_code=401,
            detail=_auth_error_detail(
                f"Falta header {NOTEBOOK_AUTH_HEADER}. Pega y valida cookies en la UI antes de continuar."
            ),
        )
    auth_payload = _normalize_compact_auth_payload(_base64url_decode_to_json(header_auth))
    csrf_token, session_id = await fetch_tokens(auth_payload["cookies"])
    auth = AuthTokens(
        cookies=dict(auth_payload["cookies"]),
        csrf_token=csrf_token,
        session_id=session_id,
    )
    return NotebookLMClient(auth, timeout=resolved_timeout)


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
                    "No hay sesion autenticada. Ejecuta `notebooklm login` y vuelve a intentar."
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
                "La sesion de NotebookLM expiro o no es valida. Ejecuta `notebooklm login` nuevamente."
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

    return HTTPException(
        status_code=500,
        detail={"error_type": "unexpected_error", "message": message},
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    """Health endpoint for container/service checks."""
    return {"ok": True, "service": "notebooklm-api"}


@app.post("/auth/validate-cookies")
async def validate_cookies(body: ValidateCookiesRequest) -> dict[str, Any]:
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

        await fetch_tokens(auth_payload["cookies"])
        return {
            "ok": True,
            "message": "Cookies validas para NotebookLM.",
            "format_detected": format_detected,
            "cookie_domains": cookie_domains,
            "selected_cookie_names": auth_payload["cookie_names"],
            "missing_required_cookies": [],
            "token_fetch_ok": True,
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Validate authentication and connectivity."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            notebooks = await client.notebooks.list()

        auth_source = _auth_source(x_notebooklm_auth)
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Refresh CSRF/session tokens without re-running browser login."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            tokens = await client.refresh_auth()

        auth_source = _auth_source(x_notebooklm_auth)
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """List notebooks available in the authenticated account."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            notebooks = await client.notebooks.list()

        payload = [{"id": nb.id, "title": nb.title} for nb in notebooks]
        return {"ok": True, "items": payload}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks")
async def create_notebook(
    body: CreateNotebookRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Create a new notebook."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """List notebook sources."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            sources = await client.sources.list(notebook_id)

        return {"ok": True, "items": [_source_payload(src) for src in sources]}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/sources/url")
async def add_source_url(
    notebook_id: str,
    body: AddUrlRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Add URL source to a notebook."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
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

        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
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


@app.post("/notebooks/{notebook_id}/chat")
async def ask(
    notebook_id: str,
    body: AskRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Ask a question against a notebook and optional conversation."""
    try:
        final_question = body.resolved_question()
        final_conversation_id = body.resolved_conversation_id()
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            result = await client.chat.ask(
                notebook_id,
                final_question,
                conversation_id=final_conversation_id,
            )

        references = [
            {
                "citation_number": ref.citation_number,
                "source_id": ref.source_id,
            }
            for ref in result.references
        ]
        return {
            "ok": True,
            "answer": result.answer,
            "conversation_id": result.conversation_id,
            "references": references,
        }
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/customize")
async def customize_notebook(
    notebook_id: str,
    body: CustomizeNotebookRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Customize notebook chat mode, persona, and response length."""
    try:
        body.ensure_has_changes()
        persona = body.resolved_persona()
        mode = _parse_chat_mode(body.mode) if body.mode else None
        response_length = _parse_response_length(body.response_length)

        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Get sharing configuration and collaborators for a notebook."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            status = await client.sharing.get_status(notebook_id)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/share/public")
async def set_public_share(
    notebook_id: str,
    body: ShareSetPublicRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Enable or disable public sharing for a notebook."""
    try:
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            status = await client.sharing.set_public(notebook_id, body.public)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/share/view-level")
async def set_share_view_level(
    notebook_id: str,
    body: ShareSetViewLevelRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Set viewer scope (full notebook or chat-only) for shared access."""
    try:
        view_level = _parse_share_view_level(body.view_level)
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            status = await client.sharing.set_view_level(notebook_id, view_level)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc


@app.post("/notebooks/{notebook_id}/share/users")
async def add_share_user(
    notebook_id: str,
    body: ShareAddUserRequest,
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Share notebook with a user as viewer/editor."""
    try:
        email = _validate_email(body.email)
        permission = _parse_share_permission(body.permission)
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Update an already shared user's permission."""
    try:
        valid_email = _validate_email(email)
        permission = _parse_share_permission(body.permission)
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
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
    x_notebooklm_auth: str | None = Header(default=None, alias=NOTEBOOK_AUTH_HEADER),
) -> dict[str, Any]:
    """Remove shared access for a user."""
    try:
        valid_email = _validate_email(email)
        async with await _create_client_from_header_auth(x_notebooklm_auth) as client:
            status = await client.sharing.remove_user(notebook_id, valid_email)

        return {"ok": True, "item": _share_status_payload(status)}
    except Exception as exc:  # noqa: BLE001
        raise _to_http_error(exc) from exc
