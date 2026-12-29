"""Tests for the optimisation pass: on-demand tools, mission brief, duplicate
call blocking, per-step checkpoint/lint, deterministic completion checks."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import agent, config, tools  # noqa: E402
from backend import ollama as ollama_module  # noqa: E402
from backend.ollama import OllamaClient, OllamaError  # noqa: E402


class _FakeDb:
    def __init__(self, messages=None):
        self._messages = list(messages or [])

    def list_memories(self):
        return []

    def get_messages(self, cid):
        return list(self._messages)

    def get_conversation_row(self, cid):
        return {"id": cid, "title": "test"}

    def add_mission_history(self, **kwargs):
        return True


class _FakeOllama:
    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0
        self.seen_messages = []
        self.seen_tools = []

    def chat_stream(self, messages, tool_defs, cancel_event, on_delta, **kwargs):
        turn = self.turns[min(self.calls, len(self.turns) - 1)]
        self.calls += 1
        self.seen_messages.append([dict(m) for m in messages])
        self.seen_tools.append([(t.get("function") or {}).get("name") for t in tool_defs])
        for d in turn[0]:
            on_delta(d)
        return turn[0], turn[1], turn[2]

    def health(self):
        return {"ok": True, "model_present": True}

    def unload_model(self):
        return True

    def close_active_responses(self):
        pass


class _FakeExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, name, args, ctx):
        self.calls.append((name, dict(args or {})))
        if name in ("write_file", "edit_file"):
            return {"ok": True, "path": args.get("path"), "summary": "Fichier modifié"}
        if name == "run_command":
            return {"ok": True, "exit_code": 0, "stdout": "OK", "stderr": "", "summary": "Code de sortie 0"}
        if name == "lint_code":
            return {"ok": True, "summary": "Lint OK"}
        if name == "run_python_file":
            return {"ok": True, "stdout": "OK", "summary": "Exécution réussie"}
        if name == "update_plan":
            plan = {"steps": list(args.get("steps") or []), "done": int(args.get("done") or 0)}
            if ctx is not None:
                ctx.set_plan(plan)
            return {"ok": True, "plan": plan, "summary": "Plan mis à jour"}
        return {"ok": True, "summary": "Terminé"}


def _make_svc(executor, turns, user_text="Travaille sur le projet dans le workspace."):
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._auto_approve_mode = True
    svc._approvals = {}
    svc._approval_lock = threading.Lock()
    svc._lock = threading.RLock()
    svc._calls_since_unload = 0
    svc._unload_lock = threading.Lock()
    svc.db = _FakeDb(messages=[{"role": "user", "content": user_text}])
    svc.docs = None
    svc.ollama = _FakeOllama(turns)
    svc.executor = executor
    svc._last_edit_content = {}
    return svc


@pytest.fixture(autouse=True)
def _no_audit(monkeypatch):
    import backend.audit as audit_mod

    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)


# --------------------------------------------------------------------------- tool selection
def test_core_specs_small_and_extra_tools_on_demand() -> None:
    core = {t["function"]["name"] for t in tools.select_tool_specs()}
    assert "read_file" in core and "edit_file" in core and "load_tools" in core
    assert "web_search" not in core and "git_commit" not in core
    extra = {t["function"]["name"] for t in tools.select_tool_specs({"web_search", "read_json"})}
    assert "web_search" in extra and "read_json" in extra
    assert "git_commit" not in extra


def test_extra_tools_for_text_detects_keywords() -> None:
    assert "web_search" in tools.extra_tools_for_text("Cherche sur le web un exemple de README")
    assert "read_json" in tools.extra_tools_for_text("Lis data.json et corrige le total")
    assert "git_status" in tools.extra_tools_for_text("Fais un git status avant de modifier")
    assert not tools.extra_tools_for_text("Corrige la fonction valeur_totale dans stock.py")


def test_load_tools_activates_extra_tool_for_next_step() -> None:
    executor = _FakeExecutor()
    turns = [
        (["Je charge les outils."], [{"function": {"name": "load_tools", "arguments": {"names": ["web_search", "inconnu"]}}}], {}),
        (["Je lis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert "load_tools" in svc.ollama.seen_tools[0]
    assert "web_search" not in svc.ollama.seen_tools[0]
    # Activé par load_tools dès l'appel suivant.
    assert "web_search" in svc.ollama.seen_tools[1]
    assert not any(c[0] == "load_tools" for c in executor.calls)
    assert "<tool" not in ctx.assistant_text


def test_keyword_in_task_activates_extra_tools_on_first_call() -> None:
    executor = _FakeExecutor()
    turns = [(["Terminé."], [], {})]
    svc = _make_svc(executor, turns, user_text="Lis le fichier data.json et dis sa taille.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)
    assert "read_json" in svc.ollama.seen_tools[0]


# --------------------------------------------------------------------------- context compression
def test_old_read_results_are_reduced_to_stub() -> None:
    msgs = []
    for i in range(4):
        msgs.append(
            {
                "role": "tool",
                "tool_name": "read_file",
                "_detail": f"f{i}.py",
                "content": json.dumps({"ok": True, "summary": "Fichier lu", "output": "L" * 3000}),
            }
        )
    out = agent._compress_tool_history(msgs)
    contents = [m["content"] for m in out]
    # Les deux plus récentes restent lisibles, les anciennes sont de courts stubs.
    assert len(contents[0]) <= 200
    assert "f0.py" in contents[0]
    assert "L" * 500 not in contents[0]
    assert "L" * 500 in contents[3]


def test_mission_brief_is_injected_in_llm_messages() -> None:
    executor = _FakeExecutor()
    turns = [
        (["Je lis."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="Analyse le fichier a.txt et résume-le.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    first = svc.ollama.seen_messages[0]
    briefs = [m for m in first if m.get("role") == "user" and str(m.get("content", "")).startswith("[État mission")]
    assert briefs, first
    assert "Objectif" in briefs[0]["content"]
    assert briefs[0].get("_synthetic") is True


def test_mission_brief_is_never_saved_in_history() -> None:
    # Le briefing est injecté dans l'appel, pas dans la liste persistante des messages.
    executor = _FakeExecutor()
    turns = [
        (["Terminé."], [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}),
        (["Fini."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="Analyse le fichier a.txt.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)
    # L'événement tool ne contient pas le briefing (qui n'est qu'un message LLM).
    assert all("État mission" not in json.dumps(ev) for ev in ctx.events)


# --------------------------------------------------------------------------- duplicate calls
def test_duplicate_action_call_is_not_executed_twice() -> None:
    executor = _FakeExecutor()
    cmd = {"function": {"name": "run_command", "arguments": {"command": "python -c print(1)"}}}
    turns = [
        (["Je lance."], [cmd], {}),
        (["Je relance."], [cmd], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    run_calls = [c for c in executor.calls if c[0] == "run_command"]
    assert len(run_calls) == 1
    third = svc.ollama.seen_messages[2]
    tool_msgs = [m for m in third if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[-1]["content"])
    assert payload["ok"] is True
    assert "a déjà réussi" in payload.get("output", payload.get("summary", ""))


def test_command_can_rerun_after_edit_even_if_it_failed_before() -> None:
    class _Exec(_FakeExecutor):
        def execute(self, name, args, ctx):
            if name == "run_command":
                self.calls.append((name, dict(args or {})))
                if sum(1 for c in self.calls if c[0] == "run_command") == 1:
                    return {"ok": False, "exit_code": 1, "stdout": "", "stderr": "FAIL", "summary": "Code de sortie 1"}
                return {"ok": True, "exit_code": 0, "stdout": "OK", "stderr": "", "summary": "Code de sortie 0"}
            return super().execute(name, args, ctx)

    executor = _Exec()
    cmd = {"function": {"name": "run_command", "arguments": {"command": "python -m unittest"}}}
    edit = {"function": {"name": "edit_file", "arguments": {"path": "a.py", "old": "x", "new": "y"}}}
    turns = [
        (["Je teste."], [cmd], {}),
        (["Je corrige."], [edit], {}),
        (["Je relance."], [cmd], {}),
        (["OK."], [], {}),
    ]
    svc = _make_svc(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    run_calls = [c for c in executor.calls if c[0] == "run_command"]
    assert len(run_calls) == 2


def test_duplicate_read_is_not_executed_when_file_unchanged() -> None:
    """Relire le même fichier inchangé est bloqué ; le contenu déjà lu reste dans le contexte."""
    executor = _FakeExecutor()
    read = lambda: [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}]
    turns = [
        (["Je lis."], read(), {}),
        (["Je relis."], read(), {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert len([c for c in executor.calls if c[0] == "read_file"]) == 1
    assert any("Déjà lu" in str(m.get("content")) for call in svc.ollama.seen_messages for m in call if m.get("role") == "tool")


# --------------------------------------------------------------------------- checkpoint / lint per step
def test_checkpoint_created_once_per_step(monkeypatch) -> None:
    cp_calls = []
    monkeypatch.setattr(
        agent.git_ops,
        "commit_checkpoint",
        lambda message, timeout=30: cp_calls.append(message) or {"hash": "abc123", "skipped": False},
    )
    executor = _FakeExecutor()
    turns = [
        (
            ["J'écris deux fichiers."],
            [
                {"function": {"name": "write_file", "arguments": {"path": "a.txt", "content": "1"}}},
                {"function": {"name": "write_file", "arguments": {"path": "b.txt", "content": "2"}}},
            ],
            {},
        ),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert len(cp_calls) == 1
    assert ctx.meta_extra["checkpoints"] == ["abc123"]


def test_post_edit_lint_runs_once_per_file_and_step() -> None:
    executor = _FakeExecutor()
    plan_turn = (
        ["Je planifie."],
        [{"function": {"name": "update_plan", "arguments": {
            "steps": ["Lire main.py", "Corriger le calcul", "Vérifier le résultat"], "done": 3,
        }}}],
        {},
    )
    turns = [
        plan_turn,
        (
            ["Je corrige."],
            [
                {"function": {"name": "edit_file", "arguments": {"path": "main.py", "old_text": "a", "new_text": "b"}}},
                {"function": {"name": "edit_file", "arguments": {"path": "main.py", "old_text": "c", "new_text": "d"}}},
            ],
            {},
        ),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="Corrige le calcul dans main.py.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    lint_calls = [c for c in executor.calls if c[0] == "lint_code"]
    assert len(lint_calls) == 1
    assert [c for c in executor.calls if c[0] == "edit_file"].__len__() == 2


# --------------------------------------------------------------------------- deterministic completion checks
def test_task_completion_issues_rules() -> None:
    assert agent._task_completion_issues("bonjour", files_modified=[]) == []
    assert agent._task_completion_issues("Corrige le bug et lance les tests", files_modified=["a.py"], verification_attempted=False, commands_executed=[])
    assert agent._task_completion_issues("Corrige le bug et lance les tests", files_modified=["a.py"], verification_attempted=True, commands_executed=[]) == []
    issues = agent._task_completion_issues(
        "Lance `python -m unittest discover -s tests -t .`",
        commands_executed=[],
    )
    assert any("commande" in i for i in issues)
    assert agent._task_completion_issues(
        "Lance `python -m unittest discover -s tests -t .`",
        commands_executed=[{"command": "python -m unittest discover -s tests -t .", "ok": True}],
    ) == []
    issues = agent._task_completion_issues(
        "Crée le fichier rapport.py et corrige stock.py",
        files_modified=["stock.py"],
        file_exists=lambda name: False,
    )
    assert any("rapport.py" in i for i in issues)
    assert agent._task_completion_issues(
        "Crée le fichier rapport.py et corrige stock.py",
        files_modified=["stock.py"],
        file_exists=lambda name: name == "rapport.py",
    ) == []
    failed = agent._task_completion_issues("Termine", tests_failed=2)
    assert any("échouent" in i for i in failed)


def test_missing_verification_triggers_single_nudge_then_runs_tests() -> None:
    executor = _FakeExecutor()
    plan_turn = (
        ["Je planifie."],
        [{"function": {"name": "update_plan", "arguments": {
            "steps": ["Écrire la note", "Lancer les tests", "Vérifier le résultat"], "done": 3,
        }}}],
        {},
    )
    turns = [
        plan_turn,
        (["J'écris."], [{"function": {"name": "write_file", "arguments": {"path": "notes.txt", "content": "x"}}}], {}),
        (["Terminé."], [], {}),
        (["Je lance les tests."], [{"function": {"name": "run_command", "arguments": {"command": "python -m unittest"}}}], {}),
        (["Terminé, tests OK."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="Ajoute une note dans notes.txt et lance les tests.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert any(c[0] == "run_command" for c in executor.calls)
    # Le nudge de vérification est arrivé au modèle après la 1re réponse finale.
    nudge_call = svc.ollama.seen_messages[3]
    assert any("Vérification automatique" in str(m.get("content", "")) for m in nudge_call)
    assert ctx.meta_extra["task_check_issues"] == []
    assert ctx.meta_extra["verification_attempted"] is True


def test_failed_call_repeated_identical_still_stops_after_corrections() -> None:
    class _FailExecutor(_FakeExecutor):
        def execute(self, name, args, ctx):
            self.calls.append((name, dict(args or {})))
            return {"ok": False, "exit_code": 1, "stderr": "boom", "summary": "Échec — code de sortie 1"}

    executor = _FailExecutor()
    failing = (["Je lance."], [{"function": {"name": "run_command", "arguments": {"command": "mauvais"}}}], {})
    svc = _make_svc(executor, [failing] * 6)
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert svc.ollama.calls == 4  # 1 essai + 3 tentatives de correction
    assert "Échec après 3 tentatives" in ctx.assistant_text
    # Le même appel n'a été exécuté qu'une seule fois.
    assert len(executor.calls) == 1


# --------------------------------------------------------------------------- checklist / tree / reread

def test_task_checklist_tracks_done_and_todo() -> None:
    text = (
        "Corrige le bug, ajoute des tests et lance `python -m unittest discover -s tests -t .`. "
        "Crée le fichier rapport.py."
    )
    items = agent._task_checklist(
        text,
        files_modified=["tests/test_stock.py"],
        commands_executed=[],
        file_exists=lambda name: False,
    )
    as_dict = dict(items)
    assert as_dict["fichier rapport.py"] is False
    assert as_dict["ajouter des tests"] is True
    assert as_dict["vérifier (tests)"] is False
    assert any(k.startswith("commande `python -m unittest") and v is False for k, v in items)
    brief = agent._mission_brief(None, None, checklist=items)
    assert "[à faire]" in brief and "[fait]" in brief
    done = agent._task_checklist(
        text,
        files_modified=["tests/test_stock.py", "rapport.py"],
        verification_attempted=True,
        commands_executed=[{"command": "python -m unittest discover -s tests -t .", "ok": True}],
    )
    assert all(done_flag for _, done_flag in done)


def test_workspace_tree_lists_files_bounded(tmp_path, monkeypatch) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(agent.config, "WORKSPACE", tmp_path)
    tree = agent._workspace_tree()
    assert "README.md" in tree and "src/a.py" in tree


def test_reread_useful_after_compaction_once() -> None:
    sig = 'read_file:{"path": "a.py"}'
    msgs = [
        {"role": "tool", "tool_name": "read_file", "content": "{}", "_call_sig": sig, "_detail": "a.py"},
        {"role": "tool", "tool_name": "read_file", "content": "{}"},
        {"role": "tool", "tool_name": "lint_code", "content": "{}"},
    ]
    assert agent._read_again_useful(msgs, sig, "read_file", {"path": "a.py"}) is True
    fresh = [msgs[0], {"role": "tool", "tool_name": "read_file", "content": "{}"}]
    assert agent._read_again_useful(fresh, sig, "read_file", {"path": "a.py"}) is False
    assert agent._read_again_useful(msgs, "run_command:{}", "run_command", {}) is False


def test_reread_useful_when_file_changed(tmp_path, monkeypatch) -> None:
    f = tmp_path / "a.py"
    f.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(agent.security, "resolve_path", lambda raw, **kw: f)
    sig = 'read_file:{"path": "a.py"}'
    msgs = [{"role": "tool", "tool_name": "read_file", "content": "{}", "_call_sig": sig, "_file_stamp": "1:1"}]
    assert agent._read_again_useful(msgs, sig, "read_file", {"path": "a.py"}) is True


def test_modified_file_read_is_kept_readable() -> None:
    msgs = []
    for name in ("f0.py", "f1.py", "f2.py"):
        msgs.append(
            {
                "role": "tool",
                "tool_name": "read_file",
                "_detail": name,
                "content": json.dumps({"ok": True, "summary": "Fichier lu", "output": "L" * 3000}),
            }
        )
    out = agent._compress_tool_history(msgs, keep_read_paths={"f2.py"})
    assert "L" * 200 not in out[0]["content"]
    assert "L" * 200 in out[2]["content"]


def test_lint_uses_ruff_errors_only(monkeypatch) -> None:
    captured = {}

    class _Res:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_which(name):
        return "C:/tools/ruff.EXE" if name.lower().startswith("ruff") else None

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _Res()

    monkeypatch.setattr(tools.shutil, "which", fake_which)
    monkeypatch.setattr(tools.subprocess, "run", fake_run)
    monkeypatch.setattr(tools.security, "rel_to_workspace", lambda p: "fake.py")
    res = tools.ToolExecutor._run_formatter_or_linter(None, "lint", Path("fake.py"))
    assert res["ok"] is True
    assert captured["cmd"][1:] == ["check", "--select", "E9,F", "--output-format", "concise", "fake.py"]


# --------------------------------------------------------------------------- Ollama options
def test_chat_payload_uses_low_temperature_for_tools(monkeypatch) -> None:
    client = OllamaClient()
    captured = {}

    class _Resp:
        status_code = 500
        text = "{}"

        def close(self):
            pass

    def fake_post(url, json=None, **kwargs):
        captured["payload"] = json
        return _Resp()

    monkeypatch.setattr(client, "_is_model_loaded", lambda: True)
    monkeypatch.setattr(ollama_module.requests, "post", fake_post)
    with pytest.raises(OllamaError):
        client._chat_stream_once(
            [{"role": "user", "content": "salut"}], [], threading.Event(), lambda d: None
        )
    opts = captured["payload"]["options"]
    assert opts["temperature"] == config.TEMPERATURE
    assert opts["temperature"] <= 0.3
    assert opts["presence_penalty"] == config.PRESENCE_PENALTY == 0.0
    assert opts["num_predict"] == config.NUM_PREDICT >= 2048


def test_periodic_unload_is_disabled_by_default() -> None:
    assert config.RELOAD_AFTER_LLM_CALLS == 0


def test_theme_specialties_appended_only_for_non_dark_themes() -> None:
    old = agent.get_active_theme()
    try:
        for theme, needle in (
            ("neon", "SPÉCIALITÉ DU MODE NÉON"),
            ("matrix", "SPÉCIALITÉ DU MODE MATRIX"),
            ("red", "SPÉCIALITÉ DU MODE ALERTE ROUGE"),
        ):
            agent.set_active_theme(theme)
            prompt = agent.build_system_prompt("(aucun)", "29/12/2026", "manuel")
            assert needle in prompt
        agent.set_active_theme("dark")
        dark_prompt = agent.build_system_prompt("(aucun)", "29/12/2026", "manuel")
        assert "SPÉCIALITÉ DU MODE" not in dark_prompt
        assert "NEXUS-Ω" in dark_prompt
    finally:
        agent.set_active_theme(old)


# --------------------------------------------------------------------------- projet de A à Z

def test_project_protocol_in_all_theme_prompts() -> None:
    old = agent.get_active_theme()
    try:
        for theme in ("dark", "neon", "matrix", "red"):
            agent.set_active_theme(theme)
            prompt = agent.build_system_prompt("(aucun)", "29/12/2026", "manuel")
            assert "PROJET DE A À Z" in prompt
            assert prompt.count("PROJET DE A À Z") == 1
    finally:
        agent.set_active_theme(old)


def test_project_completion_gates_require_change_and_tests() -> None:
    text = "Corrige panier.py et lance `python -m unittest -v`."
    issues = agent._task_completion_issues(text, files_modified=[], commands_executed=[])
    assert any("aucun fichier" in i for i in issues)
    no_tests = agent._task_completion_issues(
        "Corrige panier.py.",
        files_modified=["panier.py"],
        commands_executed=[],
        tests_available=True,
    )
    assert any("aucun test" in i for i in no_tests)
    ok = agent._task_completion_issues(
        "Corrige panier.py.",
        files_modified=["panier.py"],
        commands_executed=[{"command": "python -m unittest -v", "ok": True}],
        tests_available=True,
    )
    assert ok == []
    deleted = agent._task_completion_issues(
        "Nettoie le dossier workspace et supprime tmp.log.",
        files_modified=[],
        files_deleted=["tmp.log"],
        commands_executed=[],
    )
    assert deleted == []
    assert "aucun fichier" not in "\n".join(
        agent._task_completion_issues("Explique-moi un poème sur la mer.", files_modified=[])
    )


def test_delete_protection_requires_explicit_request() -> None:
    assert agent._protected_delete_block("clean the workspace folder", {"path": "docs"})
    assert agent._protected_delete_block("clean the workspace folder", {"path": "README.md"})
    assert agent._protected_delete_block("nettoie le projet", {"path": ".gitignore"})
    assert agent._protected_delete_block(
        "Nettoie le workspace sans toucher à README.md ni docs.", {"path": "README.md"}
    )
    assert agent._protected_delete_block("supprime README.md", {"path": "README.md"}) == ""
    assert agent._protected_delete_block("supprime le dossier docs", {"path": "docs"}) == ""
    assert agent._protected_delete_block("supprime tmp.log", {"path": "tmp.log"}) == ""


def test_protected_delete_is_not_executed_in_loop() -> None:
    executor = _FakeExecutor()
    turns = [
        (["Je supprime."], [{"function": {"name": "delete_path", "arguments": {"path": "docs"}}}], {}),
        (["Impossible sans demande explicite."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="clean the workspace folder")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert not any(c[0] == "delete_path" for c in executor.calls)
    assert "bloquée" in ctx.assistant_text.lower() or "bloquée" in str(svc.ollama.seen_messages[1])


def test_test_run_failure_tracked_then_cleared_after_fix() -> None:
    class _Exec(_FakeExecutor):
        def __init__(self):
            super().__init__()
            self.test_runs = 0

        def execute(self, name, args, ctx):
            if name == "run_command":
                self.calls.append((name, dict(args or {})))
                self.test_runs += 1
                if self.test_runs == 1:
                    return {
                        "ok": False, "exit_code": 1, "stdout": "FAILED (failures=1)",
                        "stderr": "", "summary": "Code de sortie 1",
                    }
                return {
                    "ok": True, "exit_code": 0, "stdout": "Ran 1 test OK",
                    "stderr": "", "summary": "Code de sortie 0",
                }
            return super().execute(name, args, ctx)

    executor = _Exec()
    cmd = {"function": {"name": "run_command", "arguments": {"command": "python -m unittest -v"}}}
    edit = {"function": {"name": "edit_file", "arguments": {"path": "panier.py", "old": "a", "new": "b"}}}
    plan_turn = (
        ["Je planifie."],
        [{"function": {"name": "update_plan", "arguments": {
            "steps": ["Lire panier.py", "Corriger le calcul", "Relancer les tests"], "done": 3,
        }}}],
        {},
    )
    turns = [
        plan_turn,
        (["Je teste."], [cmd], {}),
        (["Je corrige."], [edit], {}),
        (["Je relance."], [cmd], {}),
        (["Corrigé, tests OK."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="Corrige panier.py et lance `python -m unittest -v`.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert len([c for c in executor.calls if c[0] == "run_command"]) == 2
    assert ctx.meta_extra["tests_failed"] == 0
    assert ctx.meta_extra["tests_passed"] >= 1
    assert agent._test_failure_count({"stdout": "FAILED (failures=2)"}) == 2
    assert not agent._looks_like_test_run("run_command", {"command": "python app.py"})


def test_incomplete_project_is_not_declared_done() -> None:
    executor = _FakeExecutor()
    final = (["C'est fait."], [], {})
    svc = _make_svc(executor, [final] * 6, user_text="Corrige panier.py et lance `python -m unittest -v`.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert "Vérification incomplète" in ctx.assistant_text
    assert "aucun fichier" in ctx.assistant_text
    assert ctx.meta_extra["status"] == "failed"
    assert ctx.meta_extra["final_verification"] is False


def test_project_plan_must_be_detailed_and_fully_checked() -> None:
    assert any("aucun plan" in i for i in agent._project_plan_issues(None))
    assert any("trop court" in i for i in agent._project_plan_issues({"steps": ["a", "b"], "done": 2}))
    assert any("plan incomplet" in i for i in agent._project_plan_issues({"steps": ["a", "b", "c"], "done": 1}))
    assert agent._project_plan_issues({"steps": ["a", "b", "c"], "done": 3}) == []


def test_plan_is_enforced_before_other_tools() -> None:
    executor = _FakeExecutor()
    write = {"function": {"name": "write_file", "arguments": {"path": "main.py", "content": "x"}}}
    plan_short = {"function": {"name": "update_plan", "arguments": {"steps": ["Lire", "Corriger"], "done": 0}}}
    plan_ok = {"function": {"name": "update_plan", "arguments": {
        "steps": ["Lire main.py", "Corriger le bug", "Vérifier avec un test"], "done": 3,
    }}}
    turns = [
        (["J'écris."], [write], {}),
        (["Plan court."], [plan_short], {}),
        (["J'écris encore."], [write], {}),
        (["Plan complet."], [plan_ok], {}),
        (["J'écris."], [write], {}),
        (["Terminé."], [], {}),
    ]
    svc = _make_svc(executor, turns, user_text="Corrige main.py.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert len([c for c in executor.calls if c[0] == "write_file"]) == 1
    assert len(ctx.plan["steps"]) == 3 and ctx.plan["done"] == 3
    assert ctx.meta_extra["status"] == "terminé"
    # Les deux premières tentatives d'écriture ont reçu le refus « plan obligatoire ».
    refused = [
        m for call in svc.ollama.seen_messages for m in call
        if m.get("role") == "tool" and "Plan obligatoire" in str(m.get("content"))
    ]
    assert len(refused) >= 2


def test_incomplete_plan_blocks_final_answer() -> None:
    executor = _FakeExecutor()
    plan_partial = (
        ["Je planifie."],
        [{"function": {"name": "update_plan", "arguments": {
            "steps": ["Lire main.py", "Corriger le bug", "Vérifier"], "done": 1,
        }}}],
        {},
    )
    edit = (["Je corrige."], [{"function": {"name": "edit_file", "arguments": {"path": "main.py", "old": "a", "new": "b"}}}], {})
    final = (["Terminé."], [], {})
    svc = _make_svc(executor, [plan_partial, edit, final, final, final, final], user_text="Corrige main.py.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert "plan incomplet" in ctx.assistant_text
    assert ctx.meta_extra["status"] == "failed"
    assert ctx.meta_extra["final_verification"] is False


def test_post_edit_test_failure_then_pass_clears_counter(tmp_path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    (ws / "tests").mkdir(parents=True)
    (ws / "main.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "tests" / "test_main.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "WORKSPACE", ws)

    class _Exec(_FakeExecutor):
        def __init__(self):
            super().__init__()
            self.test_runs = 0

        def execute(self, name, args, ctx):
            if name == "run_python_file":
                self.calls.append((name, dict(args or {})))
                self.test_runs += 1
                if self.test_runs == 1:
                    return {"ok": False, "stdout": "", "stderr": "ImportError", "summary": "Échec — code de sortie 1"}
                return {"ok": True, "stdout": "OK", "summary": "Code de sortie 0"}
            return super().execute(name, args, ctx)

    executor = _Exec()
    plan_turn = (
        ["Je planifie."],
        [{"function": {"name": "update_plan", "arguments": {
            "steps": ["Lire main.py", "Corriger main.py", "Lancer les tests"], "done": 3,
        }}}],
        {},
    )
    edit = (["Je corrige."], [{"function": {"name": "edit_file", "arguments": {"path": "main.py", "old": "a", "new": "b"}}}], {})
    edit2 = (["Je corrige encore."], [{"function": {"name": "edit_file", "arguments": {"path": "main.py", "old": "c", "new": "d"}}}], {})
    final = (["Terminé, tests OK."], [], {})
    turns = [plan_turn, edit, edit2, final, final, final]
    svc = _make_svc(executor, turns, user_text="Corrige main.py et lance les tests.")
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert executor.test_runs == 2
    assert ctx.meta_extra["tests_failed"] == 0
    assert ctx.meta_extra["tests_passed"] == 1
    assert ctx.meta_extra["status"] == "terminé"
    assert "échouent" not in ctx.assistant_text


def test_run_python_file_imports_local_package(tmp_path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "pkg" / "mod.py").write_text("VALUE = 41\n", encoding="utf-8")
    (ws / "scripts").mkdir()
    (ws / "scripts" / "probe.py").write_text(
        "from pkg.mod import VALUE\nprint(VALUE + 1)\n", encoding="utf-8"
    )
    monkeypatch.setattr(config, "WORKSPACE", ws)

    class _Ctx:
        conversation_id = "conv1"
        cancel_event = threading.Event()

    executor = tools.ToolExecutor(None, None)
    result = executor._tool_run_python_file({"path": "scripts/probe.py"}, _Ctx())

    assert result["ok"] is True, result
    assert "42" in result["stdout"]


def test_invalid_tool_args_retry_adds_small_edit_hint() -> None:
    class _RetryOllama(_FakeOllama):
        def __init__(self):
            super().__init__([(["fini"], [], {})])
            self.retry_msgs = None

        def chat_stream(self, messages, tool_defs, cancel_event, on_delta, **kwargs):
            if self.calls == 0:
                self.calls += 1
                kwargs["on_retry"](
                    1,
                    "Détail : llama-server returned invalid tool call arguments for "
                    "edit_file: unexpected end of JSON input",
                )
                self.retry_msgs = kwargs["retry_messages"](1)
                return "Je relis.", [{"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}], {}
            return super().chat_stream(messages, tool_defs, cancel_event, on_delta, **kwargs)

    executor = _FakeExecutor()
    svc = _make_svc(executor, [])
    svc.ollama = _RetryOllama()
    ctx = agent.RunContext(svc, "run1", "conv1", threading.Event())
    svc._agent_loop(ctx)

    assert svc.ollama.retry_msgs is not None
    joined = " ".join(str(m.get("content") or "") for m in svc.ollama.retry_msgs)
    assert "JSON tronqué" in joined
    assert "old_text" in joined
