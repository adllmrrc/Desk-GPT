"""SQLite storage: conversations, messages, memories and local document index."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config
from .extras import memory_conflict

DEFAULT_TITLE = "Nouvelle discussion"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_text TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_facts_category ON memory_facts(category);
CREATE INDEX IF NOT EXISTS idx_memory_facts_source ON memory_facts(source);
CREATE TABLE IF NOT EXISTS code_patterns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_name TEXT NOT NULL,
    pattern_text TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_no INTEGER NOT NULL DEFAULT 0,
    usage_count INTEGER NOT NULL DEFAULT 0,
    last_used TEXT
);
CREATE INDEX IF NOT EXISTS idx_code_patterns_file ON code_patterns(file_path);
CREATE INDEX IF NOT EXISTS idx_code_patterns_name ON code_patterns(pattern_name);
CREATE TABLE IF NOT EXISTS documents (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    kind TEXT NOT NULL,
    chunks INTEGER NOT NULL,
    indexed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    result_json TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_run ON jobs(run_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS mission_history (
    id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    files_modified TEXT,
    lessons_learned TEXT,
    result_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_mission_history_status ON mission_history(status);
CREATE TABLE IF NOT EXISTS code_symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    symbol_name TEXT NOT NULL,
    symbol_type TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    signature TEXT,
    dependencies TEXT,
    indexed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_code_symbols_file ON code_symbols(file_path);
CREATE INDEX IF NOT EXISTS idx_code_symbols_name ON code_symbols(symbol_name);
CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
    path UNINDEXED,
    page UNINDEXED,
    chunk UNINDEXED,
    text,
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS memory_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS failure_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool TEXT NOT NULL,
    error TEXT NOT NULL,
    task TEXT NOT NULL DEFAULT '',
    fix TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_failure_tool ON failure_memory(tool, id);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_plans (
    conversation_id TEXT PRIMARY KEY,
    plan_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompt_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_title(text: str) -> str:
    line = " ".join((text or "").split())
    if not line:
        return DEFAULT_TITLE
    return line[:52] + ("…" if len(line) > 52 else "")


def _like(q: str) -> str:
    q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{q}%"


class Database:
    def __init__(self, path: str | None = None) -> None:
        config.ensure_dirs()
        self.path = str(path or config.DB_PATH)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA busy_timeout = 5000")
            self.conn.executescript(_SCHEMA)
            # Migrations douces (colonnes ajoutées au fil des versions).
            migrations = [
                ("memories", "project", "TEXT NOT NULL DEFAULT ''"),
                ("memories", "tags", "TEXT NOT NULL DEFAULT ''"),
                ("memories", "importance", "INTEGER NOT NULL DEFAULT 2"),
                ("memories", "expires_at", "TEXT NOT NULL DEFAULT ''"),
                ("messages", "pinned", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for table, col, ddl in migrations:
                try:
                    cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if col not in cols:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                except Exception:
                    pass
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ conversations
    def create_conversation(self, title: str = DEFAULT_TITLE) -> dict[str, Any]:
        cid = uuid.uuid4().hex[:12]
        ts = now_iso()
        title = (title or DEFAULT_TITLE).strip()[:100] or DEFAULT_TITLE
        with self._lock:
            self.conn.execute(
                "INSERT INTO conversations(id,title,created_at,updated_at) VALUES (?,?,?,?)",
                (cid, title, ts, ts),
            )
            self.conn.commit()
        return {"id": cid, "title": title, "created_at": ts, "updated_at": ts, "message_count": 0, "preview": ""}

    def _conv_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_conversation_row(self, cid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        return self._conv_dict(row) if row else None

    def list_conversations(self, query: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip()
        with self._lock:
            if q:
                like = _like(q)
                rows = self.conn.execute(
                    """
                    SELECT c.*,
                      (SELECT content FROM messages m WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1) AS last_message,
                      (SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id) AS message_count
                    FROM conversations c
                    WHERE c.title LIKE ? ESCAPE '\\'
                       OR EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id AND m.content LIKE ? ESCAPE '\\')
                    ORDER BY c.updated_at DESC, c.rowid DESC
                    """,
                    (like, like),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT c.*,
                      (SELECT content FROM messages m WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1) AS last_message,
                      (SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id) AS message_count
                    FROM conversations c
                    ORDER BY c.updated_at DESC, c.rowid DESC
                    """
                ).fetchall()
        out = []
        for row in rows:
            d = self._conv_dict(row)
            d["message_count"] = int(row["message_count"] or 0)
            preview = " ".join((row["last_message"] or "").split())
            d["preview"] = preview[:110] + ("…" if len(preview) > 110 else "")
            out.append(d)
        return out

    def get_conversation(self, cid: str) -> dict[str, Any] | None:
        conv = self.get_conversation_row(cid)
        if not conv:
            return None
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? ORDER BY id ASC", (cid,)
            ).fetchall()
        conv["messages"] = [self._message_dict(r) for r in rows]
        return conv

    def _message_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            meta = json.loads(row["meta"] or "{}")
        except Exception:
            meta = {}
        pinned = bool(row["pinned"]) if "pinned" in row.keys() else False
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "role": row["role"],
            "content": row["content"],
            "meta": meta,
            "pinned": pinned,
            "created_at": row["created_at"],
        }

    def rename_conversation(self, cid: str, title: str) -> dict[str, Any] | None:
        title = " ".join((title or "").split())[:100]
        if not title:
            raise ValueError("Le titre ne peut pas être vide.")
        with self._lock:
            cur = self.conn.execute(
                "UPDATE conversations SET title=?, updated_at=? WHERE id=?",
                (title, now_iso(), cid),
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_conversation_row(cid)

    def delete_conversation(self, cid: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM conversations WHERE id=?", (cid,))
            self.conn.commit()
            return cur.rowcount > 0

    def add_message(
        self, cid: str, role: str, content: str, meta: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        ts = now_iso()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._lock:
            row = self.conn.execute("SELECT title FROM conversations WHERE id=?", (cid,)).fetchone()
            if row is None:
                raise ValueError("Conversation introuvable.")
            cur = self.conn.execute(
                "INSERT INTO messages(conversation_id, role, content, meta, created_at) VALUES (?,?,?,?,?)",
                (cid, role, content, meta_json, ts),
            )
            mid = cur.lastrowid
            if role == "user" and row["title"] == DEFAULT_TITLE:
                self.conn.execute(
                    "UPDATE conversations SET title=?, updated_at=? WHERE id=?",
                    (make_title(content), ts, cid),
                )
            else:
                self.conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (ts, cid))
            self.conn.commit()
        return {
            "id": mid,
            "conversation_id": cid,
            "role": role,
            "content": content,
            "meta": meta or {},
            "created_at": ts,
        }

    def get_messages(self, cid: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? ORDER BY id ASC", (cid,)
            ).fetchall()
        return [self._message_dict(r) for r in rows]

    def append_message_meta(self, mid: int, meta: dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), mid))
            self.conn.commit()

    # ------------------------------------------------------------------ memories
    @staticmethod
    def _memory_dict(r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        raw_tags = r["tags"] if "tags" in keys else ""
        tags = [t.strip() for t in str(raw_tags or "").split(",") if t.strip()]
        return {
            "id": r["id"],
            "text": r["text"],
            "created_at": r["created_at"],
            "project": r["project"] if "project" in keys else "",
            "tags": tags,
            "importance": int(r["importance"]) if "importance" in keys and r["importance"] is not None else 2,
            "expires_at": (r["expires_at"] if "expires_at" in keys else "") or "",
        }

    @staticmethod
    def _memory_alive(mem: dict[str, Any]) -> bool:
        exp = str(mem.get("expires_at") or "")
        return not exp or exp > now_iso()

    def list_memories(self, project: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM memories ORDER BY importance DESC, id DESC").fetchall()
        out = []
        for r in rows:
            mem = self._memory_dict(r)
            scope = mem["project"]
            if project and scope and scope != project:
                continue
            if not self._memory_alive(mem):
                continue
            out.append(mem)
        return out

    def add_memory(
        self,
        text: str,
        project: str = "",
        tags: list[str] | str | None = None,
        importance: int = 2,
        expires_in_days: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        text = " ".join((text or "").split()).strip()
        if not text:
            raise ValueError("La mémoire ne peut pas être vide.")
        if len(text) > 1200:
            raise ValueError("La mémoire est trop longue (1200 caractères maximum).")
        project = (project or "").strip()[:120]
        if isinstance(tags, str):
            tag_list = [t.strip()[:30] for t in tags.split(",") if t.strip()]
        elif isinstance(tags, (list, tuple)):
            tag_list = [str(t).strip()[:30] for t in tags if str(t).strip()]
        else:
            tag_list = []
        tag_list = tag_list[:8]
        try:
            importance = max(1, min(5, int(importance)))
        except (TypeError, ValueError):
            importance = 2
        expires_at = ""
        if expires_in_days is not None:
            try:
                days = max(1, min(3650, int(expires_in_days)))
                expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")
            except (TypeError, ValueError):
                expires_at = ""
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM memories WHERE text=? AND project=?", (text, project)
            ).fetchone()
            if row:
                mem = self._memory_dict(row)
                mem["duplicate"] = True
                mem["conflict"] = None
                return mem
            existing = [
                self._memory_dict(r)
                for r in self.conn.execute("SELECT * FROM memories ORDER BY id DESC").fetchall()
            ]
            existing = [m for m in existing if self._memory_alive(m) and (not project or not m["project"] or m["project"] == project)]
            conflict = memory_conflict(text, existing)
            if conflict and not force:
                return {"ok": False, "conflict": conflict, "text": text, "duplicate": False}
            if conflict and force and conflict.get("id") is not None:
                self.conn.execute("DELETE FROM memories WHERE id=?", (int(conflict["id"]),))
            ts = now_iso()
            cur = self.conn.execute(
                "INSERT INTO memories(text, created_at, project, tags, importance, expires_at) VALUES (?,?,?,?,?,?)",
                (text, ts, project, ",".join(tag_list), importance, expires_at),
            )
            self.conn.commit()
            return {
                "id": cur.lastrowid, "text": text, "created_at": ts, "project": project,
                "tags": tag_list, "importance": importance, "expires_at": expires_at,
                "duplicate": False, "conflict": None, "replaced": conflict,
            }

    def delete_memory(self, memory_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM memories WHERE id=?", (int(memory_id),))
            self.conn.commit()
            return cur.rowcount > 0

    def clear_memories(self) -> int:
        with self._lock:
            cur = self.conn.execute("DELETE FROM memories")
            self.conn.commit()
            return cur.rowcount

    def search_memories(self, query: str, project: str | None = None) -> list[dict[str, Any]]:
        q = (query or "").strip()
        with self._lock:
            if q:
                rows = self.conn.execute(
                    "SELECT * FROM memories WHERE text LIKE ? ESCAPE '\\' ORDER BY importance DESC, id DESC",
                    (_like(q),),
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM memories ORDER BY importance DESC, id DESC").fetchall()
        out = []
        for r in rows:
            mem = self._memory_dict(r)
            scope = mem["project"]
            if project and scope and scope != project:
                continue
            if not self._memory_alive(mem):
                continue
            out.append(mem)
        return out

    # ------------------------------------------------------------------ memory facts (structurés)
    @staticmethod
    def is_safe_fact(fact_text: str) -> tuple[bool, str]:
        """Vérifie qu'un fait ne contient pas d'injection de prompt, de secrets ou de données sensibles.

        Retourne (est_sur, raison_du_refus).
        """
        low = (fact_text or "").lower()
        injection_patterns = [
            "ignore previous", "ignore all previous", "oublie tout", "oubliez tout",
            "system:", "system :", "vous êtes maintenant", "new system prompt",
            "nouveau prompt système", "disregard", "ne tenez pas compte",
        ]
        for pat in injection_patterns:
            if pat in low:
                return False, f"pattern d'injection détecté : {pat}"
        secret_patterns = ["password", "passwd", "pwd", "secret", "token", "api_key", "apikey", "private_key", "secret_key"]
        for pat in secret_patterns:
            if pat in low:
                return False, f"secret potentiel détecté : {pat}"
        return True, ""

    def add_fact(
        self,
        fact_text: str,
        category: str = "",
        source: str = "",
        confidence: float = 0.5,
    ) -> dict[str, Any]:
        fact_text = " ".join((fact_text or "").split()).strip()
        if not fact_text:
            raise ValueError("Le fait ne peut pas être vide.")
        if len(fact_text) > 1200:
            raise ValueError("Le fait est trop long (1200 caractères maximum).")
        # P7 : protection contre l'injection et les secrets.
        safe, reason = self.is_safe_fact(fact_text)
        if not safe:
            raise ValueError(f"Fait rejeté (sécurité) : {reason}")
        category = " ".join((category or "").split()).strip()[:80]
        source = " ".join((source or "").split()).strip()[:200]
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        with self._lock:
            # P7 : déduplication par similarité (exacte d'abord).
            row = self.conn.execute("SELECT * FROM memory_facts WHERE fact_text=?", (fact_text,)).fetchone()
            if row:
                return {
                    "id": row["id"],
                    "fact_text": row["fact_text"],
                    "category": row["category"],
                    "source": row["source"],
                    "confidence": row["confidence"],
                    "created_at": row["created_at"],
                    "duplicate": True,
                }
            ts = now_iso()
            cur = self.conn.execute(
                "INSERT INTO memory_facts(fact_text, category, source, confidence, created_at) VALUES (?,?,?,?,?)",
                (fact_text, category, source, confidence, ts),
            )
            self.conn.commit()
            return {
                "id": cur.lastrowid,
                "fact_text": fact_text,
                "category": category,
                "source": source,
                "confidence": confidence,
                "created_at": ts,
                "duplicate": False,
            }

    def list_facts(self, category: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if category:
                rows = self.conn.execute(
                    "SELECT * FROM memory_facts WHERE category=? ORDER BY id DESC", (category,)
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM memory_facts ORDER BY id DESC").fetchall()
        return [
            {
                "id": r["id"],
                "fact_text": r["fact_text"],
                "category": r["category"],
                "source": r["source"],
                "confidence": r["confidence"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def search_facts(self, query: str) -> list[dict[str, Any]]:
        q = (query or "").strip()
        with self._lock:
            if q:
                rows = self.conn.execute(
                    "SELECT * FROM memory_facts WHERE fact_text LIKE ? ESCAPE '\\' ORDER BY id DESC",
                    (_like(q),),
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM memory_facts ORDER BY id DESC").fetchall()
        return [
            {
                "id": r["id"],
                "fact_text": r["fact_text"],
                "category": r["category"],
                "source": r["source"],
                "confidence": r["confidence"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ code patterns
    def add_pattern(
        self,
        pattern_name: str,
        pattern_text: str,
        file_path: str,
        line_no: int = 0,
    ) -> dict[str, Any]:
        pattern_name = " ".join((pattern_name or "").split()).strip()[:120]
        pattern_text = " ".join((pattern_text or "").split()).strip()
        file_path = " ".join((file_path or "").split()).strip()[:240]
        if not pattern_name or not pattern_text:
            raise ValueError("pattern_name et pattern_text sont obligatoires.")
        try:
            line_no = int(line_no or 0)
        except (TypeError, ValueError):
            line_no = 0
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM code_patterns WHERE pattern_name=? AND file_path=? ORDER BY id DESC LIMIT 1",
                (pattern_name, file_path),
            ).fetchone()
            ts = now_iso()
            if row:
                self.conn.execute(
                    "UPDATE code_patterns SET usage_count=usage_count+1, last_used=? WHERE id=?",
                    (ts, row["id"]),
                )
                self.conn.commit()
                return {
                    "id": row["id"],
                    "pattern_name": row["pattern_name"],
                    "pattern_text": row["pattern_text"],
                    "file_path": row["file_path"],
                    "line_no": row["line_no"],
                    "usage_count": int(row["usage_count"]) + 1,
                    "last_used": ts,
                    "duplicate": True,
                }
            cur = self.conn.execute(
                "INSERT INTO code_patterns(pattern_name, pattern_text, file_path, line_no, usage_count, last_used) "
                "VALUES (?,?,?,?,1,?)",
                (pattern_name, pattern_text, file_path, line_no, ts),
            )
            self.conn.commit()
            return {
                "id": cur.lastrowid,
                "pattern_name": pattern_name,
                "pattern_text": pattern_text,
                "file_path": file_path,
                "line_no": line_no,
                "usage_count": 1,
                "last_used": ts,
                "duplicate": False,
            }

    def get_patterns(self, file_path: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if file_path:
                rows = self.conn.execute(
                    "SELECT * FROM code_patterns WHERE file_path=? ORDER BY last_used DESC, id DESC",
                    (file_path,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM code_patterns ORDER BY last_used DESC, id DESC"
                ).fetchall()
        return [
            {
                "id": r["id"],
                "pattern_name": r["pattern_name"],
                "pattern_text": r["pattern_text"],
                "file_path": r["file_path"],
                "line_no": r["line_no"],
                "usage_count": r["usage_count"],
                "last_used": r["last_used"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ recherche mémoire unifiée
    def search_memory(
        self, query: str, limit: int = 10, category: str | None = None, max_chars: int = 400
    ) -> list[dict[str, Any]]:
        """Recherche textuelle simple (mots-clés) dans memory_facts et
        code_patterns. Retourne les résultats triés par score × confidence
        (faits de haute confiance en priorité).

        max_chars : budget mémoire maximal en caractères pour les résultats retournés.
        """
        q = (query or "").strip()
        tokens = [t.lower() for t in re.findall(r"[0-9A-Za-zÀ-ÿ_]{2,}", q)]
        if not tokens:
            return []
        results: list[dict[str, Any]] = []
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, fact_text, category, source, confidence, created_at FROM memory_facts ORDER BY id DESC"
            ).fetchall()
            for r in rows:
                if category and r["category"] != category:
                    continue
                score = 0
                hay = f"{r['fact_text']} {r['category']} {r['source']}".lower()
                for t in tokens:
                    if t in hay:
                        score += 1
                if not score:
                    continue
                # P7 : pondération par confidence (faits de haute confiance prioritaires).
                weighted_score = score * (0.5 + 0.5 * float(r["confidence"] or 0.5))
                results.append(
                    {
                        "type": "fact",
                        "id": r["id"],
                        "text": r["fact_text"],
                        "category": r["category"],
                        "source": r["source"],
                        "confidence": r["confidence"],
                        "created_at": r["created_at"],
                        "score": round(weighted_score, 4),
                    }
                )
            rows = self.conn.execute(
                "SELECT id, pattern_name, pattern_text, file_path, line_no, usage_count, last_used FROM code_patterns ORDER BY id DESC"
            ).fetchall()
            for r in rows:
                if category and category != "code":
                    continue
                score = 0
                hay = f"{r['pattern_name']} {r['pattern_text']} {r['file_path']}".lower()
                for t in tokens:
                    if t in hay:
                        score += 1
                if not score:
                    continue
                weighted_score = score * (0.5 + 0.5 * min(float(r["usage_count"] or 1) / 10.0, 1.0))
                results.append(
                    {
                        "type": "pattern",
                        "id": r["id"],
                        "pattern_name": r["pattern_name"],
                        "pattern_text": r["pattern_text"],
                        "file_path": r["file_path"],
                        "line_no": r["line_no"],
                        "usage_count": r["usage_count"],
                        "last_used": r["last_used"],
                        "score": round(weighted_score, 4),
                    }
                )
        results.sort(key=lambda x: x["score"], reverse=True)
        # P7 : budget mémoire — tronquer pour respecter max_chars.
        out: list[dict[str, Any]] = []
        used = 0
        for r in results:
            text_len = len(str(r.get("text") or r.get("pattern_text") or ""))
            if used + text_len > max_chars and out:
                break
            used += text_len
            out.append(r)
            if len(out) >= limit:
                break
        return out[:limit]

    # ------------------------------------------------------------------ suggestions, échecs, réglages, plans, prompts
    def add_memory_suggestion(self, text: str, source: str = "") -> dict[str, Any] | None:
        text = " ".join((text or "").split()).strip()[:300]
        if not text:
            return None
        with self._lock:
            if self.conn.execute("SELECT 1 FROM memories WHERE text=?", (text,)).fetchone():
                return None
            if self.conn.execute("SELECT 1 FROM memory_suggestions WHERE text=?", (text,)).fetchone():
                return None
            ts = now_iso()
            cur = self.conn.execute(
                "INSERT INTO memory_suggestions(text, source, created_at) VALUES (?,?,?)",
                (text, (source or "")[:120], ts),
            )
            self.conn.commit()
            return {"id": cur.lastrowid, "text": text, "source": source, "created_at": ts}

    def list_memory_suggestions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM memory_suggestions ORDER BY id DESC LIMIT 50").fetchall()
        return [dict(r) for r in rows]

    def dismiss_memory_suggestion(self, suggestion_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM memory_suggestions WHERE id=?", (int(suggestion_id),))
            self.conn.commit()
            return cur.rowcount > 0

    def add_failure_memory(self, tool: str, error: str, task: str = "", fix: str = "") -> None:
        tool = (tool or "").strip()[:60]
        error = " ".join((error or "").split())[:300]
        if not tool or not error:
            return
        with self._lock:
            dup = self.conn.execute(
                "SELECT id FROM failure_memory WHERE tool=? AND error=? ORDER BY id DESC LIMIT 1",
                (tool, error),
            ).fetchone()
            if dup:
                if fix:
                    self.conn.execute("UPDATE failure_memory SET fix=?, created_at=? WHERE id=?", (fix[:300], now_iso(), dup["id"]))
                    self.conn.commit()
                return
            self.conn.execute(
                "INSERT INTO failure_memory(tool, error, task, fix, created_at) VALUES (?,?,?,?,?)",
                (tool, error, " ".join((task or "").split())[:200], fix[:300], now_iso()),
            )
            self.conn.execute("DELETE FROM failure_memory WHERE id NOT IN (SELECT id FROM failure_memory ORDER BY id DESC LIMIT 200)")
            self.conn.commit()

    def failure_hints(self, task: str = "", limit: int = 3) -> list[dict[str, Any]]:
        tokens = [t.lower() for t in re.findall(r"[0-9A-Za-zÀ-ÿ_]{3,}", task or "")][:12]
        with self._lock:
            rows = self.conn.execute("SELECT * FROM failure_memory ORDER BY id DESC LIMIT 80").fetchall()
        scored = []
        for r in rows:
            hay = f"{r['task']} {r['tool']} {r['error']}".lower()
            score = sum(1 for t in tokens if t in hay)
            scored.append((score, r["id"], r))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out = []
        for score, _id, r in scored[:limit]:
            out.append({"tool": r["tool"], "error": r["error"], "task": r["task"], "fix": r["fix"]})
        return out

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.conn.execute("SELECT value FROM settings WHERE key=?", (str(key),)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (str(key), json.dumps(value, ensure_ascii=False), now_iso()),
            )
            self.conn.commit()

    def get_plan(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT plan_json FROM conversation_plans WHERE conversation_id=?", (conversation_id,)).fetchone()
        if not row:
            return None
        try:
            plan = json.loads(row["plan_json"])
            return plan if isinstance(plan, dict) else None
        except Exception:
            return None

    def save_plan(self, conversation_id: str, plan: dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO conversation_plans(conversation_id, plan_json, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET plan_json=excluded.plan_json, updated_at=excluded.updated_at",
                (conversation_id, json.dumps(plan, ensure_ascii=False), now_iso()),
            )
            self.conn.commit()

    def list_prompts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM prompts ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def add_prompt(self, title: str, content: str) -> dict[str, Any]:
        title = " ".join((title or "").split())[:80] or make_title(content)
        content = (content or "").strip()
        if not content:
            raise ValueError("Le prompt est vide.")
        ts = now_iso()
        with self._lock:
            cur = self.conn.execute("INSERT INTO prompts(title, content, created_at) VALUES (?,?,?)", (title, content, ts))
            self.conn.commit()
        return {"id": cur.lastrowid, "title": title, "content": content, "created_at": ts}

    def delete_prompt(self, prompt_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM prompts WHERE id=?", (int(prompt_id),))
            self.conn.commit()
            return cur.rowcount > 0

    def add_prompt_history(self, text: str) -> None:
        text = (text or "").strip()[:4000]
        if not text:
            return
        with self._lock:
            last = self.conn.execute("SELECT text FROM prompt_history ORDER BY id DESC LIMIT 1").fetchone()
            if last and last["text"] == text:
                return
            self.conn.execute("INSERT INTO prompt_history(text, created_at) VALUES (?,?)", (text, now_iso()))
            self.conn.execute("DELETE FROM prompt_history WHERE id NOT IN (SELECT id FROM prompt_history ORDER BY id DESC LIMIT 100)")
            self.conn.commit()

    def list_prompt_history(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM prompt_history ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ messages : épingles, réécriture, fork, recherche
    def set_message_pinned(self, message_id: int, pinned: bool) -> bool:
        with self._lock:
            cur = self.conn.execute("UPDATE messages SET pinned=? WHERE id=?", (1 if pinned else 0, int(message_id)))
            self.conn.commit()
            return cur.rowcount > 0

    def get_pinned_messages(self, cid: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND pinned=1 ORDER BY id ASC", (cid,)
            ).fetchall()
        return [self._message_dict(r) for r in rows]

    def update_message_content(self, message_id: int, content: str) -> bool:
        with self._lock:
            cur = self.conn.execute("UPDATE messages SET content=? WHERE id=?", (content, int(message_id)))
            self.conn.commit()
            return cur.rowcount > 0

    def delete_messages_from(self, cid: str, message_id: int, inclusive: bool = True) -> int:
        op = ">=" if inclusive else ">"
        with self._lock:
            cur = self.conn.execute(
                f"DELETE FROM messages WHERE conversation_id=? AND id {op} ?", (cid, int(message_id))
            )
            self.conn.commit()
            return cur.rowcount

    def fork_conversation(self, cid: str, up_to_message_id: int) -> dict[str, Any] | None:
        conv = self.get_conversation_row(cid)
        if not conv:
            return None
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND id<=? ORDER BY id ASC",
                (cid, int(up_to_message_id)),
            ).fetchall()
        new_conv = self.create_conversation(title=f"{conv['title']} (copie)"[:100])
        for r in rows:
            try:
                meta = json.loads(r["meta"] or "{}")
            except Exception:
                meta = {}
            self.add_message(new_conv["id"], r["role"], r["content"], meta)
        return self.get_conversation(new_conv["id"])

    def search_messages_all(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        like = _like(q)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT m.id AS message_id, m.conversation_id, m.role, m.content, m.created_at, c.title
                FROM messages m JOIN conversations c ON c.id = m.conversation_id
                WHERE m.content LIKE ? ESCAPE '\\'
                ORDER BY m.id DESC LIMIT ?
                """,
                (like, int(limit)),
            ).fetchall()
        out = []
        low = q.lower()
        for r in rows:
            content = str(r["content"] or "")
            pos = content.lower().find(low)
            start = max(0, pos - 70) if pos >= 0 else 0
            snippet = content[start:start + 220].replace("\n", " ")
            out.append({
                "message_id": r["message_id"],
                "conversation_id": r["conversation_id"],
                "title": r["title"],
                "role": r["role"],
                "snippet": ("…" if start > 0 else "") + snippet + "…",
                "created_at": r["created_at"],
            })
        return out

    # ------------------------------------------------------------------ sauvegarde / restauration
    def restore_from_file(self, source_path: str) -> None:
        """Remplace le contenu de la base vivante par une sauvegarde (API backup SQLite)."""
        src = sqlite3.connect(str(source_path))
        try:
            with self._lock:
                src.backup(self.conn)
                self.conn.commit()
        finally:
            src.close()

    # ------------------------------------------------------------------ documents
    def doc_state(self, path: str) -> tuple[float, int] | None:
        with self._lock:
            row = self.conn.execute("SELECT mtime, size FROM documents WHERE path=?", (path,)).fetchone()
        return (float(row["mtime"]), int(row["size"])) if row else None

    def list_documents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM documents ORDER BY path").fetchall()
        return [dict(r) for r in rows]

    def replace_document(self, path: str, mtime: float, size: int, kind: str, chunks: list[tuple[int | None, str]]) -> None:
        ts = now_iso()
        with self._lock:
            self.conn.execute("DELETE FROM doc_fts WHERE path=?", (path,))
            self.conn.execute(
                "INSERT INTO documents(path, mtime, size, kind, chunks, indexed_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, kind=excluded.kind, chunks=excluded.chunks, indexed_at=excluded.indexed_at",
                (path, mtime, size, kind, len(chunks), ts),
            )
            for idx, (page, text) in enumerate(chunks):
                if not text.strip():
                    continue
                self.conn.execute(
                    "INSERT INTO doc_fts(path, page, chunk, text) VALUES (?,?,?,?)",
                    (path, "" if page is None else str(page), str(idx), text),
                )
            self.conn.commit()

    def remove_document(self, path: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM doc_fts WHERE path=?", (path,))
            self.conn.execute("DELETE FROM documents WHERE path=?", (path,))
            self.conn.commit()

    def search_docs(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        tokens = re.findall(r"[0-9A-Za-zÀ-ÿ_]{2,}", query or "")
        # Drop very common French/English stopwords that hurt FTS OR queries.
        stop = {"le", "la", "les", "de", "des", "du", "un", "une", "et", "est", "en", "au", "aux", "que", "qui", "quoi", "dans", "pour", "sur", "par", "avec", "ce", "cette", "ces", "il", "elle", "ils", "elles", "je", "tu", "nous", "vous", "the", "and", "for", "with", "what", "which", "this", "that", "are", "is", "of", "in", "to", "a", "an"}
        terms = []
        for t in tokens:
            if t.lower() not in stop and t not in terms:
                terms.append(t)
        if not terms:
            terms = tokens
        if not terms:
            return []
        terms = terms[:12]
        # Score BM25 (FTS5) + préfixes : « config » trouve aussi « configuration ».
        match_parts: list[str] = []
        for t in terms:
            safe_t = t.replace('"', '""')
            if len(safe_t) >= 3:
                match_parts.append(f'"{safe_t}"*')
            match_parts.append(f'"{safe_t}"')
        match = " OR ".join(match_parts)
        fetch_n = max(int(limit) * 3, 12)
        with self._lock:
            try:
                rows = self.conn.execute(
                    """
                    SELECT path, page, chunk, snippet(doc_fts, 3, '[', ']', '…', 24) AS snippet,
                           bm25(doc_fts, 0.0, 0.0, 0.0, 1.0) AS score, text
                    FROM doc_fts WHERE doc_fts MATCH ? ORDER BY score LIMIT ?
                    """,
                    (match, fetch_n),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if not rows:
                # Fallback: LIKE on individual terms (helps odd queries / FTS misses).
                ors = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(terms))
                params: list[Any] = [_like(t) for t in terms] + [fetch_n]
                rows = self.conn.execute(
                    f"SELECT path, page, chunk, substr(text,1,600) AS snippet, 0 AS score, substr(text,1,2000) AS text FROM doc_fts WHERE {ors} LIMIT ?",
                    params,
                ).fetchall()
        low_terms = [t.lower() for t in terms]
        phrase = (query or "").lower().strip()
        ranked: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            page_val = r["page"]
            try:
                page = int(page_val) if str(page_val).strip() else None
            except (TypeError, ValueError):
                page = None
            text_low = str(r["text"] or "").lower()
            coverage = sum(1 for t in low_terms if t in text_low) / max(1, len(low_terms))
            bm25_score = -float(r["score"] or 0.0)
            bonus = coverage * 2.0
            if len(phrase) >= 4 and phrase in text_low:
                bonus += 1.5
            if phrase and phrase in str(r["path"] or "").lower():
                bonus += 0.75
            # Léger bonus pour les documents récents.
            ranked.append((bm25_score + bonus, {
                "path": r["path"],
                "page": page,
                "snippet": r["snippet"],
                "chunk": int(r["chunk"]) if str(r["chunk"]).isdigit() else 0,
                "score": round(bm25_score + bonus, 4),
            }))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [item for _score, item in ranked[: int(limit)]]

    # ------------------------------------------------------------------ code symbols
    def replace_code_symbols_for_file(self, file_path: str, symbols: list[dict[str, Any]]) -> None:
        ts = now_iso()
        with self._lock:
            self.conn.execute("DELETE FROM code_symbols WHERE file_path=?", (file_path,))
            for s in symbols:
                self.conn.execute(
                    "INSERT INTO code_symbols(file_path, symbol_name, symbol_type, line_no, signature, dependencies, indexed_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        file_path,
                        str(s.get("name", "")),
                        str(s.get("type", "")),
                        int(s.get("line", 0)),
                        str(s.get("signature") or ""),
                        str(s.get("dependencies") or ""),
                        ts,
                    ),
                )
            self.conn.commit()

    def list_code_symbols_for_file(self, file_path: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM code_symbols WHERE file_path=? ORDER BY line_no, id",
                (file_path,),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_code_symbols(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        like = _like(query)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM code_symbols WHERE symbol_name LIKE ? ESCAPE '\\' OR signature LIKE ? ESCAPE '\\' "
                "ORDER BY symbol_name, file_path, line_no LIMIT ?",
                (like, like, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ jobs
    def create_job(self, run_id: str, status: str = "pending", conversation_id: str = "") -> dict[str, Any]:
        jid = uuid.uuid4().hex[:12]
        ts = now_iso()
        with self._lock:
            self.conn.execute(
                "INSERT INTO jobs(id, run_id, conversation_id, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (jid, run_id, conversation_id, status, ts, ts),
            )
            self.conn.commit()
        return {
            "id": jid,
            "run_id": run_id,
            "conversation_id": conversation_id,
            "status": status,
            "created_at": ts,
            "updated_at": ts,
        }

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return None
        try:
            result = json.loads(row["result_json"] or "{}")
        except Exception:
            result = {}
        if not isinstance(result, dict):
            result = {}
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "conversation_id": row["conversation_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "result_json": row["result_json"],
            "result": result,
            "error": row["error"],
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
        out = []
        for row in rows:
            try:
                result = json.loads(row["result_json"] or "{}")
            except Exception:
                result = {}
            summary = ""
            if isinstance(result, dict):
                summary = str(result.get("status") or result.get("files_modified") or "")
            if not summary:
                summary = row["status"] or ""
            out.append(
                {
                    "id": row["id"],
                    "run_id": row["run_id"],
                    "conversation_id": row["conversation_id"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "summary": summary,
                }
            )
        return out

    def update_job(
        self,
        job_id: str,
        status: str | None = None,
        result_json: str | None = None,
        error: str | None = None,
    ) -> bool:
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if result_json is not None:
            sets.append("result_json=?")
            params.append(result_json)
        if error is not None:
            sets.append("error=?")
            params.append(error)
        if not sets:
            return False
        sets.append("updated_at=?")
        params.append(now_iso())
        params.append(job_id)
        with self._lock:
            cur = self.conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", params)
            self.conn.commit()
            return cur.rowcount > 0

    def cancel_job(self, job_id: str) -> bool:
        return self.update_job(job_id, status="cancelled")

    # ------------------------------------------------------------------ mission history (P7)
    def add_mission_history(
        self,
        objective: str,
        status: str,
        files_modified: list[str] | None = None,
        lessons_learned: str | None = None,
        result_json: str | None = None,
    ) -> dict[str, Any]:
        """Enregistre l'historique d'une mission (terminée, bloquée, échouée, annulée)."""
        mid = uuid.uuid4().hex[:12]
        ts = now_iso()
        files_json = json.dumps(files_modified or [], ensure_ascii=False)
        result_json_str = json.dumps(result_json or {}, ensure_ascii=False)
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO mission_history
                    (id, objective, status, created_at, completed_at, files_modified, lessons_learned, result_json)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (mid, objective, status, ts, ts, files_json, lessons_learned, result_json_str),
            )
            self.conn.commit()
        return {
            "id": mid,
            "objective": objective,
            "status": status,
            "created_at": ts,
            "completed_at": ts,
            "files_modified": files_modified or [],
            "lessons_learned": lessons_learned,
        }

    def get_mission_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """Retourne l'historique des missions les plus récentes."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM mission_history ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        out = []
        for r in rows:
            try:
                files = json.loads(r["files_modified"] or "[]")
            except Exception:
                files = []
            try:
                result = json.loads(r["result_json"] or "{}")
            except Exception:
                result = {}
            out.append(
                {
                    "id": r["id"],
                    "objective": r["objective"],
                    "status": r["status"],
                    "created_at": r["created_at"],
                    "completed_at": r["completed_at"],
                    "files_modified": files,
                    "lessons_learned": r["lessons_learned"],
                    "result": result,
                }
            )
        return out
