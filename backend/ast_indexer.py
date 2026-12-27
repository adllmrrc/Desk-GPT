"""Indexeur AST Python : extrait les symboles (def/class/import) et les stocke dans SQLite."""
from __future__ import annotations

import ast
import logging
import os
from pathlib import Path
from typing import Any

from . import security
from .db import Database

logger = logging.getLogger(__name__)

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", "dist", "build"}


class ASTIndexer:
    """Parcourt les fichiers .py et indexe leurs symboles dans la table code_symbols."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ---------------------------------------------------------------- public
    def index_file(self, path: str | Path) -> dict[str, Any]:
        """Indexe un seul fichier .py : extrait ses symboles et les stocke."""
        p = Path(path)
        if not p.is_absolute():
            p = security.resolve_path(str(p), must_exist=True)
        if p.suffix.lower() != ".py":
            return {"ok": False, "indexed": 0, "symbols": 0, "reason": "not a Python file"}
        try:
            source = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning("Impossible de lire %s : %s", p, exc)
            return {"ok": False, "indexed": 0, "symbols": 0, "error": str(exc)}
        try:
            tree = ast.parse(source, filename=str(p))
        except SyntaxError as exc:
            logger.warning("Syntaxe invalide dans %s : %s", p, exc)
            return {"ok": False, "indexed": 0, "symbols": 0, "reason": "syntax_error"}
        symbols = self._extract(tree)
        rel = security.rel_to_workspace(p)
        self.db.replace_code_symbols_for_file(rel, symbols)
        return {"ok": True, "indexed": 1, "symbols": len(symbols), "file": rel}

    def index_directory(self, path: str | Path) -> dict[str, Any]:
        """Indexe récursivement tous les fichiers .py d'un dossier."""
        p = Path(path)
        if not p.is_absolute():
            p = security.resolve_path(str(p), must_exist=True)
        if not p.is_dir():
            return {"ok": False, "indexed": 0, "symbols": 0, "reason": "not a directory"}
        indexed = 0
        symbols = 0
        errors = 0
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
            for fname in sorted(filenames):
                if not fname.endswith(".py") or fname.startswith("."):
                    continue
                res = self.index_file(Path(dirpath) / fname)
                if res.get("ok"):
                    indexed += 1
                    symbols += int(res.get("symbols", 0))
                else:
                    errors += 1
        return {"ok": True, "indexed": indexed, "symbols": symbols, "errors": errors}

    def search_symbols(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Recherche des symboles par nom ou signature dans l'index."""
        return self.db.search_code_symbols(query, limit=limit)

    def get_symbols_in_file(self, path: str | Path) -> list[dict[str, Any]]:
        """Retourne tous les symboles indexés d'un fichier."""
        p = Path(path)
        if not p.is_absolute():
            p = security.resolve_path(str(p), must_exist=True)
        rel = security.rel_to_workspace(p)
        return self.db.list_code_symbols_for_file(rel)

    # ---------------------------------------------------------------- extraction
    def _extract(self, tree: ast.AST) -> list[dict[str, Any]]:
        symbols: list[dict[str, Any]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append(
                    {
                        "name": node.name,
                        "type": "function",
                        "line": node.lineno,
                        "end_line": getattr(node, "end_lineno", node.lineno),
                        "signature": f"def {node.name}({', '.join(a.arg for a in node.args.args)})",
                        "dependencies": self._called_names(node),
                    }
                )
            elif isinstance(node, ast.ClassDef):
                bases = ", ".join(self._base_name(b) for b in node.bases)
                symbols.append(
                    {
                        "name": node.name,
                        "type": "class",
                        "line": node.lineno,
                        "end_line": getattr(node, "end_lineno", node.lineno),
                        "signature": f"class {node.name}" + (f"({bases})" if bases else ""),
                        "dependencies": bases,
                    }
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    symbols.append(
                        {
                            "name": alias.name,
                            "type": "import",
                            "line": node.lineno,
                            "signature": f"import {alias.name}"
                            + (f" as {alias.asname}" if alias.asname else ""),
                            "dependencies": alias.name,
                        }
                    )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                names = ", ".join(a.name for a in node.names)
                symbols.append(
                    {
                        "name": module,
                        "type": "import_from",
                        "line": node.lineno,
                        "signature": f"from {module} import {names}",
                        "dependencies": names,
                    }
                )
        symbols.sort(key=lambda s: s["line"])
        return symbols

    @staticmethod
    def _called_names(node: ast.AST) -> str:
        names: list[str] = []
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                func = child.func
                if isinstance(func, ast.Name):
                    names.append(func.id)
                elif isinstance(func, ast.Attribute):
                    names.append(func.attr)
        return ", ".join(dict.fromkeys(names))

    @staticmethod
    def _base_name(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return "?"
