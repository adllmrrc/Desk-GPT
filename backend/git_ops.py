"""Git operations inside the workspace (status, diff, commit, revert)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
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
        if not found:
            continue
        # Git for Windows place un petit lanceur dans cmd\ (et bin\) qui démarre
        # le vrai git.exe en sous-processus. Si Python tue le lanceur au timeout,
        # le vrai git peut rester vivant, garder les pipes ouverts et bloquer
        # subprocess.run() pour toujours. On préfère donc le binaire réel.
        if os.name == "nt":
            try:
                p = Path(found)
                if p.name.lower() == "git.exe":
                    real = p.parent.parent / "mingw64" / "bin" / "git.exe"
                    if real.is_file():
                        return str(real)
            except Exception:
                pass
        return found
    return "git"


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def run_git(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONUTF8"] = "1"
    cmd = [_git_exe(), "-c", "core.quotepath=false", *args]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(config.WORKSPACE),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError as exc:
        raise security.ToolError("Git n'est pas installé ou introuvable dans le PATH.") from exc
    except OSError as exc:
        raise security.ToolError(f"Impossible de lancer Git : {exc}") from exc
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # Tue tout l'arbre (taskkill /T) puis relit la sortie avec un délai
        # borné : jamais de communicate() sans limite qui bloquerait le run.
        _kill_tree(proc)
        try:
            out_b, err_b = proc.communicate(timeout=2)
        except Exception:
            out_b = exc.output or b""
            err_b = exc.stderr or b""
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        raise security.ToolError("La commande Git a dépassé le délai.") from exc
    return subprocess.CompletedProcess(
        cmd,
        proc.returncode,
        (out_b or b"").decode("utf-8", errors="replace"),
        (err_b or b"").decode("utf-8", errors="replace"),
    )


def _cap(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= _MAX_OUTPUT:
        return text
    return text[: _MAX_OUTPUT * 2 // 3] + "\n… [tronqué] …\n" + text[-_MAX_OUTPUT // 3 :]


def _ensure_repo(timeout: int = 30) -> None:
    if not (config.WORKSPACE / ".git").exists():
        raise security.ToolError("Le dossier workspace n'est pas un dépôt Git (dossier .git absent).")
    res = run_git(["rev-parse", "--is-inside-work-tree"], timeout=timeout)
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


def commit_checkpoint(message: str, timeout: int = 30) -> dict[str, Any]:
    """Commit l'état actuel des fichiers suivis comme un point de restauration.

    Retourne un dict {ok, skipped, hash, message, reason}. Ne lève jamais
    d'exception pour un cas "rien à committer" : le run ne doit pas échouer
    à cause d'un checkpoint. Utilise git add -u (fichiers suivis seulement) afin
    de ne pas embarquer de fichiers non suivis hors de propos.
    """
    _ensure_repo(timeout=timeout)
    message = (message or "Checkpoint Desk GPT").strip()
    if not message:
        message = "Checkpoint Desk GPT"
    if len(message) > 500:
        message = message[:500]
    stage = run_git(["add", "-u"], timeout=timeout)
    if stage.returncode != 0:
        return {"ok": False, "skipped": True, "hash": None, "message": message,
                "reason": f"git add -u a échoué : {_cap(stage.stderr or stage.stdout)}"}
    listed = run_git(["diff", "--cached", "--name-only"], timeout=timeout)
    if not listed.stdout.strip():
        return {"ok": True, "skipped": True, "hash": None, "message": message,
                "reason": "Aucune modification suivie à pointer."}
    res = run_git([*_IDENTITY, "commit", "-m", message], timeout=timeout)
    if res.returncode != 0:
        return {"ok": False, "skipped": True, "hash": None, "message": message,
                "reason": f"git commit a échoué : {_cap(res.stderr or res.stdout)}"}
    head = run_git(["rev-parse", "--short", "HEAD"], timeout=timeout)
    h = (head.stdout or "").strip()
    return {"ok": True, "skipped": False, "hash": h, "message": message,
            "reason": "Checkpoint créé."}


def restore_checkpoint(target: str) -> dict[str, Any]:
    """Restaure les fichiers suivis d'un checkpoint (sans toucher aux fichiers plus récents)."""
    target = (target or "").strip()
    if not re.match(r"^[0-9a-fA-F]{4,40}$", target):
        raise security.ToolError("Identifiant de checkpoint invalide.")
    kind = run_git(["cat-file", "-t", target])
    if kind.returncode != 0 or kind.stdout.strip() != "commit":
        raise security.ToolError("Checkpoint introuvable dans l'historique Git.")
    anc = run_git(["merge-base", "--is-ancestor", target, "HEAD"])
    if anc.returncode != 0:
        raise security.ToolError("Ce checkpoint n'appartient pas à l'historique actuel du workspace.")
    listed = run_git(["ls-tree", "-r", "--name-only", target])
    if listed.returncode != 0:
        raise security.ToolError(f"Lecture du checkpoint impossible : {_cap(listed.stderr)}")
    files = [ln.strip() for ln in listed.stdout.splitlines() if ln.strip()]
    diff = run_git(["diff", "--name-only", target, "--", "."])
    changed = {ln.strip() for ln in (diff.stdout or "").splitlines() if ln.strip()}
    if not changed and not any(not (config.WORKSPACE / f).exists() for f in files):
        return {"ok": True, "restored": [], "summary": "Workspace déjà identique au checkpoint."}
    restored: list[str] = []
    failed: list[str] = []
    for rel in files:
        try:
            in_ckpt_gone = not (config.WORKSPACE / rel).exists()
            if rel not in changed and not in_ckpt_gone:
                continue
            show = run_git(["show", f"{target}:{rel}"])
            if show.returncode != 0:
                failed.append(rel)
                continue
            path = security.resolve_path(rel, must_exist=False, for_write=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(show.stdout, encoding="utf-8", newline="\n")
            restored.append(rel)
        except Exception:
            failed.append(rel)
    return {
        "ok": not failed,
        "checkpoint": target,
        "restored": restored,
        "failed": failed,
        "summary": f"Checkpoint {target} restauré ({len(restored)} fichier(s))." + (f" {len(failed)} échec(s)." if failed else ""),
    }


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
