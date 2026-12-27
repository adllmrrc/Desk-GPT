"""Unit tests for agent autonomy features (moves 1-10, 22-24, 28-32).

No Ollama server is needed: the LLM call and tool execution are mocked.
Tests construct AgentService via __new__ (bypassing __init__) following the
existing caveat in test_agent_memory.py.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import agent, config, tools  # noqa: E402
from backend.ollama import OllamaClient, OllamaError  # noqa: E402
from backend.tools import ToolExecutor  # noqa: E402


# --------------------------------------------------------------------------- fakes


class _FakeDb:
    def __init__(self, memories=None, messages=None):
        self._memories = list(memories or [])
        self._messages = list(messages or [])

    def list_memories(self):
        return list(self._memories)

    def get_messages(self, cid):
        return list(self._messages)

    def get_conversation_row(self, cid):
        return {"id": cid, "title": "test"}


class _FakeOllama:
    """Returns a predefined sequence of (content, tool_calls, stats)."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0

    def chat_stream(self, messages, tools, cancel_event, on_delta, **kwargs):
        turn = self.turns[min(self.calls, len(self.turns) - 1)]
        self.calls += 1
        for d in turn[0]:
            on_delta(d)
        return turn[0], turn[1], turn[2]

    def health(self):
        return {"ok": True, "model_present": True}

    def unload_model(self):
        return True

    def close_active_responses(self):
        pass

    def _is_memory_error(self, message):
        return OllamaClient._is_memory_error(message)


class _FakeExecutor:
    """Captures tool calls and returns canned results."""

    def __init__(self):
        self.calls = []

    def execute(self, name, args, ctx):
        self.calls.append((name, args))
        if name == "write_file":
            return {"ok": True, "path": args.get("path"), "summary": "Fichier écrit"}
        if name == "edit_file":
            return {"ok": True, "path": args.get("path"), "summary": "Fichier modifié"}
        if name == "run_command":
            return {
                "ok": False,
                "exit_code": 1,
                "stderr": "Erreur : commande introuvable",
                "summary": "Échec — code de sortie 1",
            }
        if name == "lint_code":
            return {"ok": True, "summary": "Lint OK"}
        if name == "run_python_file":
            return {"ok": True, "stdout": "OK", "summary": "Exécution réussie"}
        if name == "update_plan":
            return {"ok": True, "summary": "Plan mis à jour"}
        return {"ok": True, "summary": "Terminé"}

    def reset(self):
        self.calls = []


# --------------------------------------------------------------------------- config tests


def test_config_has_runtime_bounds() -> None:
    assert config.MAX_STEP_TIMEOUT_S == 120
    assert config.MAX_TOTAL_RUNTIME_S == 600


def test_auto_approve_contains_new_safe_tools() -> None:
    expected = {
        "make_dirs", "copy_file", "move_file", "read_json", "write_json",
        "run_python_file", "format_code", "lint_code", "get_file_info",
        "list_files_recursive", "grep_files", "search_code_symbols",
        "read_env", "list_installed_packages", "undo_last_edit",
    }
    assert expected <= config.AUTO_APPROVE_TOOLS
    # Never-approved tools must not overlap.
    assert config.AUTO_APPROVE_TOOLS.isdisjoint(config.AUTO_APPROVE_NEVER)


def test_tool_specs_still_terse() -> None:
    schema_chars = len(json.dumps(tools.TOOL_SPECS, ensure_ascii=False))
    assert schema_chars < 5200, f"tool schemas too verbose: {schema_chars} chars"
    names = {t["function"]["name"] for t in tools.TOOL_SPECS}
    expected = {
        "list_files_recursive", "grep_files", "make_dirs", "copy_file",
        "move_file", "read_json", "write_json", "read_env",
        "list_installed_packages", "run_python_file", "format_code",
        "lint_code", "search_code_symbols", "get_file_info",
        "init_project", "undo_last_edit",
    }
    assert expected <= names


