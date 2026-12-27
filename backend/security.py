"""Workspace sandboxing and risk checks."""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import config


class ToolError(Exception):
    """A clean, user-readable tool error."""


class CancelledRun(Exception):
    """Raised when the user presses Stop or closes the app during a run."""


_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WRITE_BLOCKED_FIRST = {".git"}


def _is_under(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


# Mode auto : accès complet au disque (comme un agent autonome). En mode manuel,
# tous les chemins restent limités au dossier workspace.
_FULL_ACCESS = False


def set_full_access(enabled: bool) -> None:
    global _FULL_ACCESS
    _FULL_ACCESS = bool(enabled)


def is_full_access() -> bool:
    return _FULL_ACCESS


def _protected_write_dirs() -> list[Path]:
    """Dossiers critiques qu'un outil d'écriture/suppression ne peut jamais viser lui-même."""
    home = Path.home()
    anchor = Path(home.anchor)
    protected: list[Path] = [config.WORKSPACE, config.ROOT, home, anchor]
    win = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if win:
        protected.append(Path(win))
    for sub in ("Desktop", "Documents", "Downloads", "OneDrive"):
        protected.append(home / sub)
    for name in ("Users", "Windows", "Program Files", "Program Files (x86)", "ProgramData"):
        protected.append(anchor / name)
    out: list[Path] = []
    for p in protected:
        try:
            out.append(p.resolve(strict=False))
        except OSError:
            pass
    return out


def _is_protected_write(resolved: Path) -> bool:
    r = os.path.normcase(str(resolved)).rstrip("\\/")
    for p in _protected_write_dirs():
        pn = os.path.normcase(str(p)).rstrip("\\/")
        if pn and (r == pn or pn.startswith(r + os.sep)):
            return True
    return False


def resolve_path(rel: str | None, *, must_exist: bool = False, for_write: bool = False) -> Path:
    """Resolve a path inside the workspace sandbox. Reject anything that escapes it."""
    raw = (rel or ".").strip() if isinstance(rel, str) else "."
    if "\x00" in raw:
        raise ToolError("Chemin invalide.")
    raw = raw.replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    # Les résumés d'outils affichent « workspace/... » : on accepte ce préfixe
    # pour que le modèle puisse réutiliser tel quel un chemin qu'il a reçu.
    low = raw.lower()
    if low in ("workspace", "workspace/"):
        raw = "."
    elif low.startswith("workspace/"):
        raw = raw[len("workspace/"):]
    ws = config.WORKSPACE.resolve()
    if _FULL_ACCESS:
        expanded = os.path.expanduser(raw) if raw.startswith("~") else raw
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = ws / expanded
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise ToolError("Chemin invalide.") from exc
        if for_write and _is_protected_write(resolved):
            raise ToolError("Écriture refusée : dossier protégé (racine, dossier utilisateur, workspace ou système).")
        if must_exist and not resolved.exists():
            raise ToolError(f"Fichier ou dossier introuvable : {display_path(resolved)}")
        return resolved

    if raw.startswith("/") or raw.startswith("//") or _DRIVE_RE.match(raw) or raw.startswith("~"):
        raise ToolError("Les chemins doivent être relatifs (pas de chemin absolu).")

    resolved = (ws / raw).resolve(strict=False)
    if not _is_under(resolved, ws):
        raise ToolError("Accès refusé : ce chemin sort du dossier workspace.")

    rel_posix = resolved.relative_to(ws).as_posix()
    first = rel_posix.split("/", 1)[0]
    if for_write and (resolved == ws or first in _WRITE_BLOCKED_FIRST):
        raise ToolError("Écriture refusée à la racine ou dans .git.")
    if must_exist and not resolved.exists():
        raise ToolError(f"Fichier ou dossier introuvable : {rel_posix}")
    return resolved


def rel_to_workspace(path: Path) -> str:
    """Return a path relative to workspace, or to project root if outside workspace."""
    resolved = path.resolve()
    ws = config.WORKSPACE.resolve()
    try:
        return resolved.relative_to(ws).as_posix()
    except ValueError:
        pass
    root = config.ROOT.resolve()
    try:
        return "root/" + resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def display_path(path: Path) -> str:
    rel = rel_to_workspace(path)
    if rel.startswith("root/") or _DRIVE_RE.match(rel) or rel.startswith("/"):
        return rel
    return f"workspace/{rel}" if rel != "." else "workspace"


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} octets"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} Ko"
    return f"{n / (1024 * 1024):.1f} Mo"


def command_risks(command: str) -> list[str]:
    """Return human-readable risk tags for a shell command."""
    c = command.lower()
    risks: list[str] = []

    def hit(pattern: str) -> bool:
        return re.search(pattern, c, flags=re.IGNORECASE) is not None

    if hit(r"\b(pip3?|uv\s+pip|npm|pnpm|yarn|winget|choco|scoop|gem|cargo|go)\b[^\n]*\b(install|add|get)\b") or hit(r"\b(msiexec|apt(-get)?\s+install)\b"):
        risks.append("Installation de logiciel")
    if hit(r"\b(rm|rmdir|del|erase|remove-item|ri|rd|shred|format|shutdown|restart-computer|reg\s+delete|takeown|icacls)\b") or hit(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|push)\b"):
        risks.append("Suppression ou opération destructive")
    if hit(r"\b(curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm|ssh|scp|ftp|sftp|nc|ncat|telnet|npm\s+publish)\b"):
        risks.append("Accès réseau depuis la commande")
    if hit(r"\b(runas|set-executionpolicy|net\s+user|reg\s+add)\b") or hit(r"start-process[^\n]*-verb\s+['\"]?runas"):
        risks.append("Droits administrateur ou modification système")
    if hit(r"(^|[\s\"'=])([a-z]:[\\/]|\\\\)") or hit(r"\.\.[\\/]"):
        risks.append("Chemins hors workspace possibles")
    return risks


def has_high_risk(command: str) -> bool:
    return bool(command_risks(command))
