"""Desk GPT backend process: JSON-lines protocol over stdin/stdout (no HTTP server)."""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Allow running as a script: python backend/server.py
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "backend"

from . import audit, config, extras, git_ops, security  # noqa: E402
from . import agent as agent_module  # noqa: E402
from .agent import AgentService  # noqa: E402
from .db import Database  # noqa: E402
from .docs import DocumentIndex  # noqa: E402
from .ollama import OllamaClient  # noqa: E402

# ------------------------------------------------------------------ system prompt (P11)
_SYSTEM_PROMPT_PATH = None  # set lazily to avoid circular import at module load
_SYSTEM_PROMPT_ORIGINAL_PATH = None  # backup of the original NEXUS-Ω prompt


def _system_prompt_paths() -> tuple[str, str]:
    """Chemins du prompt actif (prompt normal ou prompt du thème Dark)."""
    global _SYSTEM_PROMPT_PATH, _SYSTEM_PROMPT_ORIGINAL_PATH
    _SYSTEM_PROMPT_PATH = str(agent_module.active_system_prompt_path())
    _SYSTEM_PROMPT_ORIGINAL_PATH = _SYSTEM_PROMPT_PATH + ".nexus-omega.original"
    return _SYSTEM_PROMPT_PATH, _SYSTEM_PROMPT_ORIGINAL_PATH


