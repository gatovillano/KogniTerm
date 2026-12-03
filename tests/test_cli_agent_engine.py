"""Tests para el motor de agentes CLI externos (Antigravity & OpenCode) en KogniTerm."""

import asyncio
import json
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from kogniterm.core.agent_state import AgentState
from kogniterm.core.agents.agent_catalog import (
    SUPPORTED_CHAT_AGENTS,
    create_agent_runner,
    describe_agents,
    normalize_agent_id,
)
from kogniterm.core.agents.cli_agent import (
    CLIAgentChatRunner,
    CLIAgentRunner,
    build_agy_mcp_config,
    build_opencode_mcp_config,
    detect_cli_engines,
)
from kogniterm.terminal.config_manager import ConfigManager


def test_mcp_config_translation_opencode_and_agy():
    servers = {
        "local-mcp": {
            "command": "python3",
            "args": ["-m", "my_mcp"],
            "env": {"FOO": "bar"},
        },
        "remote-mcp": {
            "transport": "sse",
            "url": "http://127.0.0.1:9000/sse",
            "headers": {"Authorization": "Bearer secret"},
        },
        "disabled-mcp": {
            "command": "echo",
            "disabled": True,
        },
        "deleted-mcp": {
            "command": "echo",
            "deleted": True,
        },
    }

    oc = build_opencode_mcp_config(servers, instructions_path="/tmp/sys.md")
    assert oc["instructions"] == ["/tmp/sys.md"]
    assert oc["autoupdate"] is False
    oc_srvs = oc["mcp"]["servers"]
    assert "disabled-mcp" not in oc_srvs
    assert "deleted-mcp" not in oc_srvs
    assert oc_srvs["local-mcp"]["type"] == "local"
    assert oc_srvs["local-mcp"]["command"] == ["python3", "-m", "my_mcp"]
    assert oc_srvs["local-mcp"]["codemode"] is False
    assert oc_srvs["local-mcp"]["environment"] == {"FOO": "bar"}
    assert oc_srvs["remote-mcp"]["type"] == "remote"
    assert oc_srvs["remote-mcp"]["url"] == "http://127.0.0.1:9000/sse"
    assert oc_srvs["remote-mcp"]["headers"]["Authorization"] == "Bearer secret"

    agy = build_agy_mcp_config(servers)
    agy_srvs = agy["mcpServers"]
    assert "disabled-mcp" not in agy_srvs
    assert "deleted-mcp" not in agy_srvs
    assert agy_srvs["local-mcp"]["command"] == "python3"
    assert agy_srvs["local-mcp"]["args"] == ["-m", "my_mcp"]
    assert agy_srvs["local-mcp"]["env"] == {"FOO": "bar"}
    assert agy_srvs["remote-mcp"]["url"] == "http://127.0.0.1:9000/sse"
    assert agy_srvs["remote-mcp"]["headers"]["Authorization"] == "Bearer secret"


def test_config_manager_engine_and_cli_model(tmp_path, monkeypatch):
    monkeypatch.delenv("KOGNITERM_AGENT_ENGINE", raising=False)
    monkeypatch.setattr(ConfigManager, "GLOBAL_CONFIG_DIR", tmp_path / "global")
    monkeypatch.setattr(ConfigManager, "GLOBAL_CONFIG_FILE", tmp_path / "global" / "config.json")
    monkeypatch.setattr(ConfigManager, "PROJECT_CONFIG_DIR", tmp_path / "project")
    monkeypatch.setattr(ConfigManager, "PROJECT_CONFIG_FILE", tmp_path / "project" / "config.json")

    cm = ConfigManager()
    assert cm.get_agent_engine() == "builtin"

    assert cm.set_agent_engine("agy") == "antigravity"
    assert cm.get_agent_engine() == "antigravity"

    assert cm.set_cli_model("antigravity", "gemini-3-flash") == "gemini-3-flash"
    assert cm.get_cli_model("antigravity") == "gemini-3-flash"

    assert cm.set_agent_engine("opencode", scope="project") == "opencode"
    assert cm.get_agent_engine() == "opencode"
    assert cm.set_cli_model("opencode", "opencode/big-pickle", scope="project") == "opencode/big-pickle"
    assert cm.get_cli_model("opencode") == "opencode/big-pickle"

    # Reset cli model to default
    assert cm.set_cli_model("opencode", "default", scope="project") == ""
    assert cm.get_cli_model("opencode") == ""

    with pytest.raises(ValueError):
        cm.set_agent_engine("motor_inexistente")


