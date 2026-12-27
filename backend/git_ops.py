"""Git operations inside the workspace (status, diff, commit, revert)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any

from . import config, security

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_GIT_CANDIDATES = ["git.exe", "git"]
_TARGET_RE = re.compile(r"^(HEAD(~[0-9]+)?|[0-9a-fA-F]{7,40})$")
_IDENTITY = ["-c", "user.name=Desk GPT", "-c", "user.email=desk-gpt@local"]
_MAX_OUTPUT = 6000


def _git_exe() -> str:
    for name in _GIT_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    return "git"


def run_git(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONUTF8"] = "1"
    cmd = [_git_exe(), "-c", "core.quotepath=false", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(config.WORKSPACE),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError as exc:
        raise security.ToolError("Git n'est pas installé ou introuvable dans le PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise security.ToolError("La commande Git a dépassé le délai.") from exc


def _cap(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= _MAX_OUTPUT:
        return text
    return text[: _MAX_OUTPUT * 2 // 3] + "\n… [tronqué] …\n" + text[-_MAX_OUTPUT // 3 :]


def _ensure_repo() -> None:
    if not (config.WORKSPACE / ".git").exists():
        raise security.ToolError("Le dossier workspace n'est pas un dépôt Git (dossier .git absent).")
    res = run_git(["rev-parse", "--is-inside-work-tree"])
    if res.returncode != 0 or "true" not in res.stdout.lower():
        raise security.ToolError("Le dossier workspace n'est pas un dépôt Git valide.")


def _status_lines() -> list[str]:
    res = run_git(["status", "--porcelain"])
    if res.returncode != 0:
        raise security.ToolError(f"git status a échoué : {_cap(res.stderr or res.stdout)}")
    return [line for line in res.stdout.splitlines() if line.strip()]


def get_status() -> dict[str, Any]:
    _ensure_repo()
    branch = run_git(["status", "--short", "--branch"])
    log = run_git(["log", "-6", "--format=%h %s"])
    if branch.returncode != 0:
        raise security.ToolError(f"git status a échoué : {_cap(branch.stderr)}")
    text = _cap(branch.stdout)
    commits = _cap(log.stdout) if log.returncode == 0 else ""
    summary = "Dépôt Git propre" if not _status_lines() else f"{len(_status_lines())} modification(s) en attente"
    return {
        "ok": True,
        "summary": summary,
        "status": text,
        "recent_commits": commits,
        "text": f"Statut :\n{text}\n\nDerniers commits :\n{commits}",
    }


def get_diff(path: str = "") -> dict[str, Any]:
    _ensure_repo()
    args = ["diff", "--stat"]
    args_path: list[str] = []
    if path:
        p = security.resolve_path(path)
        rel = security.rel_to_workspace(p)
        if not rel or rel == ".":
            raise security.ToolError("Chemin invalide pour git diff.")
        args_path = ["--", rel]
    stat = run_git(args + args_path)
    diff = run_git(["diff"] + args_path)
    if diff.returncode != 0:
        raise security.ToolError(f"git diff a échoué : {_cap(diff.stderr)}")
    text = _cap((stat.stdout or "").strip() + "\n\n" + (diff.stdout or "").strip())
    if not (diff.stdout or "").strip():
        untracked = [line for line in _status_lines() if line.startswith("??")]
        if untracked:
            listing = ", ".join(line[3:].strip() for line in untracked[:20])
            text = "Aucune différence sur les fichiers suivis. Fichiers non suivis : " + listing
            summary = f"{len(untracked)} fichier(s) non suivi(s)"
        else:
            text = "Aucune différence : le dossier de travail est propre."
            summary = "Aucune différence"
    else:
        summary = "Différences Git récupérées"
    return {"ok": True, "summary": summary, "text": text}


def commit_preview(message: str) -> dict[str, Any]:
    _ensure_repo()
    message = (message or "").strip()
    if not message:
        raise security.ToolError("Le message de commit est vide.")
    if len(message) > 500:
        raise security.ToolError("Le message de commit est trop long (500 caractères maximum).")
    if "\n" in message:
        raise security.ToolError("Le message de commit doit tenir sur une seule ligne.")
    changed = _status_lines()
    if not changed:
        raise security.ToolError("Aucune modification à valider : le dossier de travail est propre.")
    files = [line[3:].strip() for line in changed]
    return {"message": message, "changed": changed, "files": files}


def commit(message: str) -> dict[str, Any]:
    preview = commit_preview(message)
    msg = preview["message"]
    add = run_git(["add", "-A"])
    if add.returncode != 0:
        raise security.ToolError(f"git add a échoué : {_cap(add.stderr or add.stdout)}")
    res = run_git([*_IDENTITY, "commit", "-m", msg])
    if res.returncode != 0:
        raise security.ToolError(f"git commit a échoué : {_cap(res.stderr or res.stdout)}")
    head = run_git(["log", "-1", "--format=%h %s"])
    head_txt = _cap(head.stdout)
    return {
        "ok": True,
        "summary": f"Commit créé : {head_txt}",
        "text": f"Commit créé : {head_txt}\n{_cap(res.stdout)}",
        "files": preview["files"],
    }


def commit_checkpoint(message: str) -> dict[str, Any]:
    """Commit l'état actuel des fichiers suivis comme un point de restauration.

    Retourne un dict {ok, skipped, hash, message, reason}. Ne lève jamais
    d'exception pour un cas "rien à committer" : le run ne doit pas échouer
    à cause d'un checkpoint. Utilise git add -u (fichiers suivis seulement) afin
    de ne pas embarquer de fichiers non suivis hors de propos.
    """
    _ensure_repo()
    message = (message or "Checkpoint Desk GPT").strip()
    if not message:
        message = "Checkpoint Desk GPT"
    if len(message) > 500:
        message = message[:500]
    stage = run_git(["add", "-u"])
    if stage.returncode != 0:
        return {"ok": False, "skipped": True, "hash": None, "message": message,
                "reason": f"git add -u a échoué : {_cap(stage.stderr or stage.stdout)}"}
    listed = run_git(["diff", "--cached", "--name-only"])
    if not listed.stdout.strip():
        return {"ok": True, "skipped": True, "hash": None, "message": message,
                "reason": "Aucune modification suivie à pointer."}
    res = run_git([*_IDENTITY, "commit", "-m", message])
    if res.returncode != 0:
        return {"ok": False, "skipped": True, "hash": None, "message": message,
                "reason": f"git commit a échoué : {_cap(res.stderr or res.stdout)}"}
    head = run_git(["rev-parse", "--short", "HEAD"])
    h = (head.stdout or "").strip()
    return {"ok": True, "skipped": False, "hash": h, "message": message,
            "reason": "Checkpoint créé."}


def revert_preview(target: str = "HEAD") -> dict[str, Any]:
    _ensure_repo()
    target = (target or "HEAD").strip()
    if not _TARGET_RE.match(target):
        raise security.ToolError("Cible de revert invalide. Utilisez HEAD, HEAD~1 ou un identifiant de commit.")
    dirty = _status_lines()
    if dirty:
        raise security.ToolError(
            "Le dossier de travail doit être propre avant d'annuler un commit. "
            f"Il reste {len(dirty)} modification(s) non validée(s)."
        )
    show = run_git(["log", "-1", "--format=%h %s", target])
    if show.returncode != 0:
        raise security.ToolError(f"Commit introuvable : {_cap(show.stderr)}")
    commit_line = _cap(show.stdout)
    parents = run_git(["rev-list", "--parents", "-n", "1", target])
    if parents.returncode == 0 and len(parents.stdout.split()) < 2:
        raise security.ToolError("Impossible d'annuler le commit initial : il n'a pas de commit parent.")
    return {"target": target, "commit": commit_line}


def revert(target: str = "HEAD") -> dict[str, Any]:
    preview = revert_preview(target)
    res = run_git([*_IDENTITY, "revert", "--no-edit", preview["target"]], timeout=60)
    if res.returncode != 0:
        try:
            run_git(["revert", "--abort"])
        except Exception:
            pass
        raise security.ToolError(
            "L'annulation du commit a échoué (conflit possible). "
            f"Le revert a été annulé automatiquement. Détail : {_cap(res.stderr or res.stdout)}"
        )
    return {
        "ok": True,
        "summary": f"Commit annulé : {preview['commit']}",
        "text": f"Commit {preview['target']} ({preview['commit']}) annulé par un nouveau commit revert.\n{_cap(res.stdout)}",
    }
