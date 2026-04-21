#!/usr/bin/env python3
"""Create a NotebookLM notebook, add sources, and ask a question.

This script automates a practical NotebookLM flow:
1. Create a notebook.
2. Add one or more sources (URL and/or local file).
3. Ask a question against the notebook sources.

Examples:
    python workflow_notebooklm.py \
      --title "Demo NotebookLM" \
      --url "https://en.wikipedia.org/wiki/Artificial_intelligence" \
      --file "C:\\path\\to\\document.pdf" \
      --question "Resume los puntos principales y dame 3 conclusiones" \
      --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from notebooklm import (
    AuthError,
    NotebookLMClient,
    RPCError,
    SourceProcessingError,
    SourceTimeoutError,
)
from notebooklm.types import source_status_to_str


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for the workflow."""
    parser = argparse.ArgumentParser(
        description=(
            "Create a notebook, add sources (URL/file), and ask a question using "
            "notebooklm-py."
        )
    )
    parser.add_argument(
        "--title",
        required=True,
        help="Notebook title.",
    )
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        help="Source URL to add. Repeat this argument for multiple URLs.",
    )
    parser.add_argument(
        "--file",
        action="append",
        default=[],
        help="Local file path to upload. Repeat this argument for multiple files.",
    )
    parser.add_argument(
        "--question",
        required=True,
        help="Question to ask after adding sources.",
    )
    parser.add_argument(
        "--wait-timeout",
        type=float,
        default=300.0,
        help="Timeout in seconds while waiting for source processing (default: 300).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output.",
    )
    args = parser.parse_args()

    if not args.url and not args.file:
        parser.error("At least one source is required: provide --url and/or --file.")

    if args.wait_timeout <= 0:
        parser.error("--wait-timeout must be greater than 0.")

    return args


def _build_source_payload(source: Any) -> dict[str, Any]:
    """Convert a Source object into a JSON-serializable dict."""
    status_text = source_status_to_str(source.status)
    return {
        "id": source.id,
        "title": source.title,
        "kind": str(source.kind),
        "status": int(source.status),
        "status_text": status_text,
    }


def _build_error_payload(message: str, error_type: str) -> dict[str, Any]:
    """Build a structured error payload."""
    return {
        "ok": False,
        "error": {
            "type": error_type,
            "message": message,
        },
    }


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    """Print payload in JSON or human-readable text."""
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not payload.get("ok", False):
        err = payload.get("error", {})
        print(f"Error [{err.get('type', 'unknown')}]: {err.get('message', 'Unknown error')}")
        return

    print(f"Notebook creado: {payload['notebook_id']} ({payload['notebook_title']})")
    print("Fuentes agregadas:")
    for source in payload["sources"]:
        print(
            f"- {source['id']} | {source.get('title') or '(sin titulo)'} | "
            f"{source['kind']} | {source['status_text']}"
        )

    print("\nRespuesta:")
    print(payload["answer"])

    references = payload.get("references", [])
    if references:
        print("\nReferencias:")
        for ref in references:
            citation = ref.get("citation_number")
            source_id = ref.get("source_id")
            print(f"- [{citation}] source_id={source_id}")
    else:
        print("\nReferencias: (sin referencias devueltas)")


async def run_workflow(args: argparse.Namespace) -> dict[str, Any]:
    """Execute notebook creation, source upload, and query flow."""
    file_paths: list[Path] = []
    for raw_path in args.file:
        path = Path(raw_path).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"File not found: {path}")
        if not path.is_file():
            raise FileNotFoundError(f"Path is not a file: {path}")
        file_paths.append(path)

    async with await NotebookLMClient.from_storage() as client:
        notebook = await client.notebooks.create(args.title)
        source_payloads: list[dict[str, Any]] = []

        for url in args.url:
            source = await client.sources.add_url(
                notebook.id,
                url,
                wait=True,
                wait_timeout=args.wait_timeout,
            )
            source_payloads.append(_build_source_payload(source))

        for file_path in file_paths:
            source = await client.sources.add_file(
                notebook.id,
                file_path,
                wait=True,
                wait_timeout=args.wait_timeout,
            )
            source_payloads.append(_build_source_payload(source))

        ask_result = await client.chat.ask(notebook.id, args.question)
        references = [
            {
                "citation_number": ref.citation_number,
                "source_id": ref.source_id,
            }
            for ref in ask_result.references
        ]

        return {
            "ok": True,
            "notebook_id": notebook.id,
            "notebook_title": notebook.title,
            "sources": source_payloads,
            "answer": ask_result.answer,
            "conversation_id": ask_result.conversation_id,
            "references": references,
        }


def main() -> int:
    """CLI entrypoint."""
    args = parse_args()

    try:
        payload = asyncio.run(run_workflow(args))
        _emit(payload, args.json)
        return 0
    except FileNotFoundError as exc:
        message = str(exc)
        lower_message = message.lower()
        is_auth_issue = (
            "storage_state.json" in lower_message
            or "storage file not found" in lower_message
            or "notebooklm login" in lower_message
        )
        payload = _build_error_payload(
            message if not is_auth_issue else f"{message} Run 'notebooklm login' and try again.",
            "authentication_error" if is_auth_issue else "file_not_found",
        )
        _emit(payload, args.json)
        return 5 if is_auth_issue else 2
    except SourceTimeoutError as exc:
        payload = _build_error_payload(str(exc), "source_timeout")
        _emit(payload, args.json)
        return 3
    except SourceProcessingError as exc:
        payload = _build_error_payload(str(exc), "source_processing_error")
        _emit(payload, args.json)
        return 4
    except AuthError as exc:
        payload = _build_error_payload(
            f"{exc}. Run 'notebooklm login' and try again.",
            "authentication_error",
        )
        _emit(payload, args.json)
        return 5
    except RPCError as exc:
        payload = _build_error_payload(str(exc), "rpc_error")
        _emit(payload, args.json)
        return 6
    except ValueError as exc:
        # Common from auth loading/parsing in from_storage() for malformed auth data.
        payload = _build_error_payload(str(exc), "configuration_error")
        _emit(payload, args.json)
        return 7
    except Exception as exc:  # noqa: BLE001 - last-resort error boundary for CLI UX.
        payload = _build_error_payload(str(exc), "unexpected_error")
        _emit(payload, args.json)
        return 1


if __name__ == "__main__":
    sys.exit(main())
