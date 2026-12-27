"""Desk GPT backend process: JSON-lines protocol over stdin/stdout (no HTTP server)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Any

# Allow running as a script: python backend/server.py
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "backend"

from . import audit, config, git_ops  # noqa: E402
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
        # Mode approbation : False = manuel (confirmation systématique + bac à sable),
        # True = auto (tous les outils sans modale + accès complet au disque).
        self._auto_approve_mode = bool(config.AUTO_APPROVE_MODE)
        try:
            stats = self.docs.refresh(force=True)
            audit.log("app_started", version=config.APP_VERSION, docs=stats.get("total", 0))
        except Exception as exc:
            audit.log("app_start_error", error=str(exc))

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
            }
        if method == "conversations.list":
            return self.db.list_conversations(str(p.get("query") or ""))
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
            return self.agent.send_message(str(p.get("conversation_id") or ""), str(p.get("text") or ""))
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
            mem = self.db.add_memory(text)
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
            self.docs.refresh(force=True)
            return {"documents": self.db.list_documents()}
        if method == "docs.reindex":
            stats = self.docs.refresh(force=True)
            self.emit_event("docs_changed", stats=stats)
            return stats
        if method == "mode.get":
            return {"auto_approve": bool(self._auto_approve_mode)}
        if method == "mode.set":
            enabled = bool(p.get("enabled"))
            self._auto_approve_mode = enabled
            self.agent.set_auto_approve_mode(enabled)
            audit.log("mode_changed", auto_approve=enabled)
            return {"auto_approve": enabled}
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
        raise ValueError(f"Méthode inconnue : {method}")

    def shutdown(self) -> None:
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