def test_agent_catalog_includes_cli_engines():
    assert "antigravity" in SUPPORTED_CHAT_AGENTS
    assert "opencode" in SUPPORTED_CHAT_AGENTS
    assert normalize_agent_id("agy") == "antigravity"
    assert normalize_agent_id("oc") == "opencode"
    assert normalize_agent_id("builtin") == "super_agent"

    ids = {a["id"] for a in describe_agents()}
    assert {"super_agent", "bash_agent", "code_agent", "researcher_agent", "antigravity", "opencode"} <= ids

    agy_runner = create_agent_runner("antigravity", llm_service=None)
    oc_runner = create_agent_runner("opencode", llm_service=None)
    assert isinstance(agy_runner, CLIAgentChatRunner)
    assert agy_runner.engine == "antigravity"
    assert isinstance(oc_runner, CLIAgentChatRunner)
    assert oc_runner.engine == "opencode"


def test_detect_cli_engines_structure():
    detected = detect_cli_engines()
    assert "antigravity" in detected
    assert "opencode" in detected
    for eng in ("antigravity", "opencode"):
        assert "installed" in detected[eng]
        assert "binary" in detected[eng]
        assert "name" in detected[eng]


def test_session_id_persistence_and_clear(tmp_path):
    runner = CLIAgentRunner(state_dir=tmp_path)
    assert runner.get_session_id("t1", "opencode") is None
    runner.set_session_id("t1", "opencode", "ses_123")
    runner.set_session_id("t1", "antigravity", "conv_456")
    assert runner.get_session_id("t1", "opencode") == "ses_123"
    assert runner.get_session_id("t1", "antigravity") == "conv_456"

    runner.clear_session_id("t1", "opencode")
    assert runner.get_session_id("t1", "opencode") is None
    assert runner.get_session_id("t1", "antigravity") == "conv_456"


def test_persistent_antigravity_session_and_chat_runner(tmp_path, monkeypatch):
    """Verifica sesión persistente `agy` stream-json y el adaptador CLIAgentChatRunner."""
    fake_agy = tmp_path / "fake_agy.py"
    pid_log = tmp_path / "agy_pids.log"
    fake_agy.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys

with open({str(pid_log)!r}, "a", encoding="utf-8") as f:
    f.write(f"{{os.getpid()}}\\n")

print(json.dumps({{"event": "init", "conversation_id": "conv_kogni_1"}}), flush=True)

