import json
import os
from pathlib import Path
from typing import Any, Dict, Optional


class ConfigManager:
    """Gestor de configuración para KogniTerm.
    - Soporta settings globales (~/.kogniterm/config.json) y por workspace (.kogniterm/config.json).
    - Permite guardar y recuperar credenciales/API keys por provider (multi-workspace, multi-provider).
    - Las settings del proyecto sobrescriben las globales.
    """

    GLOBAL_CONFIG_DIR = Path.home() / ".kogniterm"
    GLOBAL_CONFIG_FILE = GLOBAL_CONFIG_DIR / "config.json"
    PROJECT_CONFIG_DIR = Path(".kogniterm")
    PROJECT_CONFIG_FILE = PROJECT_CONFIG_DIR / "config.json"

    def __init__(self):
        self._ensure_global_dir_exists()

    def _ensure_global_dir_exists(self):
        """Ensures the global configuration directory exists with 0700 permissions."""
        if not self.GLOBAL_CONFIG_DIR.exists():
            self.GLOBAL_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.GLOBAL_CONFIG_DIR, 0o700)
        except Exception:
            pass

    def _ensure_project_dir_exists(self):
        """Ensures the project configuration directory exists."""
        if not self.PROJECT_CONFIG_DIR.exists():
            self.PROJECT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    def _load_json(self, path: Path) -> Dict[str, Any]:
        """Loads a JSON file, returning an empty dict if it doesn't exist or is invalid."""
        if not path.exists():
            return {}
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return {}

    def _save_json(self, path: Path, data: Dict[str, Any]):
        """Saves a dictionary to a JSON file with 0600 permissions."""
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass

    def load_global_config(self) -> Dict[str, Any]:
        """Loads the global configuration."""
        return self._load_json(self.GLOBAL_CONFIG_FILE)

    def load_project_config(self) -> Dict[str, Any]:
        """Loads the project-specific configuration."""
        return self._load_json(self.PROJECT_CONFIG_FILE)

    def get_config(self, key: Optional[str] = None) -> Any:
        """
        Retrieves a configuration value.
        If key is None, returns the merged configuration (project overrides global).
        """
        global_config = self.load_global_config()
        project_config = self.load_project_config()

        # Merge configs: project overrides global
        merged_config = {**global_config, **project_config}

        if key is None:
            return merged_config

        return merged_config.get(key)

    def set_global_config(self, key: str, value: Any):
        """Sets a value in the global configuration."""
        config = self.load_global_config()
        config[key] = value
        self._save_json(self.GLOBAL_CONFIG_FILE, config)

    def set_project_config(self, key: str, value: Any):
        """Sets a value in the project-specific configuration."""
        self._ensure_project_dir_exists()
        config = self.load_project_config()
        config[key] = value
        self._save_json(self.PROJECT_CONFIG_FILE, config)

    def get_all_config(self) -> Dict[str, Any]:
        """Returns the complete merged configuration."""
        return self.get_config()

    def get_api_key(self, provider: str) -> Optional[str]:
        """
        Obtiene la API key para un provider (ej: 'google', 'openai', 'anthropic', etc.)
        Busca primero en config del proyecto, luego en global. Si no existe, retorna None.
        """
        key_name = f"api_key_{provider.lower()}"
        # Merge config: project > global
        merged = self.get_config()
        return merged.get(key_name)

    def set_api_key(self, provider: str, key: str, scope: str = "project"):
        """
        Guarda la API key para un provider en el config.json (por defecto en el workspace).
        scope: 'project' o 'global'.
        """
        key_name = f"api_key_{provider.lower()}"
        if scope == "global":
            self.set_global_config(key_name, key)
        else:
            self.set_project_config(key_name, key)

    def get_mcp_servers(self, include_external: bool = True) -> Dict[str, Any]:
        """Obtiene la configuración de servidores MCP combinando fuentes externas (Claude Code, etc.), global y proyecto."""
        external_servers: Dict[str, Any] = {}
        if include_external:
            try:
                from kogniterm.core.mcp.external_sync import discover_external_mcp_servers
                external_servers = discover_external_mcp_servers(os.getcwd())
            except Exception as e:
                import logging
                logging.getLogger(__name__).debug("Error descubriendo servidores MCP externos: %s", e)

        global_servers = self.load_global_config().get("mcpServers", {}) or {}
        project_servers = self.load_project_config().get("mcpServers", {}) or {}

        # Precedencia: external < global < project
        merged = {**external_servers, **global_servers, **project_servers}

        # Filtrar servidores eliminados explícitamente en KogniTerm
        active_servers = {}
        for s_name, s_conf in merged.items():
            if isinstance(s_conf, dict) and s_conf.get("deleted"):
                continue
            active_servers[s_name] = s_conf

        return active_servers

    def set_mcp_server(self, name: str, server_config: Dict[str, Any], scope: str = "project"):
        """Guarda o actualiza la configuración de un servidor MCP."""
        key = "mcpServers"
        current_config = self.load_global_config() if scope == "global" else self.load_project_config()
        mcp_servers = dict(current_config.get(key, {}))
        
        # Si tenía marca de eliminado, removerla
        conf_to_save = dict(server_config)
        conf_to_save.pop("deleted", None)
        
        mcp_servers[name] = conf_to_save
        if scope == "global":
            self.set_global_config(key, mcp_servers)
        else:
            self.set_project_config(key, mcp_servers)

    def delete_mcp_server(self, name: str, scope: str = "all") -> bool:
        """Elimina un servidor MCP de la configuración.

        scope: 'project' | 'global' | 'all' (por defecto 'all' para que el
        servidor desaparezca de la lista combinada sin importar dónde esté
        guardado). Retorna True si se eliminó/ocultó algo, False si no existía.
        """
        key = "mcpServers"
        scopes = ["global", "project"] if scope == "all" else [scope]

        # ¿Viene de una fuente externa (Claude Code/Desktop, .mcp.json, Cursor)?
        is_external = False
        try:
            from kogniterm.core.mcp.external_sync import discover_external_mcp_servers
            external = discover_external_mcp_servers(os.getcwd())
            is_external = name in external
        except Exception:
            is_external = False

        found = is_external  # ocultar un externo ya cuenta como "encontrado"
        for sc in scopes:
            current_config = self.load_global_config() if sc == "global" else self.load_project_config()
            mcp_servers = dict(current_config.get(key, {}) or {})

            if name in mcp_servers:
                # Si ya es solo una marca de borrado, no hay nada más que quitar
                if isinstance(mcp_servers[name], dict) and mcp_servers[name].get("deleted"):
                    found = True
                else:
                    del mcp_servers[name]
                    found = True

            # Si el servidor es externo, marcamos deleted: True en project
            # (tiene la precedencia más alta en el merge) para que no reaparezca.
            # Con scope="all" la marca va a project; con scope explícito se
            # respeta ese scope para no sorprender a la TUI.
            if is_external:
                if scope == "all" and sc == "project":
                    mcp_servers[name] = {"deleted": True}
                elif scope != "all":
                    mcp_servers[name] = {"deleted": True}

            if sc == "global":
                self.set_global_config(key, mcp_servers)
            else:
                self.set_project_config(key, mcp_servers)

        return found

    # ── Motor de IA (builtin / antigravity / opencode) ────────────────────────

    VALID_AGENT_ENGINES = ("builtin", "antigravity", "opencode")

    def get_agent_engine(self) -> str:
        """Devuelve el motor de agente activo ('builtin', 'antigravity' u 'opencode')."""
        env_eng = os.environ.get("KOGNITERM_AGENT_ENGINE", "").strip().lower()
        if env_eng in self.VALID_AGENT_ENGINES:
            return env_eng
        val = str(self.get_config("agent_engine") or "builtin").strip().lower()
        if val in self.VALID_AGENT_ENGINES:
            return val
        return "builtin"

    def set_agent_engine(self, engine: str, scope: str = "global") -> str:
        """Persiste el motor de agente activo ('builtin', 'antigravity' u 'opencode')."""
        eng = (engine or "builtin").strip().lower()
        if eng in ("super_agent", "super", "litellm", "default", "nativo", "native"):
            eng = "builtin"
        elif eng in ("agy", "antigravity_cli"):
            eng = "antigravity"
        elif eng in ("oc", "opencode_cli"):
            eng = "opencode"
        if eng not in self.VALID_AGENT_ENGINES:
            raise ValueError(
                f"Motor de agente inválido: {engine!r}. "
                f"Opciones válidas: {', '.join(self.VALID_AGENT_ENGINES)}"
            )
        if scope == "project":
            self.set_project_config("agent_engine", eng)
        else:
            self.set_global_config("agent_engine", eng)
        return eng

    def get_cli_model(self, engine: str) -> str:
        """Devuelve el modelo configurado para un motor CLI ('antigravity' u 'opencode'), o '' para default."""
        eng = (engine or "").strip().lower()
        merged = self.get_config()
        cli_models = merged.get("cli_models")
        if isinstance(cli_models, dict):
            return str(cli_models.get(eng) or "").strip()
        return ""

    def set_cli_model(self, engine: str, model: str, scope: str = "global") -> str:
        """Guarda el modelo para un motor CLI ('antigravity' u 'opencode'). Vacío o 'default' usa el predeterminado."""
        eng = (engine or "").strip().lower()
        if eng not in ("antigravity", "opencode"):
            raise ValueError(f"Motor CLI inválido: {engine!r}")
        cleaned = (model or "").strip()
        if cleaned.lower() == "default":
            cleaned = ""
        current_cfg = self.load_project_config() if scope == "project" else self.load_global_config()
        cli_models = dict(current_cfg.get("cli_models") or {})
        cli_models[eng] = cleaned
        if scope == "project":
            self.set_project_config("cli_models", cli_models)
        else:
            self.set_global_config("cli_models", cli_models)
        return cleaned
