"""
CLI Agent Runner para KogniTerm.

Permite usar agentes CLI externos (`opencode` y `agy` / Antigravity CLI) como motor de IA
principal en modo headless JSON-streaming, conservando los servidores MCP de KogniTerm,
su system prompt / contexto de workspace y las skills procedimentales.

Arquitectura de rendimiento:
- Antigravity (`agy`) corre como un subproceso persistente por sesión/hilo usando
  `--input-format stream-json --output-format stream-json`, manteniendo el runtime y las
  conexiones MCP calientes entre turnos (cero cold-start a partir del turno 2).
- OpenCode (`opencode`) levanta un daemon privado persistente `opencode serve` con
  `OPENCODE_CONFIG_CONTENT` cargado una sola vez; cada turno se conecta vía `--server`
  en ~0.1-0.3s en lugar de reiniciar todos los servidores MCP con `--standalone`.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, HumanMessage

from kogniterm.core.agent_state import AgentState

logger = logging.getLogger("kogniterm.cli_agent")

CLI_ENGINES = ("opencode", "antigravity")
DEFAULT_MAX_WARM_AGY_SESSIONS = 3

_GUI_SESSION_ENV_KEYS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_SESSION_TYPE",
    "XAUTHORITY",
)


def _collect_gui_session_env() -> Dict[str, str]:
    """Recoge variables de entorno gráficas necesarias para herramientas MCP interactivas."""
    out: Dict[str, str] = {}
    for key in _GUI_SESSION_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            out[key] = val
    if "XAUTHORITY" not in out:
        xauth = Path.home() / ".Xauthority"
        if xauth.is_file():
            out["XAUTHORITY"] = str(xauth)
    return out


def find_cli_binary(engine: str) -> Optional[str]:
    """Localiza el binario CLI instalado para 'opencode' o 'antigravity' (`agy`)."""
    candidates: List[str] = []
    if engine == "opencode":
        found = shutil.which("opencode")
        if found:
            candidates.append(found)
        candidates.extend([
            str(Path.home() / ".opencode" / "bin" / "opencode"),
            str(Path.home() / ".local" / "bin" / "opencode"),
            "/usr/local/bin/opencode",
        ])
    elif engine == "antigravity":
        found = shutil.which("agy")
        if found:
            candidates.append(found)
        candidates.extend([
            str(Path.home() / ".local" / "bin" / "agy"),
            "/usr/local/bin/agy",
        ])

    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def detect_cli_engines() -> Dict[str, Dict[str, Any]]:
    """Devuelve el estado de instalación de los motores CLI soportados."""
    out: Dict[str, Dict[str, Any]] = {}
    for eng in CLI_ENGINES:
        bin_path = find_cli_binary(eng)
        out[eng] = {
            "id": eng,
            "name": "OpenCode (Agente CLI)" if eng == "opencode" else "Antigravity (Agente CLI)",
            "installed": bin_path is not None,
            "binary": bin_path or "",
        }
    return out


async def list_cli_models(engine: str, timeout: float = 20.0) -> List[Dict[str, str]]:
    """Consulta los modelos disponibles mediante `opencode models --standalone` o `agy models`."""
    binary = find_cli_binary(engine)
    if not binary:
        return []

    cmd = [binary, "models", "--standalone"] if engine == "opencode" else [binary, "models"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        text = stdout.decode("utf-8", errors="replace")
    except Exception as e:
        logger.warning("No se pudieron listar modelos para %s: %s", engine, e)
        return []

    models: List[Dict[str, str]] = []
    seen = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if engine == "antigravity" and "\t" in line:
            parts = line.split("\t", 1)
            mid = parts[0].strip()
            label = parts[1].strip() or mid
            if mid and re.match(r"^[A-Za-z0-9._-]+$", mid) and mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "name": label})
        elif engine == "opencode" and "/" in line and " " not in line:
            if re.match(r"^[A-Za-z0-9._-]+/\S+$", line) and line not in seen:
                seen.add(line)
                label = line.split("/", 1)[1]
                models.append({"id": line, "name": f"{label} ({line.split('/', 1)[0]})"})
    return models


def _is_remote_mcp_config(cfg: Dict[str, Any]) -> bool:
    """Determina si una configuración de servidor MCP corresponde a un endpoint remoto (SSE/HTTP)."""
    if not isinstance(cfg, dict):
        return False
    transport = str(cfg.get("transport") or cfg.get("type") or "").lower().strip()
    if transport in ("sse", "http", "streamable-http", "remote"):
        return True
    if any(cfg.get(k) for k in ("url", "serverUrl", "endpoint")) and not cfg.get("command"):
        return True
    return False


def _build_remote_headers(cfg: Dict[str, Any]) -> Dict[str, str]:
    """Construye los headers HTTP de un servidor MCP remoto."""
    headers: Dict[str, str] = {}
    raw = cfg.get("headers")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v is not None:
                headers[str(k)] = str(v)
    token = cfg.get("bearer_token") or cfg.get("token")
    if token and "Authorization" not in headers:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _clean_mcp_servers(mcp_servers: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Filtra servidores MCP deshabilitados o eliminados."""
    active: Dict[str, Dict[str, Any]] = {}
    for sid, cfg in (mcp_servers or {}).items():
        if not isinstance(cfg, dict) or cfg.get("disabled") or cfg.get("deleted"):
            continue
        active[sid] = cfg
    return active


