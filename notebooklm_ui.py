#!/usr/bin/env python3
"""Streamlit interface for NotebookLM workflows.

Features:
- Verify NotebookLM authentication state.
- Create a new notebook or select an existing one.
- Add sources by URL or by local file upload.
- Ask questions and continue conversation threads.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import streamlit as st
from notebooklm import (
    AuthError,
    NotebookLMClient,
    RPCError,
    SourceProcessingError,
    SourceTimeoutError,
)
from notebooklm.types import source_status_to_str


@dataclass
class UiSource:
    """Lightweight source model for session state."""

    id: str
    title: str
    kind: str
    status: int
    status_text: str


@dataclass
class UiNotebook:
    """Lightweight notebook model for session state."""

    id: str
    title: str


def run_async(coro: Any) -> Any:
    """Execute an async coroutine from Streamlit callbacks."""
    try:
        return asyncio.run(coro)
    except RuntimeError as exc:
        # Fallback for environments with an already running loop.
        if "asyncio.run() cannot be called from a running event loop" in str(exc):
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(coro)
            finally:
                loop.close()
        raise


def ensure_state() -> None:
    """Initialize Streamlit session state keys."""
    defaults = {
        "auth_ok": False,
        "auth_message": "Sin verificar",
        "active_notebook_id": None,
        "active_notebook_title": None,
        "conversation_id": None,
        "chat_history": [],
        "sources": [],
        "notebooks_cache": [],
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def set_active_notebook(notebook_id: str, notebook_title: str) -> None:
    """Set active notebook and reset conversation context."""
    st.session_state.active_notebook_id = notebook_id
    st.session_state.active_notebook_title = notebook_title
    st.session_state.conversation_id = None
    st.session_state.chat_history = []
    st.session_state.sources = []


def source_to_ui(source: Any) -> UiSource:
    """Convert notebooklm Source object into UI model."""
    return UiSource(
        id=source.id,
        title=source.title or "(sin titulo)",
        kind=str(source.kind),
        status=int(source.status),
        status_text=source_status_to_str(source.status),
    )


def notebook_to_ui(notebook: Any) -> UiNotebook:
    """Convert notebooklm Notebook object into UI model."""
    return UiNotebook(
        id=notebook.id,
        title=notebook.title or "(sin titulo)",
    )


def upsert_source(ui_source: UiSource) -> None:
    """Insert or update source entry in session state."""
    updated = False
    for index, current in enumerate(st.session_state.sources):
        if current["id"] == ui_source.id:
            st.session_state.sources[index] = asdict(ui_source)
            updated = True
            break
    if not updated:
        st.session_state.sources.append(asdict(ui_source))


def format_exception(exc: Exception) -> str:
    """Map API exceptions to user-friendly Spanish messages."""
    message = str(exc).strip() or exc.__class__.__name__
    lower = message.lower()

    if isinstance(exc, FileNotFoundError):
        if "storage_state.json" in lower or "notebooklm login" in lower:
            return (
                "No hay sesion autenticada. Ejecuta `notebooklm login` en la terminal "
                "y vuelve a intentar."
            )
        return message

    if isinstance(exc, AuthError):
        return "La sesion de NotebookLM no es valida. Ejecuta `notebooklm login` nuevamente."

    if isinstance(exc, SourceTimeoutError):
        return "La fuente demoro demasiado en procesar. Sube el timeout e intenta de nuevo."

    if isinstance(exc, SourceProcessingError):
        return "NotebookLM fallo al procesar la fuente."

    if isinstance(exc, RPCError):
        return f"Error RPC de NotebookLM: {message}"

    if isinstance(exc, ValueError):
        return f"Error de configuracion/autenticacion: {message}"

    return message


async def api_list_notebooks() -> list[Any]:
    """Return notebooks from NotebookLM."""
    async with await NotebookLMClient.from_storage() as client:
        return await client.notebooks.list()


async def api_create_notebook(title: str) -> Any:
    """Create notebook with given title."""
    async with await NotebookLMClient.from_storage() as client:
        return await client.notebooks.create(title)


async def api_list_sources(notebook_id: str) -> list[Any]:
    """List sources for a notebook."""
    async with await NotebookLMClient.from_storage() as client:
        return await client.sources.list(notebook_id)


async def api_add_url_with_mode(
    notebook_id: str,
    url: str,
    wait_timeout: float,
    wait_for_processing: bool,
) -> Any:
    """Add URL source to notebook with configurable wait mode."""
    async with await NotebookLMClient.from_storage() as client:
        return await client.sources.add_url(
            notebook_id,
            url,
            wait=wait_for_processing,
            wait_timeout=wait_timeout,
        )


async def api_add_file(notebook_id: str, file_path: Path, wait_timeout: float) -> Any:
    """Add local file source to notebook."""
    async with await NotebookLMClient.from_storage() as client:
        return await client.sources.add_file(
            notebook_id,
            file_path,
            wait=True,
            wait_timeout=wait_timeout,
        )


async def api_ask(notebook_id: str, question: str, conversation_id: str | None) -> Any:
    """Ask a question on notebook chat."""
    async with await NotebookLMClient.from_storage() as client:
        return await client.chat.ask(
            notebook_id,
            question,
            conversation_id=conversation_id,
        )


def apply_custom_style() -> None:
    """Inject custom CSS for a distinctive interface."""
    st.markdown(
        """
        <style>
            @import url('https://fonts.googleapis.com/css2?family=DM+Serif+Display:ital@0;1&family=Manrope:wght@400;500;700&display=swap');

            .stApp {
                background:
                    radial-gradient(1200px 600px at 10% 10%, rgba(255, 214, 165, 0.45), transparent 60%),
                    radial-gradient(1000px 500px at 90% 0%, rgba(133, 235, 225, 0.35), transparent 60%),
                    linear-gradient(180deg, #f9f6f1 0%, #eef4f1 100%);
            }
            .block-container {
                max-width: 1100px;
                padding-top: 1.2rem;
                padding-bottom: 2.5rem;
            }
            h1, h2, h3 {
                font-family: "DM Serif Display", serif !important;
                color: #1a2a2a !important;
                letter-spacing: 0.2px;
            }
            html, body, [class*="st-"], .stMarkdown, .stTextInput label, .stButton button {
                font-family: "Manrope", sans-serif !important;
            }
            .hero {
                border: 1px solid rgba(20, 42, 36, 0.12);
                background: rgba(255, 255, 255, 0.72);
                backdrop-filter: blur(4px);
                border-radius: 16px;
                padding: 1rem 1.2rem;
                margin-bottom: 0.8rem;
                box-shadow: 0 6px 20px rgba(28, 45, 41, 0.06);
            }
            .badge {
                display: inline-block;
                font-size: 0.85rem;
                font-weight: 700;
                border-radius: 999px;
                padding: 0.25rem 0.7rem;
                margin-right: 0.45rem;
                border: 1px solid rgba(0, 0, 0, 0.1);
            }
            .badge-ok {
                background: #d6f5e8;
                color: #064c32;
                border-color: #86d7b5;
            }
            .badge-muted {
                background: #f2f1ee;
                color: #4b4b4a;
            }
            .chat-card {
                border-left: 4px solid #0c8e7a;
                background: rgba(255, 255, 255, 0.83);
                border-radius: 10px;
                padding: 0.75rem 0.95rem;
                margin-bottom: 0.65rem;
                box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
            }
        </style>
        """,
        unsafe_allow_html=True,
    )


def parse_bulk_urls(raw_text: str) -> list[str]:
    """Extract and deduplicate HTTP(S) URLs from free-form text."""
    candidates = re.findall(r"https?://[^\s]+", raw_text, flags=re.IGNORECASE)
    parsed_urls: list[str] = []
    seen: set[str] = set()

    for item in candidates:
        cleaned = item.strip().strip("\"'").rstrip("),;]>")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if cleaned in seen:
            continue
        seen.add(cleaned)
        parsed_urls.append(cleaned)

    return parsed_urls


def render_header() -> None:
    """Render top hero section."""
    st.markdown(
        """
        <div class="hero">
            <h1 style="margin: 0;">NotebookLM Control Deck</h1>
            <p style="margin: 0.35rem 0 0 0; color: #3d5653;">
                Crea notebooks, agrega fuentes por URL/archivo y consulta en un flujo continuo.
            </p>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_sidebar() -> None:
    """Render sidebar actions and session status."""
    st.sidebar.header("Estado de sesion")
    st.sidebar.write(
        "Primero autentica en terminal con `notebooklm login`. "
        "Luego verifica aqui para habilitar operaciones."
    )

    if st.sidebar.button("Verificar autenticacion", use_container_width=True):
        try:
            notebooks = run_async(api_list_notebooks())
            parsed = [asdict(notebook_to_ui(nb)) for nb in notebooks]
            st.session_state.notebooks_cache = parsed
            st.session_state.auth_ok = True
            st.session_state.auth_message = f"Sesion valida. Notebooks detectados: {len(parsed)}"
        except Exception as exc:  # noqa: BLE001 - UI boundary
            st.session_state.auth_ok = False
            st.session_state.auth_message = format_exception(exc)

    if st.session_state.auth_ok:
        st.sidebar.success(st.session_state.auth_message)
    else:
        st.sidebar.warning(st.session_state.auth_message)

    st.sidebar.divider()
    st.sidebar.caption("Comando de inicio")
    st.sidebar.code("streamlit run notebooklm_ui.py")


def render_notebook_section() -> None:
    """Render notebook creation/selection UI."""
    st.subheader("1) Notebook")
    col_create, col_pick = st.columns(2)

    with col_create:
        st.markdown("**Crear nuevo notebook**")
        new_title = st.text_input(
            "Titulo",
            key="new_notebook_title",
            placeholder="Ej: Investigacion IA 2026",
            label_visibility="collapsed",
        )
        if st.button("Crear notebook", use_container_width=True):
            title = new_title.strip()
            if not title:
                st.error("Escribe un titulo para crear el notebook.")
            else:
                try:
                    with st.spinner("Creando notebook..."):
                        notebook = run_async(api_create_notebook(title))
                    parsed = notebook_to_ui(notebook)
                    set_active_notebook(parsed.id, parsed.title)

                    # Keep cache fresh.
                    cache_ids = {nb["id"] for nb in st.session_state.notebooks_cache}
                    if parsed.id not in cache_ids:
                        st.session_state.notebooks_cache.append(asdict(parsed))

                    st.success(f"Notebook creado: {parsed.title} ({parsed.id})")
                except Exception as exc:  # noqa: BLE001 - UI boundary
                    st.error(format_exception(exc))

    with col_pick:
        st.markdown("**Usar notebook existente**")
        if st.button("Cargar lista de notebooks", use_container_width=True):
            try:
                with st.spinner("Cargando notebooks..."):
                    notebooks = run_async(api_list_notebooks())
                st.session_state.notebooks_cache = [
                    asdict(notebook_to_ui(nb)) for nb in notebooks
                ]
                st.success(f"Notebooks cargados: {len(st.session_state.notebooks_cache)}")
            except Exception as exc:  # noqa: BLE001
                st.error(format_exception(exc))

        notebooks = st.session_state.notebooks_cache
        if notebooks:
            options = [f"{nb['title']} - {nb['id']}" for nb in notebooks]
            selected_label = st.selectbox(
                "Selecciona notebook",
                options=options,
                key="notebook_selectbox",
                label_visibility="collapsed",
            )
            if st.button("Usar notebook seleccionado", use_container_width=True):
                selected_index = options.index(selected_label)
                selected = notebooks[selected_index]
                set_active_notebook(selected["id"], selected["title"])
                st.success(f"Notebook activo: {selected['title']}")
        else:
            st.caption("Sin notebooks en cache. Usa el boton de carga.")

    if st.session_state.active_notebook_id:
        st.markdown(
            (
                f"<span class='badge badge-ok'>Activo</span>"
                f"<span class='badge badge-muted'>{st.session_state.active_notebook_title}</span>"
                f"<span class='badge badge-muted'>{st.session_state.active_notebook_id}</span>"
            ),
            unsafe_allow_html=True,
        )
    else:
        st.info("Aun no hay notebook activo.")


def render_sources_section() -> None:
    """Render source import controls."""
    st.subheader("2) Fuentes")
    notebook_id = st.session_state.active_notebook_id
    if not notebook_id:
        st.info("Primero crea o selecciona un notebook.")
        return

    wait_timeout = st.number_input(
        "Timeout de procesamiento (segundos)",
        min_value=30.0,
        max_value=1200.0,
        value=300.0,
        step=30.0,
    )

    col_url, col_file = st.columns(2)
    with col_url:
        st.markdown("**Agregar por URL (individual y masivo)**")
        wait_for_processing_urls = st.checkbox(
            "Esperar procesamiento por cada URL",
            value=False,
            help=(
                "Recomendado en OFF para lotes grandes. "
                "Luego usa 'Refrescar fuentes' para ver estado final."
            ),
        )
        url_value = st.text_input(
            "URL",
            key="url_input",
            placeholder="https://...",
            label_visibility="collapsed",
        )
        if st.button("Agregar URL", use_container_width=True):
            url = url_value.strip()
            if not url:
                st.error("Escribe una URL valida.")
            else:
                try:
                    with st.spinner("Agregando URL..."):
                        source = run_async(
                            api_add_url_with_mode(
                                notebook_id,
                                url,
                                wait_timeout,
                                wait_for_processing_urls,
                            )
                        )
                    ui_source = source_to_ui(source)
                    upsert_source(ui_source)
                    st.success(f"Fuente agregada: {ui_source.title}")
                except Exception as exc:  # noqa: BLE001
                    st.error(format_exception(exc))

        bulk_urls = st.text_area(
            "Carga masiva de URLs (una por linea o pegado libre)",
            key="bulk_urls_input",
            height=220,
            placeholder=(
                "https://dominio/archivo1.pdf\n"
                "https://dominio/archivo2.pdf\n"
                "..."
            ),
        )
        if st.button("Cargar URLs en lote", use_container_width=True):
            urls = parse_bulk_urls(bulk_urls)
            if not urls:
                st.error("No se detectaron URLs validas en el texto pegado.")
            else:
                total = len(urls)
                successes = 0
                failures: list[str] = []
                progress = st.progress(0.0, text="Iniciando carga masiva...")
                status_box = st.empty()

                for index, url in enumerate(urls, start=1):
                    status_box.info(f"[{index}/{total}] Cargando: {url}")
                    try:
                        source = run_async(
                            api_add_url_with_mode(
                                notebook_id,
                                url,
                                wait_timeout,
                                wait_for_processing_urls,
                            )
                        )
                        upsert_source(source_to_ui(source))
                        successes += 1
                    except Exception as exc:  # noqa: BLE001
                        failures.append(f"{url} -> {format_exception(exc)}")
                    progress.progress(
                        index / total,
                        text=f"Procesadas {index}/{total} URLs",
                    )

                status_box.empty()
                if successes:
                    st.success(f"URLs cargadas correctamente: {successes}/{total}")
                if failures:
                    st.error(f"URLs con error: {len(failures)}/{total}")
                    with st.expander("Ver detalle de errores por URL"):
                        st.code("\n".join(failures), language="text")
                if successes and not wait_for_processing_urls:
                    st.info(
                        "La carga fue en modo rapido (sin espera por procesamiento). "
                        "Presiona 'Refrescar fuentes desde NotebookLM' en 1-3 minutos."
                    )

    with col_file:
        st.markdown("**Subir archivos**")
        uploaded_files = st.file_uploader(
            "Archivos",
            accept_multiple_files=True,
            label_visibility="collapsed",
        )
        if st.button("Subir archivos seleccionados", use_container_width=True):
            if not uploaded_files:
                st.error("Selecciona al menos un archivo.")
            else:
                failures: list[str] = []
                successes = 0
                for uploaded in uploaded_files:
                    suffix = Path(uploaded.name).suffix
                    temp_path: Path | None = None
                    try:
                        with tempfile.NamedTemporaryFile(
                            delete=False,
                            suffix=suffix,
                            prefix="nlm_ui_",
                        ) as temp_file:
                            temp_file.write(uploaded.getbuffer())
                            temp_path = Path(temp_file.name)

                        with st.spinner(f"Subiendo {uploaded.name}..."):
                            source = run_async(api_add_file(notebook_id, temp_path, wait_timeout))

                        ui_source = source_to_ui(source)
                        upsert_source(ui_source)
                        successes += 1
                    except Exception as exc:  # noqa: BLE001
                        failures.append(f"{uploaded.name}: {format_exception(exc)}")
                    finally:
                        if temp_path and temp_path.exists():
                            temp_path.unlink(missing_ok=True)

                if successes:
                    st.success(f"Archivos procesados correctamente: {successes}")
                if failures:
                    st.error("Errores:\n- " + "\n- ".join(failures))

    if st.button("Refrescar fuentes desde NotebookLM", use_container_width=False):
        try:
            with st.spinner("Consultando fuentes..."):
                sources = run_async(api_list_sources(notebook_id))
            st.session_state.sources = [asdict(source_to_ui(src)) for src in sources]
            st.success(f"Fuentes sincronizadas: {len(st.session_state.sources)}")
        except Exception as exc:  # noqa: BLE001
            st.error(format_exception(exc))

    if st.session_state.sources:
        st.dataframe(
            st.session_state.sources,
            use_container_width=True,
            hide_index=True,
            column_order=["id", "title", "kind", "status_text"],
        )
    else:
        st.caption("Aun no hay fuentes en esta sesion.")


def render_chat_section() -> None:
    """Render chat controls and history."""
    st.subheader("3) Consultas")
    notebook_id = st.session_state.active_notebook_id
    if not notebook_id:
        st.info("Activa un notebook para empezar a consultar.")
        return

    continue_thread = st.checkbox(
        "Continuar conversacion (follow-up)",
        value=True,
    )
    question = st.text_area(
        "Pregunta",
        placeholder="Ej: Cuales son los temas principales y que contradicciones detectas?",
        height=120,
    )

    col_ask, col_reset = st.columns([2, 1])
    with col_ask:
        if st.button("Consultar", use_container_width=True):
            if not question.strip():
                st.error("Escribe una pregunta.")
            else:
                try:
                    conv_id = st.session_state.conversation_id if continue_thread else None
                    with st.spinner("Consultando NotebookLM..."):
                        result = run_async(api_ask(notebook_id, question.strip(), conv_id))
                    st.session_state.conversation_id = result.conversation_id

                    references = [
                        {
                            "citation_number": ref.citation_number,
                            "source_id": ref.source_id,
                        }
                        for ref in result.references
                    ]
                    st.session_state.chat_history.append(
                        {
                            "question": question.strip(),
                            "answer": result.answer,
                            "references": references,
                        }
                    )
                    st.success("Respuesta recibida.")
                except Exception as exc:  # noqa: BLE001
                    st.error(format_exception(exc))

    with col_reset:
        if st.button("Reiniciar hilo", use_container_width=True):
            st.session_state.conversation_id = None
            st.success("Hilo de conversacion reiniciado.")

    if st.session_state.chat_history:
        st.markdown("#### Historial")
        for item in reversed(st.session_state.chat_history):
            st.markdown(
                "<div class='chat-card'>"
                f"<strong>Pregunta:</strong><br>{item['question']}<br><br>"
                f"<strong>Respuesta:</strong><br>{item['answer']}"
                "</div>",
                unsafe_allow_html=True,
            )
            if item["references"]:
                st.caption(
                    "Referencias: "
                    + ", ".join(
                        [
                            f"[{ref['citation_number']}] {ref['source_id']}"
                            for ref in item["references"]
                        ]
                    )
                )
    else:
        st.caption("Sin consultas aun.")


def main() -> None:
    """Run Streamlit app."""
    st.set_page_config(
        page_title="NotebookLM Control Deck",
        page_icon="book",
        layout="wide",
    )
    apply_custom_style()
    ensure_state()
    render_sidebar()
    render_header()
    render_notebook_section()
    st.divider()
    render_sources_section()
    st.divider()
    render_chat_section()


if __name__ == "__main__":
    main()