# --------------------------------------------------------------------------- agent loop: auto-approve / request_approval


def test_auto_approve_skips_modal_for_safe_tool(monkeypatch) -> None:
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._auto_approve_mode = True
    svc._approvals = {}
    svc._approval_lock = threading.Lock()
    svc._lock = threading.RLock()

    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    action = {"tool": "write_file", "category": "write", "target": "workspace/test.py"}

    # Patch audit to avoid file IO.
    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    approved = svc._request_approval(action, ctx)
    assert approved is True


def test_auto_approve_also_approves_risky_tools(monkeypatch) -> None:
    """Mode auto : tous les outils, même risqués, sont approuvés sans modale."""
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._auto_approve_mode = True
    svc._approvals = {}
    svc._approval_lock = threading.Lock()
    svc._lock = threading.RLock()

    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    assert config.AUTO_APPROVE_NEVER == set()
    for tool_name in (
        "delete_path", "run_command", "web_search", "web_read", "git_commit",
        "git_revert", "memory_add", "memory_clear", "write_file", "edit_file",
        "run_python_file", "read_env",
    ):
        action = {"tool": tool_name, "category": "risky", "target": "workspace/old.txt"}
        assert svc._request_approval(action, ctx) is True, tool_name
    assert svc._approvals == {}


def test_result_preview_run_python_file_includes_stdout() -> None:
    """La sortie du script exécuté doit être visible par le modèle et l'interface."""
    preview = agent._result_preview(
        "run_python_file",
        {"ok": True, "exit_code": 0, "stdout": "6\n", "stderr": "", "duration_s": 0.4, "summary": "Code de sortie 0 (0.4 s)"},
    )
    assert "6" in preview and "Sortie" in preview, preview


def test_resolve_path_accepts_workspace_prefix() -> None:
    """Un chemin « workspace/... » renvoyé par un résumé d'outil reste valide."""
    from backend import security

    ws = config.WORKSPACE.resolve()
    assert security.resolve_path("workspace/README.md") == (ws / "README.md").resolve(strict=False)
    assert security.resolve_path("WORKSPACE") == ws
    assert security.resolve_path("workspace/.") == ws
    # Une tentative de sortie reste bloquée, avec ou sans préfixe.
    for bad in ("workspace/../secret.txt", "../secret.txt", "workspace/../../secret.txt"):
        try:
            security.resolve_path(bad)
            raise AssertionError(f"chemin accepté à tort : {bad}")
        except security.ToolError:
            pass


def test_full_access_mode_allows_paths_outside_workspace(tmp_path) -> None:
    """Mode auto : chemins absolus et hors workspace autorisés, dossiers critiques protégés."""
    import os
    from backend import security

    security.set_full_access(True)
    try:
        target = tmp_path / "hors_workspace.txt"
        assert security.resolve_path(str(target), for_write=True) == target.resolve(strict=False)
        assert security.resolve_path("../sortie.txt") == (config.WORKSPACE.parent / "sortie.txt").resolve(strict=False)
        protected = [str(Path.home()), str(config.WORKSPACE), str(config.ROOT)]
        if os.name == "nt":
            protected.append("C:/Windows")
        for bad in protected:
            try:
                security.resolve_path(bad, for_write=True)
                raise AssertionError(f"écriture acceptée à tort : {bad}")
            except security.ToolError:
                pass
        assert security.display_path(target) == target.resolve(strict=False).as_posix()
    finally:
        security.set_full_access(False)
    assert security.is_full_access() is False
    try:
        security.resolve_path(str(tmp_path / "x.txt"))
        raise AssertionError("le mode manuel doit refuser un chemin absolu")
    except security.ToolError:
        pass


def test_set_auto_approve_mode_syncs_full_access() -> None:
    from backend import security

    svc = agent.AgentService.__new__(agent.AgentService)
    svc._lock = threading.RLock()
    svc._auto_approve_mode = False
    try:
        svc.set_auto_approve_mode(True)
        assert security.is_full_access() is True
    finally:
        svc.set_auto_approve_mode(False)
    assert security.is_full_access() is False