def _fingerprint_mcp_config(config_obj: Dict[str, Any]) -> str:
    """Hash determinista de una configuración MCP traducida."""
    raw = json.dumps(config_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _trim_system_prompt(system_prompt: str, max_chars: int = 8000) -> str:
    """Recorta el system prompt para evitar desbordar modelos CLI con ventanas pequeñas."""
    s = (system_prompt or "").strip()
    if len(s) <= max_chars:
        return s
    return (
        s[:max_chars].rstrip()
        + "\n\n[... instrucciones resumidas por límite de contexto; usa tus herramientas para más detalle ...]"
    )


def _find_free_port() -> int:
    """Reserva un puerto TCP efímero en loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def build_opencode_mcp_config(
    mcp_servers: Dict[str, Any],
    instructions_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Traduce los servidores MCP activos de KogniTerm al formato `OPENCODE_CONFIG_CONTENT`
    de OpenCode v2 (con `codemode: false` para exponer las herramientas directamente).
    """
    servers_out: Dict[str, Any] = {}
    for sid, cfg in _clean_mcp_servers(mcp_servers).items():
        if _is_remote_mcp_config(cfg):
            url = (cfg.get("url") or cfg.get("serverUrl") or cfg.get("endpoint") or "").strip()
            if not url:
                continue
            headers = _build_remote_headers(cfg)
            entry: Dict[str, Any] = {
                "type": "remote",
                "url": url,
                "oauth": False,
                "codemode": False,
                "timeout": {"execution": 300_000},
            }
            if headers:
                entry["headers"] = headers
            servers_out[sid] = entry
        else:
            cmd = (cfg.get("command") or "").strip()
            if not cmd:
                continue
            args = [str(a) for a in (cfg.get("args") or [])]
            entry = {
                "type": "local",
                "command": [cmd, *args],
                "codemode": False,
                "timeout": {"execution": 300_000},
            }
            env = cfg.get("env")
            if isinstance(env, dict) and env:
                merged_env = {str(k): str(v) for k, v in env.items() if v is not None}
                if merged_env:
                    entry["environment"] = merged_env
            servers_out[sid] = entry

    out: Dict[str, Any] = {
        "mcp": {"servers": servers_out},
        "autoupdate": False,
        "share": "disabled",
    }
    if instructions_path:
        out["instructions"] = [instructions_path]
    return out


def build_agy_mcp_config(mcp_servers: Dict[str, Any]) -> Dict[str, Any]:
    """
    Traduce los servidores MCP activos de KogniTerm al formato
    `~/.gemini/config/mcp_config.json` de Antigravity CLI (`agy`).
    """
    servers_out: Dict[str, Any] = {}
    for sid, cfg in _clean_mcp_servers(mcp_servers).items():
        if _is_remote_mcp_config(cfg):
            url = (cfg.get("url") or cfg.get("serverUrl") or cfg.get("endpoint") or "").strip()
            if not url:
                continue
            headers = _build_remote_headers(cfg)
            entry: Dict[str, Any] = {
                "url": url,
                "timeoutSeconds": 300,
            }
            if headers:
                entry["headers"] = headers
            servers_out[sid] = entry
        else:
            cmd = (cfg.get("command") or "").strip()
            if not cmd:
                continue
            entry = {
                "command": cmd,
                "args": [str(a) for a in (cfg.get("args") or [])],
                "timeoutSeconds": 300,
            }
            env = cfg.get("env")
            if isinstance(env, dict) and env:
                merged_env = {str(k): str(v) for k, v in env.items() if v is not None}
                if merged_env:
                    entry["env"] = merged_env
            servers_out[sid] = entry

    return {"mcpServers": servers_out}


def _prepare_agy_home(session_dir: Path, mcp_servers: Dict[str, Any]) -> Path:
    """
    Prepara un HOME aislado para una sesión de Antigravity CLI, inyectando los servidores
    MCP de KogniTerm sin sobrescribir `~/.gemini/config/mcp_config.json`, pero compartiendo
    las credenciales OAuth, skills (`~/.agents`, `~/.claude`) y configuración base.
    """
    real_home = Path.home()
    agy_home = session_dir / "agy-home"
    gemini_cfg = agy_home / ".gemini" / "config"
    agy_dir = agy_home / ".gemini" / "antigravity-cli"
    gemini_cfg.mkdir(parents=True, exist_ok=True)
    agy_dir.mkdir(parents=True, exist_ok=True)

    real_agy_dir = real_home / ".gemini" / "antigravity-cli"
    if real_agy_dir.is_dir():
        for item in real_agy_dir.iterdir():
            if item.name in ("settings.json", "brain"):
                continue
            target = agy_dir / item.name
            if not target.exists() and not target.is_symlink():
                try:
                    target.symlink_to(item)
                except OSError:
                    pass

    (agy_dir / "brain").mkdir(parents=True, exist_ok=True)

    real_gemini_cfg = real_home / ".gemini" / "config"
    if real_gemini_cfg.is_dir():
        for item in real_gemini_cfg.iterdir():
            if item.name == "mcp_config.json":
                continue
            target = gemini_cfg / item.name
            if not target.exists() and not target.is_symlink():
                try:
                    target.symlink_to(item)
                except OSError:
                    pass

    # Enlazar directorios de skills y config para que agy descubra ~/.agents/skills, ~/.claude/skills, etc.
    for shared_name in (".agents", ".claude", ".config"):
        src = real_home / shared_name
        dst = agy_home / shared_name
        if src.exists() and not dst.exists() and not dst.is_symlink():
            try:
                dst.symlink_to(src)
            except OSError:
                pass

    mcp_cfg_path = gemini_cfg / "mcp_config.json"
    rendered = json.dumps(build_agy_mcp_config(mcp_servers), indent=2, ensure_ascii=False)
    try:
        existing_txt = mcp_cfg_path.read_text(encoding="utf-8") if mcp_cfg_path.exists() else None
    except OSError:
        existing_txt = None
    if existing_txt != rendered:
        mcp_cfg_path.write_text(rendered, encoding="utf-8")
        try:
            os.chmod(mcp_cfg_path, 0o600)
        except OSError:
            pass

    return agy_home


def _sync_agy_oauth_token(agy_home: Path) -> None:
    """Preserva el token OAuth refrescado si `agy` reemplazó el symlink por un archivo regular."""
    real_token = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    local_token = agy_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    if local_token.exists() and not local_token.is_symlink():
        try:
            shutil.move(str(local_token), str(real_token))
            local_token.symlink_to(real_token)
        except OSError:
            pass


def _terminate_proc_sync(proc: Optional[asyncio.subprocess.Process]) -> None:
    """Terminación síncrona best-effort de un subproceso."""
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        pass
    except Exception:
        pass


async def _terminate_proc_async(
    proc: Optional[asyncio.subprocess.Process],
    timeout: float = 1.5,
) -> None:
    """Termina un subproceso ordenadamente, escalando a kill si no sale a tiempo."""
    if proc is None or proc.returncode is not None:
        return
    try:
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
    except Exception:
        pass
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    except Exception:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    except Exception:
        pass


async def _drain_stream(
    stream: Optional[asyncio.StreamReader],
    buf: Optional[Deque[str]] = None,
) -> None:
    """Drena continuamente un pipe para evitar deadlocks en daemons de larga duración."""
    if stream is None:
        return
    try:
        while True:
            chunk = await stream.readline()
            if not chunk:
                break
            if buf is not None:
                buf.append(chunk.decode("utf-8", errors="replace").rstrip())
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


@dataclass
class _AgySession:
    """Proceso persistente `agy --input-format stream-json --output-format stream-json`."""

    thread_id: str
    proc: asyncio.subprocess.Process
    agy_home: Path
    model: str
    cwd: str
    mcp_hash: str
    conversation_id: Optional[str] = None
    system_prompt_sent: bool = False
    last_used: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stderr_lines: Deque[str] = field(default_factory=lambda: deque(maxlen=40))
    stderr_task: Optional[asyncio.Task] = None

    @property
    def is_alive(self) -> bool:
        return self.proc.returncode is None

    def matches(self, model: str, cwd: str, mcp_hash: str) -> bool:
        return self.model == model and self.cwd == cwd and self.mcp_hash == mcp_hash

    def close_sync(self) -> None:
        if self.stderr_task and not self.stderr_task.done():
            self.stderr_task.cancel()
        _terminate_proc_sync(self.proc)

    async def close(self) -> None:
        if self.stderr_task and not self.stderr_task.done():
            self.stderr_task.cancel()
        await _terminate_proc_async(self.proc)
        _sync_agy_oauth_token(self.agy_home)


@dataclass
class _OpenCodeServer:
    """Daemon privado persistente `opencode serve` compartido entre turnos."""

    proc: asyncio.subprocess.Process
    url: str
    password: str
    mcp_hash: str
    cwd: str
    stderr_lines: Deque[str] = field(default_factory=lambda: deque(maxlen=40))
    stdout_task: Optional[asyncio.Task] = None
    stderr_task: Optional[asyncio.Task] = None

    @property
    def is_alive(self) -> bool:
        return self.proc.returncode is None

    def matches(self, mcp_hash: str) -> bool:
        return self.mcp_hash == mcp_hash

    def close_sync(self) -> None:
        for t in (self.stdout_task, self.stderr_task):
            if t and not t.done():
                t.cancel()
        _terminate_proc_sync(self.proc)

    async def close(self) -> None:
        for t in (self.stdout_task, self.stderr_task):
            if t and not t.done():
                t.cancel()
        await _terminate_proc_async(self.proc)


def _atexit_shutdown(runner_ref: "weakref.ref[CLIAgentRunner]") -> None:
    runner = runner_ref()
    if runner is not None:
        runner.shutdown()


class CLIAgentRunner:
    """
    Ejecuta turnos contra `opencode` o `agy` como subprocesos JSON-streaming,
    manteniendo sesiones/servidores calientes entre turnos para evitar cold-starts.
    """

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        max_warm_agy_sessions: int = DEFAULT_MAX_WARM_AGY_SESSIONS,
    ):
        self.state_dir = state_dir or (Path.home() / ".kogniterm" / "cli_sessions")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._max_warm_agy_sessions = max(1, int(max_warm_agy_sessions))
        self._active_procs: Dict[str, asyncio.subprocess.Process] = {}
        self._agy_sessions: Dict[str, _AgySession] = {}
        self._oc_server: Optional[_OpenCodeServer] = None
        self._oc_server_lock: Optional[asyncio.Lock] = None
        self._agy_pool_lock: Optional[asyncio.Lock] = None
        atexit.register(_atexit_shutdown, weakref.ref(self))

    def _get_oc_lock(self) -> asyncio.Lock:
        if self._oc_server_lock is None:
            self._oc_server_lock = asyncio.Lock()
        return self._oc_server_lock

    def _get_agy_pool_lock(self) -> asyncio.Lock:
        if self._agy_pool_lock is None:
            self._agy_pool_lock = asyncio.Lock()
        return self._agy_pool_lock

    def _thread_dir(self, thread_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", thread_id or "default")
        d = self.state_dir / safe
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _meta_path(self, thread_id: str) -> Path:
        return self._thread_dir(thread_id) / "session.json"

    def get_session_id(self, thread_id: str, engine: str) -> Optional[str]:
        p = self._meta_path(thread_id)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            val = data.get(engine)
            return str(val).strip() if val else None
        except Exception:
            return None

    def set_session_id(self, thread_id: str, engine: str, session_id: str) -> None:
        p = self._meta_path(thread_id)
        data: Dict[str, Any] = {}
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data[engine] = session_id
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def clear_session_id(self, thread_id: str, engine: Optional[str] = None) -> None:
        """Limpia el ID de sesión persistido para iniciar una conversación nueva."""
        p = self._meta_path(thread_id)
        if not p.exists():
            return
        if engine is None:
            try:
                p.unlink()
            except OSError:
                pass
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            data.pop(engine, None)
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def close_thread(self, thread_id: str) -> None:
        """Cierra cualquier sesión CLI caliente asociada a un hilo/sesión."""
        sess = self._agy_sessions.pop(thread_id, None)
        if sess is not None:
            sess.close_sync()
        proc = self._active_procs.pop(thread_id, None)
        _terminate_proc_sync(proc)

    def abort(self, thread_id: Optional[str] = None) -> None:
        """Termina subprocesos CLI activos (y sesión agy persistente) para un hilo o todos."""
        targets = (
            [thread_id]
            if thread_id
            else list(set(self._active_procs.keys()) | set(self._agy_sessions.keys()))
        )
        for tid in targets:
            proc = self._active_procs.pop(tid, None)
            _terminate_proc_sync(proc)
            sess = self._agy_sessions.pop(tid, None)
            if sess is not None:
                sess.close_sync()

    def shutdown(self) -> None:
        """Termina síncronamente todos los servidores CLI y sesiones persistentes."""
        for tid in list(self._active_procs.keys()):
            _terminate_proc_sync(self._active_procs.pop(tid, None))
        for tid in list(self._agy_sessions.keys()):
            sess = self._agy_sessions.pop(tid, None)
            if sess is not None:
                sess.close_sync()
        if self._oc_server is not None:
            self._oc_server.close_sync()
            self._oc_server = None

    async def ashutdown(self) -> None:
        """Termina asíncronamente todos los servidores CLI y sesiones persistentes."""
        for tid in list(self._active_procs.keys()):
            await _terminate_proc_async(self._active_procs.pop(tid, None))
        for tid in list(self._agy_sessions.keys()):
            sess = self._agy_sessions.pop(tid, None)
            if sess is not None:
                await sess.close()
        if self._oc_server is not None:
            srv = self._oc_server
            self._oc_server = None
            await srv.close()

    async def warmup(
        self,
        engine: str,
        mcp_servers: Dict[str, Any],
        thread_id: Optional[str] = None,
        model: Optional[str] = None,
        cwd: Optional[str] = None,
    ) -> bool:
        """Precalienta en segundo plano el motor CLI seleccionado."""
        try:
            if engine == "opencode":
                if not find_cli_binary("opencode"):
                    return False
                work_dir = cwd if (cwd and os.path.isdir(cwd)) else os.getcwd()
                srv = await self._ensure_opencode_server(mcp_servers, work_dir)
                return srv is not None
            if engine == "antigravity" and thread_id:
                if not find_cli_binary("antigravity"):
                    return False
                work_dir = cwd if (cwd and os.path.isdir(cwd)) else os.getcwd()
                await self._ensure_agy_session(
                    thread_id=thread_id,
                    mcp_servers=mcp_servers,
                    model=(model or "").strip(),
                    cwd=work_dir,
                )
                return True
        except Exception as e:
            logger.debug("CLI warmup omitido/fallido para %s: %s", engine, e)
        return False

    async def _ensure_opencode_server(
        self,
        mcp_servers: Dict[str, Any],
        cwd: str,
        startup_timeout: float = 10.0,
    ) -> Optional[_OpenCodeServer]:
        """Asegura un daemon privado `opencode serve` con la configuración MCP actual."""
        binary = find_cli_binary("opencode")
        if not binary:
            return None

        cfg_obj = build_opencode_mcp_config(mcp_servers, instructions_path=None)
        mcp_hash = _fingerprint_mcp_config(cfg_obj)

        async with self._get_oc_lock():
            if self._oc_server is not None:
                if self._oc_server.is_alive and self._oc_server.matches(mcp_hash):
                    return self._oc_server
                old = self._oc_server
                self._oc_server = None
                await old.close()

            port = _find_free_port()
            password = secrets.token_urlsafe(18)
            url = f"http://127.0.0.1:{port}"

            env = dict(os.environ)
            for k, v in _collect_gui_session_env().items():
                env.setdefault(k, v)
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg_obj, ensure_ascii=False)
            env["OPENCODE_SERVER_PASSWORD"] = password

            t0 = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                binary,
                "serve",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(port),
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            stderr_buf: Deque[str] = deque(maxlen=40)
            stdout_task = asyncio.create_task(_drain_stream(proc.stdout, None))
            stderr_task = asyncio.create_task(_drain_stream(proc.stderr, stderr_buf))

            deadline = t0 + startup_timeout
            ready = False
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    break
                try:
                    _reader, writer = await asyncio.wait_for(
                        asyncio.open_connection("127.0.0.1", port),
                        timeout=0.2,
                    )
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass
                    ready = True
                    break
                except (OSError, asyncio.TimeoutError):
                    await asyncio.sleep(0.05)

            if not ready:
                logger.warning(
                    "opencode serve no estuvo listo en %.2fs (rc=%s, stderr=%s). Usando --standalone.",
                    time.monotonic() - t0,
                    proc.returncode,
                    " | ".join(list(stderr_buf)[-5:]),
                )
                stdout_task.cancel()
                stderr_task.cancel()
                await _terminate_proc_async(proc)
                return None

            srv = _OpenCodeServer(
                proc=proc,
                url=url,
                password=password,
                mcp_hash=mcp_hash,
                cwd=cwd,
                stderr_lines=stderr_buf,
                stdout_task=stdout_task,
                stderr_task=stderr_task,
            )
            self._oc_server = srv
            logger.info("Persistent opencode serve listo en %s en %.2fs", url, time.monotonic() - t0)
            return srv

    async def _evict_agy_sessions_locked(self, keep_thread_id: str) -> None:
        """Expulsa sesiones agy inactivas LRU cuando se supera el límite del pool."""
        while len(self._agy_sessions) >= self._max_warm_agy_sessions:
            candidates = [
                s
                for tid, s in self._agy_sessions.items()
                if tid != keep_thread_id and not s.lock.locked()
            ]
            if not candidates:
                break
            oldest = min(candidates, key=lambda s: s.last_used)
            self._agy_sessions.pop(oldest.thread_id, None)
            await oldest.close()

    async def _ensure_agy_session(
        self,
        thread_id: str,
        mcp_servers: Dict[str, Any],
        model: str,
        cwd: str,
        init_timeout: float = 45.0,
    ) -> _AgySession:
        """Devuelve una sesión persistente caliente de `agy` para `thread_id`."""
        binary = find_cli_binary("antigravity")
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) no está instalado en este sistema.")

        agy_cfg = build_agy_mcp_config(mcp_servers)
        mcp_hash = _fingerprint_mcp_config(agy_cfg)

        async with self._get_agy_pool_lock():
            existing = self._agy_sessions.get(thread_id)
            if existing is not None:
                if existing.is_alive and existing.matches(model=model, cwd=cwd, mcp_hash=mcp_hash):
                    existing.last_used = time.monotonic()
                    return existing
                self._agy_sessions.pop(thread_id, None)
                await existing.close()

            await self._evict_agy_sessions_locked(keep_thread_id=thread_id)

            tdir = self._thread_dir(thread_id)
            agy_home = _prepare_agy_home(tdir, mcp_servers)
            existing_conv = self.get_session_id(thread_id, "antigravity")

            args = [
                binary,
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--dangerously-skip-permissions",
            ]
            if existing_conv:
                args.extend(["--conversation", existing_conv])
            if model:
                args.extend(["--model", model])
            args.append("-p=")

            env = dict(os.environ)
            for k, v in _collect_gui_session_env().items():
                env.setdefault(k, v)
            env["HOME"] = str(agy_home)

            t0 = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )

            stderr_buf: Deque[str] = deque(maxlen=40)
            stderr_task = asyncio.create_task(_drain_stream(proc.stderr, stderr_buf))

            conv_id = existing_conv
            try:
                assert proc.stdout is not None
                while True:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=init_timeout)
                    if not raw:
                        err_txt = " | ".join(list(stderr_buf)[-8:])
                        raise RuntimeError(
                            f"Antigravity CLI terminó durante la inicialización (rc={proc.returncode}): {err_txt[:400]}"
                        )
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("event") == "init":
                        cid = ev.get("conversation_id") or (ev.get("init") or {}).get("conversation_id")
                        if cid:
                            conv_id = str(cid)
                            self.set_session_id(thread_id, "antigravity", conv_id)
                        break
            except Exception:
                stderr_task.cancel()
                await _terminate_proc_async(proc)
                raise

            sess = _AgySession(
                thread_id=thread_id,
                proc=proc,
                agy_home=agy_home,
                model=model,
                cwd=cwd,
                mcp_hash=mcp_hash,
                conversation_id=conv_id,
                system_prompt_sent=bool(existing_conv),
                last_used=time.monotonic(),
                stderr_lines=stderr_buf,
                stderr_task=stderr_task,
            )
            self._agy_sessions[thread_id] = sess
            logger.info(
                "Sesión persistente agy lista para '%s' (conv=%s, resumed=%s) en %.2fs",
                thread_id,
                conv_id,
                bool(existing_conv),
                time.monotonic() - t0,
            )
            return sess

    async def run_turn(
        self,
        engine: str,
        thread_id: str,
        user_message: str,
        system_prompt: str,
        mcp_servers: Dict[str, Any],
        model: Optional[str] = None,
        cwd: Optional[str] = None,
        attachments: Optional[List[str]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        on_tool_start: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_tool_end: Optional[Callable[[str, str], None]] = None,
    ) -> Tuple[str, List[str]]:
        """Ejecuta un turno en `opencode` o `antigravity`. Devuelve `(respuesta, tools_usadas)`."""
        if engine == "opencode":
            return await self._run_opencode(
                thread_id=thread_id,
                user_message=user_message,
                system_prompt=system_prompt,
                mcp_servers=mcp_servers,
                model=model,
                cwd=cwd,
                attachments=attachments,
                on_token=on_token,
                on_thinking=on_thinking,
                on_tool_start=on_tool_start,
                on_tool_end=on_tool_end,
            )
        if engine == "antigravity":
            return await self._run_antigravity(
                thread_id=thread_id,
                user_message=user_message,
                system_prompt=system_prompt,
                mcp_servers=mcp_servers,
                model=model,
                cwd=cwd,
                attachments=attachments,
                on_token=on_token,
                on_thinking=on_thinking,
                on_tool_start=on_tool_start,
                on_tool_end=on_tool_end,
            )
        raise ValueError(f"Motor CLI no soportado: {engine}")

    async def _run_opencode(
        self,
        thread_id: str,
        user_message: str,
        system_prompt: str,
        mcp_servers: Dict[str, Any],
        model: Optional[str],
        cwd: Optional[str],
        attachments: Optional[List[str]],
        on_token: Optional[Callable[[str], None]],
        on_thinking: Optional[Callable[[str], None]],
        on_tool_start: Optional[Callable[[str, Dict[str, Any]], None]],
        on_tool_end: Optional[Callable[[str, str], None]],
    ) -> Tuple[str, List[str]]:
        binary = find_cli_binary("opencode")
        if not binary:
            raise RuntimeError("OpenCode CLI (`opencode`) no está instalado en este sistema.")

        work_dir = cwd if (cwd and os.path.isdir(cwd)) else os.getcwd()
        existing_sid = self.get_session_id(thread_id, "opencode")

        oc_srv = await self._ensure_opencode_server(mcp_servers, work_dir)

        prompt_to_send = user_message
        if not existing_sid and system_prompt.strip():
            compact_sys = _trim_system_prompt(system_prompt, max_chars=6000)
            prompt_to_send = (
                f"<system_instructions>\n{compact_sys}\n</system_instructions>\n\n"
                f"{user_message}"
            )

        env = dict(os.environ)
        for k, v in _collect_gui_session_env().items():
            env.setdefault(k, v)
        if oc_srv is not None:
            args = [binary, "run", "--server", oc_srv.url, "--format", "json", "--thinking"]
            env["OPENCODE_SERVER_PASSWORD"] = oc_srv.password
        else:
            cfg_json = json.dumps(
                build_opencode_mcp_config(mcp_servers, instructions_path=None),
                ensure_ascii=False,
            )
            args = [binary, "run", "--standalone", "--format", "json", "--thinking"]
            env["OPENCODE_CONFIG_CONTENT"] = cfg_json

        if existing_sid:
            args.extend(["-s", existing_sid])
        if model and model.strip():
            args.extend(["-m", model.strip()])
        for att in (attachments or []):
            if att and os.path.isfile(att):
                args.extend(["-f", att])
        args.extend(["--", prompt_to_send])

        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=work_dir,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self._active_procs[thread_id] = proc

        tools_used: List[str] = []
        final_parts: List[str] = []
        error_msg: Optional[str] = None

        try:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue

                sid = ev.get("sessionID")
                if sid:
                    self.set_session_id(thread_id, "opencode", str(sid))

                ev_type = ev.get("type", "")
                part = ev.get("part") or {}

                if ev_type == "reasoning":
                    r_txt = str(part.get("text") or "")
                    if r_txt and on_thinking:
                        on_thinking(r_txt)
                elif ev_type == "text":
                    raw_t = str(part.get("text") or "")
                    think_blocks = re.findall(r"<think>(.*?)</think>", raw_t, flags=re.S)
                    for tb in think_blocks:
                        if tb.strip() and on_thinking:
                            on_thinking(tb.strip())
                    cleaned = re.sub(r"<think>.*?</think>", "", raw_t, flags=re.S)
                    if "</think>" in cleaned:
                        cleaned = cleaned.split("</think>")[-1]
                    cleaned = cleaned.strip()
                    if cleaned:
                        sep = "\n\n" if final_parts else ""
                        final_parts.append(cleaned)
                        if on_token:
                            on_token(sep + cleaned)
                elif ev_type == "tool_use":
                    tname = str(part.get("tool") or "")
                    if tname and tname not in ("invalid", "execute"):
                        state_obj = part.get("state") or {}
                        t_input = (
                            state_obj.get("input")
                            if isinstance(state_obj.get("input"), dict)
                            else {}
                        )
                        t_output = str(state_obj.get("output") or "")
                        tools_used.append(tname)
                        if on_tool_start:
                            on_tool_start(tname, t_input)
                        if on_tool_end:
                            on_tool_end(tname, t_output[:1500] if t_output else "OK")
                elif ev_type == "error":
                    err_obj = ev.get("error") or {}
                    data_obj = err_obj.get("data") if isinstance(err_obj, dict) else {}
                    error_msg = (
                        (data_obj.get("message") if isinstance(data_obj, dict) else None)
                        or (err_obj.get("message") if isinstance(err_obj, dict) else None)
                        or str(err_obj)
                    )

            stderr_bytes = await proc.stderr.read() if proc.stderr else b""
            await proc.wait()

            if error_msg:
                raise RuntimeError(f"OpenCode: {error_msg}")
            if proc.returncode not in (0, None) and not final_parts:
                err_txt = stderr_bytes.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"OpenCode terminó con código {proc.returncode}: {err_txt[:400]}")

            return "\n\n".join(final_parts).strip(), tools_used
        finally:
            self._active_procs.pop(thread_id, None)
            if proc.returncode is None:
                _terminate_proc_sync(proc)

    async def _run_antigravity(
        self,
        thread_id: str,
        user_message: str,
        system_prompt: str,
        mcp_servers: Dict[str, Any],
        model: Optional[str],
        cwd: Optional[str],
        attachments: Optional[List[str]],
        on_token: Optional[Callable[[str], None]],
        on_thinking: Optional[Callable[[str], None]],
        on_tool_start: Optional[Callable[[str, Dict[str, Any]], None]],
        on_tool_end: Optional[Callable[[str, str], None]],
    ) -> Tuple[str, List[str]]:
        work_dir = cwd if (cwd and os.path.isdir(cwd)) else os.getcwd()
        model_norm = (model or "").strip()

        sess = await self._ensure_agy_session(
            thread_id=thread_id,
            mcp_servers=mcp_servers,
            model=model_norm,
            cwd=work_dir,
        )

        async with sess.lock:
            if not sess.is_alive:
                self._agy_sessions.pop(thread_id, None)
                sess = await self._ensure_agy_session(
                    thread_id=thread_id,
                    mcp_servers=mcp_servers,
                    model=model_norm,
                    cwd=work_dir,
                )

            prompt = user_message
            if attachments:
                att_lines = "\n".join(f"- {a}" for a in attachments if a)
                if att_lines:
                    prompt = f"{prompt}\n\nArchivos adjuntos:\n{att_lines}"

            if not sess.system_prompt_sent and system_prompt.strip():
                compact_sys = _trim_system_prompt(system_prompt, max_chars=16000)
                prompt = f"{compact_sys}\n\n---\n\nMensaje del usuario:\n{prompt}"

            payload = (
                json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False)
                + "\n"
            )

            assert sess.proc.stdin is not None
            assert sess.proc.stdout is not None

            try:
                sess.proc.stdin.write(payload.encode("utf-8"))
                await sess.proc.stdin.drain()
            except Exception as write_err:
                self._agy_sessions.pop(thread_id, None)
                await sess.close()
                raise RuntimeError(
                    f"Antigravity CLI sesión cerrada inesperadamente: {write_err}"
                ) from write_err

            sess.system_prompt_sent = True
            sess.last_used = time.monotonic()

            tools_used: List[str] = []
            shown_tools: set = set()
            final_chunks: List[str] = []
            got_result = False
            result_error: Optional[str] = None

            try:
                while True:
                    raw = await sess.proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    ev_name = ev.get("event", "")
                    if ev_name == "init":
                        cid = ev.get("conversation_id") or (ev.get("init") or {}).get(
                            "conversation_id"
                        )
                        if cid:
                            sess.conversation_id = str(cid)
                            self.set_session_id(thread_id, "antigravity", str(cid))
                    elif ev_name == "step_update":
                        su = ev.get("step_update") or {}
                        idx = int(su.get("step_index") or 0)
                        stype = str(su.get("step_type") or "")
                        state = str(su.get("state") or "")

                        if stype == "agent_response":
                            delta = str(su.get("text_delta") or "")
                            if delta:
                                final_chunks.append(delta)
                                if on_token:
                                    on_token(delta)
                            think_delta = str(su.get("thinking_delta") or "")
                            if think_delta and on_thinking:
                                on_thinking(think_delta)
                        elif stype not in ("user_input", ""):
                            tinfo = su.get("tool_info") or {}
                            tname = str(su.get("tool_name") or tinfo.get("name") or "")
                            params = (
                                tinfo.get("parameters")
                                if isinstance(tinfo.get("parameters"), dict)
                                else {}
                            )
                            if (
                                tname == "call_mcp_tool"
                                and params.get("ServerName")
                                and params.get("ToolName")
                            ):
                                tname = f"{params['ServerName']}__{params['ToolName']}"
                                params = (
                                    params.get("Arguments")
                                    if isinstance(params.get("Arguments"), dict)
                                    else params
                                )
                            if tname and idx not in shown_tools:
                                shown_tools.add(idx)
                                tools_used.append(tname)
                                if on_tool_start:
                                    on_tool_start(tname, params)
                            if tname and state in ("DONE", "ERROR") and on_tool_end:
                                res_txt = str(
                                    tinfo.get("output")
                                    or (tinfo.get("error") or {}).get("message")
                                    or state
                                )
                                on_tool_end(tname, res_txt[:1500])
                    elif ev_name == "result":
                        got_result = True
                        res = ev.get("result") or {}
                        cid = res.get("conversation_id")
                        if cid:
                            sess.conversation_id = str(cid)
                            self.set_session_id(thread_id, "antigravity", str(cid))
                        if str(res.get("status") or "").upper() == "ERROR":
                            result_error = str(
                                res.get("error") or "Error desconocido en Antigravity CLI"
                            )
                        elif not final_chunks:
                            fallback_resp = str(res.get("response") or "").strip()
                            if fallback_resp:
                                final_chunks.append(fallback_resp)
                                if on_token:
                                    on_token(fallback_resp)
                        break

                _sync_agy_oauth_token(sess.agy_home)
                sess.last_used = time.monotonic()

                if not got_result:
                    self._agy_sessions.pop(thread_id, None)
                    await sess.close()
                    if not final_chunks:
                        err_txt = " | ".join(list(sess.stderr_lines)[-8:]).strip()
                        raise RuntimeError(
                            f"Antigravity CLI terminó con código {sess.proc.returncode}: {err_txt[:400]}"
                        )

                if result_error:
                    raise RuntimeError(f"Antigravity CLI: {result_error}")

                return "".join(final_chunks).strip(), tools_used
            except asyncio.CancelledError:
                self._agy_sessions.pop(thread_id, None)
                await sess.close()
                raise


