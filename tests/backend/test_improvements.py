"""Tests for the 50-improvement pass: batch edits, syntax guard, rename, tests,
dry-run simulation, project memory, bulk-delete block, auto rollback, replay."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import agent, config, security, tools  # noqa: E402
from backend.db import Database  # noqa: E402


class _Ctx:
    def __init__(self):
        self.conversation_id = "conv-test"
        self.run_id = "run-test"
        self.cancel_event = threading.Event()
        self.plan = None
        self.events: list[tuple[str, dict]] = []

    def request_approval(self, action):
        return True

    def emit(self, event_type, **payload):
        self.events.append((event_type, payload))

    def set_plan(self, plan):
        self.plan = plan
        self.emit("plan", plan=plan)


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "WORKSPACE", ws)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "desk.db")
    monkeypatch.setattr(config, "AUDIT_LOG", tmp_path / "logs" / "audit.jsonl")
    monkeypatch.setattr(config, "AUTO_APPROVE_MODE", True)
    return ws


def test_edit_files_batch_is_atomic(sandbox) -> None:
    (sandbox / "a.py").write_text("x = 1\n", encoding="utf-8")
    (sandbox / "b.py").write_text("y = 2\n", encoding="utf-8")
    executor = tools.ToolExecutor(None, None)
    ctx = _Ctx()
    res = executor.execute(
        "edit_files",
        {"edits": [
            {"path": "a.py", "old_text": "x = 1", "new_text": "x = 10"},
            {"path": "b.py", "old_text": "y = 2", "new_text": "y = 20"},
        ]},
        ctx,
    )
    assert res["ok"] is True
    assert sorted(res["paths"]) == ["a.py", "b.py"]
    assert (sandbox / "a.py").read_text(encoding="utf-8") == "x = 10\n"
    assert (sandbox / "b.py").read_text(encoding="utf-8") == "y = 20\n"

    bad = executor.execute(
        "edit_files",
        {"edits": [
            {"path": "a.py", "old_text": "x = 10", "new_text": "x = 11"},
            {"path": "b.py", "old_text": "introuvable", "new_text": "z"},
        ]},
        ctx,
    )
    assert bad["ok"] is False
    assert (sandbox / "a.py").read_text(encoding="utf-8") == "x = 10\n"


def test_edit_file_by_lines_returns_diff(sandbox) -> None:
    (sandbox / "m.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    executor = tools.ToolExecutor(None, None)
    res = executor.execute(
        "edit_file",
        {"path": "m.py", "start_line": 2, "end_line": 2, "new_text": "b = 20"},
        _Ctx(),
    )
    assert res["ok"] is True
    assert "b = 20" in (sandbox / "m.py").read_text(encoding="utf-8")
    assert "-b = 2" in res["diff"] and "+b = 20" in res["diff"]


def test_write_file_rejects_broken_python(sandbox) -> None:
    executor = tools.ToolExecutor(None, None)
    res = executor.execute("write_file", {"path": "broken.py", "content": "def f(:\n  pass\n"}, _Ctx())
    assert res["ok"] is False
    assert not (sandbox / "broken.py").exists()


def test_rename_symbol_only_renames_code_identifiers(sandbox) -> None:
    (sandbox / "mod.py").write_text(
        '"""old_fn docstring."""\n\n\ndef old_fn(x):\n    # old_fn comment\n    return old_fn_helper(x) if False else x\n\n\ns = "old_fn"\n',
        encoding="utf-8",
    )
    executor = tools.ToolExecutor(None, None)
    res = executor.execute("rename_symbol", {"old_name": "old_fn", "new_name": "new_fn"}, _Ctx())
    assert res["ok"] is True, res
    text = (sandbox / "mod.py").read_text(encoding="utf-8")
    assert "def new_fn(x):" in text
    assert '"old_fn"' in text
    assert "old_fn_helper" in text
    assert "# old_fn comment" in text


def test_run_tests_detects_and_runs_unittest(sandbox) -> None:
    (sandbox / "tests").mkdir()
    (sandbox / "tests" / "test_ok.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n",
        encoding="utf-8",
    )
    executor = tools.ToolExecutor(None, None)
    res = executor.run_tests(_Ctx())
    assert res["ok"] is True, res
    assert "Tests : OK" in res["summary"]

    (sandbox / "tests" / "test_ok.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_ko(self):\n        self.assertEqual(1, 2)\n",
        encoding="utf-8",
    )
    res = executor.run_tests(_Ctx())
    assert res["ok"] is False
    assert res["failures"] >= 1


def test_dry_run_simulates_without_side_effect(sandbox) -> None:
    (sandbox / "a.txt").write_text("salut", encoding="utf-8")
    executor = tools.ToolExecutor(None, None)
    executor.dry_run = True
    res = executor.execute("write_file", {"path": "a.txt", "content": "change"}, _Ctx())
    assert res["ok"] is True and res.get("dry_run") is True
    assert (sandbox / "a.txt").read_text(encoding="utf-8") == "salut"
    res2 = executor.execute("delete_path", {"path": "a.txt"}, _Ctx())
    assert res2.get("dry_run") is True
    assert (sandbox / "a.txt").exists()


def test_memory_is_scoped_per_project(sandbox, tmp_path) -> None:
    db = Database(str(tmp_path / "data" / "mem.db"))
    try:
        db.add_memory("global souvenir", project="")
        db.add_memory("souvenir projet A", project="projetA")
        db.add_memory("souvenir projet B", project="projetB")
        names_a = [m["text"] for m in db.list_memories(project="projetA")]
        assert "souvenir projet A" in names_a and "global souvenir" in names_a
        assert "souvenir projet B" not in names_a
        hits_b = [m["text"] for m in db.search_memories("souvenir", project="projetB")]
        assert "souvenir projet B" in hits_b and "souvenir projet A" not in hits_b
    finally:
        db.close()


def test_bulk_delete_block_needs_explicit_request(sandbox) -> None:
    big = sandbox / "gros"
    big.mkdir()
    for i in range(6):
        (big / f"f{i}.txt").write_text("x", encoding="utf-8")
    blocked = agent._protected_delete_block("Range le projet, supprime les fichiers inutiles.", {"path": "gros"})
    assert "bloquée" in blocked and "6 fichiers" in blocked

    allowed = agent._protected_delete_block("Supprime le dossier gros en entier stp.", {"path": "gros"})
    assert allowed == ""

    small = sandbox / "petit"
    small.mkdir()
    (small / "a.txt").write_text("x", encoding="utf-8")
    assert agent._protected_delete_block("Nettoie le dossier.", {"path": "petit"}) == ""


def test_auto_rollback_restores_previous_content(sandbox) -> None:
    target = sandbox / "calc.py"
    target.write_text("broken(\n", encoding="utf-8")
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._last_edit_content = {"calc.py": "x = 1\n"}
    ctx = _Ctx()
    assert svc._auto_rollback_edit("calc.py", ctx) is True
    assert target.read_text(encoding="utf-8") == "x = 1\n"
    assert any(ev_type == "run_notice" for ev_type, _ in ctx.events)


# --------------------------------------------------------------------------- replay without Ollama
class _ReplayOllama:
    def __init__(self, turns):
        self.turns = turns
        self.calls = 0
        self.seen_messages = []

    def chat_stream(self, messages, tool_defs, cancel_event, on_delta, **kwargs):
        turn = self.turns[min(self.calls, len(self.turns) - 1)]
        self.calls += 1
        self.seen_messages.append([dict(m) for m in messages])
        for d in turn.get("deltas") or []:
            on_delta(d)
        calls = []
        for tc in turn.get("tool_calls") or []:
            calls.append({"function": {"name": tc["name"], "arguments": tc["arguments"]}})
        return "".join(turn.get("deltas") or []), calls, dict(turn.get("stats") or {})

    def health(self):
        return {"ok": True, "model_present": True}

    def unload_model(self):
        return True

    def close_active_responses(self):
        pass


class _ReplayDb:
    def __init__(self, user_text):
        self._messages = [{"role": "user", "content": user_text}]

    def list_memories(self):
        return []

    def get_messages(self, cid):
        return list(self._messages)

    def get_conversation_row(self, cid):
        return {"id": cid, "title": "replay"}

    def add_mission_history(self, **kwargs):
        return True


class _ReplayExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, name, args, ctx):
        self.calls.append((name, dict(args or {})))
        if name in ("write_file", "edit_file", "edit_files"):
            return {"ok": True, "path": args.get("path"), "summary": "Fichier modifié"}
        if name == "read_file":
            return {"ok": True, "text": "a\n", "summary": "Lu"}
        if name == "lint_code":
            return {"ok": True, "summary": "Lint OK"}
        if name == "update_plan":
            plan = {"steps": list(args.get("steps") or []), "done": int(args.get("done") or 0)}
            if ctx is not None:
                ctx.set_plan(plan)
            return {"ok": True, "plan": plan, "summary": "Plan mis à jour"}
        return {"ok": True, "summary": "Terminé"}


def test_replay_fixture_runs_without_ollama(tmp_path, monkeypatch) -> None:
    import backend.audit as audit_mod

    monkeypatch.setattr(audit_mod, "log", lambda *a, **k: None)
    fixture = json.loads((Path(__file__).parent / "fixtures" / "replay_turns.json").read_text(encoding="utf-8"))
    svc = agent.AgentService.__new__(agent.AgentService)
    svc._auto_approve_mode = True
    svc._approvals = {}
    svc._approval_lock = threading.Lock()
    svc._lock = threading.RLock()
    svc._calls_since_unload = 0
    svc._unload_lock = threading.Lock()
    svc.db = _ReplayDb(fixture["user_text"])
    svc.docs = None
    svc.ollama = _ReplayOllama(fixture["turns"])
    svc.executor = _ReplayExecutor()
    svc._last_edit_content = {}
    ctx = agent.RunContext(svc, "run-replay", "conv-replay", threading.Event())
    svc._agent_loop(ctx)

    names = [c[0] for c in svc.executor.calls]
    assert names.count("update_plan") == 2
    assert "edit_file" in names
    assert "Terminé." in ctx.assistant_text
    assert svc.ollama.calls == len(fixture["turns"])
