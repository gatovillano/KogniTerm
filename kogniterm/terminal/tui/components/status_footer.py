from textual.app import ComposeResult
from textual.widgets import Static, TextArea
from textual.containers import Horizontal, Vertical
from textual.message import Message
import os
import subprocess
import asyncio
import threading
import fnmatch
from textual import events
from typing import List, Optional

from kogniterm.terminal.message_history import get_message_history

class StatusFooter(Static):
    """
    Muestra información del entorno de trabajo, repo, y modelo en la parte inferior.
    """
    def __init__(self, model_name: str, engine_name: Optional[str] = None, cli_model: Optional[str] = None, **kwargs):
        super().__init__(**kwargs)
        self.model_name = model_name
        self._auto_approve_active = False  # Estado de auto-aceptación
        if engine_name is None:
            try:
                from kogniterm.terminal.config_manager import ConfigManager
                cm = ConfigManager()
                engine_name = cm.get_agent_engine()
                if cli_model is None and engine_name in ("antigravity", "opencode"):
                    cli_model = cm.get_cli_model(engine_name)
            except Exception:
                engine_name = "builtin"
        self.engine_name = (engine_name or "builtin").strip().lower()
        self.cli_model = (cli_model or "").strip()
        
    def _get_current_dir(self):
        return os.path.basename(os.getcwd())

    def _get_git_branch(self):
        # Obtener el branch actual de git, o indicar si no hay repo
        try:
            result = subprocess.run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'], capture_output=True, text=True, check=True)
            return result.stdout.strip()
        except Exception:
            return None
            
    def _build_left_text(self) -> str:
        from kogniterm.terminal.themes import ColorPalette

        current_dir = self._get_current_dir()
        branch = self._get_git_branch()
        if branch:
            return (
                f"[{ColorPalette.PRIMARY}]⎇ {branch}[/{ColorPalette.PRIMARY}]"
                f"  [{ColorPalette.TEXT_MUTED}]◫ {current_dir}[/{ColorPalette.TEXT_MUTED}]"
            )
        return f"[{ColorPalette.TEXT_MUTED}]◫ {current_dir}[/{ColorPalette.TEXT_MUTED}]"

    def _build_middle_text(self) -> str:
        from kogniterm.terminal.themes import ColorPalette

        dim = ColorPalette.TEXT_DIM
        return f"[{dim}]^E motor · ^K tareas · ^N nueva · Esc parar[/{dim}]"

    def _build_right_text(self) -> str:
        from kogniterm.terminal.themes import ColorPalette

        try:
            server_active = bool(getattr(self.app, "_server_mode", False))
        except Exception:
            server_active = False
        mode_label = (
            f"[{ColorPalette.SUCCESS}]● Server[/]"
            if server_active
            else f"[{ColorPalette.WARNING}]● Local[/]"
        )
        if self.engine_name == "antigravity":
            cli_m = self.cli_model or "default"
            model_pill = f"[{ColorPalette.PRIMARY} bold]🚀 agy[/][{ColorPalette.TEXT_DIM}]·[/][{ColorPalette.TEXT_PRIMARY}]{cli_m}[/]"
        elif self.engine_name == "opencode":
            cli_m = (self.cli_model or "default").split("/")[-1]
            model_pill = f"[{ColorPalette.PRIMARY} bold]🧘 opencode[/][{ColorPalette.TEXT_DIM}]·[/][{ColorPalette.TEXT_PRIMARY}]{cli_m}[/]"
        else:
            display_model = (self.model_name or "").split("/")[-1]
            model_pill = f"[{ColorPalette.TEXT_PRIMARY}]◆ {display_model}[/]"
        if self._auto_approve_active:
            indicator = f" [{ColorPalette.SUCCESS} bold]⚡ Auto ON[/]"
        else:
            indicator = f" [{ColorPalette.TEXT_DIM}]⇥ Shift+Tab[/]"
        return f"{mode_label}  {model_pill}  {indicator}"

    def compose(self) -> ComposeResult:
        yield Static(self._build_left_text(), id="footer_left", markup=True)
        yield Static(self._build_middle_text(), id="footer_middle", markup=True)
        yield Static(self._build_right_text(), id="footer_right", markup=True)

    def refresh_theme(self):
        """Re-renderiza las tres secciones del footer con la paleta del tema activo."""
        try:
            self.query_one("#footer_left", Static).update(self._build_left_text())
            self.query_one("#footer_middle", Static).update(self._build_middle_text())
            self.query_one("#footer_right", Static).update(self._build_right_text())
        except Exception:
            pass

    def update_model(self, new_model: str):
        """Actualiza el nombre del modelo mostrado en el footer."""
        self.model_name = new_model
        try:
            self.query_one("#footer_right", Static).update(self._build_right_text())
        except Exception:
            pass

    def update_engine(self, engine_name: str, cli_model: Optional[str] = None):
        """Actualiza el motor de IA (builtin/antigravity/opencode) mostrado en el footer."""
        self.engine_name = (engine_name or "builtin").strip().lower()
        if cli_model is not None:
            self.cli_model = cli_model.strip()
        try:
            self.query_one("#footer_right", Static).update(self._build_right_text())
        except Exception:
            pass

    def set_auto_approve(self, active: bool):
        """Actualiza el estado de auto-aceptación y refresca el footer."""
        self._auto_approve_active = active
        self._update_auto_approve_indicator()

    def _update_auto_approve_indicator(self):
        """Actualiza el indicador visual de auto-aceptación en el footer."""
        try:
            self.query_one("#footer_right", Static).update(self._build_right_text())
        except Exception:
            pass