turn = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    ev = json.loads(line)
    if ev.get("event") != "user":
        continue
    turn += 1
    content = (ev.get("message") or {{}}).get("content") or ""
    print(json.dumps({{
        "event": "step_update",
        "step_update": {{"step_index": turn, "step_type": "agent_response", "thinking_delta": "Analizando..."}},
    }}), flush=True)
    print(json.dumps({{
        "event": "step_update",
        "step_update": {{
            "step_index": turn + 10,
            "step_type": "tool_call",
            "tool_name": "read_file",
            "state": "DONE",
            "tool_info": {{"parameters": {{"path": "README.md"}}, "output": "ok"}},
        }},
    }}), flush=True)
    print(json.dumps({{
        "event": "step_update",
        "step_update": {{"step_index": turn + 20, "step_type": "agent_response", "text_delta": f"Turno {{turn}}: "}},
    }}), flush=True)
    print(json.dumps({{
        "event": "step_update",
        "step_update": {{"step_index": turn + 20, "step_type": "agent_response", "text_delta": content.splitlines()[-1]}},
    }}), flush=True)
    print(json.dumps({{
        "event": "result",
        "result": {{"status": "COMPLETED", "conversation_id": "conv_kogni_1"}},
    }}), flush=True)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setattr(
        "kogniterm.core.agents.cli_agent.find_cli_binary",
        lambda eng: str(fake_agy) if eng == "antigravity" else None,
    )

    runner = CLIAgentRunner(state_dir=tmp_path / "sessions")
    ui = MagicMock()
    streamed = []
    ui.print_stream.side_effect = lambda chunk: streamed.append(chunk)

    chat_runner = CLIAgentChatRunner(
        engine="antigravity",
        llm_service=None,
        terminal_ui=ui,
        runner=runner,
        thread_id="test_thread_agy",
    )

    state = AgentState(messages=[HumanMessage(content="Hola KogniTerm")])
    try:
        res1 = chat_runner.invoke(state)
        assert isinstance(res1["messages"][-1], AIMessage)
        assert "Turno 1: Hola KogniTerm" in res1["messages"][-1].content
        assert "".join(streamed) == "Turno 1: Hola KogniTerm"

        # Turno 2 debe reutilizar exactamente el mismo proceso agy (mismo PID)
        streamed.clear()
        state.messages.append(HumanMessage(content="Segundo mensaje"))
        res2 = chat_runner.invoke(state)
        assert "Turno 2: Segundo mensaje" in res2["messages"][-1].content

        pids = pid_log.read_text(encoding="utf-8").strip().splitlines()
        assert len(pids) == 1, f"Se esperaba reutilizar 1 proceso agy, hubo {pids}"
        assert runner.get_session_id("test_thread_agy", "antigravity") == "conv_kogni_1"
    finally:
        runner.shutdown()