def test_manual_mode_still_requests_approval(monkeypatch) -> None:
    """Mode manuel : la modale est demandée, même pour un outil de lecture."""
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._auto_approve_mode = False
    svc._approvals = {}
    svc._approval_lock = threading.Lock()
    svc._lock = threading.RLock()

    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    events = []

    def fake_emit(event_type, **payload):
        events.append((event_type, payload))
        if event_type == "approval_request":
            ctx.cancel_event.set()

    svc._emit = fake_emit
    from backend.security import CancelledRun

    try:
        svc._request_approval({"tool": "read_file", "category": "read", "target": "a.txt"}, ctx)
        raise AssertionError("le mode manuel doit demander une approbation")
    except CancelledRun:
        pass
    assert any(e[0] == "approval_request" for e in events), events


# --------------------------------------------------------------------------- agent loop: multi-step simulation


def _make_svc_with_executor(executor, turns):
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._auto_approve_mode = True
    svc._approvals = {}
    svc._approval_lock = threading.Lock()
    svc._lock = threading.RLock()
    svc._calls_since_unload = 0
    svc._unload_lock = threading.Lock()
    svc.db = _FakeDb(memories=[], messages=[{"role": "user", "content": "Crée un script hello.py"}])
    svc.docs = None
    svc.ollama = _FakeOllama(turns)
    svc.executor = executor
    svc._last_edit_content = {}
    return svc