class ChatInput(TextArea):
    """
    Entrada de texto del usuario multi-línea con historial persistente.
    """
    class Submitted(Message):
        """Mensaje emitido cuando se envía el contenido."""
        def __init__(self, value: str, input_widget: "ChatInput"):
            super().__init__()
            self.value = value
            self.input = input_widget

    def __init__(self, **kwargs):
        # Permitir id personalizado pero con default
        if "id" not in kwargs:
            kwargs["id"] = "chat_input"
        
        super().__init__(**kwargs)
        
        # Configuración básica de TextArea para que parezca un input
        self.show_line_numbers = False
        self.show_cursor_line = False
        self.cursor_line_style = "" 

        self.styles.background = "transparent"
        self.soft_wrap = True
        self.tab_behavior = "focus"
        # Desactivar explícitamente el scrollbar horizontal si aparece
        self.styles.overflow_x = "hidden"
        self.styles.overflow_y = "hidden"
        
        # Forzar altura inicial y permitir expansión
        is_splash = (kwargs.get("id") == "splash_chat_input" or getattr(self, "id", None) == "splash_chat_input")
        default_height = 1 if is_splash else 2
        self.styles.height = default_height
        self.styles.min_height = default_height
        self.styles.max_height = 50
        
        # Usar historial persistente compartido
        self._history_manager = get_message_history()
        self._history = self._history_manager.get_history()
        self._history_index = -1
        self._temp_input = ""
        
        # Inicializar suggester para autocompletado de archivos y contenedores
        try:
            from textual.app import App
            # Intentar obtener el workspace si la app lo tiene
            workspace = getattr(self.app, "workspace_directory", None)
            self.suggester = KogniTermSuggester(workspace)
        except Exception:
            self.suggester = KogniTermSuggester()

    def refresh_history(self):
        """Recarga el historial desde el almacenamiento persistente."""
        self._history = self._history_manager.get_history()
        self._history_index = -1

    def add_to_history(self, text: str):
        if text.strip() and (not self._history or self._history[0] != text):
            # Insertar al inicio local
            self._history.insert(0, text.strip())
            # Guardar en almacenamiento persistente
            self._history_manager.add_message(text.strip())
        self._history_index = -1
        self._temp_input = ""

    def on_key(self, event: events.Key):
        # Evitar que el editor procese teclas de navegación/selección si el popup está abierto
        if hasattr(self.app, "command_popup") and self.app.command_popup.display:
            if event.key in ("up", "down", "enter", "escape"):
                # Dejar que burbujee a TUIApp pero evitar comportamiento local (ej: nuevas líneas en TextArea)
                event.prevent_default()
                return

        # Shift+Tab: conmutar auto-aceptación (delegar al App antes de que
        # tab_behavior="focus" consuma la tecla para rotar el foco).
        if event.key == "shift+tab":
            try:
                self.app.action_toggle_auto_approve()
            except Exception:
                pass
            event.prevent_default()
            event.stop()
            return

        # Atajos de scroll directo con Ctrl
        if event.key == "ctrl+up":
            if hasattr(self.app, "chat_log"):
                self.app.chat_log.scroll_up(animate=False)
                event.prevent_default()
            return
        elif event.key == "ctrl+down":
            if hasattr(self.app, "chat_log"):
                self.app.chat_log.scroll_down(animate=False)
                event.prevent_default()
            return

        # Manejo de Enter para submit
        if event.key == "enter":
            text = self.text
            if text.strip():
                self.post_message(self.Submitted(text, self))
                event.stop()
                event.prevent_default()
            return

        # Teclas para forzar nueva línea (añadir salto de línea hacia abajo)
        if event.key in ("ctrl+j", "ctrl+enter", "alt+enter", "shift+enter"): 
            self.insert("\n")
            event.stop()
            event.prevent_default()
            return

        if event.key == "up":
            # Navegación de historial solo si estamos en la primera línea
            if self.cursor_location[0] == 0:
                if self._history:
                    if self._history_index >= len(self._history) - 1:
                        if hasattr(self.app, "chat_log"):
                            self.app.chat_log.scroll_up(animate=False)
                            event.prevent_default()
                        return
                    
                    if self._history_index == -1:
                        self._temp_input = self.text
                    
                    self._history_index += 1
                    self.text = self._history[self._history_index]
                    # Mover cursor al final del texto cargado
                    last_line = len(self.document.lines) - 1
                    last_col = len(self.document.lines[last_line])
                    self.cursor_location = (last_line, last_col)
                    event.prevent_default()
                    event.stop()
                else:
                    if hasattr(self.app, "chat_log"):
                        self.app.chat_log.scroll_up(animate=False)
                        event.prevent_default()
            
        elif event.key == "down":
            # Navegación de historial solo si estamos en la última línea
            last_line_idx = len(self.document.lines) - 1
            if self.cursor_location[0] == last_line_idx:
                if self._history_index > 0:
                    self._history_index -= 1
                    self.text = self._history[self._history_index]
                    last_line = len(self.document.lines) - 1
                    last_col = len(self.document.lines[last_line])
                    self.cursor_location = (last_line, last_col)
                    event.prevent_default()
                    event.stop()
                elif self._history_index == 0:
                    self._history_index = -1
                    self.text = self._temp_input
                    last_line = len(self.document.lines) - 1
                    last_col = len(self.document.lines[last_line])
                    self.cursor_location = (last_line, last_col)
                    event.prevent_default()
                    event.stop()
                else:
                    if hasattr(self.app, "chat_log"):
                        self.app.chat_log.scroll_down(animate=False)
                        event.prevent_default()

        elif event.key == "pageup":
            if hasattr(self.app, "chat_log"):
                self.app.chat_log.scroll_page_up(animate=False)
                event.prevent_default()

        elif event.key == "pagedown":
            if hasattr(self.app, "chat_log"):
                self.app.chat_log.scroll_page_down(animate=False)
                event.prevent_default()
        

    def on_mouse_scroll_up(self, event: events.MouseScrollUp):
        # Si el ratón está sobre el input pero ya no puede subir más, subir el chat log
        if self.cursor_location[0] == 0:
            if hasattr(self.app, "chat_log"):
                self.app.chat_log.scroll_up(animate=False)
                event.stop()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown):
        last_line_idx = len(self.document.lines) - 1
        if self.cursor_location[0] == last_line_idx:
            if hasattr(self.app, "chat_log"):
                self.app.chat_log.scroll_down(animate=False)
                event.stop()

    @property
    def value(self) -> str:
        """Compatibilidad con el código que espera .value"""
        return self.text

    @value.setter
    def value(self, val: str):
        if not val:
            if hasattr(self, "clear"):
                self.clear()
            else:
                self.text = ""
            self.cursor_location = (0, 0)
        else:
            self.text = val
            lines = self.document.lines
            last_line = max(0, len(lines) - 1)
            last_col = len(lines[last_line]) if lines else 0
            self.cursor_location = (last_line, last_col)
        self.call_after_refresh(self._adjust_height)

    @property
    def cursor_position(self) -> int:
        """Compatibilidad con Input.cursor_position (índice plano 0-based en el texto)."""
        row, col = self.cursor_location
        lines = self.document.lines
        pos = sum(len(lines[i]) + 1 for i in range(min(row, len(lines)))) + col
        return pos

    @cursor_position.setter
    def cursor_position(self, pos: int):
        """Mueve cursor_location a partir de un índice plano 0-based en el texto."""
        text = self.text
        pos = max(0, min(len(text), pos))
        lines = self.document.lines
        char_count = 0
        for row_idx, line in enumerate(lines):
            line_len = len(line)
            if char_count + line_len >= pos:
                col = pos - char_count
                self.cursor_location = (row_idx, col)
                return
            char_count += line_len + 1
        last_row = max(0, len(lines) - 1)
        self.cursor_location = (last_row, len(lines[last_row]) if lines else 0)

    def _get_visual_lines(self) -> int:
        """Calcula el número de líneas visuales (considerando soft-wrap y saltos explícitos)."""
        lines = 1
        try:
            wd = getattr(self, "wrapped_document", None)
            if wd is not None and hasattr(wd, "height"):
                lines = max(lines, wd.height)
        except Exception:
            pass
        try:
            doc = getattr(self, "document", None)
            if doc is not None and hasattr(doc, "line_count"):
                lines = max(lines, doc.line_count)
        except Exception:
            pass
        return lines

    def _adjust_height(self):
        """Ajusta dinámicamente la altura según el texto escrito para hacerlo expansible."""
        if getattr(self, "id", None) == "splash_chat_input":
            visual_lines = self._get_visual_lines()
            self.styles.height = max(1, min(5, visual_lines))
            return

        visual_lines = self._get_visual_lines()
        MAX_EXPAND_LINES = 50
        target_height = max(2, min(MAX_EXPAND_LINES, visual_lines))
        self.styles.height = target_height

        # Si excede el máximo de expansión, permitir scroll vertical para ver todo el texto
        if visual_lines > 50:
            self.styles.overflow_y = "auto"
        else:
            self.styles.overflow_y = "hidden"

        try:
            self.scroll_cursor_visible()
        except Exception:
            pass

    def on_text_area_changed(self, event: TextArea.Changed):
        """Ajustar altura automáticamente al escribir o borrar texto."""
        self.call_after_refresh(self._adjust_height)

    def on_resize(self, event: events.Resize):
        """Recalcular altura cuando la ventana cambie de tamaño (afecta soft-wrap)."""
        self.call_after_refresh(self._adjust_height)

    def clear(self):
        super().clear()
        self.cursor_location = (0, 0)
        self.call_after_refresh(self._adjust_height)


    def on_mount(self):
        # Actualizar workspace del suggester si no se conocía en __init__
        if hasattr(self, "suggester") and self.suggester.workspace_directory is None:
            try:
                workspace = getattr(self.app, "workspace_directory", None)
                if workspace:
                    self.suggester.workspace_directory = workspace
            except Exception:
                pass
        # Iniciar el suggester cuando se monte
        if hasattr(self, "suggester"):
            self.suggester.start()
            # Forzar actualización inmediata de archivos para que esté lista para el primer @
            self.suggester.update_files_now()

    def on_unmount(self):
        # Limpiar el suggester al desmontar
        if hasattr(self, "suggester"):
            self.suggester.stop()


