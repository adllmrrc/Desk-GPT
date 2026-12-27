"""Local document extraction and full-text index (PDF, notes, code)."""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from . import config, security
from .ast_indexer import ASTIndexer
from .db import Database

TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".rst", ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".json", ".html", ".htm", ".css", ".csv", ".yml", ".yaml", ".xml", ".ps1", ".sh", ".bat",
    ".cmd", ".sql", ".ini", ".cfg", ".java", ".c", ".cpp", ".h", ".log",
}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".pytest_cache"}
MAX_DOC_BYTES = 3_000_000
CHUNK_CHARS = 1800
CHUNK_OVERLAP = 200
MAX_PDF_PAGES = 300


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = _clean_text(text)
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + size)
        if end < n:
            cut = text.rfind("\n", start + int(size * 0.6), end)
            if cut > start:
                end = cut
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def extract_pdf(path: Path) -> list[tuple[int | None, str]]:
    reader = PdfReader(str(path))
    chunks: list[tuple[int | None, str]] = []
    pages = list(reader.pages)[:MAX_PDF_PAGES]
    for idx, page in enumerate(pages, start=1):
        try:
            raw = page.extract_text() or ""
        except Exception:
            raw = ""
        text = _clean_text(raw)
        if not text:
            continue
        for piece in _chunk_text(text):
            chunks.append((idx, piece))
    return chunks


def extract_text_file(path: Path) -> list[tuple[int | None, str]]:
    data = path.read_bytes()
    if b"\x00" in data[:4096]:
        raise ValueError("Fichier binaire")
    text = data.decode("utf-8-sig", errors="replace")
    return [(None, piece) for piece in _chunk_text(text)]


def extract_file(path: Path) -> tuple[str, list[tuple[int | None, str]]]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf", extract_pdf(path)
    return "text", extract_text_file(path)