def test_persistent_opencode_server_and_streaming(tmp_path, monkeypatch):
    """Verifica daemon persistente `opencode serve` + streaming inmediato."""
    fake_oc = tmp_path / "fake_opencode.py"
    serve_log = tmp_path / "serve_starts.log"
    fake_oc.write_text(
        f"""#!/usr/bin/env python3
import json, os, socket, sys

cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "serve":
    port = int(sys.argv[sys.argv.index("--port") + 1])
    with open({str(serve_log)!r}, "a", encoding="utf-8") as f:
        f.write(f"{{os.getpid()}}:{{port}}\\n")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(8)
    try:
        while True:
            conn, _ = s.accept()
            conn.close()
    except KeyboardInterrupt:
        pass
elif cmd == "run":
    assert "--server" in sys.argv
    assert os.environ.get("OPENCODE_SERVER_PASSWORD")
    prompt = sys.argv[-1]
    print(json.dumps({{"type": "reasoning", "sessionID": "ses_oc_1", "part": {{"text": "Pensando"}}}}), flush=True)
    print(json.dumps({{"type": "text", "sessionID": "ses_oc_1", "part": {{"text": "Eco: " + prompt.splitlines()[-1]}}}}), flush=True)
    print(json.dumps({{"type": "step_finish", "sessionID": "ses_oc_1", "part": {{"reason": "stop"}}}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_oc.chmod(fake_oc.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setattr(
        "kogniterm.core.agents.cli_agent.find_cli_binary",
        lambda eng: str(fake_oc) if eng == "opencode" else None,
    )

    runner = CLIAgentRunner(state_dir=tmp_path / "sessions")

    async def _run():
        try:
            tokens = []
            txt1, _ = await runner.run_turn(
                engine="opencode",
                thread_id="oc_t1",
                user_message="hola",
                system_prompt="Eres KogniTerm",
                mcp_servers={},
                cwd=str(tmp_path),
                on_token=tokens.append,
            )
            assert txt1 == "Eco: hola"
            assert tokens == ["Eco: hola"]

            txt2, _ = await runner.run_turn(
                engine="opencode",
                thread_id="oc_t1",
                user_message="mundo",
                system_prompt="Eres KogniTerm",
                mcp_servers={},
                cwd=str(tmp_path),
            )
            assert txt2 == "Eco: mundo"
            starts = serve_log.read_text(encoding="utf-8").strip().splitlines()
            assert len(starts) == 1, f"Se esperaba 1 servidor opencode reutilizado, hubo {starts}"
        finally:
            await runner.ashutdown()

    asyncio.run(_run())


def test_tui_engine_modal_and_cli_models(tmp_path, monkeypatch):
    """Verifica selector modal interactivo /engine y /models sensible al motor CLI en la TUI."""
    from unittest.mock import AsyncMock
    from kogniterm.terminal.tui.command_processor import TUICommandProcessor

    monkeypatch.delenv("KOGNITERM_AGENT_ENGINE", raising=False)
    monkeypatch.setattr(ConfigManager, "GLOBAL_CONFIG_DIR", tmp_path / "global")
    monkeypatch.setattr(ConfigManager, "GLOBAL_CONFIG_FILE", tmp_path / "global" / "config.json")
    monkeypatch.setattr(ConfigManager, "PROJECT_CONFIG_DIR", tmp_path / "project")
    monkeypatch.setattr(ConfigManager, "PROJECT_CONFIG_FILE", tmp_path / "project" / "config.json")

    monkeypatch.setattr(
        "kogniterm.terminal.tui.command_processor.set_agent_engine",
        AsyncMock(return_value={"status": "ok"}),
    )
    monkeypatch.setattr(
        "kogniterm.terminal.tui.command_processor.get_agent_engines",
        AsyncMock(side_effect=RuntimeError("offline")),
    )
    monkeypatch.setattr(
        "kogniterm.core.agents.cli_agent.list_cli_models",
        AsyncMock(return_value=[{"id": "gemini-3-flash", "name": "Gemini 3 Flash"}]),
    )

    ui = MagicMock()
    ui.ask_radiolist_async = AsyncMock(side_effect=["antigravity", "gemini-3-flash", "opencode"])
    ui.print_message = MagicMock()

    aim = MagicMock()
    app = MagicMock()
    app.tui_ui = ui
    app.llm_service = MagicMock(model_name="gemini/gemini-2.5-flash")
    app.agent_interaction_manager = aim
    app.list_sessions.return_value = []
    app.update_status_engine = MagicMock()

    proc = TUICommandProcessor(app)

    async def _flow():
        # 1. /engine sin argumentos abre modal y cambia a antigravity
        handled = await proc.process_command("/engine")
        assert handled is True
        assert ConfigManager().get_agent_engine() == "antigravity"
        aim.set_active_agent.assert_called_with("antigravity")
        app.update_status_engine.assert_called_with("antigravity", "")

        # 2. /models con motor CLI activo abre modal de modelos del CLI
        handled_models = await proc.process_command("/models")
        assert handled_models is True
        assert ConfigManager().get_cli_model("antigravity") == "gemini-3-flash"
        aim.set_cli_model.assert_called_with("antigravity", "gemini-3-flash")
        app.update_status_engine.assert_called_with("antigravity", "gemini-3-flash")

        # 3. /motor (alias) abre modal y cambia a opencode
        handled_alias = await proc.process_command("/motor")
        assert handled_alias is True
        assert ConfigManager().get_agent_engine() == "opencode"
        aim.set_active_agent.assert_called_with("opencode")

    asyncio.run(_flow())


def test_status_footer_renders_active_engine():
    """Verifica que StatusFooter muestre el indicador del motor activo (agy / opencode / builtin)."""
    from kogniterm.terminal.tui.components.status_footer import StatusFooter

    sf = StatusFooter(model_name="gemini/gemini-2.5-flash", engine_name="builtin")
    # Simular que no hay app montada
    sf._app = None
    assert "gemini-2.5-flash" in sf._build_right_text()
    assert "^E motor" in sf._build_middle_text()

    sf.update_engine("antigravity", "gemini-3-flash")
    right_agy = sf._build_right_text()
    assert "agy" in right_agy
    assert "gemini-3-flash" in right_agy

    sf.update_engine("opencode", "opencode/big-pickle")
    right_oc = sf._build_right_text()
    assert "opencode" in right_oc
    assert "big-pickle" in right_oc