class KogniTermSuggester:
    """
    Proporciona sugerencias para autocompletado de archivos (@) y contenedores (:).
    """
    def __init__(self, workspace_directory: str = None):
        self.workspace_directory = workspace_directory or os.getcwd()
        self.cached_files_list: List[str] = []
        self._cached_containers: List[dict] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def update_files_now(self):
        """Fuerza actualización inmediata de archivos (sin esperar al worker)."""
        self._update_files()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=1.0)

    def search_files(self, query: str, max_results: int = 20) -> List[tuple]:
        """Busca archivos cacheados usando el motor difuso de file_completer."""
        from kogniterm.terminal.file_completer import fuzzy_match_files
        with self._lock:
            files = list(self.cached_files_list)
        return fuzzy_match_files(query, files, self.workspace_directory, max_results=max_results)

    def _worker(self):
        """Hilo de segundo plano para actualizar caches periódicamente."""
        # Primera actualización inmediata, sin esperar
        self._update_files()
        self._update_containers()

        # Luego dormir entre actualizaciones completas
        while not self._stop_event.is_set():
            # Dormir 30 segundos antes de la próxima actualización completa
            # pero revisar el stop_event frecuentemente
            for _ in range(30):
                if self._stop_event.is_set():
                    break
                import time
                time.sleep(1)

    def _update_files(self):
        """Escanea el workspace en busca de archivos."""
        try:
            if not self.workspace_directory or not os.path.exists(self.workspace_directory):
                return

            from kogniterm.terminal.file_completer import is_ignored_path

            exclude_extensions = {'.pyc', '.tmp', '.log', '.swp', '.bak', '.old', '.pyfly'}
            
            items = []
            # Usar una lista temporal para evitar bloqueos largos del lock
            for root, dirs, files in os.walk(self.workspace_directory):
                # Filtrar directorios in-situ para no descender en ellos
                dirs[:] = [d for d in dirs if not is_ignored_path(d)]
                
                try:
                    rel_root = os.path.relpath(root, self.workspace_directory)
                except ValueError:
                    continue
                    
                for d in dirs:
                    rel_dir = os.path.join(rel_root, d) + '/' if rel_root else d + '/'
                    items.append(rel_dir)

                for f in files:
                    if f.startswith('.') or any(f.endswith(ext) for ext in exclude_extensions):
                        continue
                    
                    rel_path = os.path.join(rel_root, f) if rel_root else f
                    items.append(rel_path)
                    
                    if len(items) > 5000: # Aumentado el límite para mejor cobertura
                        break
                if len(items) > 5000: break
                
            # Precalcular tokens para búsqueda eficiente por palabras
            token_map = {}
            for item in items:
                lower_item = item.lower()
                tokens = set(lower_item.replace('\\', '/').split('/'))
                tokens.update(lower_item.split())
                for token in tokens:
                    if token:
                        token_map.setdefault(token, []).append(item)
            
            with self._lock:
                self.cached_files_list = items
                self._file_token_map = token_map
        except Exception as e:
            # Registrar error si es posible (aunque aquí suele ser silencioso)
            pass

    def _update_containers(self):
        """Obtiene lista de contenedores Docker activos."""
        try:
            # Solo intentar si docker está disponible
            result = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}}|{{.Status}}|{{.Image}}"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                containers = []
                for line in result.stdout.strip().split('\n'):
                    if not line: continue
                    parts = line.split('|')
                    if len(parts) >= 3:
                        containers.append({
                            'name': parts[0],
                            'status': parts[1],
                            'image': parts[2]
                        })
                with self._lock:
                    self._cached_containers = containers
        except Exception:
            pass
