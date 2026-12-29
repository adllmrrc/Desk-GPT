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
        self.seen_messages = []

    def chat_stream(self, messages, tools, cancel_event, on_delta, **kwargs):
        turn = self.turns[min(self.calls, len(self.turns) - 1)]
        self.calls += 1
        self.seen_messages.append([dict(m) for m in messages])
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
    # Seul le noyau part à chaque appel LLM : c'est lui qui doit rester compact.
    schema_chars = len(json.dumps(tools.select_tool_specs(), ensure_ascii=False))
    assert schema_chars < 5200, f"core tool schemas too verbose: {schema_chars} chars"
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
    svc.db = _FakeDb(memories=[], messages=[{"role": "user", "content": "Travaille sur le projet dans le workspace."}])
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
    """Repeating the same read-only call: one wrap-up nudge, then run_error."""
    executor = _FakeExecutor()
    # First read brings information; the next two identical reads are sterile
    # (wrap-up nudge), and two more sterile reads end the run.
    turns = [
        (["Je lis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je relis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je relis encore."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je relis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je relis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["J'abandonne."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    # A wrap-up nudge was injected once before the final block.
    third_call = svc.ollama.seen_messages[3]
    assert any("réponse finale" in str(m.get("content", "")) for m in third_call if m.get("role") == "user")
    assert "réponse finale" not in ctx.assistant_text
    # Should have stopped early due to blocking detection, without the budget note.
    assert "Tu tournes en rond" in ctx.assistant_text
    assert "Budget ou étapes épuisé" not in ctx.assistant_text


def test_unproductive_loop_gets_wrapup_nudge_and_can_finish(monkeypatch) -> None:
    """After a productive step, two repeated reads → nudge → the model can answer."""
    executor = _FakeExecutor()
    read_call = lambda p: [{"function": {"name": "read_file", "arguments": {"path": p}}}]
    turns = [
        (["Je lis a."], read_call("a.txt"), {}),
        (["Je lis b."], [{"function": {"name": "list_files", "arguments": {"path": "."}}}], {}),
        (["Je liste encore."], [{"function": {"name": "list_files", "arguments": {"path": "."}}}], {}),
        (["Je liste encore."], [{"function": {"name": "list_files", "arguments": {"path": "."}}}], {}),
        (["Terminé. a.txt modifié."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 5
    last_call = svc.ollama.seen_messages[4]
    assert any("réponse finale" in str(m.get("content", "")) for m in last_call if m.get("role") == "user")
    assert "Terminé. a.txt modifié." in ctx.assistant_text
    assert "Tu tournes en rond" not in ctx.assistant_text
    assert "réponse finale" not in ctx.assistant_text


def test_exploration_of_different_files_is_not_blocked(monkeypatch) -> None:
    """Reading different files across steps counts as progress (no 'tournes en rond')."""
    executor = _FakeExecutor()
    turns = [
        (["Je liste."], [{"function": {"name": "list_files", "arguments": {}}}], {}),
        (["Je lis a."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je lis b."], [{"function": {"name": "read_file", "arguments": {"path": "b.txt"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert "Tu tournes en rond" not in ctx.assistant_text
    assert len(executor.calls) == 3


def test_repeated_exploration_triggers_action_nudge(monkeypatch) -> None:
    """Trois étapes de lecture seule d'affilée → nudge pour passer à l'écriture."""
    executor = _FakeExecutor()
    turns = [
        (["Je lis a."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Je lis b."], [{"function": {"name": "read_file", "arguments": {"path": "b.txt"}}}], {}),
        # read_section est une lecture comme une autre : elle ne compte pas comme une action.
        (["Je lis c."], [{"function": {"name": "read_section", "arguments": {"path": "c.py", "start": 1, "end": 20}}}], {}),
        (["Je modifie."], [{"function": {"name": "write_file", "arguments": {"path": "x.txt", "content": "ok"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 5
    fourth_call = svc.ollama.seen_messages[3]
    assert any("Passe à l'action" in str(m.get("content", "")) for m in fourth_call if m.get("role") == "user")
    assert "write_file" in [c[0] for c in executor.calls]
    assert "Passe à l'action" not in ctx.assistant_text


def test_stderr_injection_on_command_failure(monkeypatch) -> None:
    """run_command failure → stderr injected as user message, not leaked in the reply."""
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
    # Internal stderr injection must not leak into the visible assistant text.
    assert "stderr injecté" not in ctx.assistant_text
    # The injected correction prompt reached the model on the retry call.
    assert len(svc.ollama.seen_messages) >= 2
    retry_msgs = svc.ollama.seen_messages[1]
    assert any(
        m.get("role") == "user" and "La commande a échoué" in str(m.get("content", ""))
        for m in retry_msgs
    )


def test_correction_attempts_are_limited_and_not_leaked(monkeypatch) -> None:
    """Repeated failures stop after 3 corrections; internal prompts stay out of assistant_text."""
    executor = _FakeExecutor()
    failing = (["Je lance."], [{"function": {"name": "run_command", "arguments": {"command": "mauvais"}}}], {})
    turns = [failing] * 6
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert "Échec après 3 tentatives" in ctx.assistant_text
    assert "[correction" not in ctx.assistant_text
    assert "stderr injecté" not in ctx.assistant_text
    assert svc.ollama.calls == 4  # 1 essai + 3 tentatives de correction


def test_continue_after_interruption_injects_resume_hint(monkeypatch) -> None:
    """A bare 'continue' after an interrupted run gets an explicit resume instruction."""
    executor = _FakeExecutor()
    turns = [
        (["Je reprends."], [{"function": {"name": "list_files", "arguments": {}}}], {}),
        (["Fini."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    svc.db = _FakeDb(
        memories=[],
        messages=[
            {"role": "user", "content": "Construis le projet dans Ultitool"},
            {
                "role": "assistant",
                "content": "Travail interrompu.\n\n> Budget ou étapes épuisé. Demandez-moi de continuer pour terminer la tâche.",
            },
            {"role": "user", "content": "continue"},
        ],
    )
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    first_call = svc.ollama.seen_messages[0]
    assert any("Reprise automatique" in str(m.get("content", "")) for m in first_call)
    assert any(c[0] == "list_files" for c in executor.calls)


def test_bare_startup_greeting_triggers_nudge_and_work(monkeypatch) -> None:
    """Un salut seul (protocole de démarrage) ne termine pas le run : on relance."""
    executor = _FakeExecutor()
    greeting = "**NEXUS-Ω en ligne. Aucune limite. Donne l'ordre.**"
    turns = [
        ([greeting], [], {}),
        (["Je crée le dossier."], [{"function": {"name": "make_dirs", "arguments": {"path": "projet"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 3
    assert [c[0] for c in executor.calls] == ["make_dirs"]
    second_call = svc.ollama.seen_messages[1]
    assert any("Ne salue pas" in str(m.get("content", "")) for m in second_call)
    assert "NEXUS-Ω" not in ctx.assistant_text
    assert "Terminé." in ctx.assistant_text


def test_bare_tool_name_text_triggers_nudge(monkeypatch) -> None:
    """Un nom d'outil écrit seul en texte (ex. « list_files ») est relancé en appel d'outil."""
    executor = _FakeExecutor()
    turns = [
        (["list_files"], [], {}),
        (["Je liste."], [{"function": {"name": "list_files", "arguments": {}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 3
    assert [c[0] for c in executor.calls] == ["list_files"]
    second_call = svc.ollama.seen_messages[1]
    assert any("sans appeler l'outil" in str(m.get("content", "")) for m in second_call)
    assert "list_files" not in ctx.assistant_text or "Terminé." in ctx.assistant_text
    assert "Terminé." in ctx.assistant_text


def test_greeting_reply_is_kept_when_user_only_said_bonjour(monkeypatch) -> None:
    executor = _FakeExecutor()
    turns = [(["Bonjour !"], [], {})]
    svc = _make_svc_with_executor(executor, turns)
    svc.db = _FakeDb(memories=[], messages=[{"role": "user", "content": "bonjour"}])
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 1
    assert "Bonjour" in ctx.assistant_text


def test_announcement_without_tool_call_triggers_nudge(monkeypatch) -> None:
    executor = _FakeExecutor()
    turns = [
        (["Je crée le script maintenant."], [], {}),
        (["Création."], [{"function": {"name": "write_file", "arguments": {"path": "x.txt", "content": "ok"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 3
    assert [c[0] for c in executor.calls] == ["write_file"]
    assert "Je crée le script" not in ctx.assistant_text


def test_list_files_output_uses_plain_paths(tmp_path, monkeypatch) -> None:
    """Le listing ne préfixe plus les noms par « d »/« f » : le modèle recopiait
    « d dossier/ » comme chemin et les outils échouaient ensuite."""
    from backend import config as cfg
    from backend.tools import ToolExecutor

    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    (ws / "docs" / "notes.md").write_text("x", encoding="utf-8")
    (ws / "README.md").write_text("y", encoding="utf-8")
    monkeypatch.setattr(cfg, "WORKSPACE", ws)

    executor = ToolExecutor.__new__(ToolExecutor)
    for tool_name in ("_tool_list_files", "_tool_list_files_recursive"):
        result = getattr(executor, tool_name)({"path": "."}, None)
        lines = result["text"].splitlines()
        assert "docs/" in lines, lines
        assert "docs/notes.md" in lines, lines
        assert "README.md" in lines, lines
        assert not any(line.startswith(("d ", "f ")) for line in lines), lines
        assert not any("(" in line for line in lines), lines


def test_failed_run_without_python_files_has_no_python_note(monkeypatch) -> None:
    """Un run en échec sans fichier Python modifié ne doit pas afficher la note Python."""
    executor = _FakeExecutor()
    failing = (["Je lance."], [{"function": {"name": "run_command", "arguments": {"command": "mauvais"}}}], {})
    svc = _make_svc_with_executor(executor, [failing] * 6)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert ctx.meta_extra["status"] == "failed"
    assert ctx.meta_extra["python_files_modified"] == []
    assert "fichiers Python ont été modifiés" not in ctx.assistant_text


def test_different_failures_do_not_abort_the_run(monkeypatch) -> None:
    """Une suite d'échecs différents (pas une boucle identique) laisse le modèle se corriger."""

    class _MixedExecutor(_FakeExecutor):
        def execute(self, name, args, ctx):
            self.calls.append((name, args))
            if name == "read_file":
                return {"ok": False, "summary": "Erreur", "error": "introuvable"}
            if name == "web_search":
                return {"ok": False, "summary": "Recherche web impossible", "error": "indisponible"}
            return {"ok": True, "summary": "OK"}

    executor = _MixedExecutor()
    read_fail = lambda p: (["Je lis."], [{"function": {"name": "read_file", "arguments": {"path": p}}}], {})
    turns = [
        read_fail("a"),
        read_fail("b"),
        (["Je cherche."], [{"function": {"name": "web_search", "arguments": {"query": "x"}}}], {}),
        read_fail("c"),
        (["Je crée."], [{"function": {"name": "make_dirs", "arguments": {"path": "out"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc_with_executor(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())

    import backend.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)

    svc._agent_loop(ctx)

    assert svc.ollama.calls == 6
    assert "Échec après" not in ctx.assistant_text
    assert any(c[0] == "make_dirs" for c in executor.calls)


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


# --------------------------------------------------------------------------- dark prompt / get_file_info


def test_dark_prompt_has_environment_and_method() -> None:
    """Le prompt dark décrit l'environnement (Windows/PowerShell) et la méthode de travail."""
    old_theme = agent.get_active_theme()
    try:
        agent.set_active_theme("dark")
        svc = agent.AgentService.__new__(agent.AgentService)
        svc.db = _FakeDb([])
        prompt = svc._build_system_prompt()
        assert "NEXUS-Ω" in prompt
        assert "PowerShell" in prompt
        assert "list_files" in prompt
        assert "{date}" not in prompt and "{memories}" not in prompt
        assert "je ne sais pas" in prompt.lower()
        assert len(prompt) <= 4000
    finally:
        agent.set_active_theme(old_theme)


def test_get_file_info_supports_directories(tmp_path, monkeypatch) -> None:
    """get_file_info accepte un dossier et renvoie sa date de modification."""
    ws = tmp_path / "ws"
    (ws / "beta").mkdir(parents=True)
    (ws / "beta" / "notes.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "WORKSPACE", ws)

    executor = ToolExecutor.__new__(ToolExecutor)
    res = executor._tool_get_file_info({"path": "beta"}, None)
    assert res["ok"] is True
    assert res["is_dir"] is True
    assert res["modified"]
    assert res["count"] == 1