def _estimate_tokens(text: str) -> int:
    """Estime le nombre de tokens (approximation : ~4 caractères par token)."""
    return max(1, len(text) // 4)


def _atomic_write(path: str, content: str) -> None:
    """Écriture atomique : écrit dans un fichier temporaire puis renomme."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.replace(tmp, path)


def _ensure_original_backup() -> None:
    """Conserve une copie immuable du prompt original NEXUS-Ω s'il n'existe pas déjà."""
    prompt_path, original_path = _system_prompt_paths()
    if not os.path.exists(original_path) and os.path.exists(prompt_path):
        shutil.copy2(prompt_path, original_path)


class Backend:
    def __init__(self) -> None:
        config.ensure_dirs()
        self.db = Database()
        self.docs = DocumentIndex(self.db)
        self.ollama = OllamaClient()
        self.agent = AgentService(self.db, self.docs, self.ollama, self.emit_event)
        self._write_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._health_cache: dict[str, Any] | None = None
        self._health_at = 0.0
        self._bench_proc: subprocess.Popen[bytes] | None = None
        self._bench_task = ""
        # Mode approbation : False = manuel (confirmation systématique + bac à sable),
        # True = auto (tous les outils sans modale + accès complet au disque).
        self._auto_approve_mode = bool(config.AUTO_APPROVE_MODE)
        self._stop_event = threading.Event()
        # Réglages persistants : modèle, niveau de permission, pas à pas, dossiers autorisés.
        try:
            saved_model = str(self.db.get_setting("model", "") or "").strip()
            if saved_model:
                self.ollama.model = saved_model
                config.MODEL = saved_model
            saved_level = str(self.db.get_setting("permission_level", "") or "").strip()
            if saved_level:
                self.agent.set_permission_level(saved_level)
            elif self._auto_approve_mode:
                self.agent.set_permission_level("total")
            self._auto_approve_mode = self.agent.is_auto_approve_mode()
            if "step_by_step" in (self.db.get_setting("step_by_step", None),) and self.db.get_setting("step_by_step", None) is not None:
                self.agent.set_step_by_step(bool(self.db.get_setting("step_by_step", False)))
            saved_dirs = self.db.get_setting("allowed_dirs", None)
            if isinstance(saved_dirs, list):
                security.set_allowed_dirs(saved_dirs)
            elif config.ALLOWED_DIRS:
                security.set_allowed_dirs(config.ALLOWED_DIRS)
        except Exception as exc:
            audit.log("settings_load_error", error=str(exc))
        try:
            # Indexation incrémentale au démarrage : seuls les fichiers modifiés sont relus.
            stats = self.docs.refresh(force=False)
            audit.log("app_started", version=config.APP_VERSION, docs=stats.get("total", 0), model=self.ollama.model, level=self.agent.get_permission_level())
        except Exception as exc:
            audit.log("app_start_error", error=str(exc))
        # Threads d'arrière-plan : surveillance des fichiers, préchauffage, reprise au démarrage.
        self._start_watcher()
        self._start_prewarm()
        self._start_auto_resume()

    # ------------------------------------------------------------------ helpers / threads d'arrière-plan
    def _run_badge(self, job: dict[str, Any]) -> str:
        st = str(job.get("status") or "")
        summary = str(job.get("summary") or "")
        if st in ("pending", "running"):
            return "en cours"
        if st == "failed":
            return "échoué"
        if st == "cancelled":
            return "annulé"
        if st == "interrupted":
            return "interrompu"
        if summary == "en cours":
            return "à vérifier"
        if summary == "failed":
            return "échoué"
        return "terminé"

    def _start_watcher(self) -> None:
        if not getattr(config, "FILE_WATCHER", True):
            return
        skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".desk-jobs"}

        def signature() -> str:
            ws = config.WORKSPACE
            if not ws.exists():
                return ""
            latest = 0.0
            count = 0
            try:
                for dirpath, dirnames, filenames in os.walk(ws):
                    dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
                    for fname in filenames:
                        if fname.startswith("."):
                            continue
                        count += 1
                        try:
                            latest = max(latest, os.path.getmtime(os.path.join(dirpath, fname)))
                        except OSError:
                            pass
            except Exception:
                pass
            return f"{count}:{latest:.3f}"

        def loop() -> None:
            last = signature()
            while not self._stop_event.wait(4.0):
                try:
                    current = signature()
                    if current == last:
                        continue
                    last = current
                    stats = self.docs.refresh(force=False)
                    if stats.get("changed") or stats.get("removed"):
                        audit.log("watcher_reindex", changed=stats.get("changed"), removed=stats.get("removed"), total=stats.get("total"))
                        self.emit_event("docs_changed", stats=stats)
                except Exception:
                    pass

        threading.Thread(target=loop, name="desk-watcher", daemon=True).start()

    def _start_prewarm(self) -> None:
        def loop() -> None:
            if self._stop_event.wait(1.5):
                return
            try:
                health = self.health(force=True)
                if health.get("ok"):
                    ok = self.ollama.prewarm()
                    audit.log("model_prewarmed", ok=bool(ok), model=self.ollama.model)
            except Exception:
                pass

        threading.Thread(target=loop, name="desk-prewarm", daemon=True).start()

    def _start_auto_resume(self) -> None:
        if not getattr(config, "AUTO_RESUME", True):
            return

        def loop() -> None:
            if self._stop_event.wait(2.5):
                return
            try:
                if self.agent.is_busy():
                    return
                for job in self.db.list_jobs()[:10]:
                    if job.get("status") != "running":
                        continue
                    cid = str(job.get("conversation_id") or "")
                    if not cid or not self.db.get_conversation_row(cid):
                        continue
                    if not any(m.get("role") == "user" for m in self.db.get_messages(cid)):
                        continue
                    self.db.update_job(job["id"], status="interrupted")
                    audit.log("run_auto_resumed", conversation_id=cid, old_job_id=job["id"])
                    self.emit_event("run_notice", message="Run interrompu par la fermeture de l'application : reprise automatique.", conversation_id=cid)
                    self.agent.send_message(
                        cid,
                        "[Reprise automatique après redémarrage] Un run avait été interrompu par la fermeture de l'application. "
                        "Reprends le plan là où il s'était arrêté, vérifie l'état réel du workspace, termine les étapes restantes et relance les tests.",
                    )
                    break
            except Exception:
                pass

        threading.Thread(target=loop, name="desk-autoresume", daemon=True).start()

    # ------------------------------------------------------------------ output
    def write_json(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
        with self._write_lock:
            try:
                sys.stdout.buffer.write(line.encode("utf-8"))
                sys.stdout.buffer.flush()
            except Exception:
                pass

    def emit_event(self, event_type: str, **payload: Any) -> None:
        event = {"type": event_type, "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **payload}
        self.write_json({"type": "event", "event": event})

    # ------------------------------------------------------------------ health
    def health(self, force: bool = False) -> dict[str, Any]:
        with self._health_lock:
            now = time.monotonic()
            if not force and self._health_cache is not None and now - self._health_at < 4.0:
                return dict(self._health_cache)
        result = self.ollama.health()
        with self._health_lock:
            self._health_cache = result
            self._health_at = time.monotonic()
        return dict(result)

    # ------------------------------------------------------------------ request dispatch
    def handle(self, method: str, params: dict[str, Any]) -> Any:
        p = params or {}
        if method == "status":
            health = self.health(force=bool(p.get("refresh")))
            return {
                "app": config.APP_NAME,
                "version": config.APP_VERSION,
                "model": config.MODEL,
                "ollama": health,
                "workspace": str(config.WORKSPACE),
                "active_run": self.agent.active_info(),
                "memories": len(self.db.list_memories()),
                "documents": len(self.db.list_documents()),
                "dry_run": bool(getattr(self.agent.executor, "dry_run", False)),
                "permission_level": self.agent.get_permission_level(),
                "step_by_step": self.agent.is_step_by_step(),
                "outside_access": security.outside_access_summary(),
            }
        if method == "conversations.list":
            convs = self.db.list_conversations(str(p.get("query") or ""))
            try:
                badges: dict[str, str] = {}
                for job in self.db.list_jobs():
                    cid = str(job.get("conversation_id") or "")
                    if cid and cid not in badges:
                        badges[cid] = self._run_badge(job)
                for c in convs:
                    c["run_status"] = badges.get(str(c.get("id") or ""), "")
            except Exception:
                pass
            return convs
        if method == "conversations.create":
            return self.db.create_conversation(str(p.get("title") or "Nouvelle discussion"))
        if method == "conversations.get":
            conv = self.db.get_conversation(str(p.get("id") or ""))
            if not conv:
                raise ValueError("Discussion introuvable.")
            return conv
        if method == "conversations.rename":
            conv = self.db.rename_conversation(str(p.get("id") or ""), str(p.get("title") or ""))
            if not conv:
                raise ValueError("Discussion introuvable.")
            self.emit_event("conversation_updated", conversation=conv)
            return conv
        if method == "conversations.delete":
            cid = str(p.get("id") or "")
            active = self.agent.active_info()
            if active and active.get("conversation_id") == cid and active.get("alive"):
                raise RuntimeError("Arrêtez la réponse en cours avant de supprimer cette discussion.")
            if not self.db.delete_conversation(cid):
                raise ValueError("Discussion introuvable.")
            audit.log("conversation_deleted", conversation_id=cid)
            return {"deleted": True, "id": cid}
        if method == "chat.send":
            text = str(p.get("text") or "")
            cid = str(p.get("conversation_id") or "")
            if text.strip().startswith("/"):
                return self._handle_slash_command(cid, text.strip())
            return self.agent.send_message(cid, text)
        if method == "chat.stop":
            return {"stopping": self.agent.stop_active()}
        if method == "approval.respond":
            accepted = self.agent.resolve_approval(str(p.get("approval_id") or ""), bool(p.get("approved")))
            return {"accepted": accepted}
        if method == "memory.list":
            return self.db.list_memories()
        if method == "memory.add":
            text = str(p.get("text") or "")
            safe, reason = self.db.is_safe_fact(text)
            if not safe:
                return {"ok": False, "error": f"Rejeté (sécurité): {reason}"}
            try:
                mem = self.db.add_memory(
                    text,
                    tags=p.get("tags"),
                    importance=int(p.get("importance") or 2),
                    expires_in_days=p.get("expires_in_days"),
                    force=bool(p.get("force")),
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if mem.get("conflict"):
                return {
                    "ok": False,
                    "conflict": mem.get("conflict"),
                    "error": "Ce fait contredit un souvenir existant : confirmez pour le remplacer.",
                }
            self.emit_event("memory_changed", count=len(self.db.list_memories()))
            return mem
        if method == "memory.delete":
            deleted = self.db.delete_memory(int(p.get("id")))
            self.emit_event("memory_changed", count=len(self.db.list_memories()))
            return {"deleted": deleted}
        if method == "memory.clear":
            count = self.db.clear_memories()
            self.emit_event("memory_changed", count=0)
            audit.log("memory_cleared", count=count)
            return {"deleted": count}
        if method == "memory.search":
            return self.db.search_memory(str(p.get("query") or ""), limit=int(p.get("limit") or 10))
        if method == "docs.list":
            self.docs.refresh(force=False)
            return {"documents": self.db.list_documents()}
        if method == "docs.reindex":
            stats = self.docs.refresh(force=True)
            self.emit_event("docs_changed", stats=stats)
            return stats
        if method == "simulation.get":
            return {"dry_run": bool(getattr(self.agent.executor, "dry_run", False))}
        if method == "simulation.set":
            enabled = bool(p.get("enabled"))
            self.agent.executor.dry_run = enabled
            audit.log("simulation_changed", dry_run=enabled)
            return {"dry_run": enabled}
        if method == "audit.tail":
            limit = max(1, min(500, int(p.get("limit") or 80)))
            event_filter = str(p.get("event") or "").strip().lower()
            query = str(p.get("query") or "").strip().lower()
            events: list[dict[str, Any]] = []
            try:
                lines = config.AUDIT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-3000:]
                for line in lines:
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    if event_filter and event_filter not in str(ev.get("event") or "").lower():
                        continue
                    if query and query not in line.lower():
                        continue
                    events.append(ev)
            except Exception:
                events = []
            events = events[-limit:]
            return {"events": events, "count": len(events)}
        if method == "bench.start":
            task = str(p.get("task") or "full")
            if task not in ("full", "valeur", "retirer", "alertes", "tests", "tout", "cli"):
                raise ValueError("Tâche de banc inconnue.")
            if self._bench_proc and self._bench_proc.poll() is None:
                return {"ok": True, "running": True, "message": "Banc déjà en cours."}
            script = config.ROOT / "scripts" / "bench_miniboutique.py"
            if not script.exists():
                raise ValueError("Script de banc introuvable.")
            log_path = config.LOGS_DIR / "bench_app.log"
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["DESK_GPT_OLLAMA_URL"] = config.OLLAMA_URL
            env["DESK_GPT_AUTO_CONTINUE"] = "0"
            try:
                log_fh = log_path.open("wb")
                flags = 0x08000000 if os.name == "nt" else 0
                self._bench_proc = subprocess.Popen(
                    [sys.executable, "-u", str(script), "--runs", "1", "--task", task],
                    cwd=str(config.ROOT),
                    env=env,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                )
                log_fh.close()
            except OSError as exc:
                raise RuntimeError(f"Lancement du banc impossible : {exc}") from exc
            self._bench_task = task
            audit.log("bench_started", task=task, pid=self._bench_proc.pid)
            return {"ok": True, "running": True, "task": task, "log": str(log_path)}
        if method == "bench.status":
            running = bool(self._bench_proc and self._bench_proc.poll() is None)
            log_path = config.LOGS_DIR / "bench_app.log"
            tail = ""
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-5000:]
            except Exception:
                pass
            return {"running": running, "task": self._bench_task, "log_tail": tail}
        if method == "mode.get":
            return {
                "auto_approve": bool(self._auto_approve_mode),
                "level": self.agent.get_permission_level(),
                "step_by_step": self.agent.is_step_by_step(),
                "allowed_dirs": security.get_allowed_dirs(),
            }
        if method == "mode.set":
            if p.get("level"):
                level = self.agent.set_permission_level(str(p.get("level")))
            elif "enabled" in p:
                level = self.agent.set_permission_level("total" if bool(p.get("enabled")) else "standard")
            else:
                level = self.agent.get_permission_level()
            if "step_by_step" in p:
                self.agent.set_step_by_step(bool(p.get("step_by_step")))
                try:
                    self.db.set_setting("step_by_step", self.agent.is_step_by_step())
                except Exception:
                    pass
            self._auto_approve_mode = self.agent.is_auto_approve_mode()
            try:
                self.db.set_setting("permission_level", level)
            except Exception:
                pass
            audit.log("mode_changed", auto_approve=bool(self._auto_approve_mode), level=level, step_by_step=self.agent.is_step_by_step())
            return {
                "auto_approve": bool(self._auto_approve_mode),
                "level": level,
                "step_by_step": self.agent.is_step_by_step(),
            }
        if method == "permissions.get":
            return {
                "level": self.agent.get_permission_level(),
                "auto_approve": bool(self._auto_approve_mode),
                "allowed_dirs": security.get_allowed_dirs(),
                "step_by_step": self.agent.is_step_by_step(),
            }
        if method == "permissions.set":
            level = self.agent.set_permission_level(str(p.get("level") or "standard"))
            self._auto_approve_mode = self.agent.is_auto_approve_mode()
            try:
                self.db.set_setting("permission_level", level)
                if "allowed_dirs" in p:
                    dirs = p.get("allowed_dirs") or []
                    if isinstance(dirs, str):
                        dirs = [d.strip() for d in dirs.splitlines() if d.strip()]
                    allowed = security.set_allowed_dirs(list(dirs))
                    self.db.set_setting("allowed_dirs", allowed)
                if "step_by_step" in p:
                    self.agent.set_step_by_step(bool(p.get("step_by_step")))
                    self.db.set_setting("step_by_step", self.agent.is_step_by_step())
            except Exception:
                pass
            return {
                "level": level,
                "auto_approve": bool(self._auto_approve_mode),
                "allowed_dirs": security.get_allowed_dirs(),
                "step_by_step": self.agent.is_step_by_step(),
            }
        if method == "project.summary":
            # État actuel du workspace : fichiers récents, dernier commit.
            try:
                files = self.agent.executor.execute("list_files", {"path": "."}, None)
            except Exception:
                files = {"text": "", "count": 0}
            try:
                git = git_ops.get_status()
            except Exception:
                git = {"summary": "Git non disponible", "status": "", "recent_commits": ""}
            return {
                "workspace": str(config.WORKSPACE),
                "files": files.get("text", ""),
                "file_count": files.get("count", 0),
                "git_summary": git.get("summary", ""),
                "git_status": git.get("status", ""),
                "recent_commits": git.get("recent_commits", ""),
                "active_run": self.agent.active_info(),
                "memories": len(self.db.list_memories()),
                "documents": len(self.db.list_documents()),
            }
        if method == "run.list":
            return self.db.list_jobs()
        if method == "jobs.list":
            return self.db.list_jobs()
        if method == "jobs.create":
            run_id = str(p.get("run_id") or "bench-" + str(uuid.uuid4().hex[:8]))
            conversation_id = str(p.get("conversation_id") or "")
            status = str(p.get("status") or "pending")
            job_row = self.db.create_job(run_id, conversation_id=conversation_id, status=status)
            return {"ok": True, "job_id": job_row["id"], "run_id": run_id, "status": status}
        if method == "run.get":
            run_id = str(p.get("run_id") or "")
            job = None
            for j in self.db.list_jobs():
                if j.get("run_id") == run_id:
                    job = j
                    break
            if not job:
                raise ValueError("Run introuvable.")
            full = self.db.get_job(job["id"])
            result = full.get("result") or {}
            return {
                "run_id": run_id,
                "job_id": full["id"],
                "conversation_id": full.get("conversation_id"),
                "status": full["status"],
                "created_at": full["created_at"],
                "updated_at": full["updated_at"],
                "error": full.get("error"),
                "plan": result.get("plan"),
                "output": result.get("output"),
                "files_modified": result.get("files_modified", []),
                "commands_executed": result.get("commands_executed", []),
                "lint_or_test_run": bool(result.get("lint_or_test_run")),
                "steps_taken": int(result.get("steps_taken", 0)),
                "tests_passed": int(result.get("tests_passed", 0)),
                "tests_failed": int(result.get("tests_failed", 0)),
                "checkpoints": result.get("checkpoints", []),
            }
        if method == "jobs.get":
            job_id = str(p.get("job_id") or "")
            full = self.db.get_job(job_id)
            if not full:
                raise ValueError("Job introuvable.")
            return full
        if method == "jobs.cancel":
            job_id = str(p.get("job_id") or "")
            ok = self.agent.cancel_active_job(job_id)
            if not ok:
                ok = self.db.cancel_job(job_id)
            return {"cancelled": bool(ok), "job_id": job_id}
        if method == "run.resume":
            run_id = str(p.get("run_id") or "")
            job = None
            for j in self.db.list_jobs():
                if j.get("run_id") == run_id:
                    job = j
                    break
            if not job:
                raise ValueError("Run introuvable.")
            full = self.db.get_job(job["id"])
            if full.get("status") not in ("cancelled", "interrupted", "failed"):
                raise ValueError("Ce run ne peut pas être repris.")
            conversation_id = full.get("conversation_id") or ""
            if not conversation_id:
                raise ValueError("Conversation introuvable pour ce run.")
            messages = self.db.get_messages(conversation_id)
            user_msgs = [m for m in messages if m.get("role") == "user"]
            if not user_msgs:
                raise ValueError("Aucun message utilisateur à reprendre.")
            text = user_msgs[-1]["content"]
            return self.agent.send_message(conversation_id, text)
        if method == "run.restore_checkpoint":
            run_id = str(p.get("run_id") or "")
            checkpoint = str(p.get("checkpoint") or "").strip()
            job = next((j for j in self.db.list_jobs() if j.get("run_id") == run_id), None)
            if not job:
                raise ValueError("Run introuvable.")
            full_job = self.db.get_job(job["id"]) or {}
            result = full_job.get("result") or {}
            allowed = [str(c) for c in (result.get("checkpoints") or [])]
            if checkpoint not in allowed:
                raise ValueError("Checkpoint inconnu pour ce run.")
            if self.agent.is_busy():
                raise RuntimeError("Arrêtez la réponse en cours avant de restaurer un checkpoint.")
            res = git_ops.restore_checkpoint(checkpoint)
            try:
                self.docs.refresh(force=False)
            except Exception:
                pass
            audit.log("checkpoint_restored", run_id=run_id, checkpoint=checkpoint, restored=len(res.get("restored") or []))
            return res
        if method == "perf.stats":
            return {"ok": True, "stats": getattr(self.agent, "_last_run_stats", {})}
        if method == "theme.get":
            return {"ok": True, "theme": agent_module.get_active_theme()}
        if method == "theme.set":
            theme = agent_module.set_active_theme(str(p.get("theme") or ""))
            audit.log("theme_changed", theme=theme)
            return {"ok": True, "theme": theme, "dark_prompt": theme == "dark"}
        if method == "system_prompt.get":
            prompt_path, original_path = _system_prompt_paths()
            _ensure_original_backup()
            content = ""
            if os.path.exists(prompt_path):
                content = open(prompt_path, "r", encoding="utf-8").read()
            original_content = content
            if os.path.exists(original_path):
                original_content = open(original_path, "r", encoding="utf-8").read()
            return {
                "ok": True,
                "content": content,
                "original_content": original_content,
                "char_count": len(content),
                "token_estimate": _estimate_tokens(content),
            }
        if method == "system_prompt.save":
            new_content = str(p.get("content") or "")
            if not new_content.strip():
                return {"ok": False, "error": "Le prompt ne peut pas être vide."}
            prompt_path, original_path = _system_prompt_paths()
            _ensure_original_backup()
            # Sauvegarde de la version précédente avant modification.
            if os.path.exists(prompt_path):
                shutil.copy2(prompt_path, prompt_path + ".previous")
            _atomic_write(prompt_path, new_content)
            return {
                "ok": True,
                "char_count": len(new_content),
                "token_estimate": _estimate_tokens(new_content),
            }
        if method == "system_prompt.restore":
            _, original_path = _system_prompt_paths()
            prompt_path, _ = _system_prompt_paths()
            if not os.path.exists(original_path):
                return {"ok": False, "error": "Aucune sauvegarde du prompt original trouvée."}
            shutil.copy2(original_path, prompt_path)
            content = open(prompt_path, "r", encoding="utf-8").read()
            return {
                "ok": True,
                "content": content,
                "char_count": len(content),
                "token_estimate": _estimate_tokens(content),
            }
        if method == "chat.estimate":
            text = str(p.get("text") or "").strip()
            words = len(text.split())
            low = text.lower()
            project = bool(re.search(r"\b(crée|creer|crée|ajoute|modifie|corrige|implémente|implémente|développe|construis|refactor|projet|application|script|fonction|fichier|logiciel|programme)\b", low))
            if project:
                steps = max(3, min(8, 2 + words // 25))
                files_max = max(1, min(6, steps - 1))
                minutes = max(1, round(steps * 0.8))
                estimate_text = f"Estimation : ~{steps} étapes, 1 à {files_max} fichier(s), ~{minutes} min"
            else:
                steps, files_max, minutes, estimate_text = 1, 0, 0.2, ""
            return {"project": project, "steps": steps, "files_min": 1 if project else 0, "files_max": files_max, "minutes": minutes, "text": estimate_text}
        if method == "chat.retry":
            cid = str(p.get("conversation_id") or "")
            conv = self.db.get_conversation(cid)
            if not conv:
                raise ValueError("Discussion introuvable.")
            msgs = list(conv.get("messages") or [])
            idx = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].get("role") == "user"), None)
            if idx is None:
                raise ValueError("Aucun message utilisateur à régénérer.")
            text = str(msgs[idx].get("content") or "")
            self.db.delete_messages_from(cid, int(msgs[idx]["id"]), inclusive=True)
            self.emit_event("conversation_updated", conversation=self.db.get_conversation_row(cid))
            return self.agent.send_message(cid, text)
        if method == "messages.pin":
            ok = self.db.set_message_pinned(int(p.get("message_id") or 0), bool(p.get("pinned", True)))
            return {"ok": ok, "message_id": int(p.get("message_id") or 0), "pinned": bool(p.get("pinned", True))}
        if method == "conversations.rewind":
            cid = str(p.get("id") or "")
            if not self.db.get_conversation_row(cid):
                raise ValueError("Discussion introuvable.")
            deleted = self.db.delete_messages_from(cid, int(p.get("message_id") or 0), inclusive=bool(p.get("inclusive", True)))
            conv = self.db.get_conversation(cid)
            self.emit_event("conversation_updated", conversation=self.db.get_conversation_row(cid))
            return {"ok": True, "deleted": deleted, "conversation": conv}
        if method == "conversations.fork":
            cid = str(p.get("id") or "")
            mid = int(p.get("message_id") or 0)
            conv = self.db.fork_conversation(cid, mid)
            if not conv:
                raise ValueError("Discussion introuvable.")
            audit.log("conversation_forked", conversation_id=cid, new_id=conv["id"], up_to=mid)
            self.emit_event("conversation_updated", conversation=self.db.get_conversation_row(conv["id"]))
            return conv
        if method == "conversations.search_all":
            return {"results": self.db.search_messages_all(str(p.get("query") or ""), limit=max(1, min(30, int(p.get("limit") or 12))))}
        if method == "plan.get":
            cid = str(p.get("conversation_id") or "")
            plan = self.db.get_plan(cid)
            if not plan:
                conv = self.db.get_conversation(cid) or {}
                for msg in reversed(conv.get("messages") or []):
                    meta = msg.get("meta") or {}
                    if isinstance(meta, dict) and meta.get("plan"):
                        plan = meta.get("plan")
                        break
            return {"plan": plan}
        if method == "plan.update":
            cid = str(p.get("conversation_id") or "")
            if not self.db.get_conversation_row(cid):
                raise ValueError("Discussion introuvable.")
            raw_steps = p.get("steps")
            if isinstance(raw_steps, str):
                raw_steps = raw_steps.splitlines()
            if not isinstance(raw_steps, list):
                raise ValueError("steps doit être une liste.")
            steps = [" ".join(str(s).split()) for s in raw_steps if str(s or "").strip()][:12]
            if not steps:
                raise ValueError("Le plan doit contenir au moins une étape.")
            try:
                done = max(0, min(len(steps), int(p.get("done") or 0)))
            except (TypeError, ValueError):
                done = 0
            plan = {"steps": steps, "done": done, "edited": True}
            self.db.save_plan(cid, plan)
            audit.log("plan_edited", conversation_id=cid, steps=len(steps), done=done)
            self.emit_event("plan_edited", conversation_id=cid, plan=plan)
            return {"ok": True, "plan": plan}
        if method == "memory.suggestions.list":
            return {"suggestions": self.db.list_memory_suggestions()}
        if method == "memory.suggestions.approve":
            sid = int(p.get("id") or 0)
            target = next((s for s in self.db.list_memory_suggestions() if int(s["id"]) == sid), None)
            if not target:
                raise ValueError("Suggestion introuvable.")
            safe, reason = self.db.is_safe_fact(target["text"])
            if not safe:
                return {"ok": False, "error": f"Rejeté (sécurité): {reason}"}
            mem = self.db.add_memory(target["text"], force=bool(p.get("force")))
            if mem.get("conflict"):
                return {"ok": False, "conflict": mem.get("conflict"), "error": "Ce fait contredit un souvenir existant."}
            self.db.dismiss_memory_suggestion(sid)
            self.emit_event("memory_changed", count=len(self.db.list_memories()))
            self.emit_event("memory_suggestions", items=self.db.list_memory_suggestions())
            return {"ok": True, "memory": mem}
        if method == "memory.suggestions.dismiss":
            return {"ok": self.db.dismiss_memory_suggestion(int(p.get("id") or 0))}
        if method == "profile.get":
            prof = self.db.get_setting("user_profile", {})
            return {"profile": prof if isinstance(prof, dict) else {}}
        if method == "profile.set":
            prof = {
                "name": str(p.get("name") or "").strip()[:80],
                "language": str(p.get("language") or "").strip()[:40],
                "style": str(p.get("style") or "").strip()[:120],
                "level": str(p.get("level") or "").strip()[:60],
            }
            self.db.set_setting("user_profile", prof)
            audit.log("profile_updated", fields=[k for k, v in prof.items() if v])
            return {"ok": True, "profile": prof}
        if method == "prompts.list":
            return {"prompts": self.db.list_prompts(), "history": self.db.list_prompt_history(30)}
        if method == "prompts.add":
            content = str(p.get("content") or "").strip()
            if not content:
                raise ValueError("Le prompt est vide.")
            prompt = self.db.add_prompt(str(p.get("title") or ""), content)
            audit.log("prompt_saved", prompt_id=prompt["id"])
            return prompt
        if method == "prompts.delete":
            return {"deleted": self.db.delete_prompt(int(p.get("id") or 0))}
        if method == "model.list":
            models = self.ollama.list_models()
            active = self.ollama.model
            if active and active not in models:
                models = [active] + models
            return {"models": models, "active": active}
        if method == "model.set":
            model = str(p.get("model") or "").strip()[:120]
            if not model:
                raise ValueError("Modèle vide.")
            self.ollama.model = model
            config.MODEL = model
            try:
                self.db.set_setting("model", model)
            except Exception:
                pass
            audit.log("model_changed", model=model)
            threading.Thread(target=self.ollama.prewarm, name="desk-prewarm-model", daemon=True).start()
            return {"ok": True, "model": model}
        if method == "files.list":
            rel = str(p.get("path") or ".")
            base = security.resolve_path(rel, must_exist=True)
            if not base.is_dir():
                raise ValueError("Ce chemin n'est pas un dossier.")
            entries: list[dict[str, Any]] = []
            skip_files = {"node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".git", ".desk-jobs"}
            try:
                children = sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            except OSError as exc:
                raise ValueError(str(exc)) from exc
            for child in children:
                if child.name.startswith(".") or child.name in skip_files:
                    continue
                try:
                    size = child.stat().st_size if child.is_file() else 0
                except OSError:
                    size = 0
                entries.append({"name": child.name, "path": security.rel_to_workspace(child), "is_dir": child.is_dir(), "size": size})
            return {"path": security.rel_to_workspace(base), "entries": entries}
        if method == "files.read":
            path = security.resolve_path(str(p.get("path") or ""), must_exist=True)
            if path.is_dir():
                raise ValueError("Ce chemin est un dossier.")
            raw = path.read_bytes()
            if b"\x00" in raw[:4096]:
                raise ValueError("Fichier binaire : édition texte impossible.")
            text = raw.decode("utf-8-sig", errors="replace")
            offset = max(0, int(p.get("offset") or 0))
            limit = int(p.get("limit") or 0)
            if limit > 0:
                chunk = text[offset:offset + limit]
                truncated = offset + limit < len(text)
            else:
                chunk = text[offset:offset + 300000]
                truncated = offset + 300000 < len(text)
            return {"path": security.rel_to_workspace(path), "content": chunk, "offset": offset, "total_chars": len(text), "truncated": truncated}
        if method == "files.write":
            content = p.get("content")
            if not isinstance(content, str):
                raise ValueError("content doit être un texte.")
            path = security.resolve_path(str(p.get("path") or ""), must_exist=False, for_write=True)
            if path.exists() and path.is_dir():
                raise ValueError("Ce chemin est un dossier.")
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".desk-ui-tmp")
            tmp.write_text(content, encoding="utf-8", newline="\n")
            tmp.replace(path)
            try:
                self.docs.refresh(force=False)
                code_index = getattr(self.docs, "index_code_file", None)
                if callable(code_index) and path.suffix.lower() in self.docs._CODE_EXTS:
                    code_index(path)
            except Exception:
                pass
            audit.log("file_written_ui", path=security.rel_to_workspace(path), bytes=len(content.encode("utf-8")))
            return {"ok": True, "path": security.rel_to_workspace(path), "bytes": len(content.encode("utf-8"))}
        if method == "files.import":
            raw_name = str(p.get("name") or "fichier").replace("\\", "/")
            name = os.path.basename(raw_name) or "fichier"
            name = re.sub(r"[^\w.\-() ]+", "_", name, flags=re.UNICODE)[:120].strip() or "fichier"
            data_b64 = str(p.get("data_base64") or "")
            if data_b64.startswith("data:") and "," in data_b64:
                data_b64 = data_b64.split(",", 1)[1]
            try:
                data = base64.b64decode(data_b64)
            except Exception as exc:
                raise ValueError("Fichier illisible (base64 invalide).") from exc
            if len(data) > 20 * 1024 * 1024:
                raise ValueError("Fichier trop volumineux (20 Mo maximum).")
            imp_dir = config.WORKSPACE / "imports"
            imp_dir.mkdir(parents=True, exist_ok=True)
            target = imp_dir / name
            stem, suffix = target.stem, target.suffix
            n = 1
            while target.exists():
                target = imp_dir / f"{stem}-{n}{suffix}"
                n += 1
            target.write_bytes(data)
            rel = security.rel_to_workspace(target)
            try:
                self.docs.refresh(force=False)
            except Exception:
                pass
            audit.log("file_imported", path=rel, bytes=len(data))
            return {"ok": True, "path": rel, "bytes": len(data), "summary": f"Fichier importé : {rel}"}
        if method == "edit.undo":
            rel = str(p.get("path") or "")
            steps = max(1, min(10, int(p.get("steps") or 1)))
            fake_ctx = SimpleNamespace(
                service=self.agent,
                conversation_id="ui",
                emit=lambda *a, **k: None,
                cancel_event=threading.Event(),
            )
            result = self.agent.executor._tool_undo_last_edit({"path": rel, "steps": steps}, fake_ctx)
            try:
                self.docs.refresh(force=False)
                path = security.resolve_path(rel, must_exist=False)
                code_index = getattr(self.docs, "index_code_file", None)
                if callable(code_index) and path.exists() and path.suffix.lower() in self.docs._CODE_EXTS:
                    code_index(path)
            except Exception:
                pass
            return result
        if method == "audit.export":
            fmt = str(p.get("format") or "json").lower()
            lines: list[str] = []
            for log_path in (config.AUDIT_LOG.with_name(config.AUDIT_LOG.name + ".1"), config.AUDIT_LOG):
                try:
                    if log_path.exists():
                        lines += [ln for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                except Exception:
                    pass
            events: list[dict[str, Any]] = []
            for ln in lines[-6000:]:
                try:
                    ev = json.loads(ln)
                    if isinstance(ev, dict):
                        events.append(ev)
                except Exception:
                    pass
            if fmt == "csv":
                keys = ["ts", "event", "conversation_id", "run_id", "tool", "approved", "summary", "error", "path", "level", "model", "theme", "reason"]
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(keys)
                for ev in events:
                    writer.writerow([json.dumps(ev.get(k), ensure_ascii=False) if isinstance(ev.get(k), (dict, list)) else ev.get(k, "") for k in keys])
                return {"ok": True, "format": "csv", "filename": "audit.csv", "count": len(events), "content": buf.getvalue()}
            content = "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + ("\n" if events else "")
            return {"ok": True, "format": "json", "filename": "audit.jsonl", "count": len(events), "content": content}
        if method == "backup.create":
            bdir = config.DATA_DIR / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            name = f"backup-{ts}.zip"
            target = bdir / name
            tmp_db = config.DATA_DIR / f".backup-{ts}.db"
            try:
                dst = sqlite3.connect(str(tmp_db))
                try:
                    self.db.conn.backup(dst)
                finally:
                    dst.close()
                with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.write(tmp_db, "data/desk.db")
                    for fn in ("system_prompt.txt", "system_prompt_dark.txt"):
                        prompt_file = config.ROOT / "backend" / fn
                        if prompt_file.exists():
                            zf.write(prompt_file, "backend/" + fn)
            finally:
                try:
                    tmp_db.unlink()
                except OSError:
                    pass
            size = target.stat().st_size
            audit.log("backup_created", name=name, bytes=size)
            return {"ok": True, "backup": name, "path": str(target), "bytes": size}
        if method == "backup.list":
            bdir = config.DATA_DIR / "backups"
            items: list[dict[str, Any]] = []
            if bdir.is_dir():
                for f in sorted(bdir.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
                    try:
                        items.append({"name": f.name, "bytes": f.stat().st_size, "mtime": datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")})
                    except OSError:
                        pass
            return {"backups": items}
        if method == "backup.restore":
            name = os.path.basename(str(p.get("name") or ""))
            target = config.DATA_DIR / "backups" / name
            if not name or not target.exists() or target.suffix.lower() != ".zip":
                raise ValueError("Sauvegarde introuvable.")
            tmp_db = config.DATA_DIR / f".restore-{int(time.time())}.db"
            try:
                with zipfile.ZipFile(target) as zf:
                    try:
                        data = zf.read("data/desk.db")
                    except KeyError as exc:
                        raise ValueError("Sauvegarde invalide : base de données absente.") from exc
                    tmp_db.write_bytes(data)
                if self.agent.is_busy():
                    raise RuntimeError("Arrêtez la réponse en cours avant de restaurer une sauvegarde.")
                self.db.restore_from_file(str(tmp_db))
                try:
                    self.docs.refresh(force=True)
                except Exception:
                    pass
                audit.log("backup_restored", name=name)
                return {"ok": True, "restored": name}
            finally:
                try:
                    tmp_db.unlink()
                except OSError:
                    pass
        if method == "diagnostic.export":
            health = self.health(force=True)
            lines = [
                f"Desk GPT {config.APP_VERSION} — diagnostic",
                f"Date : {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
                f"Modèle : {self.ollama.model} | Ollama : {config.OLLAMA_URL} | ok={health.get('ok')}",
                f"Workspace : {config.WORKSPACE}",
                f"DB : {config.DB_PATH}",
                f"Permission : {self.agent.get_permission_level()} | pas à pas : {self.agent.is_step_by_step()}",
                f"Runs : {len(self.db.list_jobs())} | Mémoires : {len(self.db.list_memories())} | Documents : {len(self.db.list_documents())}",
                "Dernier run : " + json.dumps(getattr(self.agent, "_last_run_stats", {}), ensure_ascii=False, default=str)[:900],
                "Accès hors workspace : " + json.dumps(security.outside_access_summary(), ensure_ascii=False, default=str)[:400],
                "Audit récent :",
            ]
            try:
                lines += config.AUDIT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-25:]
            except Exception:
                pass
            text = "\n".join(lines)
            out = config.LOGS_DIR / f"diagnostic-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
            out.write_text(text, encoding="utf-8")
            audit.log("diagnostic_exported", path=str(out))
            return {"ok": True, "path": str(out), "text": text}
        if method == "bench.history":
            hist_path = config.LOGS_DIR / "bench_history.jsonl"
            items: list[dict[str, Any]] = []
            try:
                for ln in hist_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]:
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict):
                            items.append(obj)
                    except Exception:
                        pass
            except Exception:
                pass
            return {"items": items[-20:]}
        raise ValueError(f"Méthode inconnue : {method}")

    def _handle_slash_command(self, conversation_id: str, text: str) -> dict[str, Any]:
        """Commandes locales rapides : /memoire, /docs, /workspace, /aide."""
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        known = ("/memoire", "/mémoire", "/docs", "/workspace", "/aide", "/help", "/cherche", "/recherche", "/annuler", "/permissions", "/pas")
        if cmd not in known:
            raise ValueError("Commande inconnue. Commandes : /memoire, /docs, /workspace, /cherche, /annuler, /permissions, /aide.")
        if not conversation_id or not self.db.get_conversation_row(conversation_id):
            raise ValueError("Discussion introuvable.")
        user_msg = self.db.add_message(conversation_id, "user", text)
        if cmd in ("/memoire", "/mémoire"):
            mems = self.db.search_memories(arg)
            body = "\n".join(f"- {m['text']}" for m in mems) if mems else "(aucune mémoire)"
            reply = f"Mémoire ({len(mems)}) :\n{body}"
        elif cmd == "/docs":
            self.docs.refresh(force=False)
            if arg:
                hits = self.docs.search(arg, limit=8)
                lines = [f"- {h.get('source') or h.get('path')} : {str(h.get('snippet') or '')[:180]}" for h in hits]
                reply = f"Documents ({len(hits)} pour « {arg} ») :\n" + ("\n".join(lines) if lines else "(aucun résultat)")
            else:
                docs = self.db.list_documents()
                lines = [f"- {d['path']} ({d.get('kind', '')}, {d.get('chunks', 0)} bloc(s))" for d in docs[:40]]
                reply = f"Documents indexés ({len(docs)}) :\n" + ("\n".join(lines) if lines else "(aucun document)")
        elif cmd == "/workspace":
            files = self.agent.executor.execute("list_files", {"path": "."}, None)
            try:
                git_summary = git_ops.get_status().get("summary") or "non disponible"
            except Exception:
                git_summary = "pas de dépôt Git"
            reply = (
                f"Workspace : {config.WORKSPACE}\n"
                f"{files.get('text') or '(vide)'}\n\nGit : {git_summary}"
            )
        elif cmd in ("/cherche", "/recherche"):
            if not arg:
                reply = "Usage : /cherche mots-clés"
            else:
                hits = self.db.search_messages_all(arg, limit=10)
                lines = [f"- [{h['title']}] ({h['role']}) {str(h['snippet'] or '')[:180]}" for h in hits]
                reply = f"Recherche dans les discussions ({len(hits)} pour « {arg} ») :\n" + ("\n".join(lines) if lines else "(aucun résultat)")
        elif cmd == "/annuler":
            if not arg:
                reply = "Usage : /annuler chemin/du/fichier [niveaux]"
            else:
                args_a = arg.split()
                rel_a = args_a[0]
                steps_a = int(args_a[1]) if len(args_a) > 1 and args_a[1].isdigit() else 1
                fake_ctx = SimpleNamespace(
                    service=self.agent,
                    conversation_id=conversation_id,
                    emit=lambda *a, **k: None,
                    cancel_event=threading.Event(),
                )
                try:
                    res_a = self.agent.executor._tool_undo_last_edit({"path": rel_a, "steps": steps_a}, fake_ctx)
                    reply = str(res_a.get("message") or res_a.get("summary") or ("Annulé." if res_a.get("ok") else res_a.get("error") or "Échec de l'annulation."))
                except Exception as exc:
                    reply = f"Annulation impossible : {exc}"
                try:
                    self.docs.refresh(force=False)
                except Exception:
                    pass
        elif cmd in ("/permissions", "/pas"):
            reply = (
                f"Permissions : {self.agent.get_permission_level()} (lecture / standard / total). "
                f"Mode pas à pas : {'activé' if self.agent.is_step_by_step() else 'désactivé'}. "
                "Dossiers autorisés hors workspace : " + (", ".join(security.get_allowed_dirs()) or "aucun") + ". "
                "Basculez via le bouton mode ou la palette (Ctrl+K)."
            )
        else:
            reply = (
                "Commandes disponibles : /memoire [mot], /docs [mot], /workspace, /cherche [mots], "
                "/annuler fichier [niveaux], /permissions, /aide"
            )
        run_id = "slash-" + str(int(time.time() * 1000))
        self.emit_event("run_started", conversation_id=conversation_id, run_id=run_id, user_message=user_msg)
        msg = self.db.add_message(
            conversation_id,
            "assistant",
            reply,
            {"events": [], "plan": None, "sources": [], "cancelled": False, "usage": [], "slash_command": cmd},
        )
        self.emit_event("assistant_done", conversation_id=conversation_id, run_id=run_id, message=msg)
        conv = self.db.get_conversation_row(conversation_id)
        self.emit_event("conversation_updated", conversation=conv)
        self.emit_event("run_ended", conversation_id=conversation_id, run_id=run_id)
        return {"run_id": run_id, "conversation_id": conversation_id, "user_message": user_msg}

    def shutdown(self) -> None:
        try:
            self._stop_event.set()
        except Exception:
            pass
        try:
            self.agent.stop_active()
        except Exception:
            pass
        try:
            self.agent.interrupt_active_job()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass


def main() -> None:
    # UTF-8 everywhere, even if the parent did not set PYTHONUTF8.
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    backend = Backend()
    audit.log("backend_ready", pid=os.getpid())
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(req, dict):
                continue
            req_id = req.get("id")
            method = str(req.get("method") or "")
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            if method == "app.shutdown":
                backend.write_json({"type": "response", "id": req_id, "ok": True, "result": {"bye": True}})
                break
            try:
                result = backend.handle(method, params)
                backend.write_json({"type": "response", "id": req_id, "ok": True, "result": result})
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                backend.write_json(
                    {
                        "type": "response",
                        "id": req_id,
                        "ok": False,
                        "error": {"message": str(exc), "kind": type(exc).__name__},
                    }
                )
    finally:
        backend.shutdown()


if __name__ == "__main__":
    main()
