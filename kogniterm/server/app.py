"""
KogniTerm Backend API — FastAPI app principal.

Canales disponibles:
  - WebSocket   /ws/{session_id}          → streaming bidireccional (principal)
  - SSE         /sse/{session_id}          → Server-Sent Events (clientes solo-lectura)
  - REST        POST /chat/{session_id}    → request/response síncrono
  - REST        GET  /sessions             → listar sesiones activas
  - REST        POST /sessions             → crear sesión nueva
  - REST        DELETE /sessions/{id}      → eliminar sesión
  - REST        POST /sessions/{id}/interrupt → interrumpir agente
  - REST        GET  /health              → health check

El agente permanece "despierto" entre mensajes: el historial de conversación,
el estado del grafo LangGraph y el contexto de herramientas se mantienen en
memoria por sesión hasta que la sesión es eliminada explícitamente.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import secrets
import shlex
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional, List, Any, Dict

import uvicorn
from fastapi import (
    FastAPI,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    Body,
    Depends,
    Header,
    Query,
    Request,
    status,
    File,
    UploadFile,
    Form,
    Response,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from starlette.requests import HTTPConnection

from pydantic import BaseModel, Field

from kogniterm.core.llm_service import LLMService
from kogniterm.server.session_pool import pool, safe_abs_path
from kogniterm.server.config import server_config, ChannelConfig, HeartbeatConfig
from kogniterm.server.heartbeat_manager import heartbeat_scheduler
from kogniterm.server.channel_adapters import (
    WebhookAdapter,
    SlackAdapter,
    CLIAdapter,
    TelegramAdapter,
)
from kogniterm.server.pty_manager import pty_manager

logger = logging.getLogger("kogniterm.server.app")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)


# ── Modelos Pydantic ───────────────────────────────────────────────────────────


class MessageRequest(BaseModel):
    message: str = Field(..., description="Mensaje para el agente")
    session_id: Optional[str] = Field(
        default=None,
        description="ID de sesión existente. Si es None, se crea una nueva.",
    )


class LLMConfigRequest(BaseModel):
    model: Optional[str] = Field(default=None, description="Nombre del modelo LLM")
    api_key: Optional[str] = Field(default=None, description="API Key del proveedor")
    provider: Optional[str] = Field(default=None, description="Proveedor del modelo")


class EngineSelectRequest(BaseModel):
    engine: str = Field(description="Motor de IA: builtin, antigravity u opencode")
    model: Optional[str] = Field(default=None, description="Modelo opcional del motor CLI")
    scope: str = Field(default="global", description="Ámbito de configuración: global o project")


class SessionCreateRequest(BaseModel):
    session_id: Optional[str] = Field(
        default=None,
        description="ID personalizado. Si es None, se genera automáticamente.",
    )
    workspace_dir: Optional[str] = Field(
        default=None,
        description="Directorio de trabajo para el espacio de trabajo de la sesión.",
    )


class WorkspaceCreateRequest(BaseModel):
    path: str = Field(..., description="Ruta absoluta o relativa del workspace")
    name: Optional[str] = Field(default=None, description="Nombre descriptivo del workspace")


class WorkspaceDeleteRequest(BaseModel):
    path: str = Field(..., description="Ruta del workspace a eliminar")


class ThreadRenameRequest(BaseModel):
    title: str = Field(..., description="Nuevo título para el hilo")


class InterruptRequest(BaseModel):
    reason: Optional[str] = Field(default="Usuario solicitó interrupción.")


class CommandRequest(BaseModel):
    command: str


class CommandResponse(BaseModel):
    output: str
    error: str = ""
    exitCode: int = 0


class FileItem(BaseModel):
    name: str
    path: str
    isDirectory: bool
    size: Optional[int] = None


class DirectoryRequest(BaseModel):
    path: str = "."


class DirectoryResponse(BaseModel):
    items: List[FileItem]
    currentPath: str


class ChatMessageRequest(BaseModel):
    message: str
    workspace_id: Optional[str] = None
    session_id: Optional[str] = None
    thread_id: Optional[str] = None


class SetConfigRequest(BaseModel):
    key: str
    value: Any
    scope: str = "project"  # "project" o "global"


class SetKeyRequest(BaseModel):
    provider: str
    key_value: Optional[str] = None
    key: Optional[str] = None
    scope: str = "project"  # "project" o "global"


class TelegramDetectRequest(BaseModel):
    token: str


class AudioTranscriptionResponse(BaseModel):
    text: str = Field(..., description="Texto transcrito a partir del audio")
    language: Optional[str] = Field(default=None, description="Código de idioma detectado o especificado")
    language_probability: Optional[float] = Field(default=None, description="Probabilidad del idioma detectado")
    duration: Optional[float] = Field(default=None, description="Duración del audio en segundos")


# ── Lifespan ───────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Inicializa el LLMService y el SessionPool al arrancar el servidor."""
    logger.info("🚀 Iniciando KogniTerm Server...")
    loop = asyncio.get_event_loop()

    # Cargar LLMService en segundo plano para no colgar ni bloquear el inicio del servidor
    async def load_llm_service_background():
        logger.info(
            "⚙️  Cargando LLMService en segundo plano (evitando bloqueos en el arranque)..."
        )
        try:
            # Ejecutar el constructor síncrono de LLMService en un hilo del pool para no bloquear el loop principal
            llm_service = await loop.run_in_executor(None, LLMService)
            pool.initialize(llm_service=llm_service, loop=loop)
            logger.info("✅ KogniTerm Server y LLMService listos en segundo plano.")
        except Exception as e:
            logger.error(
                f"❌ Error crítico al inicializar LLMService en segundo plano: {e}"
            )

    asyncio.create_task(load_llm_service_background())

    # Inicializar canales externos configurados
    active_tasks = []
    for cfg in server_config.settings.channels:
        if cfg.enabled:
            logger.info(f"📡 Iniciando canal: {cfg.name} ({cfg.type})")

            if cfg.type in ("telegram", "telegram_bot"):
                token = cfg.params.get("token")
                if token:
                    adapter = TelegramAdapter(token=token, session_id=cfg.name)
                    task = asyncio.create_task(adapter.start())
                    active_tasks.append((adapter, task))
                else:
                    logger.warning(
                        f"⚠️ Canal Telegram '{cfg.name}' habilitado pero falta 'token' en params."
                    )

    # Inicializar scheduler de heartbeats
    heartbeat_scheduler.start()

    logger.info("✅ KogniTerm Server listo.")
    yield

    logger.info("🛑 Cerrando KogniTerm Server...")
    # Detener scheduler de heartbeats
    heartbeat_scheduler.stop()

    # Detener canales activos
    for adapter, task in active_tasks:
        try:
            if hasattr(adapter, "stop"):
                await adapter.stop()
        except Exception as e:
            logger.warning(f"Error al detener canal {adapter}: {e}")
        task.cancel()

    pool._executor.shutdown(wait=False)


# ── Seguridad y Autenticación ──────────────────────────────────────────────────

def _get_or_create_api_token() -> str:
    env_token = os.environ.get("KOGNITERM_API_TOKEN")
    if env_token:
        return env_token

    token_dir = Path.home() / ".kogniterm"
    token_file = token_dir / "api_token"

    if token_file.exists():
        try:
            content = token_file.read_text().strip()
            if content:
                return content
        except Exception:
            pass

    new_token = secrets.token_urlsafe(32)
    try:
        token_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(token_dir, 0o700)
        except Exception:
            pass
        token_file.write_text(new_token)
        try:
            os.chmod(token_file, 0o600)
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"No se pudo guardar api_token: {e}")

    return new_token


API_TOKEN = _get_or_create_api_token()

ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "KOGNITERM_ALLOWED_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000,http://localhost:8755,http://127.0.0.1:8755,http://localhost:8765,http://127.0.0.1:8765,http://localhost:1420,http://127.0.0.1:1420,tauri://localhost,http://tauri.localhost,http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:5175,http://127.0.0.1:5175,oc://renderer,oc://kogniterm,null,file://,app://kogniterm,http://localhost:4444,http://127.0.0.1:4444",
    ).split(",")
    if o.strip()
]


def require_token(
    request: Request = None,
    authorization: Optional[str] = Header(None),
    token: Optional[str] = Query(None),
):
    if request is None or request.scope.get("type") == "websocket":
        return
    if request.method == "OPTIONS":
        return
    if request.url.path in ("/health", "/docs", "/openapi.json", "/redoc"):
        return

    client_host = request.client.host if request.client else ""
    if client_host in ("127.0.0.1", "::1", "localhost", "testclient"):
        return

    provided = None
    if authorization and authorization.startswith("Bearer "):
        provided = authorization[7:]
    elif token:
        provided = token

    if not provided or not secrets.compare_digest(provided, API_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de API inválido o no suministrado",
        )


# ── Aplicación ─────────────────────────────────────────────────────────────────



