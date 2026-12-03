import os
import httpx

def _get_api_base_url() -> str:
    server_url = os.environ.get("KOGNITERM_SERVER_URL")
    if server_url:
        if server_url.startswith("wss://"):
            return server_url.replace("wss://", "https://", 1)
        elif server_url.startswith("ws://"):
            return server_url.replace("ws://", "http://", 1)
        return server_url
    return "http://127.0.0.1:8755"

API_BASE_URL = _get_api_base_url()  # Sin /api, para coincidir con el backend real


def _get_headers() -> dict:
    try:
        from kogniterm.terminal.tui.ws_client import get_api_token
        token = get_api_token()
        if token:
            return {"Authorization": f"Bearer {token}"}
    except Exception:
        pass
    return {}


async def send_chat_message(message: str, workspace_id: str = None, session_id: str = None, thread_id: str = None):
    """
    Envía un mensaje de chat al backend centralizado y retorna la respuesta.
    """
    from kogniterm.terminal.tui.tui_app import _DEFAULT_SESSION_ID
    sid = session_id or _DEFAULT_SESSION_ID
    payload = {"message": message, "session_id": sid}
    if workspace_id:
        payload["workspace_id"] = workspace_id
    if thread_id:
        payload["thread_id"] = thread_id
    async with httpx.AsyncClient(headers=_get_headers(), timeout=60) as client:
        resp = await client.post(f"{API_BASE_URL}/chat/{sid}", json=payload)
        resp.raise_for_status()
        return resp.json()


async def get_available_models():
    """
    Consulta la lista de modelos y proveedores disponibles desde el backend.
    """
    async with httpx.AsyncClient(headers=_get_headers()) as client:
        resp = await client.get(f"{API_BASE_URL}/models/available")
        resp.raise_for_status()
        return resp.json()


async def get_llm_config():
    async with httpx.AsyncClient(headers=_get_headers()) as client:
        resp = await client.get(f"{API_BASE_URL}/config/llm")
        resp.raise_for_status()
        return resp.json()


async def set_llm_config(model_name: str = None, provider: str = None, api_key: str = None):
    payload = {}
    if model_name:
        payload["model"] = model_name
    if provider:
        payload["provider"] = provider
    if api_key:
        payload["api_key"] = api_key
    async with httpx.AsyncClient(headers=_get_headers()) as client:
        resp = await client.post(f"{API_BASE_URL}/config/llm", json=payload)
        resp.raise_for_status()
        return resp.json()


async def set_config_value(key: str, value: str, scope: str = "global"):
    payload = {"key": key, "value": value, "scope": scope}
    async with httpx.AsyncClient(headers=_get_headers()) as client:
        resp = await client.post(f"{API_BASE_URL}/api/config/set", json=payload)
        resp.raise_for_status()
        return resp.json()


async def transcribe_audio(
    audio_bytes: bytes,
    filename: str = "recording.wav",
    language: str = None,
):
    """Envía audio grabado al endpoint /api/audio/transcribe del servidor."""
    files = {"file": (filename, audio_bytes, "audio/wav")}
    data = {}
    if language:
        data["language"] = language
    async with httpx.AsyncClient(headers=_get_headers(), timeout=120) as client:
        resp = await client.post(
            f"{API_BASE_URL}/api/audio/transcribe",
            files=files,
            data=data,
        )
        resp.raise_for_status()
        return resp.json()


async def get_audio_status():
    """Consulta el estado del servicio de transcripción de audio en el servidor."""
    async with httpx.AsyncClient(headers=_get_headers(), timeout=10) as client:
        resp = await client.get(f"{API_BASE_URL}/api/audio/status")
        resp.raise_for_status()
        return resp.json()


async def get_agent_engines(include_models: bool = False):
    """Consulta los motores de IA disponibles (builtin, antigravity, opencode) en el servidor."""
    params = {"include_models": "true"} if include_models else {}
    async with httpx.AsyncClient(headers=_get_headers(), timeout=25) as client:
        resp = await client.get(f"{API_BASE_URL}/api/engines", params=params)
        resp.raise_for_status()
        return resp.json()


async def set_agent_engine(engine: str, model: str = None, scope: str = "global"):
    """Cambia el motor de IA activo en el servidor."""
    payload = {"engine": engine, "scope": scope}
    if model is not None:
        payload["model"] = model
    async with httpx.AsyncClient(headers=_get_headers(), timeout=15) as client:
        resp = await client.post(f"{API_BASE_URL}/api/engines/select", json=payload)
        resp.raise_for_status()
        return resp.json()
