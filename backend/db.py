"""SQLite storage: conversations, messages, memories and local document index."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from . import config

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
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "role": row["role"],
            "content": row["content"],
            "meta": meta,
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
    def list_memories(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM memories ORDER BY id DESC").fetchall()
        return [{"id": r["id"], "text": r["text"], "created_at": r["created_at"]} for r in rows]

    def add_memory(self, text: str) -> dict[str, Any]:
        text = " ".join((text or "").split()).strip()
        if not text:
            raise ValueError("La mémoire ne peut pas être vide.")
        if len(text) > 1200:
            raise ValueError("La mémoire est trop longue (1200 caractères maximum).")
        with self._lock:
            row = self.conn.execute("SELECT * FROM memories WHERE text=?", (text,)).fetchone()
            if row:
                return {"id": row["id"], "text": row["text"], "created_at": row["created_at"], "duplicate": True}
            ts = now_iso()
            cur = self.conn.execute("INSERT INTO memories(text, created_at) VALUES (?,?)", (text, ts))
            self.conn.commit()
            return {"id": cur.lastrowid, "text": text, "created_at": ts, "duplicate": False}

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

    def search_memories(self, query: str) -> list[dict[str, Any]]:
        q = (query or "").strip()
        with self._lock:
            if q:
                rows = self.conn.execute(
                    "SELECT * FROM memories WHERE text LIKE ? ESCAPE '\\' ORDER BY id DESC",
                    (_like(q),),
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM memories ORDER BY id DESC").fetchall()
        return [{"id": r["id"], "text": r["text"], "created_at": r["created_at"]} for r in rows]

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
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        with self._lock:
            try:
                rows = self.conn.execute(
                    """
                    SELECT path, page, chunk, snippet(doc_fts, 3, '[', ']', '…', 24) AS snippet, bm25(doc_fts) AS score
                    FROM doc_fts WHERE doc_fts MATCH ? ORDER BY bm25(doc_fts) LIMIT ?
                    """,
                    (match, int(limit)),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if not rows:
                # Fallback: LIKE on individual terms (helps odd queries / FTS misses).
                ors = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(terms))
                params: list[Any] = [_like(t) for t in terms] + [int(limit)]
                rows = self.conn.execute(
                    f"SELECT path, page, chunk, substr(text,1,600) AS snippet, 0 AS score FROM doc_fts WHERE {ors} LIMIT ?",
                    params,
                ).fetchall()
        results = []
        for r in rows:
            page_val = r["page"]
            try:
                page = int(page_val) if str(page_val).strip() else None
            except (TypeError, ValueError):
                page = None
            results.append(
                {
                    "path": r["path"],
                    "page": page,
                    "snippet": r["snippet"],
                    "chunk": int(r["chunk"]) if str(r["chunk"]).isdigit() else 0,
                }
            )
        return results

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