def create_app() -> FastAPI:
    enable_docs = os.environ.get("KOGNITERM_ENABLE_DOCS", "false").lower() in ("true", "1")
    application = FastAPI(
        title="KogniTerm Backend API",
        description=(
            "API persistente multi-canal para KogniTerm. "
            "El agente permanece activo entre mensajes, manteniendo contexto y herramientas."
        ),
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        dependencies=[Depends(require_token)],
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Session-ID",
            # Headers enviados por el SDK de OpenCode / KogniTerm Desktop
            "X-Opencode-Directory",
            "X-Opencode-Workspace",
            # Cabeceras genéricas de seguridad y tracking
            "X-Request-ID",
            "X-Correlation-ID",
            "Accept",
            "Accept-Language",
            "Cache-Control",
        ],
        expose_headers=["Content-Type", "X-Request-ID"],
    )

    # ── Health Check ────────────────────────────────────────────────────────────

    @application.get("/health", tags=["Sistema"])
    @application.get("/api/health", tags=["Sistema"])
    @application.get("/global/health", tags=["Sistema"])
    async def health():
        """Estado del servidor y sesiones activas."""
        sessions = pool.list_all()
        return {
            "status": "online",
            "healthy": True,
            "pid": os.getpid(),
            "version": "2.0.0",
            "active_sessions": len(sessions),
            "sessions": sessions,
            "configured_channels": [
                c.name for c in server_config.settings.channels if c.enabled
            ],
        }

    # ── Gestión de Configuración (Canales) ──────────────────────────────────────

    @application.get("/config/channels", tags=["Configuración"])
    async def list_configured_channels():
        """Lista todos los canales configurados (activos e inactivos)."""
        return {"channels": server_config.settings.channels}

    @application.post("/config/channels", tags=["Configuración"])
    async def add_or_update_channel(cfg: ChannelConfig):
        """Añade o actualiza la configuración de un canal."""
        server_config.add_channel(cfg)
        return {"status": "ok", "channel": cfg.name}

    @application.delete("/config/channels/{name}", tags=["Configuración"])
    async def remove_channel(name: str):
        """Elimina un canal de la configuración."""
        server_config.remove_channel(name)
        return {"status": "deleted", "channel": name}

    @application.patch("/config/channels/{name}/toggle", tags=["Configuración"])
    async def toggle_channel(name: str, enabled: bool):
        """Activa o desactiva un canal sin eliminarlo."""
        server_config.toggle_channel(name, enabled)
        return {"status": "updated", "channel": name, "enabled": enabled}

    # ── Gestión de Configuración (Heartbeats) ──────────────────────────────────

    @application.get("/config/heartbeats", tags=["Configuración"])
    async def list_configured_heartbeats():
        """Lista todos los heartbeats configurados."""
        return {"heartbeats": server_config.settings.heartbeats}

    @application.post("/config/heartbeats", tags=["Configuración"])
    @application.put("/config/heartbeats/{heartbeat_id}", tags=["Configuración"])
    async def add_or_update_heartbeat(cfg: HeartbeatConfig, heartbeat_id: Optional[str] = None):
        """Añade o actualiza la configuración de un heartbeat."""
        if heartbeat_id:
            cfg.id = heartbeat_id
        server_config.upsert_heartbeat(cfg)
        heartbeat_scheduler.sync_tasks()
        return {"status": "ok", "heartbeat": cfg}

    @application.delete("/config/heartbeats/{heartbeat_id}", tags=["Configuración"])
    async def remove_heartbeat(heartbeat_id: str):
        """Elimina un heartbeat de la configuración."""
        server_config.remove_heartbeat(heartbeat_id)
        heartbeat_scheduler.sync_tasks()
        return {"status": "deleted", "id": heartbeat_id}

    @application.patch("/config/heartbeats/{heartbeat_id}/toggle", tags=["Configuración"])
    async def toggle_heartbeat(heartbeat_id: str, enabled: bool):
        """Activa o desactiva un heartbeat dinámicamente."""
        server_config.toggle_heartbeat(heartbeat_id, enabled)
        heartbeat_scheduler.sync_tasks()
        return {"status": "updated", "id": heartbeat_id, "enabled": enabled}

    @application.post("/config/heartbeats/{heartbeat_id}/trigger", tags=["Configuración"])
    async def trigger_heartbeat_now(heartbeat_id: str):
        """Dispara manualmente la ejecución inmediata de un heartbeat."""
        hb = next((h for h in server_config.settings.heartbeats if h.id == heartbeat_id), None)
        if not hb:
            raise HTTPException(status_code=404, detail=f"Heartbeat {heartbeat_id} no encontrado")
        success = await heartbeat_scheduler.trigger_heartbeat(heartbeat_id)
        if not success:
            raise HTTPException(status_code=500, detail="Error ejecutando heartbeat")
        return {"status": "triggered", "id": heartbeat_id}

    # ── Gestión de Configuración (LLM) ──────────────────────────────────────

    _cached_models_data = None
    _cached_models_time = 0.0

    async def fetch_all_available_models():
        """Devuelve la lista de modelos y proveedores disponibles, intentando obtenerlos dinámicamente si hay llaves/servicios configurados."""
        import httpx
        from kogniterm.terminal.config_manager import ConfigManager

        cm = ConfigManager()
        google_key = cm.get_api_key("google") or os.environ.get("GOOGLE_API_KEY")
        openai_key = cm.get_api_key("openai") or os.environ.get("OPENAI_API_KEY")
        openrouter_key = cm.get_api_key("openrouter") or os.environ.get(
            "OPENROUTER_API_KEY"
        )
        anthropic_key = cm.get_api_key("anthropic") or os.environ.get(
            "ANTHROPIC_API_KEY"
        )
        ollama_base = os.environ.get("OLLAMA_API_BASE") or "http://127.0.0.1:11434"

        # Valores por defecto de respaldo (fallback)
        google_models = [
            "gemini/gemini-1.5-flash",
            "gemini/gemini-1.5-pro",
            "gemini/gemini-2.0-flash-exp",
        ]
        openrouter_models = [
            "openrouter/google/gemini-2.0-flash-exp:free",
            "openrouter/openai/gpt-4o",
        ]
        openai_models = ["gpt-4o", "gpt-3.5-turbo"]
        anthropic_models = ["claude-3-5-sonnet-20240620", "claude-3-opus-20240229"]
        ollama_models = ["ollama/llama3", "ollama/mistral"]
        kilocode_models = ["kilocode/kilo/auto", "kilocode/openai/gpt-4o"]
        inception_models = ["inception/mercury-2", "inception/mercury-2.5"]
        opencode_models = [
            "opencode/claude-sonnet-4-5",
            "opencode/gpt-5.5",
            "opencode/gemini-3-flash",
            "opencode/deepseek-v4-pro",
        ]
        ollama_cloud_models = [
            "ollama_cloud/llama3:70b",
            "ollama_cloud/llama3:8b",
            "ollama_cloud/mistral",
            "ollama_cloud/mixtral",
            "ollama_cloud/codellama",
        ]
        antigravity_models = [
            "antigravity/gemini-3-flash",
            "antigravity/gemini-3-pro",
            "antigravity/gemini-2.5-flash",
            "antigravity/gemini-2.5-pro",
            "antigravity/gemini-1.5-pro",
            "antigravity/gemini-1.5-flash",
        ]

        async def fetch_google():
            nonlocal google_models
            if not google_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(
                        f"https://generativelanguage.googleapis.com/v1beta/models?key={google_key}",
                        timeout=2.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        for m in data.get("models", []):
                            m_name = m.get("name", "")
                            if m_name.startswith("models/"):
                                m_name = m_name.replace("models/", "gemini/", 1)
                            if m_name and (
                                "gemini" in m_name or "text-embedding" in m_name
                            ):
                                fetched.append(m_name)
                        if fetched:
                            google_models = fetched
            except Exception:
                pass

        async def fetch_openrouter():
            nonlocal openrouter_models
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(
                        "https://openrouter.ai/api/v1/models", timeout=3.0
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        for m in data.get("data", []):
                            m_id = m.get("id")
                            if m_id:
                                fetched.append(f"openrouter/{m_id}")
                        if fetched:
                            openrouter_models = fetched
            except Exception:
                pass

        async def fetch_openai():
            nonlocal openai_models
            if not openai_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    headers = {"Authorization": f"Bearer {openai_key}"}
                    resp = await client.get(
                        "https://api.openai.com/v1/models", headers=headers, timeout=2.0
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        for m in data.get("data", []):
                            m_id = m.get("id")
                            if m_id and ("gpt" in m_id or "o1" in m_id or "o3" in m_id):
                                fetched.append(m_id)
                        if fetched:
                            openai_models = sorted(fetched)
            except Exception:
                pass

        async def fetch_anthropic():
            nonlocal anthropic_models
            if not anthropic_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    headers = {
                        "x-api-key": anthropic_key,
                        "anthropic-version": "2023-06-01",
                    }
                    resp = await client.get(
                        "https://api.anthropic.com/v1/models",
                        headers=headers,
                        timeout=2.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        for m in data.get("data", []):
                            m_id = m.get("id")
                            if m_id:
                                fetched.append(m_id)
                        if fetched:
                            anthropic_models = fetched
            except Exception:
                pass

        async def fetch_ollama():
            nonlocal ollama_models
            try:
                base = ollama_base.rstrip("/")
                if base.endswith("/v1"):
                    base = base[:-3]
                if base.endswith("/api"):
                    base = base[:-4]
                base = base.rstrip("/")
                async with httpx.AsyncClient() as client:
                    resp = await client.get(f"{base}/api/tags", timeout=1.5)
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        for m in data.get("models", []):
                            m_name = m.get("name")
                            if m_name:
                                if m_name.startswith("ollama/"):
                                    fetched.append(m_name)
                                else:
                                    fetched.append(f"ollama/{m_name}")
                        if fetched:
                            ollama_models = fetched
            except Exception:
                pass

        async def fetch_kilocode():
            nonlocal kilocode_models
            kilocode_key = cm.get_api_key("kilocode") or os.environ.get(
                "KILOCODE_API_KEY"
            )
            if not kilocode_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(
                        "https://api.kilo.ai/api/gateway/models",
                        headers={"Authorization": f"Bearer {kilocode_key}"},
                        timeout=3.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        model_list = (
                            data
                            if isinstance(data, list)
                            else data.get("models", data.get("data", []))
                        )
                        for m in model_list:
                            model_id = m.get("id", m.get("model", ""))
                            if model_id:
                                if not model_id.startswith("kilocode/"):
                                    model_id = f"kilocode/{model_id}"
                                fetched.append(model_id)
                        if fetched:
                            kilocode_models = fetched
            except Exception:
                pass

        async def fetch_ollama_cloud():
            nonlocal ollama_cloud_models
            ollama_cloud_key = cm.get_api_key("ollama_cloud") or os.environ.get("OLLAMA_CLOUD_API_KEY")
            ollama_cloud_base = os.environ.get("OLLAMA_CLOUD_API_BASE") or "https://ollama.com/v1"
            if not ollama_cloud_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    headers = {"Authorization": f"Bearer {ollama_cloud_key}"}
                    resp = await client.get(f"{ollama_cloud_base}/models", headers=headers, timeout=2.0)
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        model_list = data if isinstance(data, list) else data.get("data", data.get("models", []))
                        for m in model_list:
                            m_id = m.get("id", m.get("name", ""))
                            if m_id:
                                if not m_id.startswith("ollama_cloud/"):
                                    m_id = f"ollama_cloud/{m_id}"
                                fetched.append(m_id)
                        if fetched:
                            ollama_cloud_models = fetched
            except Exception:
                pass

        async def fetch_antigravity():
            nonlocal antigravity_models
            try:
                from kogniterm.core.antigravity_client import AntigravityClient
                loop = asyncio.get_event_loop()
                models_tuples = await loop.run_in_executor(
                    None, AntigravityClient.fetch_available_models
                )
                if models_tuples:
                    fetched = []
                    for model_id, label in models_tuples:
                        if not model_id.startswith("antigravity/"):
                            model_id = f"antigravity/{model_id}"
                        fetched.append(model_id)
                    if fetched:
                        antigravity_models = fetched
            except Exception:
                pass

        async def fetch_opencode():
            nonlocal opencode_models
            opencode_key = cm.get_api_key("opencode") or os.environ.get(
                "OPENCODE_API_KEY"
            )
            if not opencode_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(
                        "https://opencode.ai/zen/v1/models",
                        headers={"Authorization": f"Bearer {opencode_key}"},
                        timeout=3.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        model_list = (
                            data
                            if isinstance(data, list)
                            else data.get("data", data.get("models", []))
                        )
                        for m in model_list:
                            model_id = m.get("id", m.get("model", ""))
                            if model_id and not model_id.startswith("opencode/"):
                                model_id = f"opencode/{model_id}"
                            if model_id:
                                fetched.append(model_id)
                        if fetched:
                            opencode_models = sorted(fetched)
            except Exception:
                pass

        async def fetch_inception():
            nonlocal inception_models
            inception_key = (
                cm.get_api_key("inception")
                or os.environ.get("INCEPTION_API_KEY")
                or os.environ.get("INCEPTIONLABS_API_KEY")
            )
            if not inception_key:
                return
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(
                        "https://api.inceptionlabs.ai/v1/models",
                        headers={"Authorization": f"Bearer {inception_key}"},
                        timeout=5.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched = []
                        model_list = (
                            data
                            if isinstance(data, list)
                            else data.get("data", data.get("models", []))
                        )
                        for m in model_list:
                            model_id = m.get("id", m.get("model", ""))
                            if model_id:
                                if not model_id.startswith("inception/"):
                                    model_id = f"inception/{model_id}"
                                fetched.append(model_id)
                        if fetched:
                            inception_models = fetched
            except Exception:
                pass

        # Ejecutar todas las consultas en paralelo
        await asyncio.gather(
            fetch_google(),
            fetch_openrouter(),
            fetch_openai(),
            fetch_anthropic(),
            fetch_ollama(),
            fetch_kilocode(),
            fetch_inception(),
            fetch_opencode(),
            fetch_ollama_cloud(),
            fetch_antigravity(),
            return_exceptions=True,
        )

        return {
            "providers": [
                {"id": "google", "name": "Google AI Studio", "models": google_models},
                {"id": "openrouter", "name": "OpenRouter", "models": openrouter_models},
                {"id": "openai", "name": "OpenAI", "models": openai_models},
                {"id": "anthropic", "name": "Anthropic", "models": anthropic_models},
                {"id": "ollama", "name": "Ollama Local", "models": ollama_models},
                {"id": "ollama_cloud", "name": "Ollama Cloud", "models": ollama_cloud_models},
                {"id": "antigravity", "name": "Google Antigravity", "models": antigravity_models},
                {
                    "id": "kilocode",
                    "name": "KiloCode Gateway",
                    "models": kilocode_models,
                },
                {
                    "id": "inception",
                    "name": "Inception Labs",
                    "models": inception_models,
                },
                {
                    "id": "opencode",
                    "name": "OpenCode Zen",
                    "models": opencode_models,
                },
            ]
        }

    async def get_cached_available_models(ttl_seconds: float = 60.0):
        nonlocal _cached_models_data, _cached_models_time
        now = time.time()
        if _cached_models_data and (now - _cached_models_time < ttl_seconds):
            return _cached_models_data
        data = await fetch_all_available_models()
        _cached_models_data = data
        _cached_models_time = now
        return data

    @application.get("/api/models/available", tags=["Configuración"])
    @application.get("/models/available", tags=["Configuración"])
    async def get_available_models():
        return await get_cached_available_models()
    @application.get("/api/config/llm", tags=["Configuración"])
    @application.get("/config/llm", tags=["Configuración"])
    async def get_llm_config():
        """Obtiene la configuración actual del LLM (enmascarando keys)."""
        from kogniterm.terminal.config_manager import ConfigManager

        cm = ConfigManager()

        model = (
            (pool._llm_service.model_name if pool._llm_service else None)
            or cm.get_config("default_model")
            or os.environ.get("LITELLM_MODEL", "google/gemini-1.5-flash")
        )

        # Detectar proveedor basado en el modelo
        provider = "google"
        model_lower = model.lower()
        # El prefijo de Zen gana: sus ids contienen 'gpt'/'claude'/'gemini'.
        if model_lower.startswith("opencode/") or model_lower.startswith("zen/"):
            provider = "opencode"
        elif "openrouter" in model_lower:
            provider = "openrouter"
        elif "gpt" in model_lower or "openai" in model_lower:
            provider = "openai"
        elif "claude" in model_lower or "anthropic" in model_lower:
            provider = "anthropic"
        elif "ollama" in model_lower:
            provider = "ollama"
        elif "kilocode" in model_lower:
            provider = "kilocode"
        elif "inception" in model_lower or "mercury" in model_lower:
            provider = "inception"
        elif "antigravity" in model_lower:
            provider = "antigravity"

        raw_key = cm.get_api_key(provider) or ""
        masked_key = (
            f"{raw_key[:4]}...{raw_key[-4:]}" if len(raw_key) > 8 else "********"
        )

        return {
            "provider": provider,
            "model": model,
            "api_key_masked": masked_key,
            "has_key": bool(raw_key),
            "reasoning_effort": cm.get_config("reasoning_effort") or "medium",
        }

    @application.post("/api/config/llm", tags=["Configuración"])
    @application.post("/config/llm", tags=["Configuración"])
    async def update_llm_config(req: LLMConfigRequest):
        """Actualiza el modelo y la API key del LLM en el ConfigManager y en las sesiones activas."""
        from kogniterm.terminal.config_manager import ConfigManager

        cm = ConfigManager()
        target_model = req.model

        # Guardar el modelo por defecto si se proporcionó, o si se especificó un proveedor
        if req.model:
            cm.set_project_config("default_model", req.model)
            cm.set_global_config("default_model", req.model)
            os.environ["LITELLM_MODEL"] = req.model
        elif req.provider:
            default_models = {
                "google": "google/gemini-1.5-flash",
                "openai": "openai/gpt-4o",
                "anthropic": "anthropic/claude-3-5-sonnet-20240620",
                "openrouter": "openrouter/google/gemini-2.5-flash",
                "ollama": "ollama/llama3",
                "ollama_cloud": "ollama_cloud/llama3:70b",
                "kilocode": "kilocode/kilo/auto",
                "inception": "inception/mercury-2",
                "opencode": "opencode/claude-sonnet-4-5",
                "antigravity": "antigravity/gemini-3-flash",
                "litellm": "google/gemini-1.5-flash",
            }
            new_model = default_models.get(req.provider.lower())
            if new_model:
                target_model = new_model
                cm.set_project_config("default_model", new_model)
                cm.set_global_config("default_model", new_model)
                os.environ["LITELLM_MODEL"] = new_model

        # Guardar la API key si se proporcionó
        if req.api_key:
            # Intentar inferir el proveedor si no viene explícitamente
            provider = req.provider
            if not provider:
                # Mapeo simple basado en el nombre del modelo
                t_model = target_model or cm.get_config("default_model") or ""
                model_lower = t_model.lower()
                if model_lower.startswith("opencode/") or model_lower.startswith("zen/"):
                    provider = "opencode"
                elif "gemini" in model_lower or "google" in model_lower:
                    provider = "google"
                elif "openai" in model_lower or "gpt" in model_lower:
                    provider = "openai"
                elif "anthropic" in model_lower or "claude" in model_lower:
                    provider = "anthropic"
                elif "openrouter" in model_lower:
                    provider = "openrouter"
                elif "ollama" in model_lower:
                    provider = "ollama_cloud"
                elif "kilocode" in model_lower:
                    provider = "kilocode"
                elif "inception" in model_lower or "mercury" in model_lower:
                    provider = "inception"
                elif "antigravity" in model_lower:
                    provider = "antigravity"
                else:
                    provider = "litellm"  # Fallback genérico

            cm.set_api_key(provider, req.api_key)

        # Recargar/Actualizar la configuración en el LLMService del pool si ya existe
        if pool._llm_service:
            if target_model:
                pool._llm_service.set_model(target_model)
            else:
                pool._llm_service.reload_config()

        # Sincronizar dinámicamente el nuevo modelo en todas las sesiones de agente activas en el pool
        with pool._lock:
            for session in pool._sessions.values():
                if session.llm_service:
                    if target_model:
                        session.llm_service.set_model(target_model)
                    else:
                        session.llm_service.reload_config()
                if hasattr(session, "manager") and session.manager:
                    eff_model = target_model or cm.get_config("default_model")
                    if eff_model and hasattr(session.manager, "set_model"):
                        session.manager.set_model(eff_model)

        return {
            "status": "ok",
            "model": target_model or cm.get_config("default_model"),
            "provider": req.provider or "inferred/ignored",
        }

    @application.get("/api/agents", tags=["Agentes"])
    async def list_native_agents():
        """Catálogo nativo de motores conversacionales seleccionables por mensaje."""
        from kogniterm.core.agents.agent_catalog import DEFAULT_CHAT_AGENT, describe_agents

        return {"agents": describe_agents(), "default": DEFAULT_CHAT_AGENT}

    @application.get("/api/engines", tags=["Agentes"])
    async def get_agent_engines(include_models: bool = Query(False)):
        """Devuelve el motor de IA activo y el estado de los motores CLI (Antigravity, OpenCode)."""
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.agents.cli_agent import detect_cli_engines, list_cli_models

        cm = ConfigManager()
        detected = detect_cli_engines()
        engines: Dict[str, Any] = {
            "builtin": {
                "id": "builtin",
                "name": "KogniTerm Nativo (SuperAgent)",
                "installed": True,
                "binary": "",
                "active_model": cm.get_config("default_model") or "",
            },
            "opencode": {
                **detected["opencode"],
                "active_model": cm.get_cli_model("opencode"),
            },
            "antigravity": {
                **detected["antigravity"],
                "active_model": cm.get_cli_model("antigravity"),
            },
        }
        if include_models:
            for eng in ("opencode", "antigravity"):
                if engines[eng]["installed"]:
                    engines[eng]["models"] = await list_cli_models(eng)
                else:
                    engines[eng]["models"] = []
        return {
            "active_engine": cm.get_agent_engine(),
            "engines": engines,
        }

    @application.post("/api/engines/select", tags=["Agentes"])
    async def select_agent_engine(req: EngineSelectRequest = Body(...)):
        """Cambia el motor de IA activo (builtin, antigravity u opencode) y opcionalmente su modelo CLI."""
        from kogniterm.terminal.config_manager import ConfigManager

        cm = ConfigManager()
        scope = "project" if (req.scope or "").lower() == "project" else "global"
        try:
            eng = cm.set_agent_engine(req.engine, scope=scope)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        active_cli_model = ""
        if eng in ("antigravity", "opencode"):
            if req.model is not None:
                active_cli_model = cm.set_cli_model(eng, req.model, scope=scope)
            else:
                active_cli_model = cm.get_cli_model(eng)

        target_agent = "super_agent" if eng == "builtin" else eng
        if pool is not None:
            for session in list(pool._sessions.values()):
                try:
                    if hasattr(session, "apply_agent_selection") and not getattr(session, "is_running", False):
                        session.apply_agent_selection(target_agent)
                    elif hasattr(session, "manager") and session.manager and hasattr(session.manager, "set_active_agent"):
                        session.manager.set_active_agent(target_agent)
                        session.active_agent = target_agent
                    if (
                        eng in ("antigravity", "opencode")
                        and hasattr(session, "manager")
                        and session.manager
                        and hasattr(session.manager, "set_cli_model")
                    ):
                        session.manager.set_cli_model(eng, active_cli_model)
                except Exception:
                    pass

        return {
            "status": "ok",
            "active_engine": eng,
            "model": active_cli_model if eng in ("antigravity", "opencode") else (cm.get_config("default_model") or ""),
        }

    # ── Gestión de Configuración (Adicionales) ──────────────────────────────

    @application.get("/api/config/all", tags=["Configuración"])
    async def get_all_config():
        """Obtiene la configuración global, de proyecto y combinada."""
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        global_conf = cm.load_global_config()
        project_conf = cm.load_project_config()
        merged_conf = cm.get_all_config()
        
        def mask_dict(d):
            res = {}
            for k, v in d.items():
                if any(s in k.lower() for s in ("key", "token", "secret")):
                    if v and len(str(v)) > 8:
                        res[k] = f"{str(v)[:4]}...{str(v)[-4:]}"
                    elif v:
                        res[k] = "********"
                    else:
                        res[k] = ""
                else:
                    res[k] = v
            return res
            
        return {
            "global": mask_dict(global_conf),
            "project": mask_dict(project_conf),
            "merged": mask_dict(merged_conf),
            "has_keys": {
                k: bool(v) for k, v in merged_conf.items() if any(s in k.lower() for s in ("key", "token", "secret"))
            }
        }

    @application.post("/api/config/set", tags=["Configuración"])
    async def set_config_value(req: SetConfigRequest = Body(...)):
        """Establece una variable de configuración en ámbito global o proyecto."""
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        
        if req.scope == "global":
            cm.set_global_config(req.key, req.value)
        else:
            cm.set_project_config(req.key, req.value)
            
        # Si cambia algo del LLM o modelo por defecto, recargar el servicio en el pool
        if req.key in ("default_model", "reasoning_effort") or req.key.startswith("api_key_"):
            if pool._llm_service:
                pool._llm_service.reload_config()

        if req.key == "auto_approve":
            with pool._lock:
                for session in pool._sessions.values():
                    if getattr(session, "command_approval_handler", None):
                        session.command_approval_handler.auto_approve = bool(req.value)

        return {"status": "ok", "key": req.key, "scope": req.scope}

    @application.post("/api/config/set_key", tags=["Configuración"])
    async def set_key_endpoint(req: SetKeyRequest = Body(...)):
        """Establece una API Key para un proveedor en ámbito global o proyecto."""
        from kogniterm.terminal.config_manager import ConfigManager
        val = req.key_value if req.key_value is not None else req.key
        if val is None:
            raise HTTPException(status_code=400, detail="Must provide 'key_value' or 'key'")
        cm = ConfigManager()
        cm.set_api_key(req.provider, val, scope=req.scope)
        if pool._llm_service:
            pool._llm_service.reload_config()
        return {"status": "ok", "provider": req.provider, "scope": req.scope}

    @application.post("/api/config/telegram/detect-chat-id", tags=["Configuración"])
    async def detect_telegram_chat_id(req: TelegramDetectRequest):
        """Busca el primer chat_id privado que interactúa con el bot en un timeout corto."""
        from kogniterm.terminal.telegram_chatid_helper import get_first_private_chat_id
        # Hacemos una llamada rápida con timeout de 15 segundos
        loop = asyncio.get_event_loop()
        chat_id = await loop.run_in_executor(
            None, get_first_private_chat_id, req.token, 15
        )
        return {"chat_id": chat_id}

    # ── Gestión de Servidores MCP ──────────────────────────────────────────

    @application.get("/api/mcp/servers", tags=["MCP"])
    async def list_mcp_servers():
        """Obtiene la lista de servidores MCP configurados y su estado."""
        from kogniterm.core.mcp.mcp_manager import MCPManager
        manager = MCPManager.get_instance()
        return manager.get_all_servers_status()

    @application.post("/api/mcp/servers", tags=["MCP"])
    async def set_mcp_server(payload: dict = Body(...)):
        """Crea o actualiza la configuración de un servidor MCP.
        
        Soporta formato KogniTerm ({name, config, scope}), formato Claude Desktop
        ({mcpServers: {...}}), o JSON crudo en {raw_json, scope}.
        """
        from kogniterm.core.mcp.env_utils import normalize_mcp_config, parse_claude_or_mcp_json
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.mcp.mcp_manager import MCPManager

        scope = payload.get("scope", "project")
        cm = ConfigManager()

        # Si viene raw_json o formato mcpServers directo
        if "raw_json" in payload or "mcpServers" in payload:
            target_data = payload.get("raw_json") if "raw_json" in payload else payload
            parsed_servers = parse_claude_or_mcp_json(target_data, fallback_name=payload.get("name", "mcp-server"))
            if not parsed_servers:
                raise HTTPException(status_code=400, detail="No se encontraron servidores válidos en el JSON proporcionado")
            saved_names = []
            for s_name, s_conf in parsed_servers:
                norm_conf = normalize_mcp_config(s_conf)
                cm.set_mcp_server(s_name, norm_conf, scope=scope)
                saved_names.append(s_name)
            await MCPManager.get_instance().reload()
            return {"status": "ok", "names": saved_names}

        name = payload.get("name")
        config = payload.get("config", {})
        if not name:
            raise HTTPException(status_code=400, detail="El nombre del servidor es requerido")

        norm_config = normalize_mcp_config(config)
        cm.set_mcp_server(name, norm_config, scope=scope)
        await MCPManager.get_instance().reload()
        return {"status": "ok", "name": name}

    @application.delete("/api/mcp/servers/{name}", tags=["MCP"])
    async def delete_mcp_server(name: str, scope: str = "all"):
        """Elimina la configuración de un servidor MCP."""
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        removed = cm.delete_mcp_server(name, scope=scope)
        # Compat: clientes antiguos envían scope=project aunque el servidor
        # viva en global. Si no se encontró ahí, reintentar en todos lados
        # antes de dar 404, para que el borrado funcione sin rebuild.
        if not removed and scope != "all":
            removed = cm.delete_mcp_server(name, scope="all")
        if not removed:
            raise HTTPException(status_code=404, detail=f"Servidor MCP '{name}' no encontrado")

        from kogniterm.core.mcp.mcp_manager import MCPManager
        await MCPManager.get_instance().reload()
        return {"status": "ok", "name": name}

    @application.post("/api/mcp/servers/{name}/toggle", tags=["MCP"])
    async def toggle_mcp_server(name: str, scope: str = "all"):
        """Alterna el estado habilitado/deshabilitado de un servidor MCP."""
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        servers = cm.get_mcp_servers()
        if name in servers:
            conf = dict(servers[name])
            conf.pop("source", None)
            conf["disabled"] = not conf.get("disabled", False)
            # Resolver dónde está guardado realmente (project > global);
            # si solo es externo, crear el override en project. Se ignora
            # el scope del cliente si el servidor no vive ahí (clientes
            # antiguos siempre mandan scope=project).
            project_servers = cm.load_project_config().get("mcpServers", {}) or {}
            global_servers = cm.load_global_config().get("mcpServers", {}) or {}
            if scope in ("project", "global") and name in (
                project_servers if scope == "project" else global_servers
            ):
                target_scope = scope
            elif name in project_servers:
                target_scope = "project"
            elif name in global_servers:
                target_scope = "global"
            else:
                target_scope = "project"
            cm.set_mcp_server(name, conf, scope=target_scope)
            from kogniterm.core.mcp.mcp_manager import MCPManager
            await MCPManager.get_instance().reload()
            return {"status": "ok", "name": name, "disabled": conf["disabled"]}
        raise HTTPException(status_code=404, detail="Servidor MCP no encontrado")

    @application.post("/api/mcp/test-connection", tags=["MCP"])
    async def test_mcp_connection(config: dict = Body(...)):
        """Prueba la conexión con un servidor MCP sin guardar."""
        from kogniterm.core.mcp.env_utils import normalize_mcp_config, parse_claude_or_mcp_json
        from kogniterm.core.mcp.mcp_manager import MCPManager

        # Soporte si envían {raw_json: "..."}
        if "raw_json" in config:
            parsed = parse_claude_or_mcp_json(config["raw_json"])
            if parsed:
                _, config = parsed[0]

        norm_config = normalize_mcp_config(config)
        res = await MCPManager.get_instance().test_connection(norm_config)
        return res

    @application.get("/api/skills", tags=["Skills"])
    async def get_skills():
        """Lista todas las skills registradas clasificadas por su ámbito."""
        await pool.wait_until_ready()
        if not pool._llm_service or not pool._llm_service.skill_manager:
            return {"skills": []}
            
        sm = pool._llm_service.skill_manager
        try:
            sm.discover_all_skills()
        except Exception as e:
            logger.error(f"Error descubriendo skills: {e}")
            
        result = []
        for name, skill in sm.skills.items():
            path_str = str(skill.path.resolve())
            
            # bundled (por defecto)
            if hasattr(sm, 'bundled_path') and sm.bundled_path and (path_str.startswith(str(sm.bundled_path.resolve())) or (hasattr(sm, 'legacy_bundled_path') and sm.legacy_bundled_path and path_str.startswith(str(sm.legacy_bundled_path.resolve())))):
                scope = "default"
            # managed (creadas por el agente)
            elif hasattr(sm, 'managed_path') and sm.managed_path and path_str.startswith(str(sm.managed_path.resolve())):
                scope = "agent"
            # global (globales)
            elif (hasattr(sm, 'global_skills_path') and sm.global_skills_path and path_str.startswith(str(sm.global_skills_path.resolve()))) or (hasattr(sm, 'user_skills_path') and sm.user_skills_path and path_str.startswith(str(sm.user_skills_path.resolve()))):
                scope = "global"
            # workspace (del proyecto)
            elif (hasattr(sm, 'workspace_path') and sm.workspace_path and path_str.startswith(str(sm.workspace_path.resolve()))) or (hasattr(sm, 'legacy_workspace_path') and sm.legacy_workspace_path and path_str.startswith(str(sm.legacy_workspace_path.resolve()))):
                scope = "workspace"
            else:
                scope = "external"
                
            tools = []
            for tool in skill.tools:
                tools.append({
                    "name": getattr(tool, 'name', tool.__class__.__name__),
                    "description": getattr(tool, 'description', '')
                })
                
            result.append({
                "name": skill.name,
                "version": skill.version,
                "author": skill.author,
                "description": skill.description,
                "category": skill.category,
                "scope": scope,
                "path": path_str,
                "security_level": skill.security_level,
                "tags": skill.tags,
                "dependencies": skill.dependencies,
                "tools": tools,
                "loaded": skill.loaded
            })
            
        return {"skills": result}

    # ── Utilidades Desktop (Ejecución y Archivos) ─────────────────────────────

    @application.get("/api/workspace/status", tags=["Desktop"])
    async def workspace_status(session_id: Optional[str] = None):
        """Obtiene el estado del workspace (indexación, etc)."""
        try:
            # Esperar a que el pool y el LLMService estén listos para evitar colisiones en ChromaDB al arranque
            await pool.wait_until_ready()

            workspace_path = os.getcwd()
            indexed = False

            if session_id:
                s = pool.get(session_id)
                if s and getattr(s, "workspace_dir", None):
                    workspace_path = s.workspace_dir
                elif pool._thread_manager:
                    t_info = pool._thread_manager.get_thread(session_id)
                    if t_info and getattr(t_info, "workspace_dir", None):
                        workspace_path = t_info.workspace_dir
                from kogniterm.core.context.vector_db_manager import VectorDBManager
                try:
                    vdb = VectorDBManager(workspace_path)
                    indexed = vdb.is_indexed()
                    vdb.close()
                except Exception:
                    pass
            else:
                if pool._llm_service and pool._llm_service.vector_db_manager:
                    indexed = pool._llm_service.vector_db_manager.is_indexed()

            return {"indexed": indexed, "path": workspace_path}
        except Exception as e:
            return {"indexed": False, "error": str(e), "path": os.getcwd()}

    @application.get("/api/workspace/files", tags=["Desktop"])
    async def search_workspace_files(
        query: str = "",
        session_id: Optional[str] = None,
        max_results: int = 20
    ):
        """Busca archivos del workspace utilizando la búsqueda difusa de file_completer."""
        try:
            workspace_path = os.getcwd()
            if session_id:
                s = pool.get(session_id)
                if s and getattr(s, "workspace_dir", None):
                    workspace_path = s.workspace_dir
                elif pool._thread_manager:
                    t_info = pool._thread_manager.get_thread(session_id)
                    if t_info and getattr(t_info, "workspace_dir", None):
                        workspace_path = t_info.workspace_dir

            from kogniterm.terminal.file_completer import is_ignored_path, fuzzy_match_files

            exclude_extensions = {'.pyc', '.tmp', '.log', '.swp', '.bak', '.old', '.pyfly'}
            items = []

            for root, dirs, files in os.walk(workspace_path):
                dirs[:] = [d for d in dirs if not is_ignored_path(d) and not d.startswith('.')]
                try:
                    rel_root = os.path.relpath(root, workspace_path)
                except ValueError:
                    continue

                for d in dirs:
                    rel_dir = os.path.join(rel_root, d) + '/' if rel_root != '.' else d + '/'
                    items.append(rel_dir)

                for f in files:
                    if f.startswith('.') or any(f.endswith(ext) for ext in exclude_extensions):
                        continue
                    rel_path = os.path.join(rel_root, f) if rel_root != '.' else f
                    items.append(rel_path)

                    if len(items) > 10000:
                        break
                if len(items) > 10000:
                    break

            if query and query.strip():
                matches = fuzzy_match_files(query, items, workspace_path, max_results=max_results)
                results = []
                for score, path_str, meta in matches:
                    is_dir = path_str.endswith('/') or os.path.isdir(os.path.join(workspace_path, path_str))
                    results.append({
                        "path": path_str,
                        "display": path_str,
                        "is_dir": is_dir,
                        "meta": meta
                    })
            else:
                results = []
                for item in items[:max_results]:
                    is_dir = item.endswith('/') or os.path.isdir(os.path.join(workspace_path, item))
                    ext = os.path.splitext(item)[1]
                    from kogniterm.terminal.file_completer import _get_file_meta_icon
                    meta = "📁 dir" if is_dir else _get_file_meta_icon(ext)
                    results.append({
                        "path": item,
                        "display": item,
                        "is_dir": is_dir,
                        "meta": meta
                    })

            return {"query": query, "results": results}
        except Exception as e:
            logger.error(f"Error buscando archivos del workspace: {e}")
            return {"query": query, "results": [], "error": str(e)}

    @application.post("/api/workspace/index", tags=["Desktop"])
    async def trigger_indexing(session_id: Optional[str] = None):
        """Inicia el proceso de indexación del codebase en segundo plano."""
        asyncio.create_task(run_indexing_task(session_id))
        return {"status": "started", "message": "Indexación iniciada en segundo plano."}

    async def run_indexing_task(session_id: Optional[str] = None):
        """Tarea de fondo para indexar el codebase."""
        project_path = os.getcwd()
        if session_id:
            s = pool.get(session_id)
            if s and getattr(s, "workspace_dir", None):
                project_path = s.workspace_dir
        try:
            from kogniterm.core.context.codebase_indexer import CodebaseIndexer
            from kogniterm.core.context.vector_db_manager import VectorDBManager

            # Helper para enviar progreso si hay una sesión asociada
            def progress_callback(current, total, description):
                if session_id:
                    s = pool.get(session_id)
                    if s:
                        s.ui._push(
                            "indexing_progress",
                            {
                                "current": current,
                                "total": total,
                                "description": description,
                                "percentage": int((current / total) * 100)
                                if total > 0
                                else 0,
                            },
                        )

            indexer = CodebaseIndexer(project_path)
            chunks = await indexer.index_project(
                project_path, show_progress=False, progress_callback=progress_callback
            )

            if chunks:
                if pool._llm_service and pool._llm_service.vector_db_manager:
                    vdb = pool._llm_service.vector_db_manager
                    vdb.clear_collection()
                    vdb.add_chunks(chunks)
                else:
                    vdb = VectorDBManager(project_path)
                    vdb.clear_collection()
                    vdb.add_chunks(chunks)
                    vdb.close()

                if session_id:
                    s = pool.get(session_id)
                    if s:
                        s.ui._push("indexing_complete", {"chunks": len(chunks)})
            else:
                if session_id:
                    s = pool.get(session_id)
                    if s:
                        s.ui._push("indexing_complete", {"chunks": 0})

        except Exception as e:
            logger.error(f"Error en tarea de indexación: {e}")
            if session_id:
                s = pool.get(session_id)
                if s:
                    s.ui._push("indexing_error", {"message": str(e)})

    @application.post("/api/execute", response_model=CommandResponse, tags=["Desktop"])
    async def execute_command(request: CommandRequest):
        """Ejecuta un comando y devuelve la salida."""
        try:
            if not request.command or not request.command.strip():
                return CommandResponse(output="", error="Empty command", exitCode=1)

            args = shlex.split(request.command, posix=True)
            if not args:
                return CommandResponse(output="", error="Empty command", exitCode=1)

            process = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await process.communicate()
            return CommandResponse(
                output=stdout.decode("utf-8") if stdout else "",
                error=stderr.decode("utf-8") if stderr else "",
                exitCode=process.returncode or 0,
            )
        except Exception as e:
            return CommandResponse(output="", error=str(e), exitCode=1)

    @application.post(
        "/api/files/list", response_model=DirectoryResponse, tags=["Desktop"]
    )
    async def list_directory(request: DirectoryRequest):
        """Lista el contenido de un directorio."""
        try:
            path = os.path.abspath(request.path)
            items = []
            for entry in os.scandir(path):
                if entry.name.startswith("."):
                    continue
                item = FileItem(
                    name=entry.name,
                    path=entry.path,
                    isDirectory=entry.is_dir(),
                    size=entry.stat().st_size if entry.is_file() else None,
                )
                items.append(item)
            items.sort(key=lambda x: (not x.isDirectory, x.name.lower()))
            return DirectoryResponse(items=items, currentPath=path)
        except Exception as e:
            return DirectoryResponse(items=[], currentPath=request.path)

    # ── Gestión de sesiones ─────────────────────────────────────────────────────

    @application.get("/sessions", tags=["Sesiones"])
    async def list_sessions():
        """Lista todas las sesiones activas con su estado."""
        await pool.wait_until_ready()
        return {"sessions": pool.list_all()}

    @application.post("/sessions", tags=["Sesiones"], status_code=201)
    async def create_session(req: SessionCreateRequest = SessionCreateRequest()):
        """Crea una nueva sesión de agente y la mantiene en memoria."""
        await pool.wait_until_ready()
        sid = req.session_id or pool.new_session_id()
        session = pool.get_or_create(sid, workspace_dir=req.workspace_dir)
        return {
            "session_id": session.session_id,
            "created_at": session.created_at.isoformat(),
        }

    @application.delete("/sessions/{session_id}", tags=["Sesiones"])
    async def delete_session(session_id: str):
        """Elimina una sesión y libera su memoria."""
        await pool.wait_until_ready()
        deleted = pool.delete(session_id)
        if not deleted:
            raise HTTPException(
                status_code=404, detail=f"Sesión '{session_id}' no encontrada."
            )
        return {"deleted": session_id}

    @application.post("/api/sessions/{session_id}/close", tags=["Sesiones"])
    async def close_session(session_id: str):
        """Notifica que una sesión ha finalizado (ej. TUI cerrada)."""
        await pool.wait_until_ready()
        session = pool.get(session_id)
        if session:
            # Forzar guardado final por seguridad
            if session.thread_manager:
                session.thread_manager.save_thread_messages(
                    session_id, session.agent_state.messages
                )
            logger.info(f"[Server] Sesión {session_id} cerrada correctamente.")
            return {"status": "closed", "session_id": session_id}
        return {"status": "not_found", "session_id": session_id}

    # ── OpenCode Compatibility API Layer ───────────────────────────────────────

    def _workspace_project_id(ws_dir: Optional[str] = None) -> str:
        """ID de proyecto estable derivado del workspace (misma lógica que ThreadManager)."""
        import hashlib

        clean = safe_abs_path(ws_dir) if ws_dir else safe_abs_path(os.getcwd())
        digest = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:12]
        return f"ws-{digest}"

    def _workspace_to_project(ws_dir: str, name: Optional[str] = None):
        """Mapea un workspace (carpeta de trabajo) al shape Project que espera el desktop."""
        clean = safe_abs_path(ws_dir)
        now_ms = int(datetime.datetime.now().timestamp() * 1000)
        return {
            "id": _workspace_project_id(clean),
            "worktree": clean,
            "directory": clean,
            "name": name or os.path.basename(clean.rstrip("/")) or clean,
            "sandboxes": [],
            "time": {"created": now_ms, "updated": now_ms},
        }

    def _format_session_info(session_id: str, ws_dir: Optional[str] = None, title: Optional[str] = None, created_ms: Optional[int] = None):
        now_ms = int(datetime.datetime.now().timestamp() * 1000)
        t_ms = created_ms or now_ms
        dir_path = safe_abs_path(ws_dir) if ws_dir else safe_abs_path(os.getcwd())
        return {
            "id": session_id,
            "projectID": _workspace_project_id(dir_path),
            "title": title or "Terminal Session",
            "cost": 0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "time": {
                "created": t_ms,
                "updated": t_ms,
            },
            "location": {
                "directory": dir_path,
            },
        }

    @application.get("/api/session", tags=["Sesiones (OpenCode Compat)"])
    @application.get("/session", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_list_sessions(
        request: Request,
        directory: Optional[str] = None,
        limit: int = 50,
        order: str = "desc",
        parentID: Optional[str] = None,
        cursor: Optional[str] = None,
        search: Optional[str] = None,
    ):
        await pool.wait_until_ready()
        session_list = []
        seen = set()

        # In-memory sessions
        with pool._lock:
            for s in pool._sessions.values():
                seen.add(s.session_id)
                c_ms = int(s.created_at.timestamp() * 1000)
                session_list.append(_format_session_info(
                    session_id=s.session_id,
                    ws_dir=s.workspace_dir,
                    title=getattr(s, "title", "Terminal Session"),
                    created_ms=c_ms,
                ))

        # Saved threads
        if pool._thread_manager:
            dirs = [safe_abs_path(directory)] if directory else []
            threads = pool._thread_manager.list_threads(additional_dirs=dirs)
            for t in threads:
                tid = t.get("thread_id") or t.get("id")
                if tid and tid not in seen:
                    seen.add(tid)
                    updated_at_str = t.get("updated_at") or t.get("created_at")
                    try:
                        ts = int(datetime.datetime.fromisoformat(updated_at_str).timestamp() * 1000)
                    except Exception:
                        ts = int(datetime.datetime.now().timestamp() * 1000)
                    session_list.append(_format_session_info(
                        session_id=tid,
                        ws_dir=t.get("workspace_dir"),
                        title=t.get("title") or "Chat Session",
                        created_ms=ts,
                    ))

        # Filtrar por workspace cuando el desktop pide un directorio concreto:
        # cada hilo/chat pertenece al workspace indicado por su workspace_dir,
        # igual que en la TUI (`/session list` muestra Workspace por hilo).
        if directory:
            wanted = safe_abs_path(directory)
            # Registrar el directorio para que list_threads también escanee
            # hilos guardados físicamente bajo ese workspace.
            if pool._thread_manager:
                pool._thread_manager.register_workspace(wanted)
            session_list = [
                s for s in session_list
                if safe_abs_path(s.get("location", {}).get("directory")) == wanted
            ]

        if search:
            needle = search.lower()
            session_list = [
                s for s in session_list
                if needle in (s.get("id") or "").lower()
                or needle in (s.get("title") or "").lower()
            ]

        if order == "desc":
            session_list.sort(key=lambda x: x["time"]["created"], reverse=True)
        else:
            session_list.sort(key=lambda x: x["time"]["created"])

        items = session_list[:limit]
        if request.url.path.startswith("/api/"):
            return {"data": items, "cursor": {"next": None, "previous": None}}
        return items

    @application.get("/api/session/active", tags=["Sesiones (OpenCode Compat)"])
    @application.get("/session/active", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_active_sessions(request: Request):
        await pool.wait_until_ready()
        active = {}
        with pool._lock:
            for sid in pool._sessions.keys():
                active[sid] = {"type": "running"}
        if request.url.path.startswith("/api/"):
            return {"data": active}
        return active

    @application.get("/api/session/{session_id}", tags=["Sesiones (OpenCode Compat)"])
    @application.get("/session/{session_id}", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_get_session(session_id: str, request: Request):
        await pool.wait_until_ready()
        s = pool.get(session_id)
        item = None
        if s:
            c_ms = int(s.created_at.timestamp() * 1000)
            item = _format_session_info(s.session_id, s.workspace_dir, getattr(s, "title", None), c_ms)
        elif pool._thread_manager:
            th = pool._thread_manager.get_thread(session_id)
            if th:
                ws_dir = getattr(th, "workspace_dir", None) or (th.get("workspace_dir") if isinstance(th, dict) else None)
                title = getattr(th, "title", None) or (th.get("title") if isinstance(th, dict) else None)
                cat = getattr(th, "created_at", None) or (th.get("created_at") if isinstance(th, dict) else None)
                created_ms = None
                if cat:
                    try:
                        created_ms = int(datetime.datetime.fromisoformat(cat).timestamp() * 1000)
                    except Exception:
                        pass
                item = _format_session_info(session_id, ws_dir, title, created_ms)
        if not item:
            item = _format_session_info(session_id)
        if request.url.path.startswith("/api/"):
            return {"data": item}
        return item

    @application.post("/api/session", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_create_session(request: Request, req: Any = Body(default={})):
        await pool.wait_until_ready()
        sid = None
        ws_dir = None
        if isinstance(req, dict):
            sid = req.get("id")
            loc = req.get("location")
            if isinstance(loc, dict):
                ws_dir = loc.get("directory")
        sid = sid or pool.new_session_id()
        session = pool.get_or_create(sid, workspace_dir=ws_dir)
        c_ms = int(session.created_at.timestamp() * 1000)
        item = _format_session_info(session.session_id, session.workspace_dir, None, c_ms)
        if request.url.path.startswith("/api/"):
            return {"data": item}
        return item

    @application.delete("/api/session/{session_id}", tags=["Sesiones (OpenCode Compat)"])
    @application.delete("/session/{session_id}", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_delete_session(session_id: str, request: Request):
        await pool.wait_until_ready()
        pool.delete(session_id)
        if pool._thread_manager:
            pool._thread_manager.delete_thread(session_id)
        if request.url.path.startswith("/api/"):
            return {"data": True}
        return True

    @application.post("/api/session/{session_id}/prompt", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session/{session_id}/prompt", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/api/session/{session_id}/prompt_async", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session/{session_id}/prompt_async", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_prompt(session_id: str, request: Request, req: Any = Body(...)):
        """
        Envía un mensaje al agente de forma asíncrona (fire-and-forget).
        Retorna inmediatamente con el messageID. Los eventos de la respuesta
        se entregan via el stream SSE de /sse/{session_id} o WebSocket /ws/{session_id}.

        Compatible con el SDK de OpenCode v1 (promptAsync) y v2 (prompt).
        Formatos de body aceptados:
          - SDK v1: { "parts": [{"type": "text", "text": "..."}], "messageID": "..." }
          - SDK v2: { "text": "...", "messageID": "..." }
          - Simplificado: { "message": "..." }
        """
        await pool.wait_until_ready()
        message_id = str(uuid.uuid4())

        # Extraer el texto del mensaje desde cualquiera de los formatos del SDK
        message_text = ""
        images: list = []
        if isinstance(req, dict):
            # Formato v1: parts array
            parts = req.get("parts") or []
            for part in parts:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        message_text += part.get("text", "")
                    elif part.get("type") == "file":
                        url = part.get("url") or part.get("uri", "")
                        if url:
                            images.append(url)
            # Formato v2: campo texto directo
            if not message_text:
                message_text = req.get("text") or req.get("message") or ""
            # Fallback: prompt string directo
            if not message_text:
                message_text = str(req.get("prompt") or "")
            # Override de messageID si el cliente provee uno
            message_id = req.get("messageID") or req.get("id") or message_id

        if not message_text:
            logger.warning(f"[{session_id}] prompt_async: cuerpo vacío o sin texto reconocible")
            message_text = ""

        # Obtener o crear sesión
        session = pool.get_or_create(session_id)

        # Actualizar workspace si el cliente lo informa vía header o body
        directory_header = request.headers.get("x-opencode-directory") or request.headers.get("X-Opencode-Directory")
        directory_body = req.get("location", {}).get("directory") if isinstance(req, dict) else None
        directory = directory_header or directory_body
        if directory:
            try:
                # El header viene URL-encoded, decodificar
                from urllib.parse import unquote
                decoded_dir = unquote(directory)
                session.update_workspace_dir(decoded_dir)
            except Exception as exc:
                logger.debug(f"[{session_id}] No se pudo actualizar workspace desde header: {exc}")

        session.last_user_message_id = message_id
        if hasattr(session, "ui") and session.ui:
            session.ui.last_user_message_id = message_id

        # Extraer agente solicitado si el cliente lo especifica (ej. Desktop/OpenCode)
        requested_agent = req.get("agent") if isinstance(req, dict) else None

        # Lanzar el agente en background (fire-and-forget) solo si hay mensaje
        if message_text:
            asyncio.create_task(
                session.send(
                    message_text,
                    pool._executor,
                    images=images or None,
                    user_message_id=message_id,
                    agent=requested_agent,
                )
            )

        res = {
            "id": message_id,
            "sessionID": session_id,
            "admittedSeq": 0,
            "type": "user",
            "timeCreated": int(__import__("time").time() * 1000),
            "data": {"text": message_text},
            "delivery": "steer",
        }
        if request.url.path.startswith("/api/"):
            return {"data": res}
        return res

    @application.post("/api/session/{session_id}/command", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session/{session_id}/command", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_command(session_id: str, request: Request, req: Any = Body(...)):
        """Ejecuta un comando de sesión (ej: /compact, /model, /reset)."""
        await pool.wait_until_ready()
        message_id = str(uuid.uuid4())
        cmd = ""
        args = ""
        if isinstance(req, dict):
            cmd = req.get("command", "")
            args = req.get("arguments", "")
            message_id = req.get("id") or req.get("messageID") or message_id

        full_text = f"/{cmd} {args}".strip() if cmd else ""
        session = pool.get_or_create(session_id)
        if full_text:
            asyncio.create_task(session.send(full_text, pool._executor))

        res = {
            "id": message_id,
            "sessionID": session_id,
            "admittedSeq": 0,
            "type": "user",
            "timeCreated": int(__import__("time").time() * 1000),
            "data": {"text": full_text},
            "delivery": "steer",
        }
        if request.url.path.startswith("/api/"):
            return {"data": res}
        return res


    @application.post("/api/session/{session_id}/compact", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session/{session_id}/compact", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_compact(session_id: str, request: Request):
        """Compacta el historial de la sesión."""
        await pool.wait_until_ready()
        session = pool.get(session_id)
        if not session:
            if request.url.path.startswith("/api/"):
                raise HTTPException(status_code=404, detail="Session not found")
            raise HTTPException(status_code=404, detail="Session not found")
        
        if len(session.agent_state.messages) > 2:
            try:
                compress_func = (
                    getattr(session.llm_service, "compress_history", None)
                    or getattr(session.llm_service, "summarize_conversation_history", None)
                )
                if compress_func:
                    summary = await asyncio.get_event_loop().run_in_executor(
                        pool._executor,
                        compress_func,
                        session.agent_state.messages
                    )
                    summary_failed = (
                        not summary
                        or (isinstance(summary, str) and (summary.startswith("Error") or summary.startswith("Could not")))
                    )
                    if not summary_failed:
                        from langchain_core.messages import SystemMessage
                        from kogniterm.core.history_manager import HistoryManager
                        import os as _os
                        try:
                            keep_n = int(_os.getenv("KOGNITERM_COMPRESS_KEEP_MSGS", "20"))
                        except Exception:
                            keep_n = 20
                        hm = getattr(session, "history_manager", None) or getattr(session.llm_service, "history_manager", None)
                        if hm is not None and hasattr(hm, "build_compressed_history"):
                            try:
                                built = hm.build_compressed_history(
                                    list(session.agent_state.messages),
                                    summary if isinstance(summary, str) else str(summary),
                                    keep_recent=keep_n,
                                    base_system_message=None,
                                )
                            except Exception:
                                built = None
                            if isinstance(built, list) and built:
                                session.agent_state.messages = built
                            else:
                                session.agent_state.messages = [SystemMessage(content=f"{HistoryManager.SUMMARY_MARKER}\n\n{summary}")]
                        else:
                            session.agent_state.messages = [SystemMessage(content=f"{HistoryManager.SUMMARY_MARKER}\n\n{summary}")]
                        if hasattr(session, "llm_service") and session.llm_service:
                            session.llm_service.conversation_history = session.agent_state.messages
                        if hasattr(session, "history_manager") and session.history_manager:
                            session.history_manager.conversation_history = session.agent_state.messages
                        if session.thread_manager:
                            session.thread_manager.save_thread_messages(session_id, session.agent_state.messages)
                        
                        if request.url.path.startswith("/api/"):
                            return {"data": {"admittedSeq": 0, "id": str(uuid.uuid4()), "sessionID": session_id, "timeCreated": int(time.time() * 1000), "type": "compaction"}}
                        return {"admittedSeq": 0, "id": str(uuid.uuid4()), "sessionID": session_id, "timeCreated": int(time.time() * 1000), "type": "compaction"}
            except Exception as e:
                logger.error(f"Error compacting session {session_id}: {e}")
        
        if request.url.path.startswith("/api/"):
            return {"data": {"admittedSeq": 0, "id": str(uuid.uuid4()), "sessionID": session_id, "timeCreated": int(time.time() * 1000), "type": "compaction"}}
        return {"admittedSeq": 0, "id": str(uuid.uuid4()), "sessionID": session_id, "timeCreated": int(time.time() * 1000), "type": "compaction"}

    @application.post("/api/session/{session_id}/interrupt", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session/{session_id}/interrupt", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_interrupt(session_id: str, request: Request):
        await pool.wait_until_ready()
        s = pool.get(session_id)
        if s:
            s.interrupt()
        if request.url.path.startswith("/api/"):
            return {"data": True}
        return True

    @application.post("/api/session/{session_id}/abort", tags=["Sesiones (OpenCode Compat)"])
    @application.post("/session/{session_id}/abort", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_abort(session_id: str, request: Request):
        return await opencode_session_interrupt(session_id, request)

    @application.get("/api/session/{session_id}/todo", tags=["Sesiones (OpenCode Compat)"])
    @application.get("/session/{session_id}/todo", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_todos(session_id: str, request: Request):
        """Retorna las tareas (todos) activas del TaskTracker para esta sesión."""
        await pool.wait_until_ready()
        s = pool.get(session_id)
        todos = getattr(s.ui, "current_todos", []) if s and hasattr(s, "ui") else []
        if request.url.path.startswith("/api/"):
            return {"data": todos}
        return todos

    @application.get("/api/session/{session_id}/message", tags=["Sesiones (OpenCode Compat)"])
    @application.get("/session/{session_id}/message", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_messages(session_id: str, request: Request, limit: int = 100):
        """Retorna el historial de mensajes de la sesión compatible con OpenCode / KogniTerm Desktop."""
        await pool.wait_until_ready()
        s = pool.get(session_id)
        raw_msgs = []
        if s and hasattr(s, "agent_state") and s.agent_state:
            raw_msgs = s.agent_state.messages
        elif pool._thread_manager:
            raw_msgs = pool._thread_manager.load_thread_messages(session_id) or []

        from langchain_core.messages import HumanMessage, AIMessage, SystemMessage, ToolMessage

        # Mapear salidas de herramientas desde ToolMessages históricos
        tool_outputs_map = {}
        for m in raw_msgs:
            if isinstance(m, ToolMessage) or getattr(m, "type", None) == "tool":
                t_id = getattr(m, "tool_call_id", None)
                if t_id:
                    tool_outputs_map[t_id] = m.content if isinstance(m.content, str) else str(m.content)

        formatted = []
        now_ms = int(time.time() * 1000)
        num_msgs = len(raw_msgs)
        last_user_id = getattr(s, "last_user_message_id", None) if s else None

        last_human_idx = -1
        for idx in range(num_msgs - 1, -1, -1):
            if isinstance(raw_msgs[idx], HumanMessage):
                last_human_idx = idx
                break

        for i, m in enumerate(raw_msgs):
            # Monotonic chronological timestamp: older messages earlier, latest message at now_ms
            msg_time = now_ms - (num_msgs - 1 - i) * 1000
            content_str = m.content if isinstance(m.content, str) else str(m.content)
            if isinstance(m, HumanMessage):
                m_id = getattr(m, "id", None)
                if not m_id:
                    if i == last_human_idx and getattr(s, "last_user_message_id", None):
                        m_id = s.last_user_message_id
                    else:
                        m_id = f"user-msg-{i}"
                last_user_id = m_id
                formatted.append({
                    "id": m_id,
                    "sessionID": session_id,
                    "type": "user",
                    "role": "user",
                    "text": content_str,
                    "time": {"created": msg_time, "completed": msg_time},
                    "files": [],
                    "agents": [],
                    "parts": [
                        {
                            "id": f"part-u-{i}",
                            "sessionID": session_id,
                            "messageID": m_id,
                            "type": "text",
                            "text": content_str,
                        }
                    ],
                })
            elif isinstance(m, AIMessage):
                m_id = getattr(m, "id", None) or f"asst-msg-{i}"
                parts = []
                content_items = []
                # Si hay tool_calls, agregarlos con sus salidas normalizadas
                tool_calls = getattr(m, "tool_calls", None) or []
                for tc in tool_calls:
                    tc_id = tc.get("id") or str(uuid.uuid4())
                    raw_name = tc.get("name", "tool")
                    is_bash = (
                        raw_name in {"execute_command", "execute_command_tool", "run_command", "run_command_tool", "bash", "shell", "run_shell", "cmd_execution", "python_executor", "terminal"}
                        or any(k in raw_name.lower() for k in ["command", "bash", "shell"])
                    )
                    tool_name = "bash" if is_bash else (
                        "read" if raw_name in {"read_file", "view_file"} else (
                            "write" if raw_name in {"write_file", "write_to_file"} else (
                                "edit" if raw_name in {"edit_file", "replace_file_content", "advanced_file_editor", "file_update"} else (
                                    "websearch" if raw_name in {"web_search", "search_web"} else raw_name
                                )
                            )
                        )
                    )
                    tc_args = tc.get("args") or {}
                    cmd = tc_args.get("command") if isinstance(tc_args, dict) else ""
                    out = tool_outputs_map.get(tc_id, "")
                    tool_item = {
                        "id": f"tool-{tc_id}",
                        "sessionID": session_id,
                        "messageID": m_id,
                        "type": "tool",
                        "callID": tc_id,
                        "tool": tool_name,
                        "state": {
                            "status": "completed",
                            "input": tc_args,
                            "output": out,
                            "title": f"$ {cmd}" if cmd else tool_name,
                            "metadata": {
                                "command": cmd,
                                "output": out,
                            },
                            "time": {"start": msg_time, "end": msg_time},
                        },
                    }
                    parts.append(tool_item)
                    content_items.append(tool_item)
                if content_str:
                    parts.append({
                        "id": f"part-a-{i}",
                        "sessionID": session_id,
                        "messageID": m_id,
                        "type": "text",
                        "text": content_str,
                    })
                    content_items.append({
                        "type": "text",
                        "text": content_str,
                    })
                formatted.append({
                    "id": m_id,
                    "sessionID": session_id,
                    "type": "assistant",
                    "role": "assistant",
                    "parentID": last_user_id,
                    "time": {"created": msg_time, "completed": msg_time},
                    "tokens": {
                        "input": 0,
                        "output": 0,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                    "model": {"id": "gemini-2.0-flash", "providerID": "google"},
                    "modelID": "gemini-2.0-flash",
                    "providerID": "google",
                    "agent": "build",
                    "mode": "build",
                    "content": content_items,
                    "parts": parts,
                })

        order = request.query_params.get("order")
        # In OpenCode API v2, default order is "desc" (newest first).
        # When order is "desc" (or on /api/ routes where order defaults to desc),
        # return newest first. The client reverses it with .toReversed() to get chronological order.
        if order == "desc" or (order is None and request.url.path.startswith("/api/")):
            formatted_ordered = formatted[::-1]
        else:
            formatted_ordered = formatted

        if request.url.path.startswith("/api/"):
            return {"data": formatted_ordered, "cursor": {"next": None, "previous": None}}
        return formatted_ordered

    @application.get("/api/session/{session_id}/message/{message_id}", tags=["Sesiones (OpenCode Compat)"])
    @application.get("/session/{session_id}/message/{message_id}", tags=["Sesiones (OpenCode Compat)"])
    async def opencode_session_single_message(session_id: str, message_id: str, request: Request):
        """Retorna un mensaje individual por ID."""
        await pool.wait_until_ready()
        all_res = await opencode_session_messages(session_id, request)
        msgs = all_res.get("data", []) if isinstance(all_res, dict) else all_res
        for msg in msgs:
            if msg.get("id") == message_id:
                if request.url.path.startswith("/api/"):
                    return {"data": msg}
                return msg
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Message not found")

    @application.post("/api/permission/{request_id}/reply", tags=["Permisos (OpenCode Compat)"])
    @application.post("/permission/{request_id}/reply", tags=["Permisos (OpenCode Compat)"])
    @application.post("/api/session/{session_id}/permission/{request_id}/reply", tags=["Permisos (OpenCode Compat)"])
    @application.post("/session/{session_id}/permission/{request_id}/reply", tags=["Permisos (OpenCode Compat)"])
    async def opencode_permission_reply(request_id: str, request: Request, payload: Any = Body(default={}), session_id: Optional[str] = None):
        """Responde a una solicitud de confirmación de comando del agente."""
        await pool.wait_until_ready()
        reply_val = "once"
        if isinstance(payload, dict):
            reply_val = payload.get("reply", "once")
        approved = reply_val in ("once", "always", True)

        resolved = False
        target_sessions = [pool.get(session_id)] if session_id and pool.get(session_id) else pool._sessions.values()
        for s in target_sessions:
            if s and hasattr(s, "ui") and s.ui:
                s.ui.handle_approval_response(request_id, approved)
                resolved = True
                break

        if request.url.path.startswith("/api/"):
            return {"data": resolved}
        return resolved

    @application.post("/api/question/{request_id}/reply", tags=["Preguntas (OpenCode Compat)"])
    @application.post("/question/{request_id}/reply", tags=["Preguntas (OpenCode Compat)"])
    @application.post("/api/session/{session_id}/question/{request_id}/reply", tags=["Preguntas (OpenCode Compat)"])
    @application.post("/session/{session_id}/question/{request_id}/reply", tags=["Preguntas (OpenCode Compat)"])
    async def opencode_question_reply(request_id: str, request: Request, payload: Any = Body(default={}), session_id: Optional[str] = None):
        """Responde a una pregunta interactiva formulada por el agente."""
        await pool.wait_until_ready()
        selected = ""
        if isinstance(payload, dict):
            selected = payload.get("reply") or (payload.get("answers", [""])[0] if isinstance(payload.get("answers"), list) else str(payload))
        elif isinstance(payload, str):
            selected = payload

        target_sessions = [pool.get(session_id)] if session_id and pool.get(session_id) else pool._sessions.values()
        resolved = False
        for s in target_sessions:
            if s and hasattr(s, "ui") and s.ui:
                s.ui.handle_question_response(request_id, selected)
                resolved = True
                break

        if request.url.path.startswith("/api/"):
            return {"data": resolved}
        return resolved

    @application.post("/api/password/{request_id}/reply", tags=["Contraseña (Segura)"])
    @application.post("/password/{request_id}/reply", tags=["Contraseña (Segura)"])
    @application.post("/api/session/{session_id}/password/{request_id}/reply", tags=["Contraseña (Segura)"])
    @application.post("/session/{session_id}/password/{request_id}/reply", tags=["Contraseña (Segura)"])
    async def opencode_password_reply(request_id: str, request: Request, payload: Any = Body(default={}), session_id: Optional[str] = None):
        """Recibe una contraseña interactiva solicitada por el agente.

        La contraseña NO se persiste en historial: solo se entrega en memoria al worker bloqueado.
        """
        await pool.wait_until_ready()
        password = ""
        if isinstance(payload, dict):
            password = payload.get("password") or payload.get("reply") or ""
        elif isinstance(payload, str):
            password = payload

        target_sessions = [pool.get(session_id)] if session_id and pool.get(session_id) else pool._sessions.values()
        resolved = False
        for s in target_sessions:
            if s and hasattr(s, "ui") and s.ui:
                s.ui.handle_password_response(request_id, password)
                resolved = True
                break

        if request.url.path.startswith("/api/"):
            return {"data": resolved}
        return resolved

    @application.get("/api/project", tags=["Proyectos (OpenCode Compat)"])
    @application.get("/project", tags=["Proyectos (OpenCode Compat)"])
    async def opencode_list_projects(request: Request):
        # Cada workspace conocido del backend es un proyecto del desktop:
        # así el sidebar muestra los mismos workspaces (y sus hilos) que la TUI.
        await pool.wait_until_ready()
        projects = []
        seen = set()
        if pool._thread_manager:
            for ws in pool._thread_manager.get_known_workspaces():
                path = ws.get("path")
                if not path or path in seen:
                    continue
                seen.add(path)
                projects.append(_workspace_to_project(path, ws.get("name")))
        if not projects:
            projects.append(_workspace_to_project(os.getcwd(), "KogniTerm"))
        if request.url.path.startswith("/api/"):
            return {"data": projects}
        return projects

    @application.get("/api/project/current", tags=["Proyectos (OpenCode Compat)"])
    @application.get("/project/current", tags=["Proyectos (OpenCode Compat)"])
    async def opencode_current_project(request: Request, directory: Optional[str] = None):
        await pool.wait_until_ready()
        if directory:
            wanted = safe_abs_path(directory)
            if pool._thread_manager:
                pool._thread_manager.register_workspace(wanted)
            cur = _workspace_to_project(wanted)
        else:
            cur = _workspace_to_project(os.getcwd(), "KogniTerm")
        if request.url.path.startswith("/api/"):
            return {"data": cur}
        return cur

    @application.get("/api/path", tags=["Sistema (OpenCode Compat)"])
    @application.get("/path", tags=["Sistema (OpenCode Compat)"])
    async def opencode_path(request: Request):
        home = str(Path.home())
        paths = {
            "directory": os.getcwd(),
            "home": home,
            "config": str(Path.home() / ".kogniterm"),
            "state": str(Path.home() / ".kogniterm"),
            "cache": str(Path.home() / ".kogniterm" / "cache"),
            "log": str(Path.home() / ".kogniterm" / "logs"),
        }
        if request.url.path.startswith("/api/"):
            return {"data": paths}
        return paths

    @application.get("/api/location", tags=["Sistema (OpenCode Compat)"])
    @application.get("/location", tags=["Sistema (OpenCode Compat)"])
    async def opencode_location(request: Request):
        loc = {"directory": os.getcwd()}
        if request.url.path.startswith("/api/"):
            return {"data": loc}
        return loc

    @application.get("/api/agent", tags=["Agentes (OpenCode Compat)"])
    @application.get("/agent", tags=["Agentes (OpenCode Compat)"])
    async def opencode_list_agents(request: Request):
        agents = [
            {
                "id": "build",
                "name": "build",
                "description": "Agente principal de desarrollo y ejecución de tareas.",
                "mode": "primary",
                "native": True,
            },
            {
                "id": "plan",
                "name": "plan",
                "description": "Planificación y análisis de arquitectura.",
                "mode": "primary",
                "native": True,
            },
            {
                "id": "super_agent",
                "name": "super_agent",
                "description": "SuperAgent: terminal, código, herramientas y orquestación.",
                "mode": "primary",
                "native": True,
            },
            {
                "id": "bash_agent",
                "name": "bash_agent",
                "description": "Comandos de shell y administración de sistema.",
                "mode": "primary",
                "native": True,
            },
            {
                "id": "code_agent",
                "name": "code_agent",
                "description": "Edición y refactorización de código.",
                "mode": "primary",
                "native": True,
            },
            {
                "id": "researcher_agent",
                "name": "researcher_agent",
                "description": "Investigación técnica profunda.",
                "mode": "primary",
                "native": True,
            },
        ]
        if request.url.path.startswith("/api/"):
            return {"data": agents}
        return agents

    def _normalize_opencode_model_id(raw_model: str, provider_id: str) -> tuple[str, str]:
        prefix = f"{provider_id}/"
        if raw_model.startswith(prefix):
            clean_id = raw_model[len(prefix):]
        elif provider_id == "google" and raw_model.startswith("gemini/"):
            clean_id = raw_model[7:]
        else:
            clean_id = raw_model
        return clean_id, clean_id

    def _get_connected_providers():
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        connected = set()
        # Antigravity is native/built-in: ALWAYS connected and never asks for API key!
        connected.add("antigravity")
        # Ollama local is considered connected
        connected.add("ollama")
        if cm.get_api_key("google") or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
            connected.add("google")
        if cm.get_api_key("openrouter") or os.environ.get("OPENROUTER_API_KEY"):
            connected.add("openrouter")
        if cm.get_api_key("openai") or os.environ.get("OPENAI_API_KEY") or cm.get_api_key("custom_openai"):
            connected.add("openai")
        if cm.get_api_key("anthropic") or os.environ.get("ANTHROPIC_API_KEY"):
            connected.add("anthropic")
        if cm.get_api_key("kilocode") or os.environ.get("KILOCODE_API_KEY"):
            connected.add("kilocode")
        if cm.get_api_key("inception") or os.environ.get("INCEPTION_API_KEY") or os.environ.get("INCEPTIONLABS_API_KEY"):
            connected.add("inception")
        if cm.get_api_key("opencode") or os.environ.get("OPENCODE_API_KEY"):
            connected.add("opencode")
        if cm.get_api_key("ollama_cloud") or os.environ.get("OLLAMA_CLOUD_API_KEY"):
            connected.add("ollama_cloud")
        return connected

    @application.get("/api/provider", tags=["Modelos (OpenCode Compat)"])
    @application.get("/provider", tags=["Modelos (OpenCode Compat)"])
    async def opencode_list_providers(request: Request):
        models_data = await get_cached_available_models()
        raw_providers = models_data.get("providers", [])
        connected_set = _get_connected_providers()
        formatted_providers = []
        for p in raw_providers:
            p_id = p["id"]
            p_name = p.get("name", p_id)
            is_connected = p_id in connected_set
            models_dict = {}
            for m in p.get("models", []):
                clean_id, clean_name = _normalize_opencode_model_id(m, p_id)
                models_dict[clean_id] = {
                    "id": clean_id,
                    "name": clean_name,
                    "providerID": p_id,
                    "modelID": clean_id,
                    "status": "active",
                    "cost": {
                        "input": 0.001,
                        "output": 0.002,
                        "cache_read": 0.0,
                        "cache_write": 0.0,
                    },
                    "limit": {"context": 128000, "output": 8192},
                    "capabilities": {"tools": True, "input": ["text", "image"], "output": ["text"]},
                    "release_date": "2025-01-01",
                    "options": {},
                    "headers": {},
                }
            formatted_providers.append({
                "id": p_id,
                "name": p_name,
                "connected": is_connected,
                "models": models_dict,
            })
        res_dict = {
            "all": formatted_providers,
            "connected": [p["id"] for p in formatted_providers if p.get("connected")],
            "default": {},
            "data": formatted_providers,
        }
        return res_dict

    @application.get("/api/provider/auth", tags=["Modelos (OpenCode Compat)"])
    @application.get("/provider/auth", tags=["Modelos (OpenCode Compat)"])
    async def opencode_provider_auth(request: Request, directory: Optional[str] = None):
        """Métodos de autenticación soportados por proveedor para compatibilidad con OpenCode/KogniTerm Desktop."""
        models_data = await get_cached_available_models()
        raw_providers = models_data.get("providers", [])
        result = {}
        for p in raw_providers:
            p_id = p["id"]
            methods = []
            if p_id == "antigravity":
                methods.append({"type": "oauth", "label": "Google Account (Conectado)"})
            else:
                methods.append({"type": "api", "label": "API Key"})
            result[p_id] = methods

        if request.url.path.startswith("/api/"):
            return {"data": result}
        return result


    @application.get("/api/model", tags=["Modelos (OpenCode Compat)"])
    @application.get("/model", tags=["Modelos (OpenCode Compat)"])
    async def opencode_list_models(request: Request):
        models_data = await get_cached_available_models()
        raw_providers = models_data.get("providers", [])
        all_models = []
        for p in raw_providers:
            p_id = p["id"]
            for m in p.get("models", []):
                clean_id, clean_name = _normalize_opencode_model_id(m, p_id)
                all_models.append({
                    "id": clean_id,
                    "name": clean_name,
                    "providerID": p_id,
                    "modelID": clean_id,
                    "family": p_id,
                    "status": "active",
                    "enabled": True,
                    "cost": [
                        {
                            "input": 0.001,
                            "output": 0.002,
                            "cache": {"read": 0.0, "write": 0.0},
                        }
                    ],
                    "capabilities": {
                        "tools": True,
                        "input": ["text", "image"],
                        "output": ["text"],
                    },
                    "limit": {
                        "context": 128000,
                        "input": 128000,
                        "output": 8192,
                    },
                    "variants": [],
                    "time": {
                        "created": 1704067200000,
                        "updated": 1704067200000,
                        "released": 1704067200000,
                    },
                    "settings": {},
                    "headers": {},
                })
        if request.url.path.startswith("/api/"):
            return {"data": all_models}
        return all_models

    @application.get("/api/integration", tags=["Integraciones (OpenCode Compat)"])
    @application.get("/integration", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_list_integrations(request: Request):
        models_data = await get_cached_available_models()
        raw_providers = models_data.get("providers", [])
        connected_set = _get_connected_providers()
        integrations = []
        for p in raw_providers:
            p_id = p["id"]
            p_name = p.get("name", p_id)
            is_connected = p_id in connected_set
            
            methods = []
            if p_id == "antigravity":
                methods.append({"type": "oauth", "label": "Google Account (Conectado)"})
            else:
                methods.append({"type": "key", "label": "API Key"})
            
            connections = []
            if is_connected:
                label = "Nativo (Google Login)" if p_id == "antigravity" else "Configurado en KogniTerm"
                connections.append({"type": "credential", "id": p_id, "label": label})
                
            integrations.append({
                "id": p_id,
                "name": p_name,
                "methods": methods,
                "connections": connections,
            })
        if request.url.path.startswith("/api/"):
            return {"data": integrations}
        return integrations

    @application.get("/api/integration/{integration_id}", tags=["Integraciones (OpenCode Compat)"])
    @application.get("/integration/{integration_id}", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_get_integration(integration_id: str, request: Request):
        connected_set = _get_connected_providers()
        is_connected = integration_id in connected_set
        methods = []
        if integration_id == "antigravity":
            methods.append({"type": "oauth", "label": "Google Account (Conectado)"})
        else:
            methods.append({"type": "key", "label": "API Key"})
        connections = []
        if is_connected:
            label = "Nativo (Google Login)" if integration_id == "antigravity" else "Configurado en KogniTerm"
            connections.append({"type": "credential", "id": integration_id, "label": label})
        data = {
            "id": integration_id,
            "name": integration_id.capitalize(),
            "methods": methods,
            "connections": connections,
        }
        if request.url.path.startswith("/api/"):
            return {"data": data}
        return data

    @application.post("/api/integration/{integration_id}/connect/key", tags=["Integraciones (OpenCode Compat)"])
    @application.post("/integration/{integration_id}/connect/key", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_connect_integration_key(integration_id: str, payload: Dict[str, Any]):
        nonlocal _cached_models_data
        if integration_id == "antigravity":
            return Response(status_code=204)
        key = payload.get("key")
        if not key:
            raise HTTPException(status_code=400, detail="Key is required")
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        cm.set_api_key(integration_id, key, scope="global")
        _cached_models_data = None
        return Response(status_code=204)

    @application.post("/api/integration/{integration_id}/oauth/connect", tags=["Integraciones (OpenCode Compat)"])
    @application.post("/integration/{integration_id}/oauth/connect", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_oauth_connect(integration_id: str, payload: Optional[Dict[str, Any]] = None):
        if integration_id == "antigravity":
            return {"data": {"url": "https://accounts.google.com", "mode": "auto", "attemptID": "antigravity-native"}}
        raise HTTPException(status_code=400, detail="OAuth not supported for this provider")

    @application.post("/api/integration/{integration_id}/oauth/complete", tags=["Integraciones (OpenCode Compat)"])
    @application.post("/integration/{integration_id}/oauth/complete", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_oauth_complete(integration_id: str, payload: Optional[Dict[str, Any]] = None):
        return Response(status_code=204)

    @application.delete("/api/integration/{integration_id}", tags=["Integraciones (OpenCode Compat)"])
    @application.delete("/integration/{integration_id}", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_disconnect_integration(integration_id: str):
        nonlocal _cached_models_data
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        key_name = f"api_key_{integration_id.lower()}"
        g_cfg = cm.load_global_config()
        if key_name in g_cfg:
            del g_cfg[key_name]
            cm._save_json(cm.GLOBAL_CONFIG_FILE, g_cfg)
        _cached_models_data = None
        return Response(status_code=204)

    @application.put("/api/auth/{provider_id}", tags=["Integraciones (OpenCode Compat)"])
    @application.put("/auth/{provider_id}", tags=["Integraciones (OpenCode Compat)"])
    async def opencode_set_auth_legacy(provider_id: str, payload: Dict[str, Any]):
        nonlocal _cached_models_data
        auth = payload.get("auth") or {}
        key = auth.get("key") or payload.get("key")
        if not key:
            raise HTTPException(status_code=400, detail="Key is required")
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        cm.set_api_key(provider_id, key, scope="global")
        _cached_models_data = None
        return True

    @application.post("/api/instance/dispose", tags=["Sistema (OpenCode Compat)"])
    @application.post("/instance/dispose", tags=["Sistema (OpenCode Compat)"])
    async def opencode_instance_dispose():
        nonlocal _cached_models_data
        _cached_models_data = None
        return True


    @application.get("/api/model/default", tags=["Modelos (OpenCode Compat)"])
    @application.get("/model/default", tags=["Modelos (OpenCode Compat)"])
    async def opencode_default_model(request: Request):
        from kogniterm.terminal.config_manager import ConfigManager
        cm = ConfigManager()
        raw_model = cm.get_config("default_model") or os.environ.get("LITELLM_MODEL", "gemini-2.0-flash")
        if "/" in raw_model:
            prov, m_id = raw_model.split("/", 1)
        else:
            prov = "google"
            m_id = raw_model
        if prov in ["gemini"]:
            prov = "google"
        default_model = {"id": m_id, "name": m_id, "providerID": prov}
        if request.url.path.startswith("/api/"):
            return {"data": default_model}
        return default_model

    @application.get("/api/config", tags=["Configuración (OpenCode Compat)"])
    @application.get("/config", tags=["Configuración (OpenCode Compat)"])
    @application.get("/global/config", tags=["Configuración (OpenCode Compat)"])
    async def opencode_config(request: Request):
        """Retorna la configuración global compatible con OpenCode."""
        from kogniterm.terminal.config_manager import ConfigManager
        
        cm = ConfigManager()
        global_config = cm.load_global_config()
        project_config = cm.load_project_config()
        
        # Configuración que el desktop espera
        cfg = {
            "autoApprove": global_config.get("auto_approve", False),
            "theme": global_config.get("theme", "default"),
            "model": global_config.get("default_model") or os.environ.get("LITELLM_MODEL", "google/gemini-1.5-flash"),
            "reasoningEffort": global_config.get("reasoning_effort", "medium"),
            "keybinds": global_config.get("keybinds", {}),
        }
        
        if request.url.path.startswith("/api/"):
            return {"data": cfg}
        return cfg

    @application.get("/lsp", tags=["LSP (OpenCode Compat)"])
    @application.get("/api/lsp", tags=["LSP (OpenCode Compat)"])
    async def opencode_lsp(request: Request):
        if request.url.path.startswith("/api/"):
            return {"data": []}
        return []

    @application.get("/experimental/resource", tags=["Recursos (OpenCode Compat)"])
    @application.get("/api/experimental/resource", tags=["Recursos (OpenCode Compat)"])
    async def opencode_experimental_resource(request: Request):
        if request.url.path.startswith("/api/"):
            return {"data": []}
        return []

    @application.get("/api/vcs", tags=["VCS (OpenCode Compat)"])
    @application.get("/vcs", tags=["VCS (OpenCode Compat)"])
    async def opencode_vcs(request: Request):
        vcs_info = {"branch": "main", "default_branch": "main"}
        if request.url.path.startswith("/api/"):
            return {"data": vcs_info}
        return vcs_info

    @application.get("/api/command", tags=["Comandos (OpenCode Compat)"])
    @application.get("/command", tags=["Comandos (OpenCode Compat)"])
    async def opencode_commands(request: Request):
        """Lista de comandos slash disponibles (formato OpenCode)."""
        commands = [
            {"id": "help", "name": "help", "description": "Show help", "category": "session"},
            {"id": "model", "name": "model", "description": "Change model", "category": "session"},
            {"id": "provider", "name": "provider", "description": "Change provider", "category": "session"},
            {"id": "mcp", "name": "mcp", "description": "Manage MCP servers", "category": "session"},
            {"id": "theme", "name": "theme", "description": "Change theme", "category": "session"},
            {"id": "reset", "name": "reset", "description": "Reset conversation", "category": "session"},
            {"id": "undo", "name": "undo", "description": "Undo last interaction", "category": "session"},
            {"id": "compact", "name": "compact", "description": "Compact history", "category": "session"},
            {"id": "session", "name": "session", "description": "Manage sessions", "category": "session"},
            {"id": "resume", "name": "resume", "description": "Resume session", "category": "session"},
            {"id": "init", "name": "init", "description": "Re-index workspace", "category": "session"},
            {"id": "index", "name": "index", "description": "Re-index workspace", "category": "session"},
            {"id": "skills", "name": "skills", "description": "List skills", "category": "session"},
            {"id": "plan", "name": "plan", "description": "Show plan mode", "category": "session"},
            {"id": "keys", "name": "keys", "description": "Configure API keys", "category": "session"},
            {"id": "config", "name": "config", "description": "Show config", "category": "session"},
            {"id": "instructions", "name": "instructions", "description": "Manage agent instructions (Workspace/Global): list/add/remove/clear", "category": "session"},
        ]
        if request.url.path.startswith("/api/"):
            return {"data": commands}
        return commands

    @application.get("/api/reference", tags=["Referencias (OpenCode Compat)"])
    @application.get("/reference", tags=["Referencias (OpenCode Compat)"])
    async def opencode_references(request: Request, directory: Optional[str] = None):
        """Lista de referencias de archivos disponibles (@file mentions)."""
        if not directory:
            directory = request.headers.get("x-opencode-directory") or request.headers.get("X-Opencode-Directory")
            if directory:
                from urllib.parse import unquote
                directory = unquote(directory)
        
        workspace_path = safe_abs_path(directory) if directory else safe_abs_path(os.getcwd())
        
        # Obtener archivos del workspace (similar a /api/workspace/files)
        try:
            from kogniterm.terminal.file_completer import is_ignored_path
        except ImportError:
            if request.url.path.startswith("/api/"):
                return {"data": []}
            return []
        
        exclude_extensions = {'.pyc', '.tmp', '.log', '.swp', '.bak', '.old', '.pyfly'}
        refs = []
        
        for root, dirs, files in os.walk(workspace_path):
            dirs[:] = [d for d in dirs if not is_ignored_path(d)]
            try:
                rel_root = os.path.relpath(root, workspace_path)
            except ValueError:
                continue

            for f in files:
                if f.startswith('.') or any(f.endswith(ext) for ext in exclude_extensions):
                    continue
                rel_path = os.path.join(rel_root, f) if rel_root != '.' else f
                refs.append({
                    "id": f"file-{rel_path}",
                    "type": "file",
                    "path": rel_path,
                    "name": f,
                    "description": f"Reference to {rel_path}"
                })
        
        if request.url.path.startswith("/api/"):
            return {"data": refs}
        return refs

    def _resolve_opencode_dir(req: Request, d: Optional[str] = None) -> str:
        if not d:
            d = req.headers.get("x-opencode-directory") or req.headers.get("X-Opencode-Directory")
        if d:
            from urllib.parse import unquote
            d = unquote(d)
            return safe_abs_path(d)
        return safe_abs_path(os.getcwd())

    @application.get("/api/file", tags=["Archivos (OpenCode Compat)"])
    @application.get("/file", tags=["Archivos (OpenCode Compat)"])
    async def opencode_file_list(
        request: Request,
        path: str = "",
        directory: Optional[str] = None
    ):
        """Lista archivos y directorios para el árbol de archivos de OpenCode/Desktop."""
        workspace_path = _resolve_opencode_dir(request, directory)
        subpath = path.strip().lstrip("/\\")
        target_dir = safe_abs_path(os.path.join(workspace_path, subpath)) if subpath else workspace_path

        if not (target_dir == workspace_path or target_dir.startswith(workspace_path + os.sep)):
            raise HTTPException(status_code=400, detail="Path outside workspace")

        if not os.path.exists(target_dir) or not os.path.isdir(target_dir):
            if request.url.path.startswith("/api/"):
                return {"data": []}
            return []

        try:
            from kogniterm.terminal.file_completer import is_ignored_path
        except ImportError:
            is_ignored_path = lambda p: p.startswith(".") and p not in {".env", ".gitignore"}

        nodes = []
        try:
            with os.scandir(target_dir) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        continue
                    is_dir = entry.is_dir()
                    ignored = is_ignored_path(entry.name) or (entry.name.startswith(".") and entry.name not in {".env", ".gitignore", ".github", ".eslintrc", ".prettierrc"})
                    rel_to_ws = os.path.relpath(entry.path, workspace_path).replace("\\", "/")
                    nodes.append({
                        "name": entry.name,
                        "path": rel_to_ws,
                        "absolute": safe_abs_path(entry.path),
                        "type": "directory" if is_dir else "file",
                        "ignored": bool(ignored)
                    })
        except Exception as e:
            logger.error(f"Error listando archivos en {target_dir}: {e}")
            if request.url.path.startswith("/api/"):
                return {"data": []}
            return []

        nodes.sort(key=lambda x: (x["type"] != "directory", x["name"].lower()))
        if request.url.path.startswith("/api/"):
            return {"data": nodes}
        return nodes

    @application.get("/api/file/content", tags=["Archivos (OpenCode Compat)"])
    @application.get("/file/content", tags=["Archivos (OpenCode Compat)"])
    async def opencode_file_content(
        request: Request,
        path: str = "",
        directory: Optional[str] = None
    ):
        """Lee el contenido de un archivo (formato OpenCode)."""
        workspace_path = _resolve_opencode_dir(request, directory)
        subpath = path.strip().lstrip("/\\")
        file_path = safe_abs_path(path if os.path.isabs(path) else os.path.join(workspace_path, subpath))

        if not (file_path == workspace_path or file_path.startswith(workspace_path + os.sep)):
            raise HTTPException(status_code=400, detail="Path outside workspace")

        if not os.path.exists(file_path) or not os.path.isfile(file_path):
            raise HTTPException(status_code=404, detail="File not found")

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
            res = {"type": "text", "content": content}
        except UnicodeDecodeError:
            import base64
            with open(file_path, "rb") as f:
                raw = f.read()
            res = {"type": "binary", "content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}
        except Exception as e:
            logger.error(f"Error leyendo archivo {file_path}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

        if request.url.path.startswith("/api/"):
            return {"data": res}
        return res

    @application.get("/api/file/status", tags=["Archivos (OpenCode Compat)"])
    @application.get("/file/status", tags=["Archivos (OpenCode Compat)"])
    async def opencode_file_status(request: Request, directory: Optional[str] = None):
        """Retorna el estado de git de los archivos."""
        workspace_path = _resolve_opencode_dir(request, directory)
        files = []
        try:
            import subprocess
            cmd = ["git", "-C", workspace_path, "status", "--porcelain", "-uall"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if len(line) >= 4:
                        st = line[:2].strip()
                        fpath = line[3:].strip()
                        status_str = "modified"
                        if "A" in st or "?" in st:
                            status_str = "added"
                        elif "D" in st:
                            status_str = "deleted"
                        files.append({
                            "path": fpath,
                            "added": 0,
                            "removed": 0,
                            "status": status_str
                        })
        except Exception:
            pass

        if request.url.path.startswith("/api/"):
            return {"data": files}
        return files

    @application.get("/api/find/file", tags=["Archivos (OpenCode Compat)"])
    @application.get("/find/file", tags=["Archivos (OpenCode Compat)"])
    async def opencode_find_file(
        request: Request,
        query: str = "",
        directory: Optional[str] = None,
        type: Optional[str] = None,
        limit: int = 50
    ):
        """Búsqueda difusa de archivos en el workspace."""
        workspace_path = _resolve_opencode_dir(request, directory)
        results = []
        try:
            from kogniterm.terminal.file_completer import is_ignored_path, fuzzy_match_files
            exclude_extensions = {'.pyc', '.tmp', '.log', '.swp', '.bak', '.old', '.pyfly'}
            items = []
            for root, dirs, fnames in os.walk(workspace_path):
                dirs[:] = [d for d in dirs if not is_ignored_path(d) and d != ".git"]
                try:
                    rel_root = os.path.relpath(root, workspace_path).replace("\\", "/")
                except ValueError:
                    continue
                if type != "file":
                    for d in dirs:
                        rel_dir = f"{rel_root}/{d}" if rel_root != "." else d
                        items.append(rel_dir)
                if type != "directory":
                    for f in fnames:
                        if (f.startswith('.') and f not in {".env", ".gitignore"}) or any(f.endswith(ext) for ext in exclude_extensions):
                            continue
                        rel_path = f"{rel_root}/{f}" if rel_root != "." else f
                        items.append(rel_path)
                if len(items) > 5000:
                    break

            if query and query.strip():
                matches = fuzzy_match_files(query, items, workspace_path, max_results=limit)
                results = [m[1] for m in matches]
            else:
                results = items[:limit]
        except Exception as e:
            logger.error(f"Error en opencode_find_file: {e}")
            results = []

        if request.url.path.startswith("/api/"):
            return {"data": results}
        return results

    @application.get("/api/find/symbol", tags=["Archivos (OpenCode Compat)"])
    @application.get("/find/symbol", tags=["Archivos (OpenCode Compat)"])
    async def opencode_find_symbol(request: Request, query: str = "", directory: Optional[str] = None):
        """Búsqueda de símbolos (stub compat)."""
        if request.url.path.startswith("/api/"):
            return {"data": []}
        return []

    @application.get("/api/permission/request", tags=["Permisos (OpenCode Compat)"])
    @application.get("/permission/request", tags=["Permisos (OpenCode Compat)"])
    @application.get("/permission", tags=["Permisos (OpenCode Compat)"])
    async def opencode_permission_requests(request: Request):
        """Solicitudes de permiso pendientes (formato OpenCode)."""
        await pool.wait_until_ready()
        
        pending = []
        with pool._lock:
            for session in pool._sessions.values():
                if hasattr(session, "ui") and session.ui:
                    # approval_required pendientes
                    for req_id, (event, _) in session.ui._pending_approvals.items():
                        pending.append({
                            "id": req_id,
                            "sessionID": session.session_id,
                            "permission": "command",
                            "patterns": [event.get("message", "")] if isinstance(event, dict) else [str(event)],
                            "metadata": event,
                        })
                    # approval_required async pendientes
                    for req_id, (event, _) in session.ui._pending_approvals_async.items():
                        pending.append({
                            "id": req_id,
                            "sessionID": session.session_id,
                            "permission": "command",
                            "patterns": [event.get("message", "")] if isinstance(event, dict) else [str(event)],
                            "metadata": event,
                        })
        
        if request.url.path.startswith("/api/"):
            return {"data": pending}
        return pending

    def _opencode_mcp_directory(request: Request) -> Optional[str]:
        """Extrae el directory del query (location[directory]), params o headers.
        El SDK genera `location[directory]=...` en el query string."""
        from urllib.parse import unquote
        qp = request.query_params
        directory = (
            qp.get("location[directory]")
            or qp.get("location.directory")
            or qp.get("directory")
        )
        if not directory:
            raw_loc = qp.get("location")
            if raw_loc:
                try:
                    import json as _json
                    parsed = _json.loads(raw_loc)
                    if isinstance(parsed, dict):
                        directory = parsed.get("directory")
                except Exception:
                    pass
        if not directory:
            directory = request.headers.get("x-opencode-directory") or request.headers.get("X-Opencode-Directory")
        if directory:
            try:
                return unquote(directory)
            except Exception:
                return directory
        return None

    def _opencode_mcp_location(directory: Optional[str]) -> dict:
        """Construye el objeto location OpenCode con IDs de proyecto estables."""
        import hashlib
        dir_path = safe_abs_path(directory) if directory else safe_abs_path(os.getcwd())
        digest = hashlib.sha1(dir_path.encode("utf-8")).hexdigest()[:12]
        return {
            "directory": dir_path,
            "workspaceID": None,
            "project": {"id": f"ws-{digest}", "directory": dir_path},
        }

    def _opencode_mcp_servers() -> list:
        """Lista de servidores en formato McpServer del SDK (sin wrap)."""
        from kogniterm.core.mcp.mcp_manager import MCPManager
        statuses = MCPManager.get_instance().get_all_servers_status()
        servers = []
        for name, info in statuses.items():
            status_val = info.get("status", "disconnected")
            if status_val == "connected":
                status_obj = {"status": "connected"}
            elif status_val == "disabled":
                status_obj = {"status": "disabled"}
            elif status_val == "error":
                status_obj = {"status": "failed", "error": info.get("error", "Unknown error")}
            else:
                status_obj = {"status": "pending"}
            entry = {"name": name, "status": status_obj}
            if info.get("integrationID"):
                entry["integrationID"] = info["integrationID"]
            servers.append(entry)
        return servers

    @application.get("/api/mcp", tags=["MCP (OpenCode Compat)"])
    @application.get("/mcp", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp(request: Request):
        """Lista servidores MCP. El cliente generado NO desempaqueta: el body
        debe ser McpListOutput = {location, data} directamente."""
        await pool.wait_until_ready()
        directory = _opencode_mcp_directory(request)
        return {"location": _opencode_mcp_location(directory), "data": _opencode_mcp_servers()}

    @application.put("/api/mcp/{server_name}", tags=["MCP (OpenCode Compat)"])
    @application.put("/mcp/{server_name}", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp_add(server_name: str, request: Request, payload: dict = Body(...)):
        """Agrega/actualiza un servidor MCP. El cliente envía PUT con body
        {config: {type: local|remote, ...}} y espera 204 vacío."""
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.mcp.mcp_manager import MCPManager

        await pool.wait_until_ready()
        config = payload.get("config", {}) if isinstance(payload, dict) else {}
        directory = _opencode_mcp_directory(request)

        # Convertir formato OpenCode a formato interno KogniTerm
        if config.get("type") == "local":
            cmd = config.get("command") or []
            if isinstance(cmd, str):
                import shlex as _shlex
                cmd = _shlex.split(cmd)
            internal_config = {
                "transport": "stdio",
                "command": cmd[0] if cmd else "",
                "args": list(cmd[1:]) if len(cmd) > 1 else [],
                "env": config.get("environment"),
                "disabled": config.get("disabled", False),
            }
            if not internal_config["command"]:
                raise HTTPException(status_code=400, detail="Command is required for local servers")
        elif config.get("type") == "remote":
            internal_config = {
                "transport": "sse",
                "url": config.get("url"),
                "headers": config.get("headers"),
                "disabled": config.get("disabled", False),
            }
            if not internal_config["url"]:
                raise HTTPException(status_code=400, detail="URL is required for remote servers")
        else:
            raise HTTPException(status_code=400, detail="Invalid config type (expected local|remote)")

        cm = ConfigManager()
        scope = "project" if directory else "global"
        from kogniterm.core.mcp.env_utils import normalize_mcp_config
        cm.set_mcp_server(server_name, normalize_mcp_config(internal_config), scope=scope)

        await MCPManager.get_instance().reload()
        return Response(status_code=204)

    @application.delete("/api/mcp/{server_name}", tags=["MCP (OpenCode Compat)"])
    @application.delete("/mcp/{server_name}", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp_delete(server_name: str, request: Request):
        """Elimina un servidor MCP. El cliente espera 204 vacío."""
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.mcp.mcp_manager import MCPManager

        await pool.wait_until_ready()
        directory = _opencode_mcp_directory(request)

        cm = ConfigManager()
        scope = "project" if directory else "global"
        cm.delete_mcp_server(server_name, scope=scope)

        await MCPManager.get_instance().reload()
        return Response(status_code=204)

    @application.post("/api/mcp/{server_name}/connect", tags=["MCP (OpenCode Compat)"])
    @application.post("/mcp/{server_name}/connect", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp_connect(server_name: str, request: Request):
        """Habilita/conecta un servidor MCP. El cliente espera 204 vacío."""
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.mcp.mcp_manager import MCPManager

        await pool.wait_until_ready()

        cm = ConfigManager()
        servers = cm.get_mcp_servers()
        if server_name not in servers:
            raise HTTPException(status_code=404, detail="MCP server not found")

        config = servers[server_name]
        if config.get("disabled"):
            config["disabled"] = False
            cm.set_mcp_server(server_name, config)

        await MCPManager.get_instance().reload()
        return Response(status_code=204)

    @application.post("/api/mcp/{server_name}/disconnect", tags=["MCP (OpenCode Compat)"])
    @application.post("/mcp/{server_name}/disconnect", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp_disconnect(server_name: str, request: Request):
        """Deshabilita/desconecta un servidor MCP. El cliente espera 204 vacío."""
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.mcp.mcp_manager import MCPManager

        await pool.wait_until_ready()

        cm = ConfigManager()
        servers = cm.get_mcp_servers()
        if server_name not in servers:
            raise HTTPException(status_code=404, detail="MCP server not found")

        config = servers[server_name]
        config["disabled"] = True
        cm.set_mcp_server(server_name, config)

        await MCPManager.get_instance().reload()
        return Response(status_code=204)

    @application.post("/api/mcp/{server_name}/authenticate", tags=["MCP (OpenCode Compat)"])
    @application.post("/mcp/{server_name}/authenticate", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp_authenticate(server_name: str, request: Request):
        """Autentica un servidor MCP (OAuth)."""
        from kogniterm.terminal.config_manager import ConfigManager
        from kogniterm.core.mcp.mcp_manager import MCPManager

        await pool.wait_until_ready()

        cm = ConfigManager()
        servers = cm.get_mcp_servers()
        if server_name not in servers:
            raise HTTPException(status_code=404, detail="MCP server not found")

        # Intentar reconectar para disparar flujo OAuth si aplica
        await MCPManager.get_instance().reload()
        return Response(status_code=204)

    @application.get("/api/mcp/resource", tags=["MCP (OpenCode Compat)"])
    @application.get("/mcp/resource", tags=["MCP (OpenCode Compat)"])
    async def opencode_mcp_resources(request: Request):
        """Catálogo de recursos MCP. El cliente NO desempaqueta: el body debe
        ser McpResourceCatalogOutput = {location, data} directamente."""
        await pool.wait_until_ready()
        directory = _opencode_mcp_directory(request)

        # Por ahora vacío: los recursos requieren catálogo dinámico que el
        # MCPManager actual no expone.
        return {
            "location": _opencode_mcp_location(directory),
            "data": {"resources": [], "templates": []},
        }
        return response

    @application.get("/api/question/request", tags=["Preguntas (OpenCode Compat)"])
    @application.get("/question/request", tags=["Preguntas (OpenCode Compat)"])
    @application.get("/api/question", tags=["Preguntas (OpenCode Compat)"])
    @application.get("/question", tags=["Preguntas (OpenCode Compat)"])
    async def opencode_questions(request: Request):
        """Solicitudes de pregunta pendientes (formato OpenCode)."""
        await pool.wait_until_ready()
        
        pending = []
        with pool._lock:
            for session in pool._sessions.values():
                if hasattr(session, "ui") and session.ui:
                    for req_id, (event, _) in session.ui._pending_questions.items():
                        pending.append({
                            "id": req_id,
                            "sessionID": session.session_id,
                            "question": event.get("question", "") if isinstance(event, dict) else str(event),
                            "options": event.get("options", []) if isinstance(event, dict) else [],
                        })
        
        if request.url.path.startswith("/api/"):
            return {"data": pending}
        return pending

    @application.get("/api/event", tags=["Eventos (OpenCode Compat)"])
    @application.get("/event", tags=["Eventos (OpenCode Compat)"])
    @application.get("/global/event", tags=["Eventos (OpenCode Compat)"])
    async def opencode_events(request: Request):
        async def event_generator():
            init_event = {
                "id": str(uuid.uuid4()),
                "type": "server.connected",
                "properties": {},
                "data": {},
            }
            yield f"data: {json.dumps(init_event)}\n\n"

            # Suscribirse al broadcast global de eventos del pool
            queue: asyncio.Queue = asyncio.Queue()
            with pool._global_event_lock:
                pool._global_event_queues.append(queue)

            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        # Esperar evento con timeout de 15s para enviar heartbeat si no hay tráfico
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        queue.task_done()
                        yield f"data: {json.dumps(event)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            finally:
                with pool._global_event_lock:
                    if queue in pool._global_event_queues:
                        pool._global_event_queues.remove(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ── PTY / Terminal Real Interactivo (OpenCode / Desktop Compat) ────────────

    @application.get("/pty/shells", tags=["PTY (OpenCode Compat)"])
    @application.get("/api/pty/shells", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_shells(request: Request):
        """Lista los shells disponibles en el sistema para el terminal integrado."""
        import shutil
        shells = []
        candidates = [
            ("/bin/bash", "bash"),
            ("/usr/bin/bash", "bash"),
            ("/bin/zsh", "zsh"),
            ("/usr/bin/zsh", "zsh"),
            ("/bin/sh", "sh"),
            ("/usr/bin/fish", "fish"),
            ("/usr/local/bin/fish", "fish"),
        ]
        seen = set()
        for path, name in candidates:
            if path in seen:
                continue
            if shutil.which(name) or os.path.exists(path):
                actual = shutil.which(name) or path
                if actual in seen:
                    continue
                seen.add(actual)
                shells.append({
                    "path": actual,
                    "name": name,
                    "title": name.capitalize(),
                    "acceptable": True,
                })
        if not shells:
            shells.append({
                "path": "/bin/sh",
                "name": "sh",
                "title": "Sh",
                "acceptable": True,
            })
        if request.url.path.startswith("/api/"):
            return {"data": shells}
        return shells

    @application.get("/pty", tags=["PTY (OpenCode Compat)"])
    @application.get("/api/pty", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_list(request: Request):
        """Lista las sesiones PTY activas."""
        ptys = await pty_manager.list_ptys()
        if request.url.path.startswith("/api/"):
            return {"data": ptys}
        return ptys

    @application.post("/pty", tags=["PTY (OpenCode Compat)"])
    @application.post("/api/pty", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_create(request: Request, payload: Any = Body(default={})):
        """Crea una sesión PTY interactiva real en el directorio de trabajo."""
        title = None
        directory = None
        if isinstance(payload, dict):
            title = payload.get("title")
            loc = payload.get("location")
            if isinstance(loc, dict):
                directory = loc.get("directory")
            if not directory:
                directory = payload.get("directory")

        # Fallback a cabecera
        if not directory:
            raw_dir = request.headers.get("x-opencode-directory") or request.headers.get("X-Opencode-Directory")
            if raw_dir:
                from urllib.parse import unquote
                directory = unquote(raw_dir)

        proc = await pty_manager.create_pty(cwd=directory, title=title)
        res = {
            "id": proc.pty_id,
            "title": proc.title,
            "status": "running",
            "wsPath": f"/pty/{proc.pty_id}/connect",
        }
        if request.url.path.startswith("/api/"):
            return {"data": res}
        return res

    @application.get("/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    @application.get("/api/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_get(pty_id: str, request: Request):
        proc = await pty_manager.get_pty(pty_id)
        if not proc:
            res = {"id": pty_id, "status": "exited"}
        else:
            res = {"id": proc.pty_id, "title": proc.title, "status": "exited" if proc.exited else "running"}
        if request.url.path.startswith("/api/"):
            return {"data": res}
        return res

    @application.post("/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    @application.put("/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    @application.post("/api/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    @application.put("/api/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_update(pty_id: str, request: Request, payload: Any = Body(default={})):
        if isinstance(payload, dict):
            size = payload.get("size")
            if isinstance(size, dict):
                cols = size.get("cols", 80)
                rows = size.get("rows", 24)
                await pty_manager.resize_pty(pty_id, cols, rows)
            title = payload.get("title")
            if title:
                proc = await pty_manager.get_pty(pty_id)
                if proc:
                    proc.title = title
        if request.url.path.startswith("/api/"):
            return {"data": True}
        return True

    @application.delete("/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    @application.delete("/api/pty/{pty_id}", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_delete(pty_id: str, request: Request):
        await pty_manager.kill_pty(pty_id)
        if request.url.path.startswith("/api/"):
            return {"data": True}
        return True

    @application.get("/pty/{pty_id}/connect-token", tags=["PTY (OpenCode Compat)"])
    @application.post("/pty/{pty_id}/connect-token", tags=["PTY (OpenCode Compat)"])
    @application.get("/api/pty/{pty_id}/connect-token", tags=["PTY (OpenCode Compat)"])
    @application.post("/api/pty/{pty_id}/connect-token", tags=["PTY (OpenCode Compat)"])
    async def opencode_pty_connect_token(pty_id: str, request: Request):
        res = {"ticket": "1"}
        if request.url.path.startswith("/api/"):
            return {"data": res}
        return res

    @application.websocket("/pty/{pty_id}/connect")
    @application.websocket("/api/pty/{pty_id}/connect")
    async def opencode_pty_websocket(websocket: WebSocket, pty_id: str, directory: Optional[str] = None):
        """Conexión WebSocket directa para xterm.js / Ghostty al PTY."""
        await pty_manager.handle_websocket(websocket, pty_id, directory=directory)



    # ── Gestión de Workspaces ─────────────────────────────────────────────────

    @application.get("/api/workspaces", tags=["Workspaces"])
    async def list_workspaces():
        """Lista todos los workspaces conocidos registrados en el backend."""
        await pool.wait_until_ready()
        if pool._thread_manager:
            workspaces = pool._thread_manager.get_known_workspaces()
            return {"workspaces": workspaces}
        return {"workspaces": []}

    @application.post("/api/workspaces", tags=["Workspaces"], status_code=201)
    async def add_workspace(req: WorkspaceCreateRequest):
        """Registra un nuevo workspace conocido."""
        await pool.wait_until_ready()
        if not pool._thread_manager:
            raise HTTPException(status_code=500, detail="ThreadManager no disponible")

        target_path = safe_abs_path(req.path)
        if not os.path.exists(target_path) or not os.path.isdir(target_path):
            raise HTTPException(status_code=400, detail=f"El directorio no existe: {req.path}")

        success = pool._thread_manager.register_workspace(target_path)
        if not success:
            raise HTTPException(status_code=400, detail="Ruta de workspace no permitida o inválida")

        name = req.name or os.path.basename(target_path.rstrip("/")) or target_path
        ws_obj = {
            "id": _workspace_project_id(target_path),
            "name": name,
            "path": target_path
        }
        return {"status": "ok", "workspace": ws_obj}

    @application.delete("/api/workspaces", tags=["Workspaces"])
    async def remove_workspace(path: Optional[str] = None, req: Optional[WorkspaceDeleteRequest] = None):
        """Elimina un workspace de la lista de conocidos."""
        await pool.wait_until_ready()
        target_path = path or (req.path if req else None)
        if not target_path:
            raise HTTPException(status_code=400, detail="Se requiere el parámetro 'path'")

        if pool._thread_manager:
            clean = safe_abs_path(target_path)
            removed = pool._thread_manager.unregister_workspace(clean)
            return {"status": "ok", "deleted": target_path, "success": removed}
        raise HTTPException(status_code=500, detail="ThreadManager no disponible")

    @application.get("/api/workspaces/browse", tags=["Workspaces"])
    async def browse_directories(path: Optional[str] = None):
        """Lista subdirectorios de una ruta para el selector de workspaces."""
        target = safe_abs_path(path) if path and path.strip() else str(Path.home())
        if not os.path.exists(target) or not os.path.isdir(target):
            target = str(Path.home())
        parent = os.path.dirname(target.rstrip("/")) if target != "/" else None
        dirs = []
        try:
            with os.scandir(target) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir():
                            dirs.append({
                                "name": entry.name,
                                "path": safe_abs_path(entry.path),
                            })
                    except OSError:
                        continue
        except Exception as e:
            logger.warning(f"No se pudo listar directorios en {target}: {e}")
        dirs.sort(key=lambda d: d["name"].lower())
        return {
            "current": target,
            "parent": parent if parent and parent != target else None,
            "directories": dirs,
        }

    # ── Gestión de Hilos de Chat (Threads) ─────────────────────────────────────

    @application.get("/api/threads", tags=["Threads"])
    async def list_threads(workspace_dirs: Optional[str] = None, filter_only: bool = False):
        """Lista todos los hilos guardados escaneando los workspaces especificados o conocidos."""
        await pool.wait_until_ready()
        if pool._thread_manager:
            dirs = [safe_abs_path(d) for d in workspace_dirs.split(",") if d.strip()] if workspace_dirs else []
            for d in dirs:
                pool._thread_manager.register_workspace(d)
            with pool._lock:
                for sess in pool._sessions.values():
                    if sess.workspace_dir:
                        dirs.append(sess.workspace_dir)
                        pool._thread_manager.register_workspace(sess.workspace_dir)
            all_threads = pool._thread_manager.list_threads(additional_dirs=dirs)
            if filter_only and dirs:
                dir_set = set(dirs)
                all_threads = [t for t in all_threads if safe_abs_path(t.get("workspace_dir")) in dir_set]
            return {"threads": all_threads}
        return {"threads": []}

    @application.post("/api/threads", tags=["Threads"], status_code=201)
    async def create_thread(req: SessionCreateRequest = SessionCreateRequest()):
        """Crea un hilo nuevo vacío."""
        await pool.wait_until_ready()
        sid = req.session_id or pool.new_session_id()
        if pool._thread_manager:
            ws_dir = safe_abs_path(req.workspace_dir or os.getcwd())
            metadata = pool._thread_manager.create_thread(thread_id=sid, workspace_dir=ws_dir)
            return {"thread_id": sid, "metadata": metadata}
        return {"error": "ThreadManager no disponible"}

    @application.delete("/api/threads/{thread_id}", tags=["Threads"])
    async def delete_thread(thread_id: str):
        """Elimina un hilo de chat."""
        await pool.wait_until_ready()
        if pool._thread_manager:
            success = pool._thread_manager.delete_thread(thread_id)
            if success:
                # Si estaba en memoria, quitarlo
                pool.delete(thread_id)
                return {"deleted": thread_id}
        raise HTTPException(
            status_code=404, detail="Hilo no encontrado o error al eliminar"
        )

    @application.patch("/api/threads/{thread_id}", tags=["Threads"])
    async def rename_thread(thread_id: str, req: ThreadRenameRequest):
        """Renombra manualmente un hilo de chat."""
        await pool.wait_until_ready()
        if pool._thread_manager:
            success = pool._thread_manager.rename_thread(thread_id, req.title)
            if success:
                return {"status": "ok", "thread_id": thread_id, "title": req.title}
        raise HTTPException(status_code=404, detail="Hilo no encontrado")

    def message_to_frontend_dict(msg, index: int) -> dict:
        from langchain_core.messages import HumanMessage, AIMessage, SystemMessage, ToolMessage
        from datetime import datetime
        
        role = "system"
        if isinstance(msg, HumanMessage) or (hasattr(msg, "type") and msg.type == "human"):
            role = "user"
        elif isinstance(msg, AIMessage) or (hasattr(msg, "type") and msg.type == "ai"):
            role = "assistant"
        elif isinstance(msg, SystemMessage) or (hasattr(msg, "type") and msg.type == "system"):
            role = "system"
        elif isinstance(msg, ToolMessage) or (hasattr(msg, "type") and msg.type == "tool"):
            role = "tool"
            
        images = []
        content = msg.content if msg.content is not None else ""
        if isinstance(content, list):
            text_parts = [part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"]
            content = " ".join(text_parts)
            for part in msg.content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    img_url = part.get("image_url")
                    if isinstance(img_url, dict):
                        url = img_url.get("url", "")
                    else:
                        url = str(img_url)
                    if url:
                        images.append(url)
            
        reasoning = ""
        tool_calls = []
        tool_call_id = None
        
        # Extraer tool_calls si es AIMessage
        if hasattr(msg, "tool_calls") and msg.tool_calls:
            for tc in msg.tool_calls:
                tool_calls.append({
                    "id": tc.get("id") or str(index),
                    "name": tc.get("name") or "Unknown Tool",
                    "args": tc.get("args") or {}
                })
                
        # Extraer tool_call_id si es ToolMessage
        if hasattr(msg, "tool_call_id") and msg.tool_call_id:
            tool_call_id = msg.tool_call_id
            
        # Buscar razonamiento en additional_kwargs
        if hasattr(msg, "additional_kwargs") and msg.additional_kwargs:
            reasoning = msg.additional_kwargs.get("reasoning_content") or msg.additional_kwargs.get("thought") or ""
            
        res = {
            "id": f"loaded-{index}",
            "role": role,
            "content": content,
            "reasoning": reasoning,
            "tool_calls": tool_calls,
            "tool_call_id": tool_call_id,
            "timestamp": int(time.time() * 1000)
        }
        if images:
            res["images"] = images
        return res

    @application.get("/api/threads/{thread_id}/messages", tags=["Threads"])
    async def get_thread_messages(thread_id: str):
        """Obtiene los mensajes de un hilo de chat en formato compatible con el frontend."""
        from langchain_core.messages import SystemMessage
        await pool.wait_until_ready()
        if pool._thread_manager:
            messages = pool._thread_manager.load_thread_messages(thread_id)
            if messages is not None:
                frontend_messages = []
                for i, msg in enumerate(messages):
                    if isinstance(msg, SystemMessage) or (hasattr(msg, "type") and msg.type == "system"):
                        continue
                    frontend_messages.append(message_to_frontend_dict(msg, i))
                return {"messages": frontend_messages}
        return {"messages": []}

    @application.post("/api/chat/message", tags=["Chat"])
    async def chat_message_compat(req: ChatMessageRequest):
        """Endpoint compatible con la aplicación desktop (simplified chat)."""
        await pool.wait_until_ready()
        session_id = req.session_id or f"rest-{uuid.uuid4().hex[:8]}"
        session = pool.get_or_create(session_id)

        if session.is_running:
            raise HTTPException(status_code=409, detail="El agente ya está procesando.")

        # Recolectar respuesta completa
        collected: list = []
        done_event = asyncio.Event()

        async def collector():
            async for event in session.ui.events():
                collected.append(event)
                if event["type"] in ("done", "error"):
                    done_event.set()
                    break

        collect_task = asyncio.create_task(collector())
        await session.send(req.message, pool._executor)
        done_event.set()
        await asyncio.sleep(0)
        collect_task.cancel()

        text_chunks = [e["data"] for e in collected if e["type"] == "chunk"]
        # A veces el data es un dict con content
        text_content = []
        for d in text_chunks:
            if isinstance(d, dict):
                text_content.append(d.get("content", ""))
            else:
                text_content.append(str(d))

        full_text = "".join(text_content)
        return {"response": full_text}

    # ── Transcripción de Audio con Whisper Ligero ─────────────────────────────

    @application.post(
        "/api/audio/transcribe",
        response_model=AudioTranscriptionResponse,
        tags=["Audio"],
        summary="Transcribe audio utilizando Whisper ligero"
    )
    async def transcribe_audio(
        file: UploadFile = File(..., description="Archivo de audio (webm, wav, ogg, mp3, m4a)"),
        language: Optional[str] = Form(default=None, description="Código de idioma opcional (ej: 'es', 'en')")
    ):
        """Transcribe un archivo de audio para el input de usuario con Whisper ligero."""
        try:
            content = await file.read()
            if not content:
                raise HTTPException(status_code=400, detail="El archivo de audio está vacío.")

            # Limitar a 25MB para dictado de voz
            if len(content) > 25 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="El archivo de audio excede el límite de 25MB.")

            from kogniterm.core.audio_service import audio_service
            clean_lang = language.strip() if language and language.strip() else None
            result = await audio_service.transcribe_audio(
                file_bytes=content,
                filename=file.filename or "audio.webm",
                language=clean_lang
            )
            return AudioTranscriptionResponse(
                text=result.get("text", ""),
                language=result.get("language"),
                language_probability=result.get("language_probability"),
                duration=result.get("duration")
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error en transcripción de audio: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Error al transcribir audio: {str(e)}")

    @application.get(
        "/api/audio/status",
        tags=["Audio"],
        summary="Estado del servicio Whisper de transcripción"
    )
    async def audio_transcription_status():
        """Retorna información sobre el modelo Whisper activo."""
        from kogniterm.core.audio_service import audio_service
        return audio_service.get_status()

    # ── Canal REST (síncrono, para integraciones simples) ──────────────────────

    @application.post("/chat/{session_id}", tags=["Chat"])
    async def chat_rest(session_id: str, req: MessageRequest):
        """
        Envía un mensaje y espera la respuesta completa (bloqueante).
        Útil para bots/CLI que no soportan streaming.
        """
        await pool.wait_until_ready()
        session = pool.get_or_create(session_id)
        if session.is_running:
            raise HTTPException(
                status_code=409,
                detail="El agente ya está procesando un mensaje en esta sesión.",
            )

        # Cola temporal para recolectar todos los eventos de esta invocación
        collected: list = []
        done_event = asyncio.Event()

        async def collector():
            async for event in session.ui.events():
                collected.append(event)
                if event["type"] in ("done", "error"):
                    done_event.set()
                    break

        collect_task = asyncio.create_task(collector())
        await session.send(req.message, pool._executor)
        done_event.set()  # Asegurar que collector termine
        await asyncio.sleep(0)
        collect_task.cancel()

        # Extraer texto de respuesta del AI desde los eventos
        text_chunks = [e["data"] for e in collected if e["type"] == "stream"]
        full_text = "".join(text_chunks)

        return {
            "session_id": session_id,
            "response": full_text,
            "events": collected,
        }

    # ── Canal SSE (Server-Sent Events) para clientes solo-lectura ─────────────

    @application.get("/sse/{session_id}", tags=["Chat"])
    async def chat_sse(session_id: str, message: str):
        """
        Envía un mensaje y recibe la respuesta como Server-Sent Events.
        Ideal para integraciones web unidireccionales.

        Parámetro: ?message=<texto>
        """
        await pool.wait_until_ready()
        session = pool.get_or_create(session_id)

        async def event_generator() -> AsyncIterator[str]:
            send_task = asyncio.create_task(session.send(message, pool._executor))

            async for event in session.ui.events():
                # Formato SSE: "data: <json>\n\n"
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event["type"] in ("done", "error"):
                    break

            await asyncio.sleep(0)  # Ceder el loop
            send_task.cancel()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ── Canal WebSocket (bidireccional, streaming completo) ───────────────────

    @application.websocket("/ws/chat")
    async def websocket_chat_compat(websocket: WebSocket, workspace_dir: Optional[str] = None, agent: Optional[str] = None):
        """Crea una sesión nueva única por cada conexión desktop."""
        unique_id = f"desktop-{uuid.uuid4().hex[:8]}"
        await websocket_chat(websocket, unique_id, workspace_dir=workspace_dir, agent=agent)

    @application.websocket("/ws/{session_id}")
    async def websocket_chat(websocket: WebSocket, session_id: str, workspace_dir: Optional[str] = None, agent: Optional[str] = None):
        """
        Canal WebSocket bidireccional.

        Protocolo de mensajes cliente → servidor (JSON):
          {"type": "message",    "text": "...", "agent": "code_agent"} → enviar mensaje al agente
          {"type": "interrupt"}                    → interrumpir ejecución actual
          {"type": "ping"}                         → keep-alive

        Protocolo servidor → cliente (JSON):
          {"type": "stream",       "data": "...", "ts": "..."}  → chunk de texto
          {"type": "tool_start",   "data": {...}, "ts": "..."}  → inicio de herramienta
          {"type": "tool_output",  "data": {...}, "ts": "..."}  → salida de herramienta
          {"type": "live_update",  "data": "...", "ts": "..."}  → actualización visual
          {"type": "task_tracker", "data": {...}, "ts": "..."}  → progreso de tareas
          {"type": "message",      "data": {...}, "ts": "..."}  → mensaje del agente
          {"type": "done",         "data": {...}, "ts": "..."}  → fin de ciclo
          {"type": "error",        "data": {...}, "ts": "..."}  → error
          {"type": "pong",         "data": {},    "ts": "..."}  → respuesta keep-alive
        """
        # Validar Origin (Cross-Site WebSocket Hijacking Protection)
        origin = websocket.headers.get("origin")
        if origin and ALLOWED_ORIGINS and "*" not in ALLOWED_ORIGINS:
            if origin not in ALLOWED_ORIGINS:
                logger.warning(f"[WS] Intento de conexión WebSocket rechazado por origen no permitido: {origin}")
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return

        # Validar Token
        token = websocket.query_params.get("token")
        if token and not secrets.compare_digest(token, API_TOKEN):
            logger.warning("[WS] Intento de conexión WebSocket rechazado por token inválido.")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await websocket.accept()

        await pool.wait_until_ready()

        client_type = (
            websocket.query_params.get("client_type")
            or websocket.query_params.get("platform")
            or "desktop"
        )
        is_new = session_id not in pool._sessions
        session = pool.get_or_create(session_id, workspace_dir=workspace_dir, platform=client_type, agent=agent)

        logger.info(
            f"[WS] Cliente conectado a sesión {session_id} ({'NUEVA' if is_new else 'EXISTENTE'}), plataforma={session.platform}"
        )

        from kogniterm.terminal.config_manager import ConfigManager

        cm = ConfigManager()
        current_config = {
            "model": cm.get_config("default_model")
            or os.environ.get("LITELLM_MODEL", "google/gemini-1.5-flash"),
            "agent": session.active_agent or session._current_manager_agent(),
            "auto_approve": session.resolve_auto_approve(),
        }

        # Registro explícito del consumidor (antes de iniciar el relay) para
        # poder re-emitir los eventos perdidos durante la desconexión y
        # garantizar la desregistración aunque el relay nunca arranque.
        event_queue, missed_events = session.ui.register_consumer()
        relay_task: Optional[asyncio.Task] = None

        # Tarea A: relay de eventos del agente → cliente WS
        async def relay_events():
            try:
                while True:
                    event = await event_queue.get()
                    await websocket.send_json(event)
            except WebSocketDisconnect:
                logger.info(f"[WS:{session_id}] relay_events: cliente desconectado")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[WS:{session_id}] relay_events terminado: {exc}")

        # Tarea B: enviar estado inicial y recibir mensajes del cliente
        try:
            # Enviar estado inicial con configuración, estado en vivo y metadatos de persistencia
            await websocket.send_json(
                {
                    "type": "connected",
                    "data": {
                        **session.to_dict(),
                        "config": current_config,
                        "is_new": is_new,
                        "persistent": True,
                        "is_running": session.is_running,
                        "live_state": {
                            "thinking": getattr(session.ui, "current_thinking", ""),
                            "response": getattr(session.ui, "current_response", ""),
                            "terminal_entries": getattr(session.ui, "active_terminal_entries", []),
                        },
                    },
                }
            )

            # Replay de eventos perdidos mientras no había clientes conectados
            # (el agente pudo seguir trabajando durante la desconexión).
            try:
                pending_requests = session.ui.pending_request_events()
                pending_ids = {
                    req["data"].get("id")
                    for req in pending_requests
                    if isinstance(req.get("data"), dict)
                }
                for event in missed_events:
                    # No duplicar solicitudes que se re-emiten más abajo como pendientes.
                    if (
                        event.get("type")
                        in ("approval_required", "question_required", "password_required")
                        and isinstance(event.get("data"), dict)
                        and event["data"].get("id") in pending_ids
                    ):
                        continue
                    await websocket.send_json(event)
                # Re-emitir solicitudes bloqueantes aún pendientes: sin esto, un
                # worker esperando una aprobación cuya pregunta se perdió en la
                # desconexión queda colgado para siempre.
                for req_event in pending_requests:
                    await websocket.send_json(req_event)
            except WebSocketDisconnect:
                raise
            except Exception as exc:
                logger.warning(f"[WS:{session_id}] No se pudo re-emitir el backlog: {exc}")

            relay_task = asyncio.create_task(relay_events())

            while True:
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    await websocket.send_json(
                        {"type": "error", "data": "JSON inválido."}
                    )
                    continue

                msg_type = data.get("type", "message")

                if msg_type == "message":
                    text = data.get("text", "").strip() if isinstance(data.get("text", ""), str) else ""
                    raw_images = data.get("images", [])
                    images = [i for i in raw_images if isinstance(i, str) and i.strip()][:10] if isinstance(raw_images, list) else []
                    agent_name = data.get("agent")
                    if not text and not images:
                        continue
                    asyncio.create_task(
                        session.send(
                            text,
                            pool._executor,
                            images=images,
                            agent=agent_name if isinstance(agent_name, str) else None,
                        )
                    )

                elif msg_type == "interrupt":
                    session.interrupt()
                    await websocket.send_json(
                        {"type": "info", "data": "Interrupción enviada."}
                    )

                elif msg_type == "start_indexing":
                    asyncio.create_task(run_indexing_task(session_id))
                    await websocket.send_json(
                        {"type": "info", "data": "Indexación iniciada."}
                    )

                elif msg_type == "approval_response":
                    request_id = data.get("id")
                    approved = data.get("approved", False)
                    if request_id:
                        session.ui.handle_approval_response(request_id, approved)
                        await websocket.send_json(
                            {
                                "type": "info",
                                "data": f"Aprobación procesada para {request_id}.",
                            }
                        )
                    else:
                        await websocket.send_json(
                            {"type": "error", "data": "Falta ID de aprobación."}
                        )

                elif msg_type == "set_auto_approve":
                    # El cliente (desktop v3) declara su preferencia de auto-aprobación.
                    # False = preguntar siempre, aunque la config global diga auto_approve.
                    value = data.get("value")
                    session.ui.set_client_auto_approve(
                        None if value is None else bool(value)
                    )
                    await websocket.send_json(
                        {
                            "type": "auto_approve_changed",
                            "data": {"value": session.ui.resolve_auto_approve()},
                        }
                    )

                elif msg_type == "question_response":
                    request_id = data.get("id")
                    selected = data.get("selected") or data.get("response") or ""
                    if request_id:
                        session.ui.handle_question_response(request_id, selected)
                        await websocket.send_json(
                            {
                                "type": "info",
                                "data": f"Respuesta a consulta procesada para {request_id}.",
                            }
                        )
                    else:
                        await websocket.send_json(
                            {"type": "error", "data": "Falta ID de pregunta."}
                        )

                elif msg_type == "password_response":
                    request_id = data.get("id")
                    password = data.get("password") or ""
                    if request_id:
                        session.ui.handle_password_response(request_id, password)
                        await websocket.send_json(
                            {
                                "type": "info",
                                "data": f"Contraseña recibida para {request_id}.",
                            }
                        )
                    else:
                        await websocket.send_json(
                            {"type": "error", "data": "Falta ID de contraseña."}
                        )

                elif msg_type == "terminal_input":
                    text = data.get("text", "")
                    if text:
                        session.write_terminal_input(text)

                elif msg_type == "ping":
                    await websocket.send_json({"type": "pong", "data": {}})

                else:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "data": f"Tipo de mensaje desconocido: {msg_type}",
                        }
                    )

        except WebSocketDisconnect:
            logger.info(f"[WS] Cliente desconectado de sesión {session_id}")
        except Exception as exc:
            logger.error(f"[WS:{session_id}] Error inesperado: {exc}")
        finally:
            if relay_task is not None:
                relay_task.cancel()
                try:
                    await relay_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            # Desregistrar el consumidor de forma explícita (idempotente):
            # el relay pudo morir antes de limpiar su propia cola.
            try:
                session.ui.unregister_consumer(event_queue)
            except Exception:
                pass
            # Si era el último cliente de la sesión y el agente sigue en
            # ejecución, desbloquear el turno (cancela aprobaciones/preguntas
            # pendientes). Sin esto, una desconexión a mitad de turno deja la
            # sesión clavada en is_running=True para siempre.
            try:
                if session.ui.consumer_count() == 0:
                    session.on_client_disconnect()
            except Exception as exc:
                logger.warning(
                    f"[WS:{session_id}] Error en limpieza de desconexión: {exc}"
                )

    return application


app = create_app()


# ── Entry point ────────────────────────────────────────────────────────────────


def run_server(host: str = "0.0.0.0", port: int = 8755, reload: bool = False, workspace: Optional[str] = None):
    """Lanza el servidor KogniTerm."""
    import sys
    import atexit
    from pathlib import Path
    from kogniterm.utils.logger import configure_server_logging
    
    # Configurar logs para redirigir toda la salida a .kogniterm/logs/server.log
    configure_server_logging(port)
    
    # Escribir archivo PID para permitir detener el servidor después
    pid_file = Path.home() / ".kogniterm" / f"server_{port}.pid"
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()))
        
        def remove_pid_file():
            try:
                if pid_file.exists():
                    pid_file.unlink()
            except Exception:
                pass
        atexit.register(remove_pid_file)
    except Exception as e:
        logger.warning(f"⚠️  No se pudo escribir el archivo PID en {pid_file}: {e}")

    # Obtener el workspace del argumento o de la variable de entorno
    target_workspace = workspace or os.environ.get("KOGNITERM_WORKSPACE")
    if target_workspace:
        target_workspace = os.path.abspath(os.path.expanduser(target_workspace))
        if os.path.exists(target_workspace) and os.path.isdir(target_workspace):
            # Asegurar que el directorio de inicio actual esté en sys.path para que
            # las importaciones no se rompan tras cambiar el cwd
            initial_cwd = os.path.abspath(os.getcwd())
            if initial_cwd not in sys.path:
                sys.path.insert(0, initial_cwd)
                
            os.chdir(target_workspace)
            logger.info(f"📁 Directorio de trabajo cambiado a: {target_workspace}")
        else:
            logger.warning(f"⚠️  El directorio de trabajo especificado no existe o no es válido: {target_workspace}")

    uvicorn.run(
        "kogniterm.server.app:app",
        host=host,
        port=port,
        reload=reload,
        log_config=None,  # Evitar que uvicorn pise nuestra configuración
    )



if __name__ == "__main__":
    run_server()