class DocumentIndex:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.RLock()
        self._last_refresh = 0.0
        self._last_stats: dict[str, Any] = {"indexed": 0, "removed": 0, "total": 0}

    def _collect(self) -> list[tuple[str, Path, Any]]:
        ws = config.WORKSPACE
        files: list[tuple[str, Path, Any]] = []
        if not ws.exists():
            return files
        for path in ws.rglob("*"):
            try:
                if not path.is_file():
                    continue
                rel = path.relative_to(ws)
            except (OSError, ValueError):
                continue
            if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts):
                continue
            if path.suffix.lower() not in TEXT_EXTS and path.suffix.lower() != ".pdf":
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size > MAX_DOC_BYTES:
                continue
            files.append((rel.as_posix(), path, st))
        files.sort(key=lambda item: item[0])
        return files

    def refresh(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if not force and time.monotonic() - self._last_refresh < 1.0:
                return dict(self._last_stats)
            files = self._collect()
            seen: set[str] = set()
            indexed = 0
            changed = 0
            errors: list[str] = []
            for rel, path, st in files:
                seen.add(rel)
                try:
                    state = self.db.doc_state(rel)
                    if not force and state and abs(state[0] - st.st_mtime) < 1e-6 and state[1] == st.st_size:
                        indexed += 1
                        continue
                    kind, chunks = extract_file(path)
                    self.db.replace_document(rel, float(st.st_mtime), int(st.st_size), kind, chunks)
                    if path.suffix.lower() in self._CODE_EXTS:
                        try:
                            self.index_code_file(path)
                        except Exception:
                            pass
                    changed += 1
                    indexed += 1
                except Exception as exc:
                    errors.append(f"{rel}: {type(exc).__name__}")
            removed = 0
            for doc in self.db.list_documents():
                if doc["path"] not in seen:
                    self.db.remove_document(doc["path"])
                    try:
                        self.db.replace_code_symbols_for_file(doc["path"], [])
                    except Exception:
                        pass
                    removed += 1
            self._last_refresh = time.monotonic()
            self._last_stats = {
                "indexed": indexed,
                "changed": changed,
                "removed": removed,
                "total": len(seen),
                "errors": errors,
            }
            return dict(self._last_stats)

    def search(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        self.refresh()
        return self.db.search_docs(query, limit=limit)

    def list(self) -> list[dict[str, Any]]:
        self.refresh()
        return self.db.list_documents()

    _CODE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json", ".html", ".htm", ".css"}

    def index_code(self, path: str) -> dict[str, Any]:
        """Indexe les symboles de code d'un fichier ou d'un dossier (multi-langage)."""
        resolved = security.resolve_path(path, must_exist=True)
        if resolved.is_dir():
            return ASTIndexer(self.db).index_directory(resolved)
        return self.index_code_file(resolved)

    def ensure_code_index(self, root: Path) -> None:
        """(Ré)indexe les symboles de code sous root (fichier ou dossier du workspace)."""
        if root.is_file():
            if root.suffix.lower() in self._CODE_EXTS:
                try:
                    self.index_code_file(root)
                except Exception:
                    pass
            return
        if not root.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            for fname in sorted(filenames):
                if fname.startswith(".") or Path(fname).suffix.lower() not in self._CODE_EXTS:
                    continue
                try:
                    self.index_code_file(Path(dirpath) / fname)
                except Exception:
                    pass

    def index_code_file(self, path: str | Path) -> dict[str, Any]:
        """Indexe un seul fichier de code (multi-langage) : extrait ses symboles et les stocke.

        Python : AST avec lineno/end_lineno.
        JavaScript/TypeScript : fonctions, classes, imports/exports (regex).
        JSON : clés de premier niveau.
        HTML : balises avec id ou class identifiables.
        CSS : sélecteurs et blocs.
        """
        p = Path(path)
        if not p.is_absolute():
            p = security.resolve_path(str(p), must_exist=True)
        ext = p.suffix.lower()
        rel = security.rel_to_workspace(p)

        # Supprime les anciens symboles de ce fichier avant réindexation.
        try:
            self.db.conn.execute("DELETE FROM code_symbols WHERE file_path=?", (rel,))
            self.db.conn.commit()
        except Exception:
            pass

        symbols: list[dict[str, Any]] = []

        if ext == ".py":
            try:
                indexer = ASTIndexer(self.db)
                res = indexer.index_file(p)
                if res.get("ok"):
                    symbols = self.db.list_code_symbols_for_file(rel)
                    return {"ok": True, "indexed": 1, "symbols": len(symbols), "file": rel, "language": "python"}
                return {"ok": False, "indexed": 0, "symbols": 0, "file": rel, "reason": res.get("reason", "unknown")}
            except SyntaxError as exc:
                return {"ok": False, "indexed": 0, "symbols": 0, "file": rel, "reason": f"syntax_error: {exc}"}
        elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            symbols = self._extract_js_symbols(p)
        elif ext == ".json":
            symbols = self._extract_json_symbols(p)
        elif ext in (".html", ".htm"):
            symbols = self._extract_html_symbols(p)
        elif ext == ".css":
            symbols = self._extract_css_symbols(p)
        else:
            return {"ok": False, "indexed": 0, "symbols": 0, "file": rel, "reason": f"unsupported extension: {ext}"}

        try:
            self.db.replace_code_symbols_for_file(rel, symbols)
        except Exception:
            pass
        return {"ok": True, "indexed": 1, "symbols": len(symbols), "file": rel, "language": ext.lstrip(".")}

    # ------------------------------------------------------------------ extracteurs multi-langage
    @staticmethod
    def _extract_js_symbols(path: Path) -> list[dict[str, Any]]:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        lines = source.splitlines()
        symbols: list[dict[str, Any]] = []
        for i, line in enumerate(lines, start=1):
            stripped = line.strip()
            m = re.match(r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", stripped)
            if m:
                symbols.append({"name": m.group(1), "type": "function", "line": i, "signature": stripped[:120], "dependencies": ""})
                continue
            m = re.match(r"^(?:export\s+)?class\s+([A-Za-z_$][\w$]*)", stripped)
            if m:
                symbols.append({"name": m.group(1), "type": "class", "line": i, "signature": stripped[:120], "dependencies": ""})
                continue
            m = re.match(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", stripped)
            if m:
                symbols.append({"name": m.group(1), "type": "variable", "line": i, "signature": stripped[:120], "dependencies": ""})
                continue
            m = re.match(r"^import\s+.*\sfrom\s+['\"]([^'\"]+)['\"]", stripped)
            if m:
                symbols.append({"name": m.group(1), "type": "import", "line": i, "signature": stripped[:120], "dependencies": m.group(1)})
                continue
        return symbols

    @staticmethod
    def _extract_json_symbols(path: Path) -> list[dict[str, Any]]:
        import json as _json
        try:
            data = _json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return []
        symbols: list[dict[str, Any]] = []
        if isinstance(data, dict):
            for i, key in enumerate(list(data.keys())[:50], start=1):
                symbols.append({"name": key, "type": "key", "line": i, "signature": f"{key}: ...", "dependencies": ""})
        return symbols

    @staticmethod
    def _extract_html_symbols(path: Path) -> list[dict[str, Any]]:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        symbols: list[dict[str, Any]] = []
        for i, line in enumerate(source.splitlines(), start=1):
            stripped = line.strip()
            m = re.match(r"<\s*([A-Za-z][\w-]*)\b[^>]*\bid=['\"]([^'\"]+)['\"]", stripped)
            if m:
                symbols.append({"name": m.group(2), "type": "element", "line": i, "signature": stripped[:120], "dependencies": m.group(1)})
                continue
            m = re.match(r"<\s*([A-Za-z][\w-]*)\b[^>]*\bclass=['\"]([^'\"]+)['\"]", stripped)
            if m:
                symbols.append({"name": m.group(2), "type": "element_class", "line": i, "signature": stripped[:120], "dependencies": m.group(1)})
        return symbols

    @staticmethod
    def _extract_css_symbols(path: Path) -> list[dict[str, Any]]:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        symbols: list[dict[str, Any]] = []
        for i, line in enumerate(source.splitlines(), start=1):
            stripped = line.strip()
            m = re.match(r"^([.#]?[A-Za-z_][\w-]*(?:[ ,>+~][.#]?[A-Za-z_][\w-]*)*)\s*\{", stripped)
            if m:
                symbols.append({"name": m.group(1), "type": "selector", "line": i, "signature": stripped[:120], "dependencies": ""})
        return symbols

    def index_incremental(self, path: str | None = None) -> dict[str, Any]:
        """Ré-indexe uniquement les fichiers modifiés (mtime/size) depuis la dernière indexation.

        Si path est donné, ne traite que ce fichier/dossier et ne supprime que les
        entrées de ce périmètre. Sinon, parcourt tout le workspace.
        Retourne {indexed, changed, removed, total, errors}.
        """
        with self._lock:
            indexed = 0
            changed = 0
            removed = 0
            errors: list[str] = []
            seen: set[str] = set()

            files: list[tuple[str, Path, Any]] = []
            if path:
                resolved = security.resolve_path(path, must_exist=True)
                if resolved.is_dir():
                    for p in resolved.rglob("*"):
                        try:
                            if not p.is_file():
                                continue
                            # Valide chaque fichier individuellement avec resolve_path.
                            security.resolve_path(str(p), must_exist=True)
                            rel = p.relative_to(config.WORKSPACE)
                        except (OSError, ValueError):
                            continue
                        if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts):
                            continue
                        if p.suffix.lower() not in TEXT_EXTS and p.suffix.lower() != ".pdf":
                            continue
                        try:
                            st = p.stat()
                        except OSError:
                            continue
                        if st.st_size > MAX_DOC_BYTES:
                            continue
                        files.append((rel.as_posix(), p, st))
                    files.sort(key=lambda item: item[0])
                else:
                    try:
                        rel = resolved.relative_to(config.WORKSPACE)
                    except ValueError:
                        return {"indexed": 0, "changed": 0, "removed": 0, "total": 0, "errors": ["chemin hors workspace"]}
                    try:
                        st = resolved.stat()
                    except OSError:
                        st = None
                    if st:
                        files = [(rel.as_posix(), resolved, st)]
            else:
                files = self._collect()

            for rel, p, st in files:
                seen.add(rel)
                try:
                    state = self.db.doc_state(rel)
                    if state and abs(state[0] - st.st_mtime) < 1e-6 and state[1] == st.st_size:
                        indexed += 1
                        continue
                    kind, chunks = extract_file(p)
                    self.db.replace_document(rel, float(st.st_mtime), int(st.st_size), kind, chunks)
                    changed += 1
                    indexed += 1
                except Exception as exc:
                    errors.append(f"{rel}: {type(exc).__name__}")

            # Supprimer les entrées obsolètes UNIQUEMENT pour le périmètre indexé.
            for rel in seen:
                try:
                    if not self.db.doc_state(rel):
                        self.db.remove_document(rel)
                        removed += 1
                except Exception:
                    pass

            return {
                "indexed": indexed,
                "changed": changed,
                "removed": removed,
                "total": len(seen),
                "errors": errors,
            }

    def search_symbols(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Recherche des symboles de code par nom ou signature."""
        with self._lock:
            return self.db.search_code_symbols(query, limit=limit)

    def get_dependency_map(self, file_path: str) -> dict[str, Any]:
        """Retourne les dépendances (imports) d'un fichier à partir des symboles indexés."""
        resolved = security.resolve_path(file_path, must_exist=False)
        rel = security.rel_to_workspace(resolved)
        with self._lock:
            rows = self.db.conn.execute(
                "SELECT symbol_name, symbol_type, signature, dependencies, line_no FROM code_symbols WHERE file_path=? ORDER BY line_no",
                (rel,),
            ).fetchall()
        deps = []
        for r in rows:
            deps.append(
                {
                    "symbol": r["symbol_name"],
                    "type": r["symbol_type"],
                    "signature": r["signature"],
                    "line_no": r["line_no"],
                    "dependencies": r["dependencies"],
                }
            )
        return {"file": rel, "dependencies": deps}

    def get_referencing_files(self, symbol_name: str, limit: int = 10) -> list[dict[str, Any]]:
        """Retourne les fichiers qui référencent un symbole donné.

        Évite les correspondances partielles incorrectes (ex: "init" ne doit pas
        correspondre à "initialization"). Distingue les définitions des références.
        Retourne des fichiers uniques avec leurs références.
        """
        results: list[dict[str, Any]] = []
        seen_files: set[str] = set()
        with self._lock:
            rows = self.db.conn.execute(
                "SELECT file_path, symbol_name, signature, line_no, dependencies FROM code_symbols ORDER BY file_path, line_no"
            ).fetchall()
        for r in rows:
            file_path = r["file_path"]
            signature = r["signature"] or ""
            dependencies = r["dependencies"] or ""
            # Correspondance exacte du symbole dans la signature ou les dépendances,
            # avec délimiteurs de mot pour éviter les correspondances partielles.
            def _matches(text: str) -> bool:
                return re.search(rf"(?:^|[^\w]){re.escape(symbol_name)}(?:[^\w]|$)", text) is not None

            if _matches(signature) or _matches(dependencies):
                if file_path not in seen_files:
                    seen_files.add(file_path)
                    results.append(
                        {
                            "file": file_path,
                            "symbol": r["symbol_name"],
                            "signature": signature,
                            "line_no": r["line_no"],
                            "type": "reference",
                        }
                    )
                if len(results) >= limit:
                    break
        return results