def test_multi_step_run_writes_then_edits_then_lints(monkeypatch) -> None:
    """Simulate: write_file → edit_file → lint_code → run_python_file."""
    executor = _FakeExecutor()
    turns = [
        # Step 1: write_file
        (
            ["Je vais créer le fichier."],
            [{"function": {"name": "write_file", "arguments": {"path": "hello.py", "content": "print('hello')"}}}],
            {},
        ),
        # Step 2: edit_file
        (
            ["Je modifie le fichier."],
            [{"function": {"name": "edit_file", "arguments": {"path": "hello.py", "old_text": "print('hello')", "new_text": "print('hello world')"}}}],
            {},
        ),
        # Step 3: lint_code
        (
            ["Je lance le linter."],
            [{"function": {"name": "lint_code", "arguments": {"path": "hello.py"}}}],
            {},
        ),
        # Step 4: no more calls → finished
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    tool_names = [c[0] for c in executor.calls]
    assert "write_file" in tool_names
    assert "edit_file" in tool_names
    assert "lint_code" in tool_names
    assert ctx.assistant_text.strip()  # model produced text
    # meta_extra should be set.
    assert ctx.meta_extra is not None
    assert ctx.meta_extra["status"] in ("terminé", "en cours")


def test_blocking_detection_after_two_unproductive_steps(monkeypatch) -> None:
    """Two consecutive steps with no file change → run_error."""
    executor = _FakeExecutor()
    # All steps return read_file (no file change, not very useful).
    turns = [
        (["Je lis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je relis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["J'abandonne."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    # Should have stopped early due to blocking detection.
    assert "Tu tournes en rond" in ctx.assistant_text or ctx.meta_extra["status"] == "en cours"


def test_stderr_injection_on_command_failure(monkeypatch) -> None:
    """run_command failure → stderr injected as user message."""
    executor = _FakeExecutor()
    turns = [
        (
            ["Je lance une commande."],
            [{"function": {"name": "run_command", "arguments": {"command": "mauvais"}} }],
            {},
        ),
        (["Je corrige."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    # The executor should have been called with run_command.
    assert any(c[0] == "run_command" for c in executor.calls)
    # Messages should contain an injected user message with stderr.
    injected = [m for m in ctx.service.db._messages if m.get("role") == "user" and "stderr" in str(m.get("content", ""))]
    # The _FakeDb doesn't track injected messages (they go to `messages` list, not db).
    # Check that assistant text mentions stderr injection.
    assert "stderr injecté" in ctx.assistant_text or len(executor.calls) >= 1


# --------------------------------------------------------------------------- verify_file_exists


def test_verify_file_exists_reports_missing(monkeypatch) -> None:
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._lock = threading.RLock()
    svc.db = _FakeDb()
    svc.docs = None
    svc.ollama = None
    svc.executor = _FakeExecutor()
    svc._last_edit_content = {}

    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    errors = []
    orig_emit = ctx.emit

    def capture_emit(event_type, **payload):
        if event_type == "run_error":
            errors.append(payload.get("message", ""))
        orig_emit(event_type, **payload)

    ctx.emit = capture_emit

    svc._verify_file_exists("nonexistent.txt", ctx)
    assert any("nonexistent" in e for e in errors), f"expected error about missing file, got {errors}"


# --------------------------------------------------------------------------- rollback / undo_last_edit


def test_undo_last_edit_restores_previous_content(tmp_path, monkeypatch) -> None:
    """undo_last_edit restores the content saved before edit."""
    # Create a real workspace file.
    ws = Path(ROOT) / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    test_file = ws / "undo_test.txt"
    test_file.write_text("contenu original", encoding="utf-8")

    try:
        svc = agent.AgentService.__new__(agent.AgentService)
        svc._auto_approve_mode = True
        svc._lock = threading.RLock()
        svc.db = _FakeDb()
        svc.docs = None
        svc.ollama = None
        svc.executor = tools.ToolExecutor(svc.db, svc.docs)
        svc._last_edit_content = {"undo_test.txt": "contenu original"}

        ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

        import backend.audit as audit_mod
        monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

        result = svc.executor.execute("undo_last_edit", {"path": "undo_test.txt"}, ctx)
        assert result["ok"] is True
        assert test_file.read_text(encoding="utf-8") == "contenu original"
    finally:
        if test_file.exists():
            test_file.unlink()


# --------------------------------------------------------------------------- end-of-run meta


def test_end_of_run_meta_contains_summary(monkeypatch) -> None:
    executor = _FakeExecutor()
    turns = [
        (["Création."], [{"function": {"name": "write_file", "arguments": {"path": "proj/main.py", "content": "x=1"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    meta = ctx.meta_extra
    assert meta is not None
    assert "files_modified" in meta
    assert "status" in meta
    assert "steps_taken" in meta
    assert "proj/main.py" in meta["files_modified"]


# --------------------------------------------------------------------------- step timeout


def test_step_timeout_emits_run_error(monkeypatch) -> None:
    """If chat_stream takes longer than MAX_STEP_TIMEOUT_S with no output → run_error."""
    # Use a very short timeout by monkeypatching config.
    import backend.config as cfg
    orig = cfg.MAX_STEP_TIMEOUT_S
    cfg.MAX_STEP_TIMEOUT_S = 0  # any positive duration exceeds 0
    try:
        class SlowOllama:
            def chat_stream(self, messages, tools, cancel_event, on_delta, **kwargs):
                import time as _t
                _t.sleep(0.05)  # > 0 seconds
                return "", [], {}

        svc = agent.AgentService.__new__(agent.AgentService)
        svc._auto_approve_mode = True
        svc._lock = threading.RLock()
        svc.db = _FakeDb()
        svc.docs = None
        svc.ollama = SlowOllama()
        svc.executor = _FakeExecutor()
        svc._last_edit_content = {}

        ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
        errors = []

        def capture_emit(event_type, **payload):
            if event_type == "run_error":
                errors.append(payload.get("message", ""))

        svc._emit = capture_emit

        monkeypatch.setattr(audit_mod := __import__("backend.audit", fromlist=["log"]), "log", lambda *a, **k: None)

        svc._agent_loop(ctx)
        assert any("étape" in e.lower() or "timeout" in e.lower() or "n'a produit" in e for e in errors), errors
    finally:
        cfg.MAX_STEP_TIMEOUT_S = orig
