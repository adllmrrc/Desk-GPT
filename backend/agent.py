"""Agent loop: builds context, calls local Ollama, executes tools with user approval."""
from __future__ import annotations

import json
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable
from pathlib import Path

from . import audit, config, git_ops
from .db import Database
from .docs import DocumentIndex
from .ollama import OllamaClient, OllamaError
from .security import CancelledRun
from . import security
from .tools import TOOL_LABELS, TOOL_SPECS, ToolExecutor, describe_call, _text, _mask_secret


# ------------------------------------------------------------------ AgentState / MissionState (V3 Priorité 2)
class AgentState(str, Enum):
    """Machine à états déterministe du moteur agentique."""

    UNDERSTAND = "understand"
    EXPLORE = "explore"
    PLAN = "plan"
    EXECUTE = "execute"
    OBSERVE = "observe"
    VERIFY = "verify"
    REPLAN = "replan"
    COMPLETE = "complete"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


# Transitions autorisées (état courant -> états suivants possibles).
# Aucun état n'a de transition vers lui-même sauf REPLAN->PLAN (correction de trajectoire).
_TRANSITIONS: dict[AgentState, list[AgentState]] = {
    AgentState.UNDERSTAND: [
        AgentState.EXPLORE,
        AgentState.PLAN,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.EXPLORE: [
        AgentState.PLAN,
        AgentState.UNDERSTAND,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.PLAN: [
        AgentState.EXECUTE,
        AgentState.UNDERSTAND,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.EXECUTE: [
        AgentState.OBSERVE,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.OBSERVE: [
        AgentState.VERIFY,
        AgentState.EXECUTE,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.VERIFY: [
        AgentState.COMPLETE,
        AgentState.REPLAN,
        AgentState.EXECUTE,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.REPLAN: [
        AgentState.PLAN,
        AgentState.EXECUTE,
        AgentState.BLOCKED,
        AgentState.CANCELLED,
    ],
    AgentState.COMPLETE: [],
    AgentState.BLOCKED: [AgentState.UNDERSTAND, AgentState.CANCELLED],
    AgentState.CANCELLED: [],
}


def _is_valid_transition(from_state: AgentState, to_state: AgentState) -> bool:
    if from_state == to_state:
        return False
    return to_state in _TRANSITIONS.get(from_state, [])


@dataclass
class MissionState:
    """Représentation structurée de la mission en cours (hors contexte LLM brut)."""

    objective: str = ""
    constraints: list[str] = field(default_factory=list)
    success_criteria: list[str] = field(default_factory=list)
    verified_facts: list[str] = field(default_factory=list)
    hypotheses: list[str] = field(default_factory=list)
    remaining_tasks: list[dict[str, Any]] = field(default_factory=list)
    errors_encountered: list[dict[str, Any]] = field(default_factory=list)
    results_obtained: list[dict[str, Any]] = field(default_factory=list)
    decisions_made: list[dict[str, Any]] = field(default_factory=list)
    current_state: AgentState = AgentState.UNDERSTAND
    step_count: int = 0
    max_steps: int = 50
    replan_count: int = 0
    max_replans: int = 3
    attempt_history: list[dict[str, Any]] = field(default_factory=list)

    def transition_to(self, new_state: AgentState) -> bool:
        if not _is_valid_transition(self.current_state, new_state):
            return False
        self.current_state = new_state
        return True

    def add_verified_fact(self, fact: str) -> None:
        fact = fact.strip()
        if fact and fact not in self.verified_facts:
            self.verified_facts.append(fact)

    def add_hypothesis(self, hyp: str) -> None:
        hyp = hyp.strip()
        if hyp and hyp not in self.hypotheses:
            self.hypotheses.append(hyp)

    def add_error(self, error_type: str, message: str, tool: str | None = None) -> None:
        self.errors_encountered.append(
            {
                "type": error_type,
                "message": message,
                "tool": tool,
                "step": self.step_count,
            }
        )

    def add_result(self, tool: str, summary: str, ok: bool) -> None:
        self.results_obtained.append(
            {
                "tool": tool,
                "summary": summary,
                "ok": ok,
                "step": self.step_count,
            }
        )

    def add_decision(self, decision: str, rationale: str) -> None:
        self.decisions_made.append({"decision": decision, "rationale": rationale, "step": self.step_count})

    def record_attempt(
        self, tool: str, args: dict[str, Any], result: dict[str, Any], error_type: str | None = None
    ) -> None:
        """Enregistre une tentative d'exécution pour détecter les répétitions identiques."""
        self.attempt_history.append(
            {
                "tool": tool,
                "args": _mask_secret(args),
                "result_ok": bool(result.get("ok")),
                "error_type": error_type,
                "step": self.step_count,
            }
        )
        # Garde uniquement les 20 dernières tentatives.
        if len(self.attempt_history) > 20:
            self.attempt_history = self.attempt_history[-20:]

    def is_identical_retry(self, tool: str, args: dict[str, Any]) -> bool:
        """Détecte si la tentative (outil + args) est identique à une précédente."""
        masked = _mask_secret(args)
        for h in self.attempt_history:
            if h["tool"] == tool and h["args"] == masked:
                return True
        return False

    def remaining_count(self) -> int:
        return len([t for t in self.remaining_tasks if not t.get("done")])


@dataclass
class ActiveRun:
    run_id: str
    conversation_id: str
    cancel_event: threading.Event
    job_id: str | None = None
    thread: threading.Thread | None = None


@dataclass
class ApprovalSlot:
    approval_id: str
    action: dict[str, Any]
    conversation_id: str
    run_id: str
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False


# ------------------------------------------------------------------ system prompt
# Le prompt système vit dans un fichier à part (backend/system_prompt.txt) pour
# pouvoir être relu et ajusté sans toucher au code. Il utilise {date} et
# {memories} comme places de substitution.
_SYSTEM_PROMPT_PATH = Path(__file__).resolve().parent / "system_prompt.txt"
_SYSTEM_PROMPT_DARK_PATH = Path(__file__).resolve().parent / "system_prompt_dark.txt"
_ACTIVE_THEME = "neon"


def set_active_theme(theme: str) -> str:
    """Mémorise le thème actif : le thème « dark » active le prompt NEXUS-Ω illimité."""
    global _ACTIVE_THEME
    value = str(theme or "").strip().lower()
    _ACTIVE_THEME = value or "neon"
    return _ACTIVE_THEME


def get_active_theme() -> str:
    return _ACTIVE_THEME


def active_system_prompt_path() -> Path:
    """Fichier de prompt du thème actif (dark → system_prompt_dark.txt)."""
    if _ACTIVE_THEME == "dark" and _SYSTEM_PROMPT_DARK_PATH.exists():
        return _SYSTEM_PROMPT_DARK_PATH
    return _SYSTEM_PROMPT_PATH


def load_system_prompt() -> str:
    """Lit le prompt système depuis le fichier dédié du thème actif."""
    return active_system_prompt_path().read_text(encoding="utf-8")


def build_system_prompt(mem_text: str, date: str, mode: str = "manuel") -> str:
    """Assemble le prompt système en injectant date, souvenirs et mode.
    Utilise str.replace (et non .format) pour que les accolades éventuelles
    dans un souvenir soient conservées telles quelles sans casser le rendu."""
    template = load_system_prompt()
    mode_label = "AUTO" if mode == "auto" else "MANUEL"
    return template.replace("{date}", date).replace("{memories}", mem_text).replace("{mode}", mode_label)


def _clip(text: Any, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    if limit <= 28:
        return s[:limit]
    return s[: limit - 24].rstrip() + f"… [tronqué, {len(s)} car.]"


def _message_size(message: dict[str, Any]) -> int:
    size = len(str(message.get("content") or "")) + 24
    if message.get("tool_calls"):
        size += len(json.dumps(message["tool_calls"], ensure_ascii=False))
    return size


def _shrink_tool_content(content: Any, limit: int) -> str:
    """Compact an already serialized tool payload ({"ok","summary","output"})."""
    raw = str(content or "")
    try:
        obj = json.loads(raw)
    except Exception:
        return _clip(raw, limit)
    if not isinstance(obj, dict):
        return _clip(raw, limit)
    compact: dict[str, Any] = {}
    for key in ("ok", "denied", "summary"):
        if key in obj:
            compact[key] = obj[key]
    output = obj.get("output")
    if output:
        compact["output"] = _clip(output, limit)
    return json.dumps(compact, ensure_ascii=False)


def _compress_tool_history(
    messages: list[dict[str, Any]],
    newest_limit: int | None = None,
    old_limit: int = config.MAX_OLD_TOOL_RESULT_CHARS,
) -> list[dict[str, Any]]:
    """Copy of the history where the newest tool results stay readable while
    older ones are reduced to ok/summary + a tiny snippet. Deterministic."""
    newest_limit = config.MAX_TOOL_RESULT_CHARS if newest_limit is None else newest_limit
    out: list[dict[str, Any]] = list(messages)
    seen_tools = 0
    for idx in range(len(messages) - 1, -1, -1):
        m = messages[idx]
        if m.get("role") != "tool":
            continue
        content = str(m.get("content") or "")
        if seen_tools < config.KEEP_RECENT_TOOL_RESULTS:
            if len(content) > newest_limit + 80:
                shrunk = _shrink_tool_content(content, newest_limit)
                if shrunk != content:
                    out[idx] = {**m, "content": shrunk}
        elif len(content) > old_limit + 80:
            shrunk = _shrink_tool_content(content, old_limit)
            if shrunk != content:
                out[idx] = {**m, "content": shrunk}
        seen_tools += 1
    return out


def _fit_messages(
    messages: list[dict[str, Any]],
    budget: int | None = None,
    newest_tool_limit: int | None = None,
) -> list[dict[str, Any]]:
    """Keep the system message and the newest complete turns within the char
    budget. Never splits an assistant tool call from its tool results."""
    if not messages:
        return messages
    system = messages[0]
    rest = messages[1:]
    budget = config.MAX_HISTORY_CHARS if budget is None else budget
    if rest:
        rest = _compress_tool_history(rest, newest_limit=newest_tool_limit)
        # A single huge message (e.g. a 20k-char pasted request) must not eat the
        # whole context: clip each message to a sane share of the budget.
        max_msg = max(800, min(config.MAX_MESSAGE_CHARS, int(budget * 0.9)))
        clipped: list[dict[str, Any]] = []
        for m in rest:
            content = m.get("content")
            if isinstance(content, str) and len(content) > max_msg:
                clipped.append({**m, "content": _clip(content, max_msg)})
            else:
                clipped.append(m)
        rest = clipped
    # Group each assistant tool call with its tool replies, other messages alone.
    groups: list[list[dict[str, Any]]] = []
    i = 0
    while i < len(rest):
        m = rest[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            group = [m]
            i += 1
            while i < len(rest) and rest[i].get("role") == "tool":
                group.append(rest[i])
                i += 1
            groups.append(group)
        else:
            groups.append([m])
            i += 1
    kept_groups: list[list[dict[str, Any]]] = []
    total = 0
    for group in reversed(groups):
        size = sum(_message_size(m) for m in group)
        if kept_groups and total + size > budget:
            break
        kept_groups.append(group)
        total += size
    result: list[dict[str, Any]] = [system]
    for group in reversed(kept_groups):
        result.extend(group)
    return result


def _cap_preview(text: str, limit: int = 3200) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… (aperçu tronqué : {len(text)} caractères)"


def _result_preview(name: str, result: dict[str, Any]) -> str:
    if result.get("denied"):
        return "Action refusée par vous. Aucune modification n'a été faite."
    if name in ("run_command", "run_python_file"):
        parts: list[str] = []
        if result.get("exit_code") is not None:
            parts.append(f"Code de sortie : {result.get('exit_code')} ({result.get('duration_s')} s)")
        if result.get("stdout"):
            parts.append("Sortie :\n" + result["stdout"])
        if result.get("stderr"):
            parts.append("Erreurs :\n" + result["stderr"])
        if not parts and result.get("error"):
            parts.append(str(result["error"]))
        return _cap_preview("\n\n".join(parts) or result.get("summary", ""))
    if name == "read_file":
        return _cap_preview(result.get("content") or result.get("error") or "")
    if name in ("search_documents", "list_files", "git_status", "git_diff", "git_commit", "git_revert", "web_search"):
        return _cap_preview(result.get("text") or result.get("error") or result.get("summary", ""))
    if name == "web_read":
        if result.get("ok"):
            return _cap_preview(f"{result.get('title', '')}\n{result.get('url', '')}\n\n{result.get('text', '')}")
        return _cap_preview(result.get("error") or "")
    if name in ("write_file", "edit_file", "delete_path", "memory_add"):
        return _cap_preview(result.get("message") or result.get("text") or result.get("error") or result.get("summary", ""))
    if name == "memory_search":
        return _cap_preview(result.get("text") or "")
    return _cap_preview(result.get("text") or result.get("message") or result.get("error") or result.get("summary", ""))


def _tool_payload(name: str, result: dict[str, Any], limit: int | None = None) -> str:
    """Compact JSON of a tool result, meant for the model context only.
    The UI keeps its own (larger) preview from _result_preview."""
    limit = config.MAX_TOOL_RESULT_CHARS if limit is None else limit
    denied = bool(result.get("denied"))
    ok = bool(result.get("ok"))
    summary = str(result.get("summary") or ("Refusé" if denied else "Terminé" if ok else "Erreur"))
    payload: dict[str, Any] = {"ok": ok, "summary": _clip(summary, 160)}
    if denied:
        payload["denied"] = True
    preview = _result_preview(name, result)
    if preview and preview != summary:
        payload["output"] = _clip(preview, limit)
    return json.dumps(payload, ensure_ascii=False)


class RunContext:
    def __init__(self, service: "AgentService", run_id: str, conversation_id: str, cancel_event: threading.Event) -> None:
        self.service = service
        self.run_id = run_id
        self.conversation_id = conversation_id
        self.cancel_event = cancel_event
        self.events: list[dict[str, Any]] = []
        self.plan: dict[str, Any] | None = None
        self.sources: list[dict[str, Any]] = []
        self.assistant_text = ""
        self.usage: list[dict[str, Any]] = []
        self.meta_extra: dict[str, Any] | None = None

    def emit(self, event_type: str, **payload: Any) -> None:
        self.service._emit(event_type, conversation_id=self.conversation_id, run_id=self.run_id, **payload)

    def request_approval(self, action: dict[str, Any]) -> bool:
        return self.service._request_approval(action, self)

    def set_plan(self, plan: dict[str, Any]) -> None:
        # Progress must not move backwards when the same steps are updated.
        if self.plan and list(self.plan.get("steps") or []) == list(plan.get("steps") or []):
            plan = {
                "steps": list(plan.get("steps") or []),
                "done": max(int(self.plan.get("done") or 0), int(plan.get("done") or 0)),
            }
        self.plan = plan
        self.emit("plan", plan=plan)

    def advance_plan(self) -> None:
        if not self.plan or not self.plan.get("steps"):
            return
        steps = list(self.plan["steps"])
        done = int(self.plan.get("done") or 0)
        if done < len(steps):
            self.set_plan({"steps": steps, "done": done + 1})

    def complete_plan(self) -> None:
        if not self.plan or not self.plan.get("steps"):
            return
        steps = list(self.plan["steps"])
        if int(self.plan.get("done") or 0) < len(steps):
            self.set_plan({"steps": steps, "done": len(steps)})

    def add_sources(self, results: list[dict[str, Any]]) -> None:
        existing = {(s.get("source"), s.get("page")) for s in self.sources}
        added = False
        for r in results:
            key = (r.get("source"), r.get("page"))
            if key in existing:
                continue
            existing.add(key)
            self.sources.append(
                {
                    "source": r.get("source"),
                    "page": r.get("page"),
                    "snippet": (r.get("snippet") or "")[:400],
                }
            )
            added = True
        if added:
            self.emit("sources", sources=list(self.sources))


class AgentService:
    def __init__(
        self,
        db: Database,
        docs: DocumentIndex,
        ollama: OllamaClient,
        emit_event: Callable[..., None],
        auto_approve_mode: bool | None = None,
    ) -> None:
        self.db = db
        self.docs = docs
        self.ollama = ollama
        self._emit_fn = emit_event
        self.executor = ToolExecutor(db, docs)
        self._lock = threading.RLock()
        self._active: ActiveRun | None = None
        self._approval_lock = threading.Lock()
        self._approvals: dict[str, ApprovalSlot] = {}
        self._calls_since_unload = 0
        self._unload_lock = threading.Lock()
        self._auto_approve_mode = (
            bool(config.AUTO_APPROVE_MODE) if auto_approve_mode is None else bool(auto_approve_mode)
        )
        # Mode auto = accès complet au disque ; mode manuel = bac à sable workspace.
        security.set_full_access(self._auto_approve_mode)
        # In-memory map of active job_id -> run info (db is the source of truth;
        # this map is used for cancellation and run lookup).
        self._jobs: dict[str, dict] = {}
        # Contenu avant modification pour rollback (clé: chemin relatif -> contenu texte).
        self._last_edit_content: dict[str, str] = {}
        # État de la mission courante (machine à états V3).
        self.mission_state: MissionState | None = None
        # Statistiques de performance du dernier run (P9).
        self._last_run_stats: dict[str, Any] = {}

    # ------------------------------------------------------------------ events
    def _emit(self, event_type: str, **payload: Any) -> None:
        try:
            self._emit_fn(event_type, **payload)
        except Exception:
            pass

    # ------------------------------------------------------------------ lifecycle
    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._active and self._active.thread and self._active.thread.is_alive())

    def active_info(self) -> dict[str, Any] | None:
        with self._lock:
            active = self._active
        if not active:
            return None
        return {"run_id": active.run_id, "conversation_id": active.conversation_id, "alive": bool(active.thread and active.thread.is_alive())}

    def stop_active(self) -> bool:
        with self._lock:
            active = self._active
        if not active:
            return False
        active.cancel_event.set()
        try:
            self.ollama.close_active_responses()
        except Exception:
            pass
        return bool(active.thread and active.thread.is_alive())

    def cancel_active_job(self, job_id: str) -> bool:
        """Find the active run for a job and set its cancel_event."""
        with self._lock:
            active = None
            entry = self._jobs.get(job_id)
            if entry:
                active = entry.get("active")
            elif self._active and getattr(self._active, "job_id", None) == job_id:
                active = self._active
        if not active:
            return False
        active.cancel_event.set()
        try:
            self.ollama.close_active_responses()
        except Exception:
            pass
        return True

    def interrupt_active_job(self) -> bool:
        """Mark the active job interrupted (e.g. on shutdown) if not terminal."""
        with self._lock:
            active = self._active
            job_id = getattr(active, "job_id", None) if active else None
        if not job_id:
            return False
        try:
            job = self.db.get_job(job_id)
        except Exception:
            return False
        if job and job["status"] in ("pending", "running"):
            self.db.update_job(job_id, status="interrupted")
            return True
        return False

    def set_auto_approve_mode(self, enabled: bool) -> None:
        """Active ou désactive l'auto-approbation de tous les outils (+ accès complet au disque en auto)."""
        with self._lock:
            self._auto_approve_mode = bool(enabled)
        security.set_full_access(bool(enabled))

    def is_auto_approve_mode(self) -> bool:
        with self._lock:
            return bool(self._auto_approve_mode)

    # ------------------------------------------------------------------ approvals
    def _request_approval(self, action: dict[str, Any], ctx: RunContext) -> bool:
        # En mode auto, tous les outils sont exécutés sans modale, y compris les
        # actions à risque (suppression, commande shell, web, git, mémoire).
        # Le mode manuel garde la confirmation pour chaque outil.
        if getattr(self, "_auto_approve_mode", bool(config.AUTO_APPROVE_MODE)):
            audit.log(
                "approval_decision",
                conversation_id=ctx.conversation_id,
                run_id=ctx.run_id,
                approval_id="auto",
                tool=action.get("tool"),
                approved=True,
                auto_approved=True,
            )
            ctx.emit("approval_resolved", approval_id="auto", approved=True)
            return True
        approval_id = uuid.uuid4().hex[:10]
        slot = ApprovalSlot(approval_id, action, ctx.conversation_id, ctx.run_id)
        with self._approval_lock:
            self._approvals[approval_id] = slot
        ctx.emit("approval_request", approval_id=approval_id, action=action)
        cancelled = False
        while True:
            if ctx.cancel_event.is_set():
                cancelled = True
                break
            if slot.event.wait(0.1):
                break
        with self._approval_lock:
            self._approvals.pop(approval_id, None)
        if cancelled:
            ctx.emit("approval_resolved", approval_id=approval_id, approved=False, cancelled=True)
            raise CancelledRun()
        approved = bool(slot.approved)
        audit.log(
            "approval_decision",
            conversation_id=ctx.conversation_id,
            run_id=ctx.run_id,
            approval_id=approval_id,
            tool=action.get("tool"),
            approved=approved,
        )
        ctx.emit("approval_resolved", approval_id=approval_id, approved=approved)
        return approved

    def resolve_approval(self, approval_id: str, approved: bool) -> bool:
        with self._approval_lock:
            slot = self._approvals.get(str(approval_id))
        if not slot:
            return False
        slot.approved = bool(approved)
        slot.event.set()
        return True

    # ------------------------------------------------------------------ public: send / stop
    def send_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        text = (text or "").strip()
        if not text:
            raise ValueError("Le message est vide.")
        if len(text) > 20000:
            raise ValueError("Le message est trop long (20000 caractères maximum).")
        if not self.db.get_conversation_row(conversation_id):
            raise ValueError("Discussion introuvable.")
        with self._lock:
            if self._active and self._active.thread and self._active.thread.is_alive():
                raise RuntimeError("Une réponse est déjà en cours. Arrêtez-la avant d'envoyer un autre message.")
            user_msg = self.db.add_message(conversation_id, "user", text)
            conv = self.db.get_conversation_row(conversation_id)
            run_id = uuid.uuid4().hex[:10]
            cancel_event = threading.Event()
            job = self.db.create_job(run_id, "pending", conversation_id=conversation_id)
            active = ActiveRun(
                run_id=run_id,
                conversation_id=conversation_id,
                cancel_event=cancel_event,
                job_id=job["id"],
            )
            thread = threading.Thread(
                target=self._run,
                args=(active, user_msg),
                name=f"desk-run-{run_id}",
                daemon=True,
            )
            active.thread = thread
            self._active = active
            self._jobs[job["id"]] = {
                "job_id": job["id"],
                "run_id": run_id,
                "conversation_id": conversation_id,
                "active": active,
                "status": "pending",
            }
        self._emit("conversation_updated", conversation=conv)
        audit.log("chat_send", conversation_id=conversation_id, run_id=run_id, chars=len(text))
        thread.start()
        return {"run_id": run_id, "conversation_id": conversation_id, "user_message": user_msg}

    # ------------------------------------------------------------------ worker
    def _run(self, active: ActiveRun, user_msg: dict[str, Any]) -> None:
        cid = active.conversation_id
        run_id = active.run_id
        job_id = getattr(active, "job_id", None)
        ctx = RunContext(self, run_id, cid, active.cancel_event)
        ctx.job_id = job_id
        ctx.run_start_ts = time.time()
        self._emit("run_started", conversation_id=cid, run_id=run_id, user_message=user_msg)
        if job_id:
            self.db.update_job(job_id, status="running")
        try:
            # Libérer la VRAM avant le run si un modèle est déjà chargé.
            try:
                unload_if_loaded = getattr(self.ollama, "unload_if_loaded", None)
                if unload_if_loaded is not None:
                    unload_if_loaded()
            except Exception:
                pass
            self._agent_loop(ctx)
            meta_extra = getattr(ctx, "meta_extra", None) or {}
            result = {
                "files_modified": meta_extra.get("files_modified", []),
                "commands_executed": meta_extra.get("commands_executed", []),
                "lint_or_test_run": bool(meta_extra.get("lint_or_test_run")),
                "tests_passed": int(meta_extra.get("tests_passed", 0)),
                "tests_failed": int(meta_extra.get("tests_failed", 0)),
                "steps_taken": int(meta_extra.get("steps_taken", 0)),
                "checkpoints": meta_extra.get("checkpoints", []),
                "status": meta_extra.get("status", "terminé"),
                "corrections_attempted": int(meta_extra.get("corrections_attempted", 0)),
                "corrections_succeeded": int(meta_extra.get("corrections_succeeded", 0)),
                "final_verification": bool(meta_extra.get("final_verification", False)),
            }
            content = ctx.assistant_text.strip() or "(Aucune réponse texte.)"
            result["output"] = content
            result["plan"] = ctx.plan
            if job_id:
                self.db.update_job(job_id, status="completed", result_json=json.dumps(result, ensure_ascii=False))
            meta = self._build_meta(ctx)
            msg = self.db.add_message(cid, "assistant", content, meta)
            conv = self.db.get_conversation_row(cid)
            self._emit("assistant_done", conversation_id=cid, run_id=run_id, message=msg)
            self._emit("conversation_updated", conversation=conv)
        except CancelledRun:
            partial = ctx.assistant_text.rstrip()
            audit.log("run_cancelled", conversation_id=cid, run_id=run_id)
            # V3 : passage à l'état annulé.
            if self.mission_state:
                self._transition_to(ctx, AgentState.CANCELLED)
            if job_id:
                self.db.update_job(job_id, status="cancelled")
            if partial.strip():
                meta = self._build_meta(ctx)
                meta["cancelled"] = True
                msg = self.db.add_message(cid, "assistant", partial, meta)
                conv = self.db.get_conversation_row(cid)
                self._emit("assistant_done", conversation_id=cid, run_id=run_id, message=msg)
                self._emit("conversation_updated", conversation=conv)
            self._emit("run_cancelled", conversation_id=cid, run_id=run_id)
        except OllamaError as exc:
            audit.log("run_error", conversation_id=cid, run_id=run_id, error=str(exc))
            if job_id:
                self.db.update_job(job_id, status="failed", error=str(exc))
            self._emit("run_error", conversation_id=cid, run_id=run_id, message=str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            traceback.print_exc()
            audit.log("run_error", conversation_id=cid, run_id=run_id, error=f"{type(exc).__name__}: {exc}")
            if job_id:
                self.db.update_job(job_id, status="failed", error=f"{type(exc).__name__}: {exc}")
            self._emit(
                "run_error",
                conversation_id=cid,
                run_id=run_id,
                message=f"Erreur interne : {type(exc).__name__} : {exc}",
            )
        finally:
            if job_id:
                try:
                    job = self.db.get_job(job_id)
                    if job and job["status"] in ("pending", "running"):
                        self.db.update_job(job_id, status="interrupted")
                except Exception:
                    pass
            try:
                self._maybe_unload_model()
            except Exception:
                pass
            with self._lock:
                if self._active is active:
                    self._active = None
                if job_id:
                    self._jobs.pop(job_id, None)
            self._emit("run_ended", conversation_id=cid, run_id=run_id)

    def _build_meta(self, ctx: RunContext) -> dict[str, Any]:
        meta = {
            "events": ctx.events,
            "plan": ctx.plan,
            "sources": ctx.sources,
            "cancelled": False,
            "usage": ctx.usage,
        }
        extra = getattr(ctx, "meta_extra", None)
        if extra:
            meta.update(extra)
        return meta

    def _reset_llm_counter(self) -> None:
        with self._lock:
            self._calls_since_unload = 0

    def _maybe_unload_model(self) -> bool:
        """Unload the Ollama runner after N LLM calls to release context
        checkpoints / prompt cache / host commit before memory runs out."""
        threshold = config.RELOAD_AFTER_LLM_CALLS
        if threshold <= 0:
            return False
        with self._lock:
            count = getattr(self, "_calls_since_unload", 0)
            if count < threshold:
                return False
            self._calls_since_unload = 0
        with self._unload_lock:
            ok = self.ollama.unload_model()
        audit.log("model_unloaded", ok=ok, after_calls=count, reason="periodic")
        return ok

    # ------------------------------------------------------------------ prompt / loop
    def _build_system_prompt(self) -> str:
        memories = self.db.list_memories()
        lines: list[str] = []
        total = 0
        for m in reversed(memories[-config.MAX_MEMORY_IN_PROMPT :]):
            text = _clip(str(m.get("text") or "").replace("\n", " ").strip(), 220)
            if not text:
                continue
            line = f"- {text}"
            if lines and total + len(line) > config.MAX_MEMORY_PROMPT_CHARS:
                break
            lines.append(line)
            total += len(line) + 1
        # P7 : faits structurés pertinents (recherche par objectif + pertinence × confidence).
        search_mem = getattr(self.db, "search_memory", None)
        facts: list[dict[str, Any]] = []
        if search_mem:
            query = ""
            if self.mission_state and self.mission_state.objective:
                query = self.mission_state.objective
            try:
                facts = search_mem(query, limit=config.MAX_MEMORY_IN_PROMPT, max_chars=config.MAX_MEMORY_PROMPT_CHARS)
            except Exception:
                facts = []
        for f in facts:
            text = _clip(str(f.get("text") or f.get("pattern_text") or "").replace("\n", " ").strip(), 220)
            if not text:
                continue
            cat = f" [{f.get('category')}]" if f.get("category") else ""
            conf = f" (confiance {f.get('confidence', 0):.0f})" if f.get("confidence") is not None else ""
            line = f"- fait{cat}{conf}: {text}"
            if lines and total + len(line) > config.MAX_MEMORY_PROMPT_CHARS:
                break
            lines.append(line)
            total += len(line) + 1
        mem_text = "\n".join(lines) if lines else "(aucun souvenir enregistré)"
        date = datetime.now().strftime("%d/%m/%Y")
        mode = "auto" if getattr(self, "_auto_approve_mode", bool(config.AUTO_APPROVE_MODE)) else "manuel"
        return build_system_prompt(mem_text, date, mode)

    def _agent_loop(self, ctx: RunContext) -> None:
        system_prompt = self._build_system_prompt()
        history: list[dict[str, Any]] = []
        for m in self.db.get_messages(ctx.conversation_id):
            if m["role"] in ("user", "assistant") and (m.get("content") or "").strip():
                history.append({"role": m["role"], "content": m["content"]})
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}] + history

        finished = False
        # --- run-level tracking ---
        run_start = time.monotonic()
        last_file_change_step = -1
        consecutive_unproductive = 0
        files_modified: list[str] = []
        commands_executed: list[dict[str, Any]] = []
        python_files_modified: set[str] = set()
        lint_or_test_run = False
        tests_passed = 0
        tests_failed = 0
        checkpoints: list[str] = []
        step = 0
        corrections_attempted = 0
        corrections_succeeded = 0
        final_verification = False
        run_had_any_failure = False
        run_status = "terminé"
        MAX_CORRECTION_ATTEMPTS = 3
        # Boucle adaptative : pas de limite d'étapes fixe arbitraire. On s'arrête
        # sur épuisement du temps, des tokens, complétion de la tâche ou blocage.
        token_budget_limit = int(config.NUM_CTX * 0.85)
        token_compact_threshold = int(config.NUM_CTX * 0.80)
        token_budget_used = 0

        # --- V3 : initialisation de la mission et de la machine à états ---
        user_goal = ""
        for m in reversed(history):
            if m.get("role") == "user" and m.get("content"):
                user_goal = str(m["content"]).strip()
                break
        self.mission_state = MissionState(
            objective=user_goal,
            current_state=AgentState.UNDERSTAND,
        )
        # Déduire des contraintes simples à partir du contexte.
        self.mission_state.constraints.append(
            f"budget_tokens_max={config.NUM_CTX}"
        )
        self.mission_state.constraints.append(
            f"temps_max_s={config.MAX_TOTAL_RUNTIME_S}"
        )
        self._emit_mission_state(ctx)
        # V3 : passage de l'état initial à l'exploration de l'objectif.
        self._transition_to(ctx, AgentState.EXPLORE)
        while True:
            # Global run timeout: finalize with what was accomplished.
            elapsed = time.monotonic() - run_start
            if elapsed >= config.MAX_TOTAL_RUNTIME_S:
                note = f"\n\n> Temps de run écoulé ({config.MAX_TOTAL_RUNTIME_S}s). Finalisation avec ce qui a été accompli."
                ctx.assistant_text += note
                ctx.emit("delta", text=note)
                break
            if ctx.cancel_event.is_set():
                raise CancelledRun()
            # Budget de tokens (prompt_eval_count + eval_count via ctx.usage) :
            # quand le total approche 80 % de NUM_CTX, on décharge le modèle,
            # on compacte le contexte et on recharge proprement à l'étape
            # suivante, au lieu de s'arrêter net.
            if token_budget_used >= token_compact_threshold:
                try:
                    self.ollama.unload_model()
                except Exception:
                    pass
                messages = _fit_messages(messages)
                token_budget_used = 0
                self._reset_llm_counter()
                continue
            if token_budget_used >= token_budget_limit:
                note = f"\n\n> Budget de tokens atteint ({config.NUM_CTX}). Finalisation avec ce qui a été accompli."
                ctx.assistant_text += note
                ctx.emit("delta", text=note)
                break
            call_messages = _fit_messages(messages)
            step_chunks: list[str] = []
            step_start = time.monotonic()

            def on_delta(chunk: str) -> None:
                if not step_chunks and ctx.assistant_text.strip() and not ctx.assistant_text.endswith("\n"):
                    ctx.assistant_text += "\n\n"
                    ctx.emit("delta", text="\n\n")
                step_chunks.append(chunk)
                ctx.assistant_text += chunk
                ctx.emit("delta", text=chunk)

            def retry_messages(attempt: int, _messages: list[dict[str, Any]] = messages) -> list[dict[str, Any]]:
                # Retry is a cleaner, shorter prompt. It only re-runs the LLM
                # generation; tools already executed in this step are untouched.
                factor = 0.7 if attempt <= 1 else 0.45
                return _fit_messages(
                    _messages,
                    budget=max(900, int(config.MAX_HISTORY_CHARS * factor)),
                    newest_tool_limit=600 if attempt <= 1 else 300,
                )

            def on_retry(attempt: int, error: str) -> None:
                self._reset_llm_counter()
                audit.log(
                    "llm_retry",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    step=step,
                    attempt=attempt,
                    error=error[:300],
                )

            content, tool_calls, stats = self.ollama.chat_stream(
                call_messages,
                TOOL_SPECS,
                ctx.cancel_event,
                on_delta,
                retry_messages=retry_messages,
                on_retry=on_retry,
            )
            with self._lock:
                self._calls_since_unload = getattr(self, "_calls_since_unload", 0) + 1
            ctx.usage.append(stats)
            token_budget_used += int(stats.get("prompt_eval_count") or 0) + int(stats.get("eval_count") or 0)
            # Release checkpoints/prompt cache between steps once the threshold
            # is reached (the next call reloads a clean runner).
            self._maybe_unload_model()
            step_text = "".join(step_chunks)
            step_dur = time.monotonic() - step_start
            if ctx.cancel_event.is_set():
                raise CancelledRun()

            # Step timeout: model produced nothing useful within the limit.
            if step_dur > config.MAX_STEP_TIMEOUT_S and not tool_calls and not step_text.strip():
                self._emit(
                    "run_error",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    message=(
                        f"Le modèle n'a produit aucun appel d'outil ni texte à l'étape {step + 1} "
                        f"après {config.MAX_STEP_TIMEOUT_S}s. Arrêt propre."
                    ),
                )
                break
            if not tool_calls:
                finished = True
                break

            normalized_calls = [
                {
                    "function": {
                        "name": str((c.get("function") or {}).get("name") or ""),
                        "arguments": (c.get("function") or {}).get("arguments") or {},
                    },
                    "invalid_args": bool(c.get("invalid_args")),
                }
                for c in tool_calls
            ]
            messages.append(
                {
                    "role": "assistant",
                    "content": step_text,
                    "tool_calls": normalized_calls,
                }
            )

            step_had_file_change = False
            step_had_useful_call = False
            step_had_failure = False
            step_failure_summary = ""
            step_correction_attempts = 0

            # V3 : passage à l'exécution des outils.
            self._transition_to(ctx, AgentState.EXECUTE)
            for idx, call in enumerate(normalized_calls):
                if ctx.cancel_event.is_set():
                    raise CancelledRun()
                fn = call["function"]
                name = fn["name"]
                args = fn["arguments"]
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        args = {"_raw": args}
                if not isinstance(args, dict):
                    args = {}
                label = TOOL_LABELS.get(name, name or "Outil")
                detail = describe_call(name, args)
                event_id = f"{ctx.run_id}-{step}-{idx}"
                show = name != "update_plan"
                # Si les arguments JSON de l'appel d'outil sont invalides
                # (tronqués), on ne l'exécute pas : on renvoie un résultat
                # d'erreur au modèle pour qu'il puisse corriger son appel.
                if call.get("invalid_args"):
                    result = {
                        "ok": False,
                        "denied": False,
                        "summary": "Arguments d'outil invalides",
                        "error": "Les arguments de l'appel d'outil sont incomplets ou mal formés (JSON tronqué). Reformulez l'appel avec des arguments JSON complets.",
                        "invalid_args": True,
                    }
                    ok = bool(result.get("ok"))
                    denied = bool(result.get("denied"))
                    summary = str(result.get("summary") or ("Terminé" if ok else "Erreur"))
                    preview = _result_preview(name, result)
                    if show:
                        ctx.emit(
                            "tool_result",
                            id=event_id,
                            name=name,
                            label=label,
                            detail=detail,
                            ok=ok,
                            denied=denied,
                            summary=summary,
                            output_preview=preview,
                        )
                        ctx.events.append(
                            {
                                "type": "tool",
                                "id": event_id,
                                "name": name,
                                "label": label,
                                "detail": detail,
                                "ok": ok,
                                "denied": denied,
                                "summary": summary,
                                "output_preview": preview,
                            }
                        )
                    audit.log(
                        "tool_result",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        tool=name,
                        ok=ok,
                        denied=denied,
                        summary=summary,
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "content": _tool_payload(name, result),
                            "tool_name": name,
                        }
                    )
                    continue
                if show:
                    ctx.emit("tool_start", id=event_id, name=name, label=label, detail=detail)
                audit.log(
                    "tool_call",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    tool=name,
                    detail=detail,
                )

                pending_checkpoint = None
                # ---- store pre-edit content for rollback before mutating file tools ----
                if name in ("write_file", "edit_file"):
                    rel_arg = args.get("path") if isinstance(args, dict) else None
                    rel = _text(rel_arg) if rel_arg else ""
                    if rel:
                        try:
                            p = security.resolve_path(rel, must_exist=False, for_write=True)
                            if p.exists() and not p.is_dir():
                                self._last_edit_content[security.rel_to_workspace(p)] = p.read_text(
                                    encoding="utf-8", errors="replace"
                                )
                        except Exception:
                            pass  # no prior content to save (new file)
                    # Checkpoint git avant mutation (état restaurable par revert ciblé).
                    try:
                        cp = git_ops.commit_checkpoint(f"Checkpoint avant {name} de {rel}")
                        if cp and not cp.get("skipped") and cp.get("hash"):
                            pending_checkpoint = cp["hash"]
                            checkpoints.append(pending_checkpoint)
                    except Exception:
                        pass  # le checkpoint ne doit jamais faire échouer le run

                result = self.executor.execute(name, args, ctx)
                if ctx.cancel_event.is_set():
                    raise CancelledRun()
                if pending_checkpoint and isinstance(result, dict):
                    result["checkpoint"] = pending_checkpoint
                ok = bool(result.get("ok"))
                denied = bool(result.get("denied"))
                summary = str(result.get("summary") or ("Terminé" if ok else "Erreur"))
                preview = _result_preview(name, result)
                # Vague 3 : détection d'échec d'étape
                if not ok and not denied:
                    step_had_failure = True
                    run_had_any_failure = True
                    step_failure_summary = f"{name}: {summary}"
                    if name == "run_command" and result.get("exit_code") not in (None, 0):
                        step_failure_summary += f" (exit_code={result.get('exit_code')})"
                if show:
                    ctx.emit(
                        "tool_result",
                        id=event_id,
                        name=name,
                        label=label,
                        detail=detail,
                        ok=ok,
                        denied=denied,
                        summary=summary,
                        output_preview=preview,
                    )
                    ctx.events.append(
                        {
                            "type": "tool",
                            "id": event_id,
                            "name": name,
                            "label": label,
                            "detail": detail,
                            "ok": ok,
                            "denied": denied,
                            "summary": summary,
                            "output_preview": preview,
                        }
                    )
                audit.log(
                    "tool_result",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    tool=name,
                    ok=ok,
                    denied=denied,
                    summary=summary,
                )

                # ---- post-execution handling per tool ----
                if name == "run_command" and ok and not denied:
                    commands_executed.append(
                        {
                            "command": str(args.get("command", "")),
                            "exit_code": result.get("exit_code"),
                            "ok": ok,
                        }
                    )
                    step_had_useful_call = True
                    # Move 10: on error, inject stderr as a new user message so the model corrects.
                    if result.get("exit_code") not in (None, 0):
                        stderr = str(result.get("stderr") or "")
                        cmd = str(args.get("command", ""))
                        if stderr:
                            inject = (
                                f"La commande a échoué (code {result.get('exit_code')}):\n"
                                f"$ {cmd}\n{stderr}\n"
                                "Corrige le tir et relance la commande (ou essaie une autre approche)."
                            )
                            messages.append({"role": "user", "content": inject})
                            ctx.assistant_text += f"\n\n[stderr injecté pour correction]\n{inject[:500]}"
                elif name in ("write_file", "edit_file") and ok and not denied:
                    rel_out = str(result.get("path", ""))
                    if rel_out and rel_out not in files_modified:
                        files_modified.append(rel_out)
                    step_had_file_change = True
                    step_had_useful_call = True
                    last_file_change_step = step
                    # Move 22: verify file exists and is readable.
                    self._verify_file_exists(rel_out, ctx)
                    # Move 23: after editing a Python file, run lint + test.
                    if rel_out.endswith(".py"):
                        python_files_modified.add(rel_out)
                        check = self._run_post_edit_checks(rel_out, ctx, messages) or {}
                        lint_or_test_run = lint_or_test_run or bool(check.get("lint_or_test_run"))
                        tests_passed += int(check.get("tests_passed", 0))
                        tests_failed += int(check.get("tests_failed", 0))
                        step_had_useful_call = True
                elif name in ("lint_code", "run_python_file") and ok and not denied:
                    lint_or_test_run = True
                    step_had_useful_call = True
                elif name == "update_plan":
                    step_had_useful_call = True
                elif ok and not denied and name not in (
                    "read_file",
                    "list_files",
                    "list_files_recursive",
                    "search_documents",
                    "git_status",
                    "git_diff",
                    "memory_search",
                    "grep_files",
                    "search_code_symbols",
                    "get_file_info",
                    "read_env",
                    "list_installed_packages",
                    "read_json",
                ):
                    step_had_useful_call = True

                # Move 31: partial error handling — a safe tool failure does not fail the whole run.
                if not ok and not denied and name in config.AUTO_APPROVE_TOOLS:
                    audit.log(
                        "tool_safe_failure",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        tool=name,
                        summary=summary,
                    )

                messages.append(
                    {
                        "role": "tool",
                        "content": _tool_payload(name, result),
                        "tool_name": name,
                    }
                )

            # V3 : passage à l'observation des résultats d'outils.
            self._transition_to(ctx, AgentState.OBSERVE)

            # ---- Vague 3 : auto-correction après échec d'étape ----
            if step_had_failure:
                # V3 : passage à la vérification après échec.
                self._transition_to(ctx, AgentState.VERIFY)
                # Classer et enregistrer l'erreur pour la stratégie de récupération.
                self.mission_state.add_error(
                    self._classify_error("step", {"summary": step_failure_summary}),
                    step_failure_summary,
                )
                if step_correction_attempts < MAX_CORRECTION_ATTEMPTS:
                    corrections_attempted += 1
                    step_correction_attempts += 1
                    inject = (
                        f"L'étape précédente a échoué : {step_failure_summary}\n"
                        "Corrige le tir et réessaie (relis le fichier, corrige le code, puis relance la vérification)."
                    )
                    messages.append({"role": "user", "content": inject})
                    ctx.assistant_text += f"\n\n[correction #{step_correction_attempts}] {inject[:300]}"
                    ctx.emit(
                        "run_error",
                        message=f"Échec détecté, tentative de correction #{step_correction_attempts} : {step_failure_summary}",
                    )
                    continue  # re-appelle le LLM pour corriger sans incrémenter step
                else:
                    # V3 : tenter une replanification avant d'abandonner.
                    if self._attempt_replan(ctx):
                        self._transition_to(ctx, AgentState.REPLAN)
                        continue
                    # V3 : échec définitif après replanification.
                    self._transition_to(ctx, AgentState.BLOCKED)
                    note = (
                        f"\n\n> Échec après {MAX_CORRECTION_ATTEMPTS} tentatives de correction "
                        f"({step_failure_summary}). Arrêt du run."
                    )
                    ctx.assistant_text += note
                    ctx.emit("delta", text=note)
                    ctx.emit(
                        "run_error",
                        message=note.strip(),
                    )
                    run_status = "failed"
                    break
            else:
                # Étape réussie : on remet le compteur de correction à zéro.
                step_correction_attempts = 0
                if corrections_attempted > 0:
                    corrections_succeeded += 1
                    final_verification = True
                # V3 : passage à la vérification après une étape réussie.
                self._transition_to(ctx, AgentState.VERIFY)

            # ---- Move 8: blocking detection ----
            if step_had_file_change:
                consecutive_unproductive = 0
            elif step_had_useful_call:
                consecutive_unproductive = 0
            else:
                consecutive_unproductive += 1
                if consecutive_unproductive >= 2:
                    # V3 : passage à l'état bloqué.
                    self._transition_to(ctx, AgentState.BLOCKED)
                    block_msg = (
                        "Tu tournes en rond : deux étapes consécutives sans changement de fichier ni appel d'outil utile. "
                        "Essaie une autre approche (lis d'abord les fichiers, cherche les symboles, ou modifie le plan)."
                    )
                    self._emit(
                        "run_error",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        message=block_msg,
                    )
                    ctx.assistant_text += f"\n\n{block_msg}"
                    break

            # ---- Move 30: task done detection ----
            if ctx.plan and ctx.plan.get("steps") and int(ctx.plan.get("done") or 0) >= len(ctx.plan["steps"]):
                if step - last_file_change_step >= 2 and last_file_change_step >= 0:
                    # V3 : passage à l'état terminé.
                    self._transition_to(ctx, AgentState.COMPLETE)
                    finished = True
                    break

            # ---- Move 9: checkpoint in ctx.plan after file changes ----
            if step_had_file_change:
                plan = dict(ctx.plan or {})
                plan["last_file_change_step"] = step
                plan["files_modified"] = list(files_modified)
                plan["step"] = step + 1
                ctx.set_plan(plan)

            step += 1

        if not finished:
            # V3 : passage à l'état bloqué (budget épuisé sans complétion).
            self._transition_to(ctx, AgentState.BLOCKED)
            note = "\n\n> Budget ou étapes épuisé. Demandez-moi de continuer pour terminer la tâche."
            ctx.assistant_text += note
            ctx.emit("delta", text=note)
        else:
            ctx.complete_plan()
            if not run_had_any_failure:
                final_verification = True

        # ---- Move 28 & 24: end-of-run summary + forced verification ----
        meta_extra = self._build_end_of_run_meta(
            ctx,
            files_modified,
            commands_executed,
            python_files_modified,
            lint_or_test_run,
            tests_passed,
            tests_failed,
            checkpoints,
            step,
            run_status=run_status,
            corrections_attempted=corrections_attempted,
            corrections_succeeded=corrections_succeeded,
            final_verification=final_verification,
        )
        ctx.meta_extra = meta_extra

        # P7 : enregistrement de l'historique de la mission pour reprise et apprentissage.
        try:
            lessons = []
            if corrections_attempted > 0:
                lessons.append(f"{corrections_attempted} tentative(s) de correction, {corrections_succeeded} réussie(s).")
            if tests_failed > 0:
                lessons.append(f"{tests_failed} test(s) échoué(s).")
            if run_had_any_failure:
                lessons.append("Échecs rencontrés durant le run.")
            if final_verification:
                lessons.append("Vérification finale réussie.")
            lessons_str = "; ".join(lessons) if lessons else None
            self.db.add_mission_history(
                objective=getattr(self.mission_state, "objective", "") if self.mission_state else "",
                status=run_status,
                files_modified=list(files_modified) if files_modified else [],
                lessons_learned=lessons_str,
                result_json=meta_extra,
            )
        except Exception:
            pass

        # P9 : statistiques de performance du dernier run.
        self._last_run_stats = {
            "run_id": ctx.run_id,
            "status": run_status,
            "steps_taken": step,
            "files_modified": list(files_modified) if files_modified else [],
            "commands_executed": list(commands_executed) if commands_executed else [],
            "tests_passed": int(tests_passed),
            "tests_failed": int(tests_failed),
            "corrections_attempted": int(corrections_attempted),
            "corrections_succeeded": int(corrections_succeeded),
            "final_verification": bool(final_verification),
            "token_budget_used": int(token_budget_used),
            "token_budget_limit": int(token_budget_limit),
            "elapsed_s": round(time.time() - getattr(ctx, "run_start_ts", 0), 2),
        }

    # ------------------------------------------------------------------ helpers
    def _verify_file_exists(self, rel_path: str, ctx: RunContext) -> None:
        """Move 22: after write_file/edit_file, verify the file is readable."""
        try:
            p = security.resolve_path(rel_path, must_exist=True, for_write=False)
            if p.is_dir():
                ctx.emit(
                    "run_error",
                    message=f"Le chemin {rel_path} est un dossier, pas un fichier lisible.",
                )
                return
            p.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            ctx.emit(
                "run_error",
                message=f"Vérification échouée pour {rel_path}: {exc}",
            )

    def _run_post_edit_checks(self, rel_path: str, ctx: RunContext, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Move 23: after editing a Python file, run lint_code and run_python_file if a test exists."""
        result = {"lint_or_test_run": False, "tests_passed": 0, "tests_failed": 0}
        # Run lint_code.
        try:
            lint_result = self.executor.execute("lint_code", {"path": rel_path}, ctx)
            result["lint_or_test_run"] = True
            messages.append(
                {"role": "tool", "content": _tool_payload("lint_code", lint_result), "tool_name": "lint_code"}
            )
            if lint_result.get("ok"):
                audit.log(
                    "post_edit_lint",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    path=rel_path,
                    ok=True,
                )
            else:
                # Move 31: don't fail the run on lint failure.
                audit.log(
                    "post_edit_lint",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    path=rel_path,
                    ok=False,
                    summary=str(lint_result.get("summary")),
                )
        except Exception as exc:
            audit.log(
                "post_edit_lint_error",
                conversation_id=ctx.conversation_id,
                run_id=ctx.run_id,
                path=rel_path,
                error=str(exc),
            )

        # Look for an associated test file and run it.
        p = Path(rel_path)
        test_path = None
        for candidate in (f"tests/test_{p.stem}.py", f"tests/{p.stem}_test.py"):
            try:
                tp = security.resolve_path(candidate, must_exist=True, for_write=False)
                if tp.exists() and not tp.is_dir():
                    test_path = candidate
                    break
            except Exception:
                continue

        if test_path:
            try:
                run_result = self.executor.execute("run_python_file", {"path": test_path}, ctx)
                messages.append(
                    {
                        "role": "tool",
                        "content": _tool_payload("run_python_file", run_result),
                        "tool_name": "run_python_file",
                    }
                )
                if run_result.get("ok"):
                    result["tests_passed"] += 1
                    result["lint_or_test_run"] = True
                    audit.log(
                        "post_edit_test",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        path=test_path,
                        ok=True,
                    )
                else:
                    result["tests_failed"] += 1
                    audit.log(
                        "post_edit_test",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        path=test_path,
                        ok=False,
                        summary=str(run_result.get("summary")),
                    )
                    # Move 32: rollback offer if the test failed because of the edit.
                    self._offer_rollback(rel_path, ctx)
            except Exception as exc:
                audit.log(
                    "post_edit_test_error",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    path=test_path or "",
                    error=str(exc),
                )
        return result

    def _offer_rollback(self, rel_path: str, ctx: RunContext) -> None:
        """Move 32: offer to restore pre-edit content if a test/lint failed due to the edit."""
        key = security.rel_to_workspace(Path(rel_path)) if not rel_path.startswith("workspace/") else rel_path
        store = getattr(self, "_last_edit_content", None)
        old = store.get(key) if store else None
        if not old:
            return
        ctx.emit(
            "run_error",
            message=(
                f"Le test/lint a échoué après modification de {key}. "
                "Utilisez undo_last_edit pour restaurer le contenu précédent, ou corrigez le fichier manuellement."
            ),
        )

    def _build_end_of_run_meta(
        self,
        ctx: RunContext,
        files_modified: list[str],
        commands_executed: list[dict[str, Any]],
        python_files_modified: set[str],
        lint_or_test_run: bool,
        tests_passed: int = 0,
        tests_failed: int = 0,
        checkpoints: list[str] | None = None,
        steps_taken: int = 0,
        run_status: str = "terminé",
        corrections_attempted: int = 0,
        corrections_succeeded: int = 0,
        final_verification: bool = False,
    ) -> dict[str, Any]:
        """Move 28: end-of-run summary included in assistant_done meta."""
        status = "terminé"
        if ctx.plan and ctx.plan.get("steps"):
            done = int(ctx.plan.get("done") or 0)
            total = len(ctx.plan["steps"])
            if done < total:
                status = "en cours"
        # Move 24: forced verification — if Python files modified, require lint/test.
        if python_files_modified and not lint_or_test_run:
            status = "en cours"
        # Vague 3 : si les corrections sont épuisées, le run est en échec.
        if run_status == "failed":
            status = "failed"
            if not ctx.assistant_text.endswith("\n"):
                ctx.assistant_text += "\n"
            ctx.assistant_text += (
                "\n> Note : des fichiers Python ont été modifiés mais aucun test/lint n'a été exécuté sur eux. "
                "Le run n'est pas considéré comme totalement vérifié."
            )
        return {
            "files_modified": files_modified,
            "python_files_modified": sorted(python_files_modified),
            "commands_executed": commands_executed,
            "lint_or_test_run": lint_or_test_run,
            "tests_passed": int(tests_passed),
            "tests_failed": int(tests_failed),
            "checkpoints": list(checkpoints or []),
            "status": status,
            "steps_taken": int(steps_taken) if steps_taken else len(ctx.events),
            "job_id": getattr(ctx, "job_id", None),
            "corrections_attempted": int(corrections_attempted),
            "corrections_succeeded": int(corrections_succeeded),
            "final_verification": bool(final_verification),
        }

    # ------------------------------------------------------------------ V3 : machine à états de la mission
    def _emit_mission_state(self, ctx: RunContext) -> None:
        if not self.mission_state:
            return
        ms = self.mission_state
        ctx.emit(
            "mission_state",
            state=ms.current_state.value,
            objective=ms.objective,
            step_count=ms.step_count,
            replan_count=ms.replan_count,
            remaining=ms.remaining_count(),
            verified_facts=ms.verified_facts,
            errors=ms.errors_encountered[-5:],
            results=ms.results_obtained[-5:],
        )

    def _transition_to(self, ctx: RunContext, new_state: AgentState) -> bool:
        if not self.mission_state:
            return False
        if not _is_valid_transition(self.mission_state.current_state, new_state):
            return False
        old = self.mission_state.current_state
        self.mission_state.current_state = new_state
        self.mission_state.step_count += 1
        self._emit_mission_state(ctx)
        audit.log(
            "mission_state_transition",
            conversation_id=ctx.conversation_id,
            run_id=ctx.run_id,
            from_state=old.value,
            to_state=new_state.value,
            step=self.mission_state.step_count,
        )
        return True

    def _classify_error(self, tool_name: str, result: dict[str, Any]) -> str:
        summary = str(result.get("summary") or "")
        error = str(result.get("error") or "")
        exit_code = result.get("exit_code")
        text = f"{summary} {error}".lower()

        if tool_name == "run_command" and exit_code not in (None, 0):
            if "permission" in text or "accès refusé" in text:
                return "permission"
            if "module not found" in text or ("import" in text and "error" in text):
                return "dépendance"
            if "syntax" in text or "syntaxerror" in text:
                return "syntaxe"
            return "exécution"
        if tool_name in ("write_file", "edit_file") and not result.get("ok"):
            if "permission" in text or "accès refusé" in text:
                return "permission"
            return "exécution"
        if tool_name in ("lint_code", "run_python_file") and not result.get("ok"):
            if "syntax" in text or "syntaxerror" in text:
                return "syntaxe"
            return "test"
        if "non trouvé" in text or "introuvable" in text or "not found" in text:
            return "dépendance"
        if "refusé" in text or "denied" in text:
            return "permission"
        return "logique"

    def _verify_success_criteria(self, ctx: RunContext) -> bool:
        if not self.mission_state:
            return False
        if not self.mission_state.success_criteria:
            return bool(
                ctx.plan
                and ctx.plan.get("steps")
                and int(ctx.plan.get("done") or 0) >= len(ctx.plan["steps"])
            )
        verified = set(f.lower() for f in self.mission_state.verified_facts)
        positive = set(
            r["summary"].lower()
            for r in self.mission_state.results_obtained
            if r.get("ok")
        )
        for crit in self.mission_state.success_criteria:
            c = crit.lower()
            if not any(c in v or v in c for v in verified) and not any(
                c in p or p in c for p in positive
            ):
                return False
        return True

    def _attempt_replan(self, ctx: RunContext) -> bool:
        if not self.mission_state:
            return False
        if self.mission_state.replan_count >= self.mission_state.max_replans:
            return False
        self.mission_state.replan_count += 1
        self.mission_state.add_decision(
            "replan",
            f"Replanification #{self.mission_state.replan_count} après échec de vérification",
        )
        remaining = [t for t in self.mission_state.remaining_tasks if not t.get("done")]
        if remaining:
            steps = [t.get("description", str(t)) for t in remaining[:12]]
            ctx.set_plan({"steps": steps, "done": 0})
            self.mission_state.add_decision(
                "nouveau_plan",
                f"{len(steps)} étapes restantes pour atteindre l'objectif",
            )
            return True
        return False

    # ------------------------------------------------------------------ V3 : planification et autonomie (Priorité 3)
    def _decompose_objective(self, objective: str, ctx: RunContext) -> list[dict[str, Any]]:
        """Décompose un objectif complexe en sous-tâches avec dépendances.

        Utilise le LLM pour produire une liste JSON de tâches. En cas d'échec
        de parsing, revient à une décomposition par défaut (une seule tâche).
        """
        prompt = (
            "Décompose l'objectif suivant en sous-tâches concrètes et ordonnées.\n"
            "Réponds UNIQUEMENT avec un tableau JSON d'objets :\n"
            '[{"description": "...", "depends_on": [], "type": "explore|plan|execute|verify|modify|test"]}\n'
            f"\nObjectif : {objective}\n"
        )
        try:
            content, _tool_calls, _stats = self.ollama.chat_stream(
                [{"role": "user", "content": prompt}],
                TOOL_SPECS,
                ctx.cancel_event,
                lambda c: None,
            )
            import json as _json
            parsed = _json.loads(content)
            if isinstance(parsed, list):
                tasks = []
                for t in parsed[:12]:
                    if isinstance(t, dict) and t.get("description"):
                        tasks.append(
                            {
                                "description": str(t["description"]),
                                "depends_on": list(t.get("depends_on") or []),
                                "type": str(t.get("type", "execute")),
                                "done": False,
                            }
                        )
                if tasks:
                    return tasks
        except Exception:
            pass
        # Fallback : une tâche unique couvrant l'objectif.
        return [{"description": objective, "depends_on": [], "type": "execute", "done": False}]

    def _build_success_criteria(self, objective: str) -> list[str]:
        """Dérige des critères de réussite à partir de l'objectif utilisateur."""
        criteria = [
            f"L'objectif '{objective}' a été traité par au moins un appel d'outil pertinent.",
            "Aucune erreur bloquante n'est en cours après la dernière action.",
        ]
        low = objective.lower()
        if any(k in low for k in ("corrige", "bug", "erreur", "fix")):
            criteria.append("Les fichiers modifiés passent le lint et les tests associés.")
        if any(k in low for k in ("crée", "ajoute", "implémente", "nouveau")):
            criteria.append("Le(s) fichier(s) créé(s) existe(nt) et est(ont) lisible(s).")
        if any(k in low for k in ("analyse", "audit", "revue")):
            criteria.append("Un rapport d'analyse avec preuves a été produit.")
        return criteria

    def _sync_plan_to_mission(self, ctx: RunContext) -> None:
        """Synchronise le plan de contexte avec la mission (tâches restantes)."""
        if not self.mission_state or not ctx.plan:
            return
        steps = ctx.plan.get("steps") or []
        done = int(ctx.plan.get("done") or 0)
        tasks: list[dict[str, Any]] = []
        for i, s in enumerate(steps):
            tasks.append(
                {
                    "description": str(s),
                    "depends_on": [],
                    "type": "execute",
                    "done": i < done,
                }
            )
        self.mission_state.remaining_tasks = tasks

    def _mark_completed_tasks(self, ctx: RunContext) -> int:
        """Marque comme terminées les tâches dont les résultats sont positifs."""
        if not self.mission_state:
            return 0
        marked = 0
        positive_summaries = {
            r["summary"].lower()
            for r in self.mission_state.results_obtained
            if r.get("ok")
        }
        for task in self.mission_state.remaining_tasks:
            if task.get("done"):
                continue
            desc = str(task.get("description", "")).lower()
            if any(desc in p or p in desc for p in positive_summaries):
                task["done"] = True
                marked += 1
        return marked

    def _save_mission_to_job(self, ctx: RunContext) -> None:
        """Persiste l'état de la mission dans le job courant pour reprise."""
        if not self.mission_state or not ctx.job_id:
            return
        try:
            payload = {
                "objective": self.mission_state.objective,
                "current_state": self.mission_state.current_state.value,
                "verified_facts": self.mission_state.verified_facts,
                "remaining_tasks": self.mission_state.remaining_tasks,
                "errors": self.mission_state.errors_encountered,
                "results": self.mission_state.results_obtained,
                "decisions": self.mission_state.decisions_made,
                "replan_count": self.mission_state.replan_count,
            }
            job = self.db.get_job(ctx.job_id)
            if job:
                existing = {}
                try:
                    existing = json.loads(job.get("result_json") or "{}")
                except Exception:
                    existing = {}
                existing["mission_state"] = payload
                self.db.update_job(ctx.job_id, result_json=json.dumps(existing, ensure_ascii=False))
        except Exception:
            pass

    def _resume_mission_from_job(self, job_id: str) -> MissionState | None:
        """Restaure l'état de la mission depuis un job interrompu."""
        try:
            job = self.db.get_job(job_id)
            if not job:
                return None
            existing = {}
            try:
                existing = json.loads(job.get("result_json") or "{}")
            except Exception:
                existing = {}
            payload = existing.get("mission_state")
            if not payload:
                return None
            ms = MissionState(
                objective=str(payload.get("objective", "")),
                constraints=list(payload.get("constraints") or []),
                success_criteria=list(payload.get("success_criteria") or []),
                verified_facts=list(payload.get("verified_facts") or []),
                hypotheses=list(payload.get("hypotheses") or []),
                remaining_tasks=list(payload.get("remaining_tasks") or []),
                errors_encountered=list(payload.get("errors") or []),
                results_obtained=list(payload.get("results") or []),
                decisions_made=list(payload.get("decisions") or []),
                current_state=AgentState(str(payload.get("current_state", "explore"))),
                step_count=int(payload.get("replan_count", 0) or 0),
                max_steps=self.mission_state.max_steps if self.mission_state else 50,
                replan_count=int(payload.get("replan_count", 0) or 0),
                max_replans=self.mission_state.max_replans if self.mission_state else 3,
            )
            return ms
        except Exception:
            return None

    def _apply_plan_from_mission(self, ctx: RunContext) -> None:
        """Applique le plan de la mission au contexte de plan actuel."""
        if not self.mission_state:
            return
        steps = [
            str(t.get("description", ""))
            for t in self.mission_state.remaining_tasks
            if str(t.get("description", "")).strip()
        ][:12]
        done = int(
            sum(1 for t in self.mission_state.remaining_tasks if t.get("done"))
        )
        if steps:
            ctx.set_plan({"steps": steps, "done": done})

    # ------------------------------------------------------------------ V3 : planification et autonomie (Priorité 3)
    def _decompose_objective(self, objective: str, ctx: RunContext) -> list[dict[str, Any]]:
        """Décompose un objectif complexe en sous-tâches avec dépendances.

        Utilise le LLM pour produire une liste JSON de tâches. En cas d'échec
        de parsing, revient à une décomposition par défaut (une seule tâche).
        """
        prompt = (
            "Décompose l'objectif suivant en sous-tâches concrètes et ordonnées.\n"
            "Réponds UNIQUEMENT avec un tableau JSON d'objets :\n"
            '[{"description": "...", "depends_on": [], "type": "explore|plan|execute|verify|modify|test"]}\n'
            f"\nObjectif : {objective}\n"
        )
        try:
            content, _tool_calls, _stats = self.ollama.chat_stream(
                [{"role": "user", "content": prompt}],
                TOOL_SPECS,
                ctx.cancel_event,
                lambda c: None,
            )
            import json as _json
            parsed = _json.loads(content)
            if isinstance(parsed, list):
                tasks = []
                for t in parsed[:12]:
                    if isinstance(t, dict) and t.get("description"):
                        tasks.append(
                            {
                                "description": str(t["description"]),
                                "depends_on": list(t.get("depends_on") or []),
                                "type": str(t.get("type", "execute")),
                                "done": False,
                            }
                        )
                if tasks:
                    return tasks
        except Exception:
            pass
        # Fallback : une tâche unique couvrant l'objectif.
        return [{"description": objective, "depends_on": [], "type": "execute", "done": False}]

    def _build_success_criteria(self, objective: str) -> list[str]:
        """Dérige des critères de réussite à partir de l'objectif utilisateur."""
        criteria = [
            f"L'objectif '{objective}' a été traité par au moins un appel d'outil pertinent.",
            "Aucune erreur bloquante n'est en cours après la dernière action.",
        ]
        low = objective.lower()
        if any(k in low for k in ("corrige", "bug", "erreur", "fix")):
            criteria.append("Les fichiers modifiés passent le lint et les tests associés.")
        if any(k in low for k in ("crée", "ajoute", "implémente", "nouveau")):
            criteria.append("Le(s) fichier(s) créé(s) existe(nt) et est(ont) lisible(s).")
        if any(k in low for k in ("analyse", "audit", "revue")):
            criteria.append("Un rapport d'analyse avec preuves a été produit.")
        return criteria

    def _sync_plan_to_mission(self, ctx: RunContext) -> None:
        """Synchronise le plan de contexte avec la mission (tâches restantes)."""
        if not self.mission_state or not ctx.plan:
            return
        steps = ctx.plan.get("steps") or []
        done = int(ctx.plan.get("done") or 0)
        tasks: list[dict[str, Any]] = []
        for i, s in enumerate(steps):
            tasks.append(
                {
                    "description": str(s),
                    "depends_on": [],
                    "type": "execute",
                    "done": i < done,
                }
            )
        self.mission_state.remaining_tasks = tasks

    def _mark_completed_tasks(self, ctx: RunContext) -> int:
        """Marque comme terminées les tâches dont les résultats sont positifs."""
        if not self.mission_state:
            return 0
        marked = 0
        positive_summaries = {
            r["summary"].lower()
            for r in self.mission_state.results_obtained
            if r.get("ok")
        }
        for task in self.mission_state.remaining_tasks:
            if task.get("done"):
                continue
            desc = str(task.get("description", "")).lower()
            if any(desc in p or p in desc for p in positive_summaries):
                task["done"] = True
                marked += 1
        return marked

    def _save_mission_to_job(self, ctx: RunContext) -> None:
        """Persiste l'état de la mission dans le job courant pour reprise."""
        if not self.mission_state or not ctx.job_id:
            return
        try:
            payload = {
                "objective": self.mission_state.objective,
                "current_state": self.mission_state.current_state.value,
                "verified_facts": self.mission_state.verified_facts,
                "remaining_tasks": self.mission_state.remaining_tasks,
                "errors": self.mission_state.errors_encountered,
                "results": self.mission_state.results_obtained,
                "decisions": self.mission_state.decisions_made,
                "replan_count": self.mission_state.replan_count,
            }
            job = self.db.get_job(ctx.job_id)
            if job:
                existing = {}
                try:
                    existing = json.loads(job.get("result_json") or "{}")
                except Exception:
                    existing = {}
                existing["mission_state"] = payload
                self.db.update_job(ctx.job_id, result_json=json.dumps(existing, ensure_ascii=False))
        except Exception:
            pass

    def _resume_mission_from_job(self, job_id: str) -> MissionState | None:
        """Restaure l'état de la mission depuis un job interrompu."""
        try:
            job = self.db.get_job(job_id)
            if not job:
                return None
            existing = {}
            try:
                existing = json.loads(job.get("result_json") or "{}")
            except Exception:
                existing = {}
            payload = existing.get("mission_state")
            if not payload:
                return None
            ms = MissionState(
                objective=str(payload.get("objective", "")),
                constraints=list(payload.get("constraints") or []),
                success_criteria=list(payload.get("success_criteria") or []),
                verified_facts=list(payload.get("verified_facts") or []),
                hypotheses=list(payload.get("hypotheses") or []),
                remaining_tasks=list(payload.get("remaining_tasks") or []),
                errors_encountered=list(payload.get("errors") or []),
                results_obtained=list(payload.get("results") or []),
                decisions_made=list(payload.get("decisions") or []),
                current_state=AgentState(str(payload.get("current_state", "explore"))),
                step_count=int(payload.get("replan_count", 0) or 0),
                max_steps=self.mission_state.max_steps if self.mission_state else 50,
                replan_count=int(payload.get("replan_count", 0) or 0),
                max_replans=self.mission_state.max_replans if self.mission_state else 3,
            )
            return ms
        except Exception:
            return None

    def _apply_plan_from_mission(self, ctx: RunContext) -> None:
        """Applique le plan de la mission au contexte de plan actuel."""
        if not self.mission_state:
            return
        steps = [
            str(t.get("description", ""))
            for t in self.mission_state.remaining_tasks
            if str(t.get("description", "")).strip()
        ][:12]
        done = int(
            sum(1 for t in self.mission_state.remaining_tasks if t.get("done"))
        )
        if steps:
            ctx.set_plan({"steps": steps, "done": done})

    # ------------------------------------------------------------------ V3 : self-correction avancée (Priorité 6)
    def _build_correction_prompt(
        self, tool: str, error_type: str, error_message: str, previous_attempts: list[dict[str, Any]]
    ) -> str:
        """Construit un prompt de correction qui exploite les échecs précédents.

        Chaque nouvelle tentative doit proposer une approche différente,
        pas répéter la même erreur.
        """
        lines = [
            f"L'outil '{tool}' a échoué (type d'erreur : {error_type}).",
            f"Erreur : {error_message}",
            "",
            "Tentatives précédentes pour cet outil :",
        ]
        for att in previous_attempts[-3:]:
            lines.append(
                f"  - étape {att['step']}: ok={att['result_ok']}, erreur={att['error_type']}"
            )
        lines.extend(
            [
                "",
                "Consigne :",
                "- Ne répète PAS la même approche qui a échoué.",
                "- Analyse l'erreur et propose une correction différente.",
                "- Si c'est une erreur de dépendance, installe le paquet manquant ou corrige l'import.",
                "- Si c'est une erreur de syntaxe, relis le fichier et corrige la ligne indiquée.",
                "- Si c'est une erreur de permission, vérifie les droits d'accès au fichier.",
                "- Si c'est une erreur logique, reconsidère l'approche entière.",
                "Réponds avec l'appel d'outil corrigé ou une explication de la nouvelle approche.",
            ]
        )
        return "\n".join(lines)

    def _refine_correction(
        self, ctx: RunContext, tool: str, error_type: str, error_message: str, args: dict[str, Any]
    ) -> bool:
        """Tente une correction après échec, en exploitant les tentatives précédentes.

        Retourne True si une correction a été injectée (le LLM doit être rappelé),
        False si la correction est impossible (trop de répétitions identiques).
        """
        if not self.mission_state:
            return False
        # Interdire les répétitions identiques sans changement pertinent.
        if self.mission_state.is_identical_retry(tool, args):
            self.mission_state.add_decision(
                "bloque_repetition",
                f"Tentative identique détectée pour {tool}, arrêt des répétitions.",
            )
            return False
        # Enregistrer la tentative échouée.
        result = {"ok": False, "error": error_message}
        self.mission_state.record_attempt(tool, args, result, error_type)
        # Construire un prompt de correction exploitant les échecs précédents.
        correction = self._build_correction_prompt(tool, error_type, error_message, self.mission_state.attempt_history)
        messages = getattr(ctx, "messages", None)
        if messages is not None:
            messages.append({"role": "user", "content": correction})
        ctx.assistant_text += f"\n\n[correction] {error_type}: {error_message[:200]}"
        ctx.emit(
            "run_error",
            message=f"Correction nécessaire ({error_type}): {error_message}",
        )
        return True

    def _verify_before_complete(self, ctx: RunContext) -> bool:
        """Vérifie systématiquement les critères de réussite avant de déclarer terminé."""
        if not self.mission_state:
            return True
        # Aucun critère explicite : le plan doit être complété et aucune erreur bloquante.
        if not self.mission_state.success_criteria:
            return bool(
                ctx.plan
                and ctx.plan.get("steps")
                and int(ctx.plan.get("done") or 0) >= len(ctx.plan["steps"])
                and not any(
                    e["type"] in ("permission", "dépendance")
                    for e in self.mission_state.errors_encountered[-3:]
                )
            )
        # Vérifier chaque critère contre les faits vérifiés et les résultats positifs.
        return self._verify_success_criteria(ctx)
