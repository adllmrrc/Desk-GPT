"""Tests vague 4 : helpers purs, outils (patch, documents), sécurité, DB."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import config, extras, security, tools  # noqa: E402
from backend.db import Database  # noqa: E402


class _Ctx:
    def __init__(self):
        self.conversation_id = "conv-v4"
        self.run_id = "run-v4"
        self.cancel_event = threading.Event()

    def request_approval(self, action):
        return True

    def emit(self, *_a, **_k):
        pass

    def set_plan(self, plan):
        self.plan = plan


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


def test_repair_json_and_redaction() -> None:
    assert extras.repair_json('```json\n{"a": 1, "b": [1, 2,],}\n```') == {"a": 1, "b": [1, 2]}
    assert extras.repair_json('{"x": "ok"') == {"x": "ok"}
    assert extras.repair_json("pas du json") is None
    raw = "token=sk-abcdef1234567890 et api_key: supersecret123 et ghp_abcdefghijklmnopqrstuvwx"
    masked = extras.redact_secrets(raw)
    assert "sk-abcdef1234567890" not in masked
    assert "supersecret123" not in masked
    assert "ghp_abcdefghijklmnopqrstuvwx" not in masked
    assert extras.looks_secret_name(".env") is True
    assert extras.looks_secret_name("README.md") is False


def test_extract_test_failures_and_csv() -> None:
    out = "tests/test_a.py::test_ok PASSED\nFAILED tests/test_a.py::test_bad - AssertionError: 1 != 2\n1 failed, 2 passed"
    fails = extras.extract_test_failures(out)
    assert "test_bad" in fails
    csv_text = extras.make_csv_text([["nom", "age"], ["Ana", 3]])
    assert csv_text.splitlines()[0].startswith("nom")
    assert "Ana" in csv_text


def test_apply_unified_diff_and_patch_tool(sandbox) -> None:
    (sandbox / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    patch = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )
    executor = tools.ToolExecutor(None, None)
    res = executor.execute("apply_patch", {"path": "calc.py", "patch": patch}, _Ctx())
    assert res["ok"] is True
    assert res["added"] == 1 and res["removed"] == 1
    assert "return a + b" in (sandbox / "calc.py").read_text(encoding="utf-8")
    bad, info = extras.apply_unified_diff("x = 1\n", "@@ -1,1 +1,1 @@\n-y = 2\n+y = 3\n")
    assert bad is None and info.get("error")


def test_create_document_tool(sandbox) -> None:
    executor = tools.ToolExecutor(None, None)
    ctx = _Ctx()
    pdf = executor.execute("create_document", {"format": "pdf", "path": "rapport", "title": "Rapport", "content": "Bonjour"}, ctx)
    assert pdf["ok"] is True
    assert (sandbox / "rapport.pdf").read_bytes().startswith(b"%PDF")
    csv_res = executor.execute("create_document", {"format": "csv", "path": "data.csv", "rows": [["a", "b"], [1, 2]]}, ctx)
    assert csv_res["ok"] is True
    assert "a" in (sandbox / "data.csv").read_text(encoding="utf-8")


def test_hard_block_reason() -> None:
    assert security.hard_block_reason("shutdown /s /t 0")
    assert security.hard_block_reason("format c: /q")
    assert security.hard_block_reason("reg add HKLM\\Software\\Test")
    assert security.hard_block_reason("diskpart /s script.txt")
    assert security.hard_block_reason("git push --force origin main")
    assert security.hard_block_reason("git status") is None


def test_allowed_dirs_roundtrip(tmp_path) -> None:
    before = security.get_allowed_dirs()
    try:
        outside = tmp_path / "ailleurs"
        outside.mkdir()
        configured = security.set_allowed_dirs([str(outside)])
        assert any("ailleurs" in d for d in configured)
    finally:
        security.set_allowed_dirs(before)


def test_db_memory_conflict_tags_and_suggestions(sandbox) -> None:
    db = Database()
    first = db.add_memory("Je préfère le bleu", tags="perso, ui", importance=4, expires_in_days=30)
    assert first.get("id") and not first.get("conflict")
    assert "perso" in first["tags"] and "ui" in first["tags"]
    assert first["importance"] == 4
    assert first["expires_at"]
    conflict = db.add_memory("Je préfère le rouge")
    assert conflict.get("ok") is False
    assert conflict.get("conflict")
    forced = db.add_memory("Je préfère le rouge", force=True)
    assert forced.get("id") and not forced.get("conflict")
    texts = [m["text"] for m in db.list_memories()]
    assert "Je préfère le rouge" in texts
    assert "Je préfère le bleu" not in texts
    dup = db.add_memory("Je préfère le rouge")
    assert dup.get("duplicate") is True

    sug = db.add_memory_suggestion("Le projet utilise pytest pour les tests", "test")
    assert sug and sug.get("id")
    listed = db.list_memory_suggestions()
    assert any(int(s["id"]) == int(sug["id"]) for s in listed)
    assert db.dismiss_memory_suggestion(int(sug["id"])) is True
    assert not any(int(s["id"]) == int(sug["id"]) for s in db.list_memory_suggestions())
    db.conn.close()


def test_db_pins_rewind_fork_and_search(sandbox) -> None:
    db = Database()
    conv = db.create_conversation("Test vague 4")
    cid = conv["id"]
    m1 = db.add_message(cid, "user", "Premier message sur les tomates")
    m2 = db.add_message(cid, "assistant", "Réponse au sujet des tomates")
    m3 = db.add_message(cid, "user", "Question sur les carottes")
    assert db.set_message_pinned(m1["id"], True) is True
    pinned = db.get_pinned_messages(cid)
    assert len(pinned) == 1 and pinned[0]["id"] == m1["id"]

    results = db.search_messages_all("tomates")
    assert any(r["conversation_id"] == cid for r in results)

    forked = db.fork_conversation(cid, m2["id"])
    assert forked and len(forked["messages"]) == 2

    deleted = db.delete_messages_from(cid, m3["id"], inclusive=True)
    assert deleted == 1
    assert [m["id"] for m in db.get_conversation(cid)["messages"]] == [m1["id"], m2["id"]]

    db.set_setting("permission_level", "total")
    assert db.get_setting("permission_level") == "total"
    db.save_plan(cid, {"steps": ["a", "b"], "done": 1})
    assert db.get_plan(cid)["steps"] == ["a", "b"]
    p = db.add_prompt("Mon prompt", "Fais un plan court")
    assert p["id"] and db.list_prompts()[0]["title"] == "Mon prompt"
    db.add_prompt_history("Fais un plan court")
    assert db.list_prompt_history()[0]["text"] == "Fais un plan court"
    assert db.delete_prompt(p["id"]) is True
    db.conn.close()


def test_bm25_search_docs(sandbox) -> None:
    db = Database()
    with db._lock:
        db.conn.execute(
            "INSERT INTO doc_fts(path, page, chunk, text) VALUES (?,?,?,?)",
            ("guide.md", "", 0, "Installation du serveur Ollama sur le port 11435 avec configuration locale"),
        )
        db.conn.execute(
            "INSERT INTO doc_fts(path, page, chunk, text) VALUES (?,?,?,?)",
            ("autre.md", "", 0, "Recette de cuisine aux pommes"),
        )
        db.conn.commit()
    hits = db.search_docs("configuration locale")
    assert hits and hits[0]["path"] == "guide.md"
    prefix_hits = db.search_docs("configur")
    assert any(h["path"] == "guide.md" for h in prefix_hits)
    db.conn.close()


def test_profile_facts_and_conflict_helper() -> None:
    facts = extras.extract_profile_facts("Je m'appelle Camille et je préfère des réponses courtes.")
    assert any("Camille" in f for f in facts)
    conflict = extras.memory_conflict("Je préfère le rouge", [{"id": 3, "text": "Je préfère le bleu"}])
    assert conflict and conflict["id"] == 3
    assert extras.memory_conflict("Je préfère le bleu", [{"id": 3, "text": "Je préfère le bleu"}]) is None