# ─────────────────────────────────────────────────────────────────────────────
# Event loop dedicado en hilo daemon para procesos CLI persistentes
# ─────────────────────────────────────────────────────────────────────────────


class _CLIBackgroundLoop:
    """
    Mantiene un event loop asyncio estable en un hilo daemon para que las sesiones
    persistentes de `agy` y el daemon `opencode serve` permanezcan vivos entre turnos
    síncronos (`invoke`) sin quedar atados a loops efímeros de `asyncio.run()`.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

    def ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            t = threading.Thread(target=_run, name="kogniterm-cli-agent-loop", daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._loop = loop
            self._thread = t
            return loop

    def run_sync(self, coro: Any) -> Any:
        loop = self.ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result()

    async def run_async(self, coro: Any) -> Any:
        loop = self.ensure_loop()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            return await coro
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wrap_future(fut)


_DEFAULT_CLI_LOOP = _CLIBackgroundLoop()
_DEFAULT_CLI_RUNNER: Optional[CLIAgentRunner] = None


def get_cli_agent_runner() -> CLIAgentRunner:
    """Devuelve la instancia singleton de CLIAgentRunner para reutilizar sesiones calientes."""
    global _DEFAULT_CLI_RUNNER
    if _DEFAULT_CLI_RUNNER is None:
        _DEFAULT_CLI_RUNNER = CLIAgentRunner()
    return _DEFAULT_CLI_RUNNER


# ─────────────────────────────────────────────────────────────────────────────
# Adaptador KogniTerm (compatible con AgentInteractionManager y agent_catalog)
# ─────────────────────────────────────────────────────────────────────────────


class CLIAgentChatRunner:
    """
    Adaptador que expone `CLIAgentRunner` (`antigravity` u `opencode`) con el mismo
    contrato que `SuperAgentRunner` para integrarse en `AgentInteractionManager`,
    CLI, TUI y Server de KogniTerm.
    """

    def __init__(
        self,
        engine: str,
        llm_service: Any = None,
        terminal_ui: Any = None,
        interrupt_queue: Optional[queue.Queue] = None,
        command_approval_handler: Any = None,
        model: Optional[str] = None,
        runner: Optional[CLIAgentRunner] = None,
        thread_id: Optional[str] = None,
    ) -> None:
        if engine not in CLI_ENGINES:
            raise ValueError(f"Motor CLI no soportado: {engine!r}")
        self.engine = engine
        self.llm_service = llm_service
        self.terminal_ui = terminal_ui
        self.interrupt_queue = interrupt_queue or getattr(llm_service, "interrupt_queue", None)
        self.command_approval_handler = command_approval_handler
        self._explicit_model = (model or "").strip() or None
        self.runner = runner or get_cli_agent_runner()
        self._thread_id = thread_id

    def set_model(self, model: Optional[str]) -> None:
        """Actualiza el modelo del motor CLI (vacío o 'default' usa el default del CLI)."""
        cleaned = (model or "").strip()
        if cleaned.lower() in ("", "default"):
            self._explicit_model = None
        else:
            self._explicit_model = cleaned

    def _resolve_model(self) -> str:
        if self._explicit_model is not None:
            return self._explicit_model
        try:
            from kogniterm.terminal.config_manager import ConfigManager

            return ConfigManager().get_cli_model(self.engine)
        except Exception:
            return ""

    def _resolve_thread_id(self, state: AgentState) -> str:
        if self._thread_id:
            return self._thread_id
        for attr in ("session_id", "thread_id"):
            val = getattr(state, attr, None)
            if val:
                return str(val)
        hist_path = getattr(state, "history_file_path", None)
        if hist_path:
            h = hashlib.sha1(os.path.abspath(str(hist_path)).encode("utf-8")).hexdigest()[:12]
            return f"ws_{h}"
        cwd_h = hashlib.sha1(os.getcwd().encode("utf-8")).hexdigest()[:12]
        return f"cwd_{cwd_h}"

    def reset_session(self, thread_id: Optional[str] = None) -> None:
        """Reinicia la conversación CLI para el hilo dado (o el hilo por defecto)."""
        tid = thread_id or self._thread_id
        if tid:
            self.runner.close_thread(tid)
            self.runner.clear_session_id(tid, self.engine)

    def abort(self, thread_id: Optional[str] = None) -> None:
        self.runner.abort(thread_id or self._thread_id)

    def invoke(self, state: AgentState, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Punto de entrada síncrono para AgentInteractionManager (usa loop persistente)."""
        return _DEFAULT_CLI_LOOP.run_sync(self._run_async(state))

    async def ainvoke(
        self, state: AgentState, config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Punto de entrada asíncrono (despacha al mismo loop persistente)."""
        return await _DEFAULT_CLI_LOOP.run_async(self._run_async(state))

    def _build_system_prompt(self, user_query: str) -> str:
        system_prompt = ""
        if self.llm_service is not None:
            try:
                from kogniterm.core.agents.bash_agent import get_system_message

                sys_msg = get_system_message(self.llm_service)
                system_prompt = sys_msg.content if hasattr(sys_msg, "content") else str(sys_msg)
            except Exception as exc:
                logger.debug("No se pudo generar system_message para CLI engine: %s", exc)
        if not system_prompt:
            system_prompt = (
                "Eres KogniTerm, un asistente evolutivo de terminal. "
                f"Directorio de trabajo actual: {os.getcwd()}"
            )

        # Inyectar skills procedimentales relevantes por similitud semántica si están disponibles
        try:
            sm = getattr(self.llm_service, "skill_manager", None) if self.llm_service else None
            if sm is not None and user_query.strip():
                from kogniterm.core.context.semantic_skill_router import SemanticSkillRouter

                skill_block = SemanticSkillRouter(sm).build_prompt_block(user_query)
                if skill_block:
                    system_prompt = system_prompt + skill_block
        except Exception:
            pass

        return system_prompt

    def _extract_latest_user_message(self, state: AgentState) -> str:
        if state.messages and isinstance(state.messages[-1], HumanMessage):
            raw_content = state.messages[-1].content
            if isinstance(raw_content, str):
                try:
                    from kogniterm.core.utils.prompt_processor import process_prompt_references

                    sm = (
                        getattr(self.llm_service, "skill_manager", None)
                        if self.llm_service
                        else None
                    )
                    processed = process_prompt_references(raw_content, os.getcwd(), sm)
                    state.messages[-1] = HumanMessage(content=processed)
                    return processed
                except Exception:
                    return raw_content
            return str(raw_content)

        for msg in reversed(state.messages):
            if isinstance(msg, HumanMessage):
                return msg.content if isinstance(msg.content, str) else str(msg.content)
        return ""

    async def _run_async(self, state: AgentState) -> Dict[str, Any]:
        state.stop_requested = False
        if self.llm_service is not None and hasattr(self.llm_service, "stop_generation_flag"):
            self.llm_service.stop_generation_flag = False

        def _check_stop() -> bool:
            if self.interrupt_queue is not None and hasattr(self.interrupt_queue, "empty"):
                try:
                    if not self.interrupt_queue.empty():
                        return True
                except Exception:
                    pass
            if self.llm_service is not None:
                if getattr(self.llm_service, "stop_generation_flag", None) is True:
                    return True
            if getattr(state, "stop_requested", False) is True:
                return True
            return False

        user_message = self._extract_latest_user_message(state)
        if not user_message.strip():
            return {
                "messages": state.messages,
                "command_to_confirm": None,
                "tool_call_id_to_confirm": None,
            }

        thread_id = self._resolve_thread_id(state)
        self._thread_id = thread_id
        model = self._resolve_model()
        system_prompt = self._build_system_prompt(user_message)

        try:
            from kogniterm.terminal.config_manager import ConfigManager

            mcp_servers = ConfigManager().get_mcp_servers()
        except Exception:
            mcp_servers = {}

        engine_label = "Antigravity CLI" if self.engine == "antigravity" else "OpenCode CLI"
        if self.terminal_ui and hasattr(self.terminal_ui, "print_status"):
            try:
                model_tag = f" ({model})" if model else ""
                self.terminal_ui.print_status(
                    f"🚀 {engine_label}{model_tag} procesando...",
                    spinner_style="dots",
                )
            except Exception:
                pass

        thinking_chunks: List[str] = []
        text_streamed = False

        def _on_thinking(delta: str) -> None:
            if not delta:
                return
            thinking_chunks.append(delta)
            if self.terminal_ui and hasattr(self.terminal_ui, "update_live"):
                try:
                    from rich.markdown import Markdown
                    from rich.panel import Panel
                    from kogniterm.ui.themes import ColorPalette

                    panel = Panel(
                        Markdown("".join(thinking_chunks)),
                        title=f"[{ColorPalette.TEXT_DIM}]💭 Pensando ({engine_label})...[/{ColorPalette.TEXT_DIM}]",
                        border_style=ColorPalette.TEXT_DIM,
                        style=ColorPalette.TEXT_DIM,
                        padding=(0, 2),
                        expand=True,
                    )
                    self.terminal_ui.update_live(panel)
                except Exception:
                    pass

        def _on_token(delta: str) -> None:
            nonlocal text_streamed
            if not delta:
                return
            if thinking_chunks and not text_streamed:
                if self.terminal_ui and hasattr(self.terminal_ui, "stop_live"):
                    try:
                        self.terminal_ui.stop_live()
                    except Exception:
                        pass
            text_streamed = True
            if self.terminal_ui and hasattr(self.terminal_ui, "print_stream"):
                try:
                    self.terminal_ui.print_stream(delta)
                except Exception:
                    pass

        def _on_tool_start(tool_name: str, params: Dict[str, Any]) -> None:
            if self.terminal_ui and hasattr(self.terminal_ui, "print_status"):
                try:
                    self.terminal_ui.print_status(
                        f"🔧 [{engine_label}] Ejecutando `{tool_name}`...",
                        spinner_style="dots",
                    )
                except Exception:
                    pass

        def _on_tool_end(tool_name: str, output: str) -> None:
            if self.terminal_ui and hasattr(self.terminal_ui, "print_message"):
                try:
                    preview = (output or "").strip()
                    if len(preview) > 220:
                        preview = preview[:220] + "…"
                    if preview and preview != "OK":
                        self.terminal_ui.print_message(
                            f"✔ `{tool_name}`: {preview}", style="dim"
                        )
                except Exception:
                    pass

        turn_task = asyncio.create_task(
            self.runner.run_turn(
                engine=self.engine,
                thread_id=thread_id,
                user_message=user_message,
                system_prompt=system_prompt,
                mcp_servers=mcp_servers,
                model=model or None,
                cwd=os.getcwd(),
                on_token=_on_token,
                on_thinking=_on_thinking,
                on_tool_start=_on_tool_start,
                on_tool_end=_on_tool_end,
            )
        )

        cancelled_by_user = False

        async def _watch_interrupt() -> None:
            nonlocal cancelled_by_user
            while not turn_task.done():
                if _check_stop():
                    cancelled_by_user = True
                    self.runner.abort(thread_id)
                    turn_task.cancel()
                    return
                await asyncio.sleep(0.1)

        watcher_task = asyncio.create_task(_watch_interrupt())

        try:
            final_text, _tools_used = await turn_task
        except asyncio.CancelledError:
            if cancelled_by_user:
                while self.interrupt_queue is not None and hasattr(self.interrupt_queue, "empty"):
                    try:
                        if self.interrupt_queue.empty():
                            break
                        self.interrupt_queue.get_nowait()
                    except Exception:
                        break
                if self.llm_service is not None and hasattr(
                    self.llm_service, "stop_generation_flag"
                ):
                    self.llm_service.stop_generation_flag = False
                state.stop_requested = True
                if self.terminal_ui and hasattr(self.terminal_ui, "stop_live"):
                    try:
                        self.terminal_ui.stop_live()
                    except Exception:
                        pass
                if self.terminal_ui and hasattr(self.terminal_ui, "print_message"):
                    try:
                        self.terminal_ui.print_message(
                            "\n⚠️ Generación cancelada por el usuario.", style="yellow"
                        )
                    except Exception:
                        pass
                return {
                    "messages": state.messages,
                    "command_to_confirm": None,
                    "tool_call_id_to_confirm": None,
                }
            raise
        except Exception as exc:
            err_msg = f"❌ Error en {engine_label}: {exc}"
            logger.error(err_msg)
            if self.terminal_ui and hasattr(self.terminal_ui, "stop_live"):
                try:
                    self.terminal_ui.stop_live()
                except Exception:
                    pass
            if self.terminal_ui and hasattr(self.terminal_ui, "print_message"):
                try:
                    self.terminal_ui.print_message(err_msg, style="red")
                except Exception:
                    pass
            state.messages.append(AIMessage(content=err_msg))
            return {
                "messages": state.messages,
                "command_to_confirm": None,
                "tool_call_id_to_confirm": None,
            }
        finally:
            if not watcher_task.done():
                watcher_task.cancel()
                try:
                    await watcher_task
                except (asyncio.CancelledError, Exception):
                    pass
            if self.terminal_ui and hasattr(self.terminal_ui, "stop_live"):
                try:
                    self.terminal_ui.stop_live()
                except Exception:
                    pass

        if final_text:
            state.messages.append(AIMessage(content=final_text))
        else:
            state.messages.append(AIMessage(content=""))

        return {
            "messages": state.messages,
            "command_to_confirm": None,
            "tool_call_id_to_confirm": None,
        }


def create_antigravity_agent(
    llm_service: Any = None,
    terminal_ui: Any = None,
    interrupt_queue: Optional[queue.Queue] = None,
    command_approval_handler: Any = None,
    model: Optional[str] = None,
) -> CLIAgentChatRunner:
    """Crea un runner conversacional respaldado por Antigravity CLI (`agy`)."""
    return CLIAgentChatRunner(
        engine="antigravity",
        llm_service=llm_service,
        terminal_ui=terminal_ui,
        interrupt_queue=interrupt_queue,
        command_approval_handler=command_approval_handler,
        model=model,
    )


def create_opencode_agent(
    llm_service: Any = None,
    terminal_ui: Any = None,
    interrupt_queue: Optional[queue.Queue] = None,
    command_approval_handler: Any = None,
    model: Optional[str] = None,
) -> CLIAgentChatRunner:
    """Crea un runner conversacional respaldado por OpenCode CLI (`opencode`)."""
    return CLIAgentChatRunner(
        engine="opencode",
        llm_service=llm_service,
        terminal_ui=terminal_ui,
        interrupt_queue=interrupt_queue,
        command_approval_handler=command_approval_handler,
        model=model,
    )
