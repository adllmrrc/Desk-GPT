"""Agent loop: builds context, calls local Ollama, executes tools with user approval."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable
from pathlib import Path

from . import audit, config, extras, git_ops
from .db import Database
from .docs import DocumentIndex
from .ollama import OllamaClient, OllamaError
from .security import CancelledRun
from . import security
from .tools import (
    ALL_TOOL_NAMES,
    CORE_TOOLS,
    TOOL_LABELS,
    TOOL_SPECS,
    ToolExecutor,
    describe_call,
    extra_tools_for_text,
    select_tool_specs,
    _mask_secret,
    _text,
)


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


# Spécialité de chaque mode (hors dark, qui a son propre prompt NEXUS-Ω).
THEME_SPECIALTIES: dict[str, str] = {
    "neon": (
        "\n\n# SPÉCIALITÉ DU MODE NÉON\n"
        "Assistant généraliste clair et chaleureux : création, rédaction, documents, explications. "
        "Réponds de façon fluide et pédagogue ; propose des idées et des reformulations quand c'est utile."
    ),
    "matrix": (
        "\n\n# SPÉCIALITÉ DU MODE MATRIX\n"
        "Spécialiste code et terminal : lecture, écriture et exécution de code. "
        "Réponses courtes et techniques, code d'abord, sorties de commandes citées telles quelles."
    ),
    "red": (
        "\n\n# SPÉCIALITÉ DU MODE ALERTE ROUGE\n"
        "Spécialiste sécurité, audit et opérations : repère les risques, vérifie avant d'agir, "
        "signale toute action destructive ou incertaine. Réponses structurées et factuelles."
    ),
}


PROJECT_PROTOCOL = (
    "\n\n# PROJET DE A À Z\n"
    "1. update_plan d'abord : au moins 3 étapes (explorer, coder, tester, vérifier, livrer). Aucun autre outil avant.\n"
    "2. Modifie les fichiers par petites étapes : chaque edit_file reste court (moins de 40 lignes). "
    "Ne réécris pas un fichier entier pour un petit changement.\n"
    "3. Lance les tests réels (`python -m unittest -v` ou `pytest`), lis la sortie.\n"
    "4. Test rouge : corrige et relance jusqu'à 0 échec, sans modifier les tests.\n"
    "5. Avant de finir : update_plan avec done = nombre d'étapes.\n"
    "6. Relis la demande initiale point par point et vérifie que chaque point est fait.\n"
    "7. Jamais « terminé » sans fichier modifié et tests verts ; sinon dis ce qui bloque.\n"
    "8. Livrer : fichiers modifiés, commande testée, résultat.\n"
    "9. Réponds dans la langue du dernier message de l'utilisateur.\n"
)


# Recettes courtes par type de tâche (injectées au début d'un projet).
_TASK_RECIPES: dict[str, tuple[tuple[str, ...], str]] = {
    "tdd": (
        ("tdd", "test d'abord", "tests d'abord", "test-driven", "test driven", "écris d'abord les tests", "ecris d'abord les tests", "écris les tests avant"),
        "[Recette TDD] 1) Écris d'abord un test dans tests/ qui décrit le comportement demandé (rouge). "
        "2) Lance-le avec run_tests et vérifie qu'il échoue pour la bonne raison. "
        "3) Implémente le code minimal pour le faire passer. 4) Relance toute la suite jusqu'à 0 échec.",
    ),
    "cli": (
        ("cli", "commande", "argument", "alertes", "option"),
        "[Recette CLI] 1) Lis le module CLI et ses tests. 2) Ajoute la commande dans la fonction main "
        "(if args[0] == \"nom\": ...). 3) Mets à jour l'aide/erreur de commandes. 4) Ajoute des tests "
        "pour la nouvelle commande et vérifie que les commandes existantes marchent encore.",
    ),
    "tests": (
        ("test", "tests", "unittest", "pytest", "vérifie"),
        "[Recette tests] Ajoute des tests dans tests/ (unittest ou pytest), un par comportement demandé. "
        "Lance toute la suite (run_tests ou python -m unittest discover -s tests -t .). "
        "Ne modifie pas un test existant pour le faire passer : corrige le code.",
    ),
    "bug": (
        ("bug", "corrige", "corriger", "erreur", "répare"),
        "[Recette bug] Reproduis le bug par un test ou une commande, corrige la cause dans le code, "
        "relance les tests jusqu'à 0 échec, puis explique la cause et la preuve.",
    ),
    "json": (
        ("json", "données", "donnees", "config"),
        "[Recette JSON] Lis le fichier JSON avec read_json ou read_file, valide la structure attendue, "
        "modifie avec write_json ou edit_file, relis le fichier après écriture.",
    ),
    "refactor": (
        ("refactor", "renomme", "nettoie", "réorganise", "reorganise"),
        "[Recette refactor] Utilise rename_symbol pour renommer proprement, garde le comportement "
        "identique, relance toute la suite de tests avant et après.",
    ),
}


def _recipe_for_task(text: str) -> str:
    low = " " + str(text or "").lower() + " "
    for keywords, recipe in _TASK_RECIPES.values():
        if any(k in low for k in keywords):
            return recipe
    return ""


_PROJECT_PROFILE_CACHE: dict[str, tuple[float, str]] = {}


def _find_project_rules() -> str:
    """Lit AGENTS.md, DESK.md ou .desk/RULES.md à la racine du workspace."""
    for name in ("AGENTS.md", "DESK.md", ".desk/RULES.md"):
        try:
            path = security.resolve_path(name, must_exist=False)
            if path.exists() and path.is_file() and path.stat().st_size <= 20000:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text[:1600]
        except Exception:
            continue
    return ""


def _project_profile() -> str:
    """Carte du projet mise en cache : pile, commandes probables, fichiers clés."""
    try:
        ws = config.WORKSPACE.resolve()
    except Exception:
        return ""
    now = time.time()
    cached = _PROJECT_PROFILE_CACHE.get(str(ws))
    if cached and now - cached[0] < 15:
        return cached[1]
    parts: list[str] = []
    try:
        names = {p.name.lower(): p for p in ws.iterdir() if p.is_file()} if ws.exists() else {}
        dirs = {p.name.lower() for p in ws.iterdir() if p.is_dir()} if ws.exists() else set()
    except Exception:
        names, dirs = {}, set()
    if any(k in names for k in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg")) or "tests" in dirs or any(n.endswith(".py") for n in names):
        parts.append("Python")
        if "pytest.ini" in names or "pyproject.toml" in names or "tests" in dirs:
            parts.append("tests: run_tests (pytest/unittest)")
    if "package.json" in names:
        parts.append("Node")
        try:
            data = json.loads((ws / "package.json").read_text(encoding="utf-8", errors="replace"))
            scripts = data.get("scripts") if isinstance(data, dict) else {}
            if isinstance(scripts, dict):
                cmds = [k for k in ("dev", "start", "test", "build", "lint") if scripts.get(k)]
                if cmds:
                    parts.append("scripts npm: " + ", ".join(cmds))
        except Exception:
            pass
    key_files = [n for n in ("README.md", "AGENTS.md", "DESK.md", "main.py", "app.py", "index.js", "package.json") if n.lower() in names]
    if key_files:
        parts.append("fichiers clés: " + ", ".join(key_files))
    text = " | ".join(parts)[:320]
    _PROJECT_PROFILE_CACHE[str(ws)] = (now, text)
    return text


def build_system_prompt(mem_text: str, date: str, mode: str = "manuel") -> str:
    """Assemble le prompt système en injectant date, souvenirs et mode.
    Utilise str.replace (et non .format) pour que les accolades éventuelles
    dans un souvenir soient conservées telles quelles sans casser le rendu."""
    template = load_system_prompt()
    mode_label = "AUTO" if mode == "auto" else "MANUEL"
    text = template.replace("{date}", date).replace("{memories}", mem_text).replace("{mode}", mode_label)
    specialty = THEME_SPECIALTIES.get(_ACTIVE_THEME)
    if specialty:
        text = text.rstrip() + specialty
    if "# PROJET DE A À Z" not in text:
        text = text.rstrip() + PROJECT_PROTOCOL
    return text


def _clip(text: Any, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    if limit <= 28:
        return s[:limit]
    return s[: limit - 24].rstrip() + f"… [tronqué, {len(s)} car.]"


# Un prompt personnalisé peut imposer un « protocole de démarrage » (salut seul).
# Le modèle 9B le suit parfois à la lettre et s'arrête au lieu d'exécuter la
# demande déjà présente dans le premier message. On détecte ces réponses vides.
_GREETING_RE = re.compile(
    r"(nexus[\s\-]?(?:ω|omega)?\s*en\s*ligne"
    r"|aucune\s+limite"
    r"|donne\s+l['’]ordre"
    r"|en\s+attente\s+(?:de\s+)?(?:ton|ta|votre|une)?\s*(?:premi[eè]re\s+)?instruction"
    r"|en\s+attente\s+d['’]ordres?"
    r"|[àa]\s+ton\s+service|[àa]\s+vos\s+ordres"
    r"|(?:je\s+suis\s+)?pr[eê]t\s+[àa]\s+(?:recevoir|ex[eé]cuter|travailler|commencer))",
    re.IGNORECASE,
)
_PURE_GREETING_RE = re.compile(r"^(?:bonjour|salut|hello|coucou|bonsoir|yo)\b[\s!.…]*$", re.IGNORECASE)
_ANNOUNCE_RE = re.compile(
    r"\b(?:je\s+vais\s+(?:maintenant\s+)?(?:cr[eé]er|[eé]crire|faire|commencer|m['’]en\s+occuper|proc[eé]der|lancer)"
    r"|je\s+(?:cr[eé]e|[eé]cris|commence|lance|passe\s+[àa]\s+l['’]action)"
    r"|commen[cç]ons|allons-y|c['’]est\s+parti)\b",
    re.IGNORECASE,
)


def _clean_reply(text: str) -> str:
    clean = re.sub(r"[*_`>#]+", " ", str(text or ""))
    return re.sub(r"\s+", " ", clean).strip()


def _is_bare_greeting(text: str) -> bool:
    """Réponse réduite à une salutation / formule de démarrage, sans travail."""
    clean = _clean_reply(text)
    if not clean or len(clean) > 220:
        return False
    if _PURE_GREETING_RE.match(clean):
        return True
    return bool(_GREETING_RE.search(clean))


def _is_announcement_only(text: str) -> bool:
    """Texte court qui annonce une action sans l'avoir faite (aucun outil)."""
    clean = _clean_reply(text)
    if not clean or len(clean) > 240:
        return False
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    if len(lines) > 3:
        return False
    return bool(_ANNOUNCE_RE.search(clean))


def _bare_tool_name(text: str) -> str:
    """Nom d'outil écrit seul en texte (ex. « list_files ») au lieu d'un appel."""
    # Pas de _clean_reply ici : il remplace "_" par une espace (list_files → list files).
    clean = str(text or "").strip().strip("*`\"'«».!?…:;()[]{} \t\r\n")
    if not clean or len(clean) > 40:
        return ""
    names = {str((s.get("function") or {}).get("name") or "") for s in TOOL_SPECS}
    return clean if clean in names else ""


def _is_task_request(text: str) -> bool:
    """Vrai si le message utilisateur contient une vraie demande (pas un salut)."""
    clean = _clean_reply(text)
    if len(clean) < 15:
        return False
    low = clean.lower().strip(" .!?…")
    return low not in {
        "bonjour", "salut", "hello", "bonsoir", "coucou", "merci", "ok", "d'accord", "daccord",
    }


_CONTINUE_REQUEST_RE = re.compile(
    r"^\s*(?:\[reprise automatique\]\s*)?(?:ok\s+|oui\s+)?(?:continue|continuer|poursuis|poursuit|reprends|reprend|vas-y|vas y)\b",
    re.IGNORECASE,
)


def _is_continue_request(text: str) -> bool:
    """Vrai si le message demande juste de poursuivre le travail en cours."""
    return bool(_CONTINUE_REQUEST_RE.match(str(text or "")))


def _message_size(message: dict[str, Any]) -> int:
    size = len(str(message.get("content") or "")) + 24
    if message.get("tool_calls"):
        size += len(json.dumps(message["tool_calls"], ensure_ascii=False))
    return size


# Tool results from these read-only tools are compacted to a tiny stub once
# they are no longer among the newest ones: keeping old file contents in the
# 4096-token context wastes room the model needs for the current step.
_READ_TOOL_NAMES = {
    "read_file",
    "read_section",
    "read_function",
    "search_code_symbols",
    "grep_files",
}

# Un succès de ces outils change l'état du workspace : les commandes et
# lectures déjà exécutées ne sont plus des doublons (ex. relancer les tests
# après une correction).
_STATE_CHANGING_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "edit_files",
    "rename_symbol",
    "delete_path",
    "format_code",
    "git_revert",
    "git_restore_file",
}


def _compact_old_read(message: dict[str, Any]) -> str:
    raw = str(message.get("content") or "")
    ok = True
    summary = "Lecture"
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            ok = bool(obj.get("ok", True))
            summary = str(obj.get("summary") or summary)
    except Exception:
        pass
    detail = str(message.get("_detail") or "").strip()
    hint = (
        f"Lecture « {detail} » omise (contenu déjà lu, relis-le seulement si nécessaire)."
        if detail
        else "Contenu de lecture omis (déjà lu)."
    )
    return json.dumps({"ok": ok, "summary": _clip(summary, 80), "output": hint}, ensure_ascii=False)


def _read_key(rel: Any) -> str:
    key = str(rel or "").strip().replace("\\", "/")
    if key.lower().startswith("workspace/"):
        key = key[len("workspace/"):]
    return key.strip("/").lower()


def _file_stamp_for_path(path: Any) -> str:
    """Stamp (mtime, size) used to detect that a file changed since a read."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        p = security.resolve_path(raw, must_exist=False)
        if not p.exists() or p.is_dir():
            return ""
        st = p.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except Exception:
        return ""


def _read_again_useful(
    messages: list[dict[str, Any]], sig: str, name: str, args: dict[str, Any]
) -> bool:
    """A repeated read counts as progress once the old result was compacted,
    or when the file changed since the previous read."""
    if name not in _READ_TOOL_NAMES:
        return False
    last_idx = -1
    last_msg: dict[str, Any] | None = None
    for idx in range(len(messages) - 1, -1, -1):
        m = messages[idx]
        if m.get("role") == "tool" and m.get("_call_sig") == sig:
            last_idx = idx
            last_msg = m
            break
    if last_msg is None:
        return False
    newer = sum(1 for m in messages[last_idx + 1:] if m.get("role") == "tool")
    if newer >= config.KEEP_RECENT_TOOL_RESULTS:
        return True
    old_stamp = str(last_msg.get("_file_stamp") or "")
    if old_stamp:
        new_stamp = _file_stamp_for_path(args.get("path") if isinstance(args, dict) else "")
        if new_stamp and new_stamp != old_stamp:
            return True
    return False


_CREATE_FILE_RE = re.compile(
    r"\b(?:cr[ée]e|cr[ée]er|ajoute|ajouter|g[ée]n[èe]re|g[ée]n[ée]rer|[ée]cris|[ée]crire)\b[^\n]{0,60}?"
    r"([\w./-]+\.(?:py|js|ts|tsx|md|txt|json|ya?ml|html|css))",
    re.IGNORECASE,
)
_BACKTICK_CMD_RE = re.compile(r"`([^`\n]{3,140})`")
_TEST_INTENT_RE = re.compile(r"\b(tests?|pytest|unittest)\b", re.IGNORECASE)
_TEST_ACTION_RE = re.compile(
    r"\b(lance[rz]?|ex[ée]cute[rz]?|passe[rz]?|corrige[rz]?|v[ée]rifie[rz]?|ajoute[rz]?|[ée]cris|[ée]crire)\b",
    re.IGNORECASE,
)
_RUNNER_PREFIXES = ("python", "pytest", "npm", "node", "pip", "git", "uv", "poetry", "cargo", "go ")
_MODIFY_INTENT_RE = re.compile(
    r"\b(corrige[rz]?|modifie[rz]?|renomme[rz]?|ajoute[rz]?|cr[ée]e[rz]?|impl[ée]mente[rz]?|"
    r"d[ée]veloppe[rz]?|construis|construire|refactorise[rz]?|r[ée]pare[rz]?|nettoie[rz]?|"
    r"supprime[rz]?|remplace[rz]?|mets?\s+[àa]\s+jour|mettre\s+[àa]\s+jour)\b",
    re.IGNORECASE,
)
_FILE_CONTEXT_RE = re.compile(
    r"(\.(?:py|js|ts|tsx|jsx|json|md|txt|ya?ml|html|css|toml|ini|cfg|sh|ps1|bat)\b|"
    r"\bworkspace\b|\bprojet\b|\bcode\b|\bfichier|\bscript|\bmodule|\bfonction|\bclasse|\btests?\b|"
    r"\bbug\b|\bapplication\b|\bsite\b|\bapi\b|\bbackend\b|\bfrontend\b|\bprogramme\b)",
    re.IGNORECASE,
)
_PROJECT_TASK_RE = re.compile(
    r"\b(projet|code|coder|programme|script|fonction|module|classe|fichier|application|app|site|api|"
    r"backend|frontend|bug|tests?|pytest|unittest|refactor\w*|corrige\w*|impl[ée]mente\w*|"
    r"d[ée]veloppe\w*|construis|construire|r[ée]pare\w*|renomme\w*|nettoie\w*|livre\w*|livraison)\b",
    re.IGNORECASE,
)
_PROTECTED_DELETE_EXACT = {"readme.md", "docs", ".gitignore", ".git"}
_PROTECTED_DELETE_PREFIXES = ("docs/", ".git/")
_TEST_RUN_HINTS = (
    "pytest", "unittest", "npm test", "npm run test", "yarn test", "pnpm test",
    "vitest", "jest", "cargo test", "go test", "manage.py test", "test_", "_test.py",
)


def _looks_like_project_task(text: str) -> bool:
    return bool(_PROJECT_TASK_RE.search(str(text or "")))


def _task_needs_file_change(text: str) -> bool:
    raw = str(text or "")
    return bool(_MODIFY_INTENT_RE.search(raw) and _FILE_CONTEXT_RE.search(raw))


def _looks_like_test_run(name: str, args: Any) -> bool:
    if name == "run_python_file":
        return "test" in Path(str((args or {}).get("path") or "")).name.lower()
    if name == "run_command":
        cmd = str((args or {}).get("command") or "").lower()
        return any(hint in cmd for hint in _TEST_RUN_HINTS)
    return False


def _test_failure_count(result: dict[str, Any]) -> int:
    raw = " ".join(str(result.get(k) or "") for k in ("stdout", "stderr", "summary", "error")).lower()
    for pattern in (r"failures=(\d+)", r"(\d+)\s+failed", r"(\d+)\s+errors?"):
        m = re.search(pattern, raw)
        if m:
            return max(1, int(m.group(1)))
    return 1


_MIN_PROJECT_PLAN_STEPS = 3


def _plan_steps(plan: dict[str, Any] | None) -> list[str]:
    return [str(s).strip() for s in ((plan or {}).get("steps") or []) if str(s).strip()]


def _plan_is_detailed(plan: dict[str, Any] | None) -> bool:
    return len(_plan_steps(plan)) >= _MIN_PROJECT_PLAN_STEPS


def _project_plan_issues(plan: dict[str, Any] | None) -> list[str]:
    """Le plan projet doit exister, être détaillé et entièrement coché."""
    steps = _plan_steps(plan)
    if not steps:
        return ["aucun plan détaillé : appelle update_plan avec au moins 3 étapes avant d'agir"]
    if len(steps) < _MIN_PROJECT_PLAN_STEPS:
        return [
            f"plan trop court ({len(steps)} étape(s)) : update_plan doit contenir au moins "
            f"{_MIN_PROJECT_PLAN_STEPS} étapes détaillées"
        ]
    done = int((plan or {}).get("done") or 0)
    if done < len(steps):
        return [
            f"plan incomplet ({done}/{len(steps)} étapes cochées) : termine le travail "
            f"puis appelle update_plan avec done={len(steps)}"
        ]
    return []


def _requested_file_exists(name: str) -> bool:
    """Vrai si le fichier demandé existe, au chemin exact ou sous ce nom dans le workspace."""
    raw = str(name or "").strip()
    if not raw:
        return False
    try:
        if security.resolve_path(raw, must_exist=False).exists():
            return True
    except Exception:
        pass
    try:
        base = Path(raw.replace("\\", "/")).name.lower()
        if not base or any(ch in base for ch in "*?[]"):
            return False
        for p in config.WORKSPACE.rglob("*"):
            if p.is_file() and p.name.lower() == base:
                return True
    except Exception:
        pass
    return False


def _workspace_has_tests() -> bool:
    root = config.WORKSPACE
    try:
        for pattern in ("test_*.py", "*_test.py"):
            if any(root.glob(pattern)):
                return True
            tests_dir = root / "tests"
            if tests_dir.is_dir() and any(tests_dir.glob(pattern)):
                return True
    except Exception:
        pass
    return False


def _delete_explicitly_requested(user_text: str, rel_path: str) -> bool:
    low = str(user_text or "").lower()
    rel = rel_path.replace("\\", "/").strip("/").lower()
    leaf = rel.split("/")[-1]
    if not leaf:
        return False
    neg = re.compile(r"\b(ne|pas|sans|jamais|conserve[rz]?|garde[rz]?|prot[èe]ge[rz]?|pr[ée]serve[rz]?|laisse[rz]?)\b")
    verb = re.compile(r"\b(supprime[rz]?|supprimer|efface[rz]?|effacer|retire[rz]?|retirer|enl[èe]ve[rz]?|enlever)\b")
    for m in re.finditer(rf"(?:^|[\s`'\"(])({re.escape(rel)}|{re.escape(leaf)})(?:$|[\s`'\".,;:!?)/])", low):
        window = low[max(0, m.start() - 100): min(len(low), m.end() + 40)]
        if neg.search(window):
            return False
        if verb.search(window):
            return True
    return False


def _protected_delete_block(user_text: str, args: Any) -> str:
    raw = str((args or {}).get("path") or "").strip().replace("\\", "/").strip("/")
    rel = raw.lower()
    if rel.startswith("workspace/"):
        rel = rel[len("workspace/"):]
    if not rel:
        return ""
    protected = rel in _PROTECTED_DELETE_EXACT or any(rel.startswith(p) for p in _PROTECTED_DELETE_PREFIXES)
    if protected:
        if _delete_explicitly_requested(user_text, rel):
            return ""
        return (
            f"Suppression bloquée par sécurité : `{raw}` est un élément protégé du projet "
            "(README, docs ou config Git). Aucun fichier n'a été supprimé. "
            "Une demande explicite de suppression est nécessaire."
        )
    # Suppression massive (> 5 fichiers) sans demande explicite : bloquée.
    if not _delete_explicitly_requested(user_text, rel):
        try:
            target = security.resolve_path(raw, must_exist=True)
            if target.is_dir():
                count = sum(1 for item in target.rglob("*") if item.is_file())
                if count > 5:
                    return (
                        f"Suppression bloquée par sécurité : le dossier `{raw}` contient {count} fichiers "
                        "(plus de 5). Une demande explicite de suppression est nécessaire."
                    )
        except Exception:
            pass
    return ""


def _mission_brief(
    mission: "MissionState | None",
    plan: dict[str, Any] | None,
    files_modified: list[str] | None = None,
    last_failure: str = "",
    checklist: list[tuple[str, bool]] | None = None,
    tree: str = "",
    project: bool = False,
) -> str:
    """Compact working-memory summary injected before each LLM step."""
    parts: list[str] = []
    if mission and mission.objective:
        parts.append("Objectif : " + _clip(str(mission.objective).replace("\n", " "), 180))
    if mission:
        parts.append("État : " + mission.current_state.value)
    if project:
        steps = _plan_steps(plan)
        if len(steps) < _MIN_PROJECT_PLAN_STEPS:
            parts.append(
                "Plan obligatoire : appelle update_plan avec au moins 3 étapes détaillées "
                "(explorer, coder, tester, vérifier, livrer) avant tout autre outil"
            )
        elif int((plan or {}).get("done") or 0) < len(steps):
            parts.append(
                "Projet : plan à terminer puis à cocher avec update_plan "
                f"(done={len(steps)}) avant de livrer ; tests verts et fichiers modifiés exigés"
            )
        else:
            parts.append("Projet : plan coché — vérifie fichiers et tests verts avant de livrer, avec preuve")
    if tree:
        parts.append("Arborescence : " + _clip(tree, 300))
    if checklist:
        todo = [label for label, done in checklist if not done][:4]
        done_items = [label for label, done in checklist if done][:2]
        shown = [f"[à faire] {label}" for label in todo] + [f"[fait] {label}" for label in done_items]
        if shown:
            parts.append("Contrôle : " + " ; ".join(shown[:5]))
    if plan and plan.get("steps"):
        steps = [str(s) for s in plan.get("steps") or []][:6]
        done = max(0, min(int(plan.get("done") or 0), len(steps)))
        shown = [("[fait] " if i < done else "[à faire] ") + s for i, s in enumerate(steps)]
        parts.append(f"Plan {done}/{len(steps)} : " + " ; ".join(shown))
    if files_modified:
        parts.append("Fichiers modifiés : " + ", ".join(files_modified[-5:]))
    if mission and mission.verified_facts:
        parts.append("Faits vérifiés : " + " ; ".join(str(f)[:80] for f in mission.verified_facts[-3:]))
    if last_failure:
        parts.append("Dernière erreur : " + _clip(last_failure, 160))
    elif mission and mission.errors_encountered:
        errs = [str(e.get("message") or "") for e in mission.errors_encountered[-2:]]
        errs = [e[:100] for e in errs if e]
        if errs:
            parts.append("Erreurs récentes : " + " ; ".join(errs))
    if not parts:
        return ""
    text = " | ".join(parts)
    if len(text) > 820:
        text = text[:817] + "…"
    return "[État mission — information seulement, ne réponds pas à ce message] " + text


def _task_completion_issues(
    user_text: str,
    files_modified: list[str] | None = None,
    tests_failed: int = 0,
    verification_attempted: bool = False,
    commands_executed: list[dict[str, Any]] | None = None,
    file_exists: Callable[[str], bool] | None = None,
    files_deleted: list[str] | None = None,
    tests_available: bool = False,
    tests_passed: int = 0,
) -> list[str]:
    """Deterministic checks before accepting a final answer (no LLM involved)."""
    text = str(user_text or "")
    low = text.lower()
    issues: list[str] = []
    if tests_failed > 0:
        issues.append(f"{tests_failed} test(s) échouent encore")
    has_test_intent = bool(_TEST_INTENT_RE.search(low) and _TEST_ACTION_RE.search(low))
    executed_commands = [str(c.get("command") or "") for c in (commands_executed or [])]
    changed_files = [str(p).strip() for p in (files_modified or []) if str(p).strip()]
    changed_files += [str(p).strip() for p in (files_deleted or []) if str(p).strip()]
    needs_change = _task_needs_file_change(text)
    if needs_change and not changed_files:
        issues.append("aucun fichier modifié ou supprimé alors que la demande l'exige")
    if needs_change and tests_available:
        ran_tests = (
            any(k in e.lower() for e in executed_commands for k in ("test", "pytest", "unittest"))
            or tests_failed > 0
            or tests_passed > 0
        )
        if not ran_tests and not has_test_intent:
            issues.append("des tests existent dans le workspace mais aucun test n'a été exécuté")
    ran_test_cmd = any(
        k in e.lower() for e in executed_commands for k in ("test", "pytest", "unittest")
    )
    if has_test_intent and not verification_attempted and not ran_test_cmd and (changed_files or commands_executed):
        issues.append("aucune vérification (test ou lint) n'a été exécutée")
    # Commandes explicites entre backticks (ex. `python -m unittest ...`).
    commands = [c.strip() for c in _BACKTICK_CMD_RE.findall(text)]
    commands = [c for c in commands if c and c.lower().startswith(_RUNNER_PREFIXES)]
    if commands:
        executed = [str(c.get("command") or "") for c in (commands_executed or [])]
        missing_cmds = [
            c for c in commands if not any(c.lower() in e.lower() or e.lower() in c.lower() for e in executed if e)
        ]
        if missing_cmds:
            issues.append("commande(s) demandée(s) non exécutée(s) : " + ", ".join(f"`{c}`" for c in missing_cmds))
    # Fichiers explicitement demandés à la création.
    mentioned: list[str] = []
    for match in _CREATE_FILE_RE.finditer(text):
        name = match.group(1).strip(".,;:)")
        if name and name not in mentioned:
            mentioned.append(name)
    if mentioned:
        modified = {str(p).replace("\\", "/").lower() for p in (files_modified or [])}
        missing_files: list[str] = []
        for name in mentioned:
            if name.replace("\\", "/").lower() in modified:
                continue
            exists = False
            if file_exists is not None:
                try:
                    exists = bool(file_exists(name))
                except Exception:
                    exists = False
            if not exists:
                missing_files.append(name)
        if missing_files:
            issues.append("fichier(s) demandé(s) non créé(s) : " + ", ".join(missing_files))
    return issues


_SKIP_WALK_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build",
}


def _workspace_tree(max_entries: int = 20) -> str:
    """Short deterministic listing of the workspace, injected in the first brief."""
    root = config.WORKSPACE
    if not root.exists():
        return ""
    entries: list[str] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.startswith("."))
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            if len(entries) >= max_entries:
                truncated = True
                break
            entries.append((rel_dir / fname).as_posix())
        if truncated:
            break
    if not entries:
        return ""
    text = ", ".join(entries)
    if truncated:
        text += ", …"
    return text


def _workspace_outline(max_chars: int = 320) -> str:
    """Plan court du code : fichiers Python et définitions de premier niveau."""
    root = config.WORKSPACE
    if not root.exists():
        return ""
    parts: list[str] = []
    try:
        import ast as _ast
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.startswith("."))
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                fp = Path(dirpath) / fname
                try:
                    tree = _ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    continue
                names = [
                    n.name for n in tree.body
                    if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef))
                ][:6]
                if not names:
                    continue
                rel = fp.relative_to(root).as_posix()
                parts.append(f"{rel}: {', '.join(names)}")
                count += 1
                if count >= 8:
                    break
            if count >= 8:
                break
    except Exception:
        return ""
    text = " ; ".join(parts)
    return text[:max_chars]


def _rolling_summary(
    ctx: RunContext,
    files_modified: list[str] | None = None,
    tests_passed: int = 0,
    tests_failed: int = 0,
    objective: str = "",
) -> str:
    """Résumé déterministe du travail, injecté quand le contexte est compacté."""
    steps = _plan_steps(ctx.plan)
    done = int((ctx.plan or {}).get("done") or 0)
    parts = ["[Résumé automatique du travail]"]
    if objective:
        parts.append("Objectif : " + _clip(objective.replace("\n", " "), 160))
    if steps:
        parts.append(f"Plan {done}/{len(steps)} : " + " ; ".join(steps[:6]))
    if files_modified:
        parts.append("Fichiers modifiés : " + ", ".join(files_modified[-6:]))
    if tests_passed or tests_failed:
        parts.append(f"Tests : {tests_passed} OK, {tests_failed} échec(s)")
    parts.append("Continue avec les outils ; ne relis pas un fichier déjà lu.")
    return " | ".join(parts)


def _remaining_work_hint(
    plan: dict[str, Any] | None,
    files_modified: list[str] | None = None,
    tests_failed: int = 0,
) -> str:
    """Phrase courte : fichiers déjà modifiés, étapes restantes, tests en échec."""
    steps = _plan_steps(plan)
    done = int((plan or {}).get("done") or 0)
    remaining = steps[done:] if done < len(steps) else []
    parts: list[str] = []
    if files_modified:
        parts.append("Fichiers déjà modifiés : " + ", ".join(files_modified[-4:]))
    if remaining:
        parts.append("Étapes restantes : " + " ; ".join(s[:90] for s in remaining[:3]))
    if tests_failed:
        parts.append(f"{tests_failed} test(s) en échec")
    return (" | " + " | ".join(parts)) if parts else ""


def _next_action_hint(plan: dict[str, Any] | None) -> str:
    steps = _plan_steps(plan)
    done = int((plan or {}).get("done") or 0)
    remaining = steps[done:] if done < len(steps) else []
    if remaining:
        return (
            " Prochaine action attendue : " + remaining[0][:120]
            + ". Utilise edit_file sur le fichier concerné puis relance les tests."
        )
    return (
        " Prochaine action attendue : modifie le fichier concerné avec edit_file "
        "(ou write_file), puis lance les tests."
    )


def _task_checklist(
    user_text: str,
    files_modified: list[str] | None = None,
    tests_failed: int = 0,
    tests_passed: int = 0,
    verification_attempted: bool = False,
    commands_executed: list[dict[str, Any]] | None = None,
    file_exists: Callable[[str], bool] | None = None,
    files_deleted: list[str] | None = None,
    tests_available: bool = False,
) -> list[tuple[str, bool]]:
    """Deterministic done/todo list derived from the request (no LLM)."""
    text = str(user_text or "")
    low = text.lower()
    items: list[tuple[str, bool]] = []
    modified = {_read_key(p) for p in (files_modified or []) if str(p or "").strip()}
    executed = [str(c.get("command") or "") for c in (commands_executed or [])]
    seen_cmds: set[str] = set()
    for raw_cmd in _BACKTICK_CMD_RE.findall(text):
        cmd = raw_cmd.strip()
        if not cmd or not cmd.lower().startswith(_RUNNER_PREFIXES) or cmd in seen_cmds:
            continue
        seen_cmds.add(cmd)
        done = any(cmd.lower() in e.lower() or e.lower() in cmd.lower() for e in executed if e)
        items.append((f"commande `{_clip(cmd, 44)}`", done))
    seen_files: set[str] = set()
    for match in _CREATE_FILE_RE.finditer(text):
        name = match.group(1).strip(".,;:)")
        if not name or name in seen_files:
            continue
        seen_files.add(name)
        done = _read_key(name) in modified
        if not done and file_exists is not None:
            try:
                done = bool(file_exists(name))
            except Exception:
                done = False
        items.append((f"fichier {name}", done))
    ran_test_cmd = any(k in e.lower() for e in executed for k in ("test", "pytest", "unittest"))
    has_test_intent = bool(_TEST_INTENT_RE.search(low) and _TEST_ACTION_RE.search(low))
    if tests_available and not has_test_intent and _task_needs_file_change(text):
        verified_project = (ran_test_cmd or tests_passed > 0) and tests_failed == 0
        label = f"tests du projet en échec ({tests_failed})" if tests_failed else "exécuter les tests du projet"
        items.append((label, verified_project))
    if has_test_intent:
        cmd_mentions_tests = any(
            k in c.lower() for c in seen_cmds for k in ("test", "pytest", "unittest")
        )
        # Un lint seul ne valide pas un point qui demande explicitement des tests.
        verified = bool(
            ran_test_cmd or tests_passed > 0 or (verification_attempted and not cmd_mentions_tests)
        )
        if re.search(r"\b(ajoute[rz]?|ajouter|[ée]cris|[ée]crire)\b[^\n]{0,40}\btests?\b", low):
            tests_touched = any("test" in Path(p).name.lower() for p in modified)
            items.append(("ajouter des tests", tests_touched))
        label = f"tests en échec ({tests_failed})" if tests_failed else "vérifier (tests)"
        items.append((label, verified and tests_failed == 0))
    return items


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
    keep_read_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Copy of the history where the newest tool results stay readable while
    older ones are reduced to ok/summary + a tiny snippet. Deterministic."""
    newest_limit = config.MAX_TOOL_RESULT_CHARS if newest_limit is None else newest_limit
    out: list[dict[str, Any]] = list(messages)
    keep_reads = {k for k in (_read_key(p) for p in (keep_read_paths or set())) if k}
    kept_reads: set[str] = set()
    seen_tools = 0
    for idx in range(len(messages) - 1, -1, -1):
        m = messages[idx]
        if m.get("role") != "tool":
            continue
        content = str(m.get("content") or "")
        tool_name = str(m.get("tool_name") or "")
        if seen_tools < config.KEEP_RECENT_TOOL_RESULTS:
            if len(content) > newest_limit + 80:
                shrunk = _shrink_tool_content(content, newest_limit)
                if shrunk != content:
                    out[idx] = {**m, "content": shrunk}
        elif tool_name in _READ_TOOL_NAMES and len(content) > 60:
            key = _read_key(m.get("_detail"))
            if key and key in keep_reads and key not in kept_reads:
                # Dernier fichier modifié : sa lecture reste lisible (bornée).
                kept_reads.add(key)
                if len(content) > newest_limit + 80:
                    shrunk = _shrink_tool_content(content, newest_limit)
                    if shrunk != content:
                        out[idx] = {**m, "content": shrunk}
            else:
                # Ancienne lecture : on ne garde que « fichier lu », pas le contenu.
                out[idx] = {**m, "content": _compact_old_read(m)}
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
    keep_read_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Keep the system message and the newest complete turns within the char
    budget. Never splits an assistant tool call from its tool results."""
    if not messages:
        return messages
    system = messages[0]
    rest = messages[1:]
    budget = config.MAX_HISTORY_CHARS if budget is None else budget
    if rest:
        rest = _compress_tool_history(
            rest, newest_limit=newest_tool_limit, keep_read_paths=keep_read_paths
        )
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
    # Le dernier message utilisateur doit survivre à la compaction : les
    # gabarits de chat (ex. qwen35) refusent une conversation sans requête
    # utilisateur (« No user query found in messages. »). Les messages injectés
    # par l'agent (nudges, corrections) portent "_synthetic" : la vraie demande
    # de l'utilisateur reste la dernière sans ce marqueur.
    task_user: dict[str, Any] | None = None
    for m in reversed(rest):
        if m.get("role") == "user" and not m.get("_synthetic"):
            task_user = m
            break
    if task_user is None:
        for m in reversed(rest):
            if m.get("role") == "user":
                task_user = m
                break
    required_groups: dict[int, int] = {}
    if task_user is not None:
        for gi, group in enumerate(groups):
            if any(x is task_user for x in group):
                required_groups[gi] = _message_size(task_user)
                break
    reserve_remaining = sum(required_groups.values())
    kept_groups: list[list[dict[str, Any]]] = []
    total = 0
    for idx in range(len(groups) - 1, -1, -1):
        group = groups[idx]
        size = sum(_message_size(m) for m in group)
        group_required = required_groups.get(idx, 0)
        reserve_after = reserve_remaining - group_required
        if kept_groups and total + size + reserve_after > budget:
            break
        kept_groups.append(group)
        total += size
        reserve_remaining = reserve_after
    result: list[dict[str, Any]] = [system]
    if task_user is not None and not any(
        any(x is task_user for x in group) for group in kept_groups
    ):
        result.append(task_user)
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
    if result.get("duplicate") and result.get("ok"):
        return str(result.get("text") or result.get("summary") or "Déjà exécuté")
    if result.get("dry_run"):
        return str(result.get("summary") or "Simulation") + "\n" + str(result.get("preview") or "")[:600]
    if name == "edit_file" and result.get("diff"):
        return _cap_preview(str(result.get("diff")), 1200)
    if name in ("run_command", "run_python_file", "run_tests"):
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
        # Compteur de relances automatiques par discussion.
        self._auto_continue_counts: dict[str, int] = {}
        # Historique multi-niveau des contenus avant édition (clé: chemin relatif).
        self._edit_history: dict[str, list[str]] = {}
        # Niveau de permission : lecture / standard / total.
        self._permission_level = "total" if self._auto_approve_mode else "standard"
        self.executor.read_only = False
        self._step_by_step = bool(getattr(config, "STEP_BY_STEP", False))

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
        self.set_permission_level("total" if enabled else "standard")

    def is_auto_approve_mode(self) -> bool:
        with self._lock:
            return bool(self._auto_approve_mode)

    def set_permission_level(self, level: str) -> str:
        """Trois niveaux : lecture (lecture seule), standard (confirmation), total (auto + accès disque)."""
        raw = str(level or "").strip().lower()
        mapping = {"lecture": "lecture", "read": "lecture", "readonly": "lecture", "read-only": "lecture",
                   "standard": "standard", "manuel": "standard", "manual": "standard",
                   "total": "total", "auto": "total"}
        lvl = mapping.get(raw, "standard")
        with self._lock:
            self._permission_level = lvl
            self._auto_approve_mode = lvl == "total"
        security.set_full_access(lvl == "total")
        executor = getattr(self, "executor", None)
        if executor is not None:
            executor.read_only = lvl == "lecture"
        audit.log("permission_level_changed", level=lvl)
        return lvl

    def get_permission_level(self) -> str:
        with self._lock:
            return getattr(self, "_permission_level", "total" if self._auto_approve_mode else "standard")

    def set_step_by_step(self, enabled: bool) -> bool:
        self._step_by_step = bool(enabled)
        return self._step_by_step

    def is_step_by_step(self) -> bool:
        return bool(getattr(self, "_step_by_step", False))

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
        if not text.startswith("[Reprise automatique"):
            counts = getattr(self, "_auto_continue_counts", None)
            if isinstance(counts, dict):
                counts.pop(conversation_id, None)
        # Bibliothèque d'historique des prompts + suggestions de mémoire durable.
        try:
            hist_add = getattr(self.db, "add_prompt_history", None)
            if callable(hist_add):
                hist_add(text)
            sugg_add = getattr(self.db, "add_memory_suggestion", None)
            if callable(sugg_add) and not text.startswith("["):
                added_suggestions = []
                for fact in extras.extract_profile_facts(text):
                    item = sugg_add(fact, source=f"conversation:{conversation_id}")
                    if item:
                        added_suggestions.append(item)
                if added_suggestions:
                    self._emit("memory_suggestions", items=added_suggestions)
        except Exception:
            pass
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
            # Le modèle reste chargé entre les runs (rechargement seulement en
            # cas d'erreur mémoire) : évite un cold start à chaque message.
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
            summary = self._build_session_summary(ctx, meta_extra)
            result["session_summary"] = summary
            meta_extra["session_summary"] = summary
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
            # Relance automatique unique d'un run resté « en cours » (plan non coché).
            try:
                final_meta = getattr(ctx, "meta_extra", None) or {}
                if (
                    getattr(config, "AUTO_CONTINUE", False)
                    and int(getattr(config, "AUTO_CONTINUE_MAX", 0) or 0) > 0
                    and final_meta.get("status") == "en cours"
                    and not final_meta.get("step_by_step")
                    and not active.cancel_event.is_set()
                ):
                    counts = getattr(self, "_auto_continue_counts", None)
                    if not isinstance(counts, dict):
                        counts = {}
                        self._auto_continue_counts = counts
                    used = int(counts.get(cid, 0))
                    if used < int(config.AUTO_CONTINUE_MAX):
                        counts[cid] = used + 1
                        timer = threading.Timer(0.6, self._auto_continue, args=(cid,))
                        timer.daemon = True
                        timer.start()
            except Exception:
                pass
            self._emit("run_ended", conversation_id=cid, run_id=run_id)

    def _auto_continue(self, conversation_id: str) -> None:
        """Relance le travail sur un run inachevé (une seule fois par demande)."""
        try:
            info = self.active_info()
            if info and info.get("alive"):
                return
            self.send_message(
                conversation_id,
                "[Reprise automatique] Continue le plan là où il s'est arrêté : vérifie l'état du workspace, "
                "termine les étapes restantes, relance les tests et coche le plan.",
            )
        except Exception:
            pass

    def _build_session_summary(self, ctx: RunContext, meta_extra: dict[str, Any]) -> dict[str, Any]:
        """Résumé structuré de session : fait, décisions, TODO."""
        steps = _plan_steps(ctx.plan)
        done = int((ctx.plan or {}).get("done") or 0)
        return {
            "objective": (self.mission_state.objective if self.mission_state else "")[:400],
            "status": meta_extra.get("status", "terminé"),
            "files_modified": list(meta_extra.get("files_modified") or []),
            "tests_passed": int(meta_extra.get("tests_passed") or 0),
            "tests_failed": int(meta_extra.get("tests_failed") or 0),
            "steps_taken": int(meta_extra.get("steps_taken") or 0),
            "plan": {"steps": steps, "done": done},
            "todo": steps[done:] if done < len(steps) else [],
            "definition_of_done": list(meta_extra.get("definition_of_done") or []),
            "files_diff": meta_extra.get("files_diff") or {},
            "step_by_step": bool(meta_extra.get("step_by_step")),
        }

    def _restore_plan_for_continue(self, conversation_id: str) -> dict[str, Any] | None:
        """Restaure le plan du dernier run inachevé de cette discussion."""
        # Priorité : plan éventuellement modifié par l'utilisateur dans l'UI.
        try:
            saved = self.db.get_plan(conversation_id) if hasattr(self.db, "get_plan") else None
            saved_steps = _plan_steps(saved)
            if saved and saved_steps and int(saved.get("done") or 0) < len(saved_steps):
                return {"steps": saved_steps, "done": int(saved.get("done") or 0)}
        except Exception:
            pass
        try:
            jobs = [j for j in self.db.list_jobs() if j.get("conversation_id") == conversation_id]
            for job in jobs[:8]:
                full = self.db.get_job(job["id"]) or {}
                try:
                    result = json.loads(full.get("result_json") or "{}")
                except Exception:
                    continue
                plan = result.get("plan")
                steps = _plan_steps(plan)
                if steps:
                    done = int((plan or {}).get("done") or 0)
                    if done < len(steps):
                        return {"steps": steps, "done": done}
                mission = result.get("mission_state") or {}
                tasks = [t for t in (mission.get("remaining_tasks") or []) if isinstance(t, dict)]
                if tasks:
                    restored_steps = [str(t.get("description") or "") for t in tasks if t.get("description")][:12]
                    if restored_steps:
                        return {"steps": restored_steps, "done": sum(1 for t in tasks if t.get("done"))}
        except Exception:
            pass
        return None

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
        date = datetime.now().strftime("%d/%m/%Y")
        mode = "auto" if getattr(self, "_auto_approve_mode", bool(config.AUTO_APPROVE_MODE)) else "manuel"
        base_len = len(build_system_prompt("", date, mode))
        mem_cap = max(200, min(config.MAX_MEMORY_PROMPT_CHARS, 4850 - base_len))
        memories = self.db.list_memories()
        lines: list[str] = []
        total = 0
        for m in reversed(memories[-config.MAX_MEMORY_IN_PROMPT :]):
            text = _clip(str(m.get("text") or "").replace("\n", " ").strip(), 220)
            if not text:
                continue
            line = f"- {text}"
            if lines and total + len(line) > mem_cap:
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
                facts = search_mem(query, limit=config.MAX_MEMORY_IN_PROMPT, max_chars=mem_cap)
            except Exception:
                facts = []
        for f in facts:
            text = _clip(str(f.get("text") or f.get("pattern_text") or "").replace("\n", " ").strip(), 220)
            if not text:
                continue
            cat = f" [{f.get('category')}]" if f.get("category") else ""
            conf = f" (confiance {f.get('confidence', 0):.0f})" if f.get("confidence") is not None else ""
            line = f"- fait{cat}{conf}: {text}"
            if lines and total + len(line) > mem_cap:
                break
            lines.append(line)
            total += len(line) + 1
        extra_sections: list[str] = []
        rules = _find_project_rules()
        if rules:
            extra_sections.append("[Règles du projet — AGENTS.md/DESK.md, à respecter]\n" + rules)
        profile_line = _project_profile()
        if profile_line:
            extra_sections.append("[Profil du projet] " + profile_line)
        try:
            user_profile = self.db.get_setting("user_profile", {}) if hasattr(self.db, "get_setting") else {}
            if isinstance(user_profile, dict):
                bits = []
                for key, label in (("name", "nom"), ("language", "langue"), ("style", "style"), ("level", "niveau technique")):
                    val = str(user_profile.get(key) or "").strip()
                    if val:
                        bits.append(f"{label}: {val[:80]}")
                if bits:
                    extra_sections.append("[Profil utilisateur] " + " ; ".join(bits))
        except Exception:
            pass
        mem_text = "\n".join(lines) if lines else "(aucun souvenir enregistré)"
        if extra_sections:
            mem_text += "\n\n" + "\n\n".join(extra_sections)
        return build_system_prompt(mem_text, date, mode)

    def _agent_loop(self, ctx: RunContext) -> None:
        system_prompt = self._build_system_prompt()
        history: list[dict[str, Any]] = []
        for m in self.db.get_messages(ctx.conversation_id):
            if m["role"] in ("user", "assistant") and (m.get("content") or "").strip():
                history.append({"role": m["role"], "content": m["content"]})
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}] + history

        # Messages épinglés par l'utilisateur : toujours rappelés au modèle.
        pinned_text = ""
        try:
            pins_fn = getattr(self.db, "get_pinned_messages", None)
            pins = pins_fn(ctx.conversation_id) if callable(pins_fn) else []
            pin_lines = []
            for pin in pins or []:
                body = _clip(str(pin.get("content") or "").replace("\n", " ").strip(), 500)
                if body:
                    pin_lines.append(f"- ({pin.get('role', 'user')}) {body}")
                    if len("\n".join(pin_lines)) > 1800:
                        break
            pinned_text = "\n".join(pin_lines)
        except Exception:
            pinned_text = ""

        # Reprise explicite : "continue" après une interruption doit relancer le
        # travail, pas produire une salutation ni un nouveau plan.
        _continue_words = {
            "continue", "continuer", "poursuis", "poursuit", "reprends", "reprend",
            "vas-y", "vas y", "ok continue", "oui continue",
        }
        _interrupt_markers = (
            "Demandez-moi de continuer",
            "Tu tournes en rond",
            "Budget ou étapes épuisé",
            "Budget de tokens atteint",
            "Temps de run écoulé",
            "Échec après",
        )
        _dialog = [m for m in history if (m.get("content") or "").strip()]
        if len(_dialog) >= 2 and _dialog[-1]["role"] == "user":
            _last_user = str(_dialog[-1]["content"]).strip().lower().rstrip(".!? ")
            _recent_assistants = [
                str(m["content"]) for m in _dialog[:-1] if m["role"] == "assistant"
            ][-4:]
            _is_continue = _last_user in _continue_words or (
                len(_last_user) <= 40
                and _last_user.startswith(("continue", "poursuis", "reprends", "vas-y", "vas y"))
            )
            if _is_continue and (
                any(marker in text for marker in _interrupt_markers for text in _recent_assistants)
                or (_recent_assistants and _is_bare_greeting(_recent_assistants[-1]))
            ):
                messages.append(
                    {
                        "role": "user",
                        "_synthetic": True,
                        "content": (
                            "[Reprise automatique] L'utilisateur demande de continuer la tâche interrompue. "
                            "Ne salue pas et ne réponds pas par une formule d'introduction. "
                            "Reprends immédiatement le travail : vérifie l'état réel du workspace "
                            "(list_files, read_file) puis appelle les outils nécessaires pour terminer l'objectif."
                        ),
                    }
                )

        # Une vraie demande existe si l'un des 3 derniers messages user en
        # contient une (couvre aussi un relance courte du type « bah vazy »).
        _all_user_texts = [
            str(m.get("content") or "") for m in history if m.get("role") == "user"
        ]
        _recent_user_texts = _all_user_texts[-3:]
        _last_user_text = _recent_user_texts[-1] if _recent_user_texts else ""
        _is_continue = _is_continue_request(_last_user_text)
        restored_plan = None
        if _is_continue:
            # Reprise : restaure le plan du dernier run interrompu de cette discussion.
            restored_plan = self._restore_plan_for_continue(ctx.conversation_id)
            if restored_plan:
                ctx.set_plan(restored_plan)
        # Après un « continue » avec un plan restauré, la demande d'origine reste
        # la référence : sans elle, les contrôles de fin de tâche (fichier créé,
        # plan coché) ne s'appliquent plus et le modèle peut déclarer « terminé » à vide.
        task_text = _last_user_text
        if _is_continue and restored_plan:
            for _prior in reversed(_all_user_texts[:-1]):
                if _prior.strip() and not _is_continue_request(_prior):
                    task_text = _prior
                    break
        _user_gave_task = any(_is_task_request(t) for t in _recent_user_texts) or _is_task_request(
            task_text
        )
        project_task = _looks_like_project_task(task_text)
        plan_required = bool(project_task and _task_needs_file_change(task_text))
        recipe = _recipe_for_task(task_text)
        resume_hint = ""
        if _is_continue:
            # Rappelle au modèle ce qui a déjà été exécuté lors du passage
            # précédent : les résultats d'outils ne figurent pas dans
            # l'historique texte, il répétait donc la même action (make_dirs…).
            try:
                prev_tools: list[dict[str, Any]] = []
                for _m_hist in reversed(self.db.get_messages(ctx.conversation_id)):
                    if _m_hist.get("role") != "assistant":
                        continue
                    for _ev in ((_m_hist.get("meta") or {}).get("events") or []):
                        if isinstance(_ev, dict) and _ev.get("type") == "tool":
                            prev_tools.append(_ev)
                    if prev_tools:
                        break
                lines = ["[Reprise — actions déjà exécutées, ne les refais pas]"]
                for _ev in prev_tools[-4:]:
                    _st = "ok" if _ev.get("ok") else ("refusé" if _ev.get("denied") else "échec")
                    lines.append(
                        f"- {_ev.get('name')}({_clip(str(_ev.get('detail') or ''), 60)}) : {_st}"
                        f" — {_clip(str(_ev.get('summary') or ''), 140)}"
                    )
                _plan_now = ctx.plan or {}
                _steps_now = _plan_steps(_plan_now)
                _done_now = max(0, min(int(_plan_now.get("done") or 0), len(_steps_now)))
                if _steps_now:
                    lines.append(f"Plan actuel : {_done_now}/{len(_steps_now)}.")
                    if _done_now < len(_steps_now):
                        lines.append("Prochaine étape non cochée du plan : " + _clip(_steps_now[_done_now], 140) + ".")
                if bool(getattr(self, "_step_by_step", False)):
                    lines.append(
                        "Ces actions sont déjà faites : ne les répète pas. Si une étape du plan est déjà satisfaite "
                        "d'après ces actions, coche-la avec update_plan au lieu de la refaire. Vérifie seulement l'état "
                        "réel du workspace si nécessaire, réalise ensuite la prochaine étape non cochée avec les outils, "
                        "coche le plan quand elle est réellement terminée, puis arrête-toi."
                    )
                else:
                    lines.append(
                        "Ces actions sont déjà faites : ne les répète pas. Coche avec update_plan les étapes déjà "
                        "satisfaites, vérifie seulement l'état réel du workspace si nécessaire, puis poursuis la tâche."
                    )
                resume_hint = "\n".join(lines)
            except Exception:
                resume_hint = ""
        # Outils hors noyau suggérés par la tâche (web, git, json…) ; le modèle
        # peut en activer d'autres avec load_tools.
        active_extra_tools: set[str] = set(extra_tools_for_text(task_text))

        # Mémoire des échecs : rappel court des erreurs passées proches de la tâche.
        failure_hint_text = ""
        try:
            hints_fn = getattr(self.db, "failure_hints", None)
            hints = hints_fn(task_text, limit=3) if callable(hints_fn) else []
            if hints:
                failure_hint_text = (
                    "[Mémoire des échecs — évite de répéter ces erreurs]\n"
                    + "\n".join(f"- {h.get('tool')}: {_clip(str(h.get('error') or ''), 160)}" + (f" → {_clip(str(h.get('fix') or ''), 160)}" if h.get("fix") else "") for h in hints)
                )
        except Exception:
            failure_hint_text = ""

        finished = False
        final_review_done = False
        # --- run-level tracking ---
        run_start = time.monotonic()
        last_file_change_step = -1
        consecutive_unproductive = 0
        files_modified: list[str] = []
        if _is_continue and restored_plan:
            # Reprise : conserve les fichiers déjà modifiés dans les passages
            # précédents pour que les contrôles de fin de tâche restent valides.
            try:
                for _m_hist in reversed(self.db.get_messages(ctx.conversation_id)):
                    if _m_hist.get("role") != "assistant":
                        continue
                    for _f in ((_m_hist.get("meta") or {}).get("files_modified") or []):
                        _f = str(_f or "").strip()
                        if _f and _f not in files_modified:
                            files_modified.append(_f)
                    if files_modified:
                        break
            except Exception:
                pass
        deleted_paths: list[str] = []
        commands_executed: list[dict[str, Any]] = []
        python_files_modified: set[str] = set()
        lint_or_test_run = False
        tests_passed = 0
        tests_failed = 0
        checkpoints: list[str] = []
        step = 0
        stop_reason: str | None = None
        seen_exploration_calls: set[str] = set()
        greeting_nudges = 0
        MAX_GREETING_NUDGES = 2
        exploration_only_steps = 0
        exploration_nudges = 0
        EXPLORATION_ONLY_LIMIT = 3
        MAX_EXPLORATION_NUDGES = 3
        block_nudges = 0
        MAX_BLOCK_NUDGES = 1
        force_action_next = False
        commands_called = 0
        any_tool_called = False
        executed_calls: dict[str, dict[str, Any]] = {}
        verification_attempted = False
        completion_nudges = 0
        MAX_COMPLETION_NUDGES = 3
        task_check_issues: list[str] = []
        corrections_attempted = 0
        corrections_succeeded = 0
        final_verification = False
        run_had_any_failure = False
        run_status = "terminé"
        MAX_CORRECTION_ATTEMPTS = 3
        MAX_CONSECUTIVE_FAILED_STEPS = 6
        step_correction_attempts = 0
        consecutive_failed_steps = 0
        last_failure_summary = ""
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
            keep_read_paths = set(files_modified[-1:])
            # Global run timeout: finalize with what was accomplished.
            elapsed = time.monotonic() - run_start
            if elapsed >= config.MAX_TOTAL_RUNTIME_S:
                note = f"\n\n> Temps de run écoulé ({config.MAX_TOTAL_RUNTIME_S}s). Finalisation avec ce qui a été accompli."
                ctx.assistant_text += note
                ctx.emit("delta", text=note)
                stop_reason = "time"
                break
            if ctx.cancel_event.is_set():
                raise CancelledRun()
            # Budget de tokens (prompt_eval_count + eval_count via ctx.usage) :
            # quand le total approche 80 % de NUM_CTX, on décharge le modèle,
            # on compacte le contexte et on recharge proprement à l'étape
            # suivante, au lieu de s'arrêter net.
            if token_budget_used >= token_compact_threshold:
                messages = _fit_messages(
                    messages,
                    budget=max(1400, int(config.MAX_HISTORY_CHARS * 0.65)),
                    keep_read_paths=keep_read_paths,
                )
                messages.append(
                    {
                        "role": "user",
                        "_synthetic": True,
                        "content": _rolling_summary(
                            ctx, files_modified, tests_passed, tests_failed, task_text
                        ),
                    }
                )
                token_budget_used = 0
                self._reset_llm_counter()
                continue
            if token_budget_used >= token_budget_limit:
                note = f"\n\n> Budget de tokens atteint ({config.NUM_CTX}). Finalisation avec ce qui a été accompli."
                ctx.assistant_text += note
                ctx.emit("delta", text=note)
                stop_reason = "tokens"
                break
            call_messages = _fit_messages(messages, keep_read_paths=keep_read_paths)
            # HUD : ce qui a été compacté/retiré du contexte pour ce tour.
            try:
                before_chars = sum(_message_size(m) for m in messages)
                after_chars = sum(_message_size(m) for m in call_messages)
                ctx.emit(
                    "context_stats",
                    before_chars=int(before_chars),
                    after_chars=int(after_chars),
                    compacted=bool(after_chars < before_chars),
                    removed_chars=int(max(0, before_chars - after_chars)),
                    messages=len(messages),
                    kept=len(call_messages),
                    token_budget_used=int(token_budget_used),
                    token_budget_limit=int(token_budget_limit),
                )
            except Exception:
                pass
            checklist: list[tuple[str, bool]] = []
            if _user_gave_task:
                def _brief_file_exists(name: str) -> bool:
                    return _requested_file_exists(name)

                checklist = _task_checklist(
                    task_text,
                    files_modified=files_modified,
                    tests_failed=tests_failed,
                    tests_passed=tests_passed,
                    verification_attempted=verification_attempted or lint_or_test_run,
                    commands_executed=commands_executed,
                    file_exists=_brief_file_exists,
                    files_deleted=deleted_paths,
                    tests_available=_workspace_has_tests(),
                )
            tree = ""
            if not any_tool_called:
                tree = _workspace_tree()
                outline = _workspace_outline()
                if outline:
                    tree = (tree + " | Code: " + outline)[:420]
            brief = _mission_brief(
                self.mission_state,
                ctx.plan,
                files_modified,
                last_failure_summary,
                checklist=checklist,
                tree=tree,
                project=plan_required,
            )
            if brief:
                call_messages = list(call_messages) + [{"role": "user", "content": brief, "_synthetic": True}]
            if resume_hint:
                call_messages = list(call_messages) + [
                    {"role": "user", "content": resume_hint, "_synthetic": True}
                ]
            plan_reminder = ""
            if plan_required and not _plan_is_detailed(ctx.plan):
                plan_reminder = (
                    "[PLAN OBLIGATOIRE] Ta première action est d'appeler update_plan avec un plan détaillé "
                    "d'au moins 3 étapes concrètes et ordonnées (explorer, coder, tester, vérifier, livrer). "
                    "N'appelle aucun autre outil avant d'avoir créé ce plan."
                )
                call_messages = list(call_messages) + [
                    {"role": "user", "content": plan_reminder, "_synthetic": True}
                ]
            if recipe and not files_modified:
                call_messages = list(call_messages) + [
                    {"role": "user", "content": recipe, "_synthetic": True}
                ]
            if pinned_text:
                call_messages = list(call_messages) + [
                    {"role": "user", "content": "[Messages épinglés par l'utilisateur — à respecter]\n" + pinned_text, "_synthetic": True}
                ]
            if failure_hint_text and not any_tool_called:
                call_messages = list(call_messages) + [
                    {"role": "user", "content": failure_hint_text, "_synthetic": True}
                ]
            tools_for_step = select_tool_specs(active_extra_tools)
            if force_action_next:
                tools_for_step = [
                    t for t in tools_for_step
                    if str((t.get("function") or {}).get("name") or "") not in _READ_TOOL_NAMES
                ]
                force_action_next = False
            step_chunks: list[str] = []
            step_start = time.monotonic()

            def on_delta(chunk: str) -> None:
                if not step_chunks and ctx.assistant_text.strip() and not ctx.assistant_text.endswith("\n"):
                    ctx.assistant_text += "\n\n"
                    ctx.emit("delta", text="\n\n")
                step_chunks.append(chunk)
                ctx.assistant_text += chunk
                ctx.emit("delta", text=chunk)

            retry_note: list[str] = []

            def retry_messages(attempt: int, _messages: list[dict[str, Any]] = messages) -> list[dict[str, Any]]:
                # Retry is a cleaner, shorter prompt. It only re-runs the LLM
                # generation; tools already executed in this step are untouched.
                factor = 0.7 if attempt <= 1 else 0.45
                fitted = _fit_messages(
                    _messages,
                    budget=max(900, int(config.MAX_HISTORY_CHARS * factor)),
                    newest_tool_limit=600 if attempt <= 1 else 300,
                    keep_read_paths=keep_read_paths,
                )
                if brief:
                    fitted = list(fitted) + [{"role": "user", "content": brief, "_synthetic": True}]
                if resume_hint:
                    fitted = list(fitted) + [{"role": "user", "content": resume_hint, "_synthetic": True}]
                if plan_reminder:
                    fitted = list(fitted) + [{"role": "user", "content": plan_reminder, "_synthetic": True}]
                if retry_note:
                    fitted = list(fitted) + [{"role": "user", "content": retry_note[-1], "_synthetic": True}]
                if pinned_text:
                    fitted = list(fitted) + [{"role": "user", "content": "[Messages épinglés par l'utilisateur — à respecter]\n" + pinned_text, "_synthetic": True}]
                if failure_hint_text:
                    fitted = list(fitted) + [{"role": "user", "content": failure_hint_text, "_synthetic": True}]
                return fitted

            def on_retry(attempt: int, error: str) -> None:
                self._reset_llm_counter()
                retry_note.clear()
                low_err = error.lower()
                if "invalid tool call" in low_err or "unexpected end of json" in low_err:
                    retry_note.append(
                        "Ton appel d'outil précédent était mal formé (JSON tronqué ou invalide). "
                        "Ne recommence pas un appel géant : utilise edit_file avec old_text et new_text courts, "
                        "ou write_file avec un contenu court, un fichier à la fois. Puis continue la tâche."
                    )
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
                tools_for_step,
                ctx.cancel_event,
                on_delta,
                retry_messages=retry_messages,
                on_retry=on_retry,
            )
            with self._lock:
                self._calls_since_unload = getattr(self, "_calls_since_unload", 0) + 1
            ctx.usage.append(stats)
            token_budget_used += int(stats.get("prompt_eval_count") or 0) + int(stats.get("eval_count") or 0)
            ctx.emit(
                "step_stats",
                step=step + 1,
                duration_s=round(time.monotonic() - step_start, 1),
                prompt_tokens=int(stats.get("prompt_eval_count") or 0),
                eval_tokens=int(stats.get("eval_count") or 0),
                total_tokens=int(token_budget_used),
            )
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
                stop_reason = "idle"
                break
            if not tool_calls:
                # Le modèle a répondu sans appeler d'outil. Si ce n'est qu'un
                # salut ou une annonce alors que l'utilisateur a déjà demandé
                # une tâche, on le relance au lieu de terminer sur du vide.
                nudge_msg = ""
                nudge_reason = ""
                if _user_gave_task and greeting_nudges < MAX_GREETING_NUDGES:
                    if _is_bare_greeting(step_text):
                        nudge_reason = "greeting"
                        nudge_msg = (
                            "L'utilisateur a déjà donné sa demande ci-dessus. Ne salue pas et "
                            "n'attends pas d'autre instruction. Exécute la demande maintenant : "
                            "appelle directement les outils nécessaires."
                        )
                    elif not any_tool_called and _is_announcement_only(step_text):
                        nudge_reason = "announcement"
                        nudge_msg = (
                            "Tu as annoncé une action mais aucun outil n'a été appelé. "
                            "Fais-le maintenant : appelle directement les outils nécessaires."
                        )
                    elif not any_tool_called and _bare_tool_name(step_text):
                        nudge_reason = "bare_tool_name"
                        nudge_msg = (
                            f"Tu as écrit « {_bare_tool_name(step_text)} » en texte sans appeler l'outil. "
                            "Appelle-le directement (tool call) avec ses arguments JSON, puis continue la tâche."
                        )
                if nudge_msg:
                    greeting_nudges += 1
                    audit.log(
                        "greeting_nudge",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        step=step + 1,
                        reason=nudge_reason,
                    )
                    # Retire la formule vide du texte affiché/sauvegardé : la
                    # réponse finale ne doit contenir que le vrai travail.
                    if step_text:
                        ctx.assistant_text = ctx.assistant_text[
                            : max(0, len(ctx.assistant_text) - len(step_text))
                        ].rstrip()
                    messages.append({"role": "assistant", "content": step_text})
                    messages.append({"role": "user", "content": nudge_msg, "_synthetic": True})
                    step += 1
                    continue
                # Contrôle déterministe avant d'accepter la réponse finale :
                # tests en échec, vérification manquante, fichier ou commande
                # demandés non faits. Une seule relance, puis on accepte.
                task_check_issues = []
                if _user_gave_task:
                    def _file_exists(name: str) -> bool:
                        return _requested_file_exists(name)

                    task_check_issues = _task_completion_issues(
                        task_text,
                        files_modified=files_modified,
                        tests_failed=tests_failed,
                        verification_attempted=verification_attempted or lint_or_test_run,
                        commands_executed=commands_executed,
                        file_exists=_file_exists,
                        files_deleted=deleted_paths,
                        tests_available=_workspace_has_tests(),
                        tests_passed=tests_passed,
                    )
                if plan_required:
                    plan_issues = _project_plan_issues(ctx.plan)
                    # Coche automatique du plan : si tout le reste est vérifié
                    # (fichiers modifiés, tests verts), le plan est validé pour le modèle.
                    if (
                        plan_issues
                        and not task_check_issues
                        and files_modified
                        and tests_failed == 0
                        and tests_passed > 0
                        and (verification_attempted or lint_or_test_run)
                    ):
                        plan_now = dict(ctx.plan or {})
                        steps_now = _plan_steps(plan_now)
                        if steps_now:
                            ctx.set_plan({"steps": steps_now, "done": len(steps_now)})
                            audit.log(
                                "plan_auto_checked",
                                conversation_id=ctx.conversation_id,
                                run_id=ctx.run_id,
                                steps=len(steps_now),
                            )
                            plan_issues = []
                    task_check_issues = list(task_check_issues) + plan_issues
                if task_check_issues:
                    issues_text = " ; ".join(task_check_issues)
                    if completion_nudges < MAX_COMPLETION_NUDGES:
                        completion_nudges += 1
                        audit.log(
                            "completion_nudge",
                            conversation_id=ctx.conversation_id,
                            run_id=ctx.run_id,
                            step=step + 1,
                            issues=task_check_issues,
                        )
                        ctx.emit("run_notice", message="Vérification automatique : " + issues_text)
                        messages.append({"role": "assistant", "content": step_text})
                        messages.append(
                            {
                                "role": "user",
                                "_synthetic": True,
                                "content": (
                                    f"Vérification automatique avant la réponse finale : {issues_text}. "
                                    "Corrige ou termine ces points avec les outils, puis donne la réponse finale "
                                    "avec les preuves (sortie des tests). Ne réponds pas par du texte seul si une action est encore nécessaire. "
                                    "Pour un projet : modifie les fichiers, exécute les tests, corrige jusqu'à 0 échec. "
                                    "Relis aussi la demande initiale point par point pour vérifier que tout est fait."
                                ),
                            }
                        )
                        step += 1
                        continue
                    # Les relances n'ont pas suffi : ne jamais présenter un
                    # travail incomplet comme réussi.
                    run_status = "failed"
                    stop_reason = "failed"
                    hint = _remaining_work_hint(ctx.plan, files_modified, tests_failed)
                    note = f"\n\n> Vérification incomplète : {issues_text}. Le travail n'est pas déclaré terminé.{hint}"
                    ctx.assistant_text += note
                    ctx.emit("delta", text=note)
                    ctx.emit("run_error", message=note.strip())
                    audit.log(
                        "completion_incomplete",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        issues=task_check_issues,
                    )
                    finished = True
                    break
                # Relecture finale : un second passage (même modèle, autre prompt) relit le diff.
                if (
                    not final_review_done
                    and getattr(config, "FINAL_REVIEW", True)
                    and files_modified
                    and tests_failed == 0
                    and tests_passed > 0
                    and callable(getattr(self.executor, "run_tests", None))
                ):
                    final_review_done = True
                    review = self._final_review(ctx, files_modified)
                    if review:
                        audit.log("final_review_issues", conversation_id=ctx.conversation_id, run_id=ctx.run_id, issues=review[:400])
                        ctx.emit("run_notice", message="Relecture finale : points à corriger signalés au modèle.")
                        messages.append({"role": "assistant", "content": step_text})
                        messages.append({
                            "role": "user",
                            "_synthetic": True,
                            "content": (
                                "[Relecture finale] Un second passage a relu tes modifications et signale : "
                                + review
                                + ". Corrige ces points avec les outils si nécessaire, relance les tests, puis donne la réponse finale."
                            ),
                        })
                        step += 1
                        continue
                finished = True
                break

            normalized_calls = []
            for c in tool_calls:
                fn_part = c.get("function") or {}
                raw_args = fn_part.get("arguments")
                was_invalid = bool(c.get("invalid_args"))
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                        was_invalid = False
                    except json.JSONDecodeError:
                        repaired_args = extras.repair_json(raw_args)
                        if isinstance(repaired_args, dict):
                            parsed_args = repaired_args
                            was_invalid = False
                            audit.log("tool_args_repaired", conversation_id=ctx.conversation_id, run_id=ctx.run_id, tool=str(fn_part.get("name") or ""))
                        else:
                            parsed_args = {"_raw": raw_args}
                            was_invalid = True
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                    was_invalid = False if raw_args else was_invalid
                else:
                    parsed_args = {}
                normalized_calls.append(
                    {
                        "function": {"name": str(fn_part.get("name") or ""), "arguments": parsed_args},
                        "invalid_args": was_invalid,
                    }
                )
            messages.append(
                {
                    "role": "assistant",
                    "content": step_text,
                    "tool_calls": normalized_calls,
                }
            )
            any_tool_called = True

            step_had_file_change = False
            step_had_useful_call = False
            step_had_action = False
            step_had_failure = False
            step_failure_summary = ""

            # V3 : passage à l'exécution des outils.
            self._transition_to(ctx, AgentState.EXECUTE)
            step_checkpoint: str | None = None
            step_python_files: list[str] = []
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
                        repaired = extras.repair_json(args)
                        args = repaired if isinstance(repaired, dict) else {"_raw": args}
                        if isinstance(repaired, dict):
                            call["invalid_args"] = False
                if not isinstance(args, dict):
                    args = {}
                label = TOOL_LABELS.get(name, name or "Outil")
                detail = describe_call(name, args)
                event_id = f"{ctx.run_id}-{step}-{idx}"
                show = name != "update_plan"
                # Plan projet obligatoire : tant qu'aucun plan détaillé n'existe,
                # seul update_plan est autorisé à s'exécuter.
                if plan_required and not _plan_is_detailed(ctx.plan) and name != "update_plan":
                    result = {
                        "ok": False,
                        "denied": False,
                        "needs_plan": True,
                        "summary": "Plan obligatoire d'abord",
                        "error": (
                            "Crée d'abord le plan détaillé du projet avec update_plan "
                            "(au moins 3 étapes : explorer, coder, tester, vérifier, livrer). "
                            "Aucun autre outil n'est exécuté avant."
                        ),
                    }
                    self._emit_tool_outcome(ctx, event_id, name, label, detail, result, show=show)
                    audit.log(
                        "tool_needs_plan",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        tool=name,
                        detail=detail,
                    )
                    messages.append(
                        {"role": "tool", "content": _tool_payload(name, result), "tool_name": name}
                    )
                    continue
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
                # Outil méta : activer des outils hors noyau pour la suite du run.
                if name == "load_tools":
                    raw_names = args.get("names") if isinstance(args, dict) else []
                    if isinstance(raw_names, str):
                        raw_names = [raw_names]
                    if not isinstance(raw_names, list):
                        raw_names = []
                    loaded: list[str] = []
                    unknown: list[str] = []
                    for raw_name in raw_names:
                        tool_name = str(raw_name or "").strip()
                        if not tool_name:
                            continue
                        if tool_name in CORE_TOOLS or tool_name == "load_tools":
                            if tool_name not in loaded:
                                loaded.append(tool_name)
                        elif tool_name in ALL_TOOL_NAMES:
                            active_extra_tools.add(tool_name)
                            if tool_name not in loaded:
                                loaded.append(tool_name)
                        elif tool_name not in unknown:
                            unknown.append(tool_name)
                    if loaded:
                        result = {
                            "ok": True,
                            "summary": "Outils activés",
                            "text": "Outils disponibles pour la suite du run : " + ", ".join(loaded) + ".",
                        }
                    else:
                        result = {"ok": False, "summary": "Aucun outil chargé", "error": "Aucun outil valide demandé."}
                    if unknown:
                        result["error"] = "Outil(s) inconnu(s) : " + ", ".join(unknown)
                    if show:
                        ctx.emit("tool_start", id=event_id, name=name, label=label, detail=detail)
                    self._emit_tool_outcome(ctx, event_id, name, label, detail, result, show=show)
                    audit.log("tool_call", conversation_id=ctx.conversation_id, run_id=ctx.run_id, tool=name, detail=detail)
                    messages.append({"role": "tool", "content": _tool_payload(name, result), "tool_name": name})
                    step_had_useful_call = True
                    continue
                # Blocage des appels strictement identiques (même outil, mêmes
                # arguments). Un doublon d'appel réussi est ignoré ; un doublon
                # d'appel en échec compte comme le même échec (correction/stop).
                try:
                    call_sig = f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"
                except Exception:
                    call_sig = f"{name}:{args!r}"
                previous = executed_calls.get(call_sig)
                # Relecture identique d'un fichier inchangé : renvoyée comme
                # doublon sans relancer l'outil (évite les boucles de lecture).
                if (
                    previous is not None
                    and bool(previous.get("ok"))
                    and name in _READ_TOOL_NAMES
                    and not _read_again_useful(messages, call_sig, name, args)
                ):
                    result = {
                        "ok": True,
                        "denied": False,
                        "duplicate": True,
                        "summary": "Déjà lu (contenu inchangé)",
                        "text": (
                            "Tu as déjà lu ceci et le fichier n'a pas changé. "
                            "Ne relis pas : utilise le résultat déjà présent et passe à l'action "
                            "(edit_file ou write_file sur le fichier concerné)."
                        ),
                    }
                    self._emit_tool_outcome(ctx, event_id, name, label, detail, result, show=show)
                    audit.log(
                        "tool_duplicate",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        tool=name,
                        detail=detail,
                        read=True,
                    )
                    duplicate_msg: dict[str, Any] = {
                        "role": "tool",
                        "content": _tool_payload(name, result),
                        "tool_name": name,
                        "_call_sig": call_sig,
                    }
                    if detail:
                        duplicate_msg["_detail"] = detail[:160]
                    stamp = _file_stamp_for_path(args.get("path") if isinstance(args, dict) else "")
                    if stamp:
                        duplicate_msg["_file_stamp"] = stamp
                    messages.append(duplicate_msg)
                    continue
                # Les relectures (outils de lecture seuls) restent permises quand
                # l'ancien résultat a été compacté ou que le fichier a changé.
                if (
                    previous is not None
                    and not previous.get("denied")
                    and (not previous.get("ok") or name not in _READ_TOOL_NAMES)
                ):
                    prev_ok = bool(previous.get("ok"))
                    if prev_ok:
                        # Répondre ok=true : un doublon d'appel réussi ne doit pas
                        # ressembler à un échec, sinon un petit modèle relance la
                        # même commande en boucle pour « corriger » l'erreur.
                        prev_preview = str(previous.get("preview") or "").strip()
                        note = (
                            "Cet appel identique a déjà réussi. Ne le relance pas : "
                            "utilise ce résultat et passe à l'étape suivante."
                        )
                        if prev_preview:
                            note += "\nRésultat précédent :\n" + _clip(prev_preview, 700)
                        result = {
                            "ok": True,
                            "denied": False,
                            "duplicate": True,
                            "summary": "Déjà exécuté (résultat précédent)",
                            "text": note,
                        }
                    else:
                        prev_summary = str(previous.get("summary") or "Échec")
                        if name == "run_command" and previous.get("exit_code") not in (None, 0):
                            prev_summary += f" (exit_code={previous.get('exit_code')})"
                        result = {
                            "ok": False,
                            "denied": False,
                            "duplicate": True,
                            "duplicate_failed": True,
                            "summary": prev_summary,
                            "error": "Cet appel identique a déjà échoué. Consulte l'erreur précédente, corrige le problème ou change d'approche.",
                        }
                        summary = prev_summary
                        step_had_failure = True
                        run_had_any_failure = True
                        step_failure_summary = f"{name}: {summary}"
                    self._emit_tool_outcome(ctx, event_id, name, label, detail, result, show=show)
                    audit.log(
                        "tool_duplicate",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        tool=name,
                        detail=detail,
                        failed=not prev_ok,
                    )
                    messages.append({"role": "tool", "content": _tool_payload(name, result), "tool_name": name})
                    continue
                # Protection des fichiers structurants du projet : README,
                # docs/, .gitignore et .git ne se suppriment pas sur une
                # demande vague (« nettoie ») ; il faut une demande explicite.
                if name == "delete_path":
                    blocked_delete = _protected_delete_block(task_text, args)
                    if blocked_delete:
                        result = {
                            "ok": False,
                            "denied": False,
                            "protected": True,
                            "summary": "Suppression bloquée",
                            "error": blocked_delete,
                        }
                        self._emit_tool_outcome(ctx, event_id, name, label, detail, result, show=show)
                        audit.log(
                            "tool_blocked",
                            conversation_id=ctx.conversation_id,
                            run_id=ctx.run_id,
                            tool=name,
                            detail=detail,
                            reason=blocked_delete,
                        )
                        messages.append(
                            {"role": "tool", "content": _tool_payload(name, result), "tool_name": name}
                        )
                        executed_calls[call_sig] = {
                            "ok": False,
                            "summary": "Suppression bloquée",
                            "denied": False,
                            "exit_code": None,
                            "preview": _clip(blocked_delete, 700),
                        }
                        continue
                # Plafond de commandes par run.
                if name == "run_command":
                    if commands_called >= config.MAX_COMMANDS_PER_RUN:
                        result = {
                            "ok": False,
                            "denied": False,
                            "summary": "Plafond de commandes atteint",
                            "error": (
                                f"Plafond de {config.MAX_COMMANDS_PER_RUN} commandes atteint pour ce run. "
                                "Termine avec ce qui est fait, ou demande à l'utilisateur de continuer."
                            ),
                        }
                        self._emit_tool_outcome(ctx, event_id, name, label, detail, result, show=show)
                        audit.log(
                            "command_cap_reached",
                            conversation_id=ctx.conversation_id,
                            run_id=ctx.run_id,
                            tool=name,
                            detail=detail,
                        )
                        messages.append(
                            {"role": "tool", "content": _tool_payload(name, result), "tool_name": name}
                        )
                        step_had_failure = True
                        step_failure_summary = "run_command: plafond de commandes atteint"
                        continue
                    commands_called += 1
                if show:
                    ctx.emit("tool_start", id=event_id, name=name, label=label, detail=detail)
                audit.log(
                    "tool_call",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    tool=name,
                    detail=detail,
                )

                # ---- store pre-edit content for rollback before mutating file tools ----
                if name in ("write_file", "edit_file", "edit_files"):
                    rel_args: list[str] = []
                    if name == "edit_files":
                        raw_edits = args.get("edits") if isinstance(args, dict) else None
                        if isinstance(raw_edits, list):
                            rel_args = [
                                _text((it or {}).get("path")) if isinstance(it, dict) else ""
                                for it in raw_edits
                            ]
                    else:
                        rel_arg = args.get("path") if isinstance(args, dict) else None
                        rel_args = [_text(rel_arg) if rel_arg else ""]
                    for rel in rel_args:
                        if not rel:
                            continue
                        try:
                            p = security.resolve_path(rel, must_exist=False, for_write=True)
                            if p.exists() and not p.is_dir():
                                rel_key = security.rel_to_workspace(p)
                                old_text = p.read_text(encoding="utf-8", errors="replace")
                                self._last_edit_content[rel_key] = old_text
                                hist_store = getattr(self, "_edit_history", None)
                                if not isinstance(hist_store, dict):
                                    hist_store = {}
                                    self._edit_history = hist_store
                                hist_list = hist_store.setdefault(rel_key, [])
                                if not hist_list or hist_list[-1] != old_text:
                                    hist_list.append(old_text)
                                    del hist_list[:-10]
                        except Exception:
                            pass  # no prior content to save (new file)
                    rel_first = next((r for r in rel_args if r), "")
                    # Un seul checkpoint Git par étape (pas un par écriture).
                    if step_checkpoint is None and rel_first:
                        try:
                            cp = git_ops.commit_checkpoint(f"Checkpoint avant {name} de {rel_first}", timeout=8)
                            if cp and not cp.get("skipped") and cp.get("hash"):
                                step_checkpoint = cp["hash"]
                                checkpoints.append(step_checkpoint)
                        except Exception:
                            pass  # le checkpoint ne doit jamais faire échouer le run

                result = self.executor.execute(name, args, ctx)
                if ctx.cancel_event.is_set():
                    raise CancelledRun()
                if step_checkpoint and name in ("write_file", "edit_file") and isinstance(result, dict):
                    result["checkpoint"] = step_checkpoint
                ok = bool(result.get("ok"))
                denied = bool(result.get("denied"))
                summary = str(result.get("summary") or ("Terminé" if ok else "Erreur"))
                preview = _result_preview(name, result)
                if not denied:
                    if ok and name in _STATE_CHANGING_TOOL_NAMES:
                        executed_calls.clear()
                    executed_calls[call_sig] = {
                        "ok": ok,
                        "summary": summary,
                        "denied": denied,
                        "exit_code": result.get("exit_code"),
                        "preview": _clip(preview, 700),
                    }
                # Vague 3 : détection d'échec d'étape
                if not ok and not denied:
                    step_had_failure = True
                    run_had_any_failure = True
                    step_failure_summary = f"{name}: {summary}"
                    if name == "run_command" and result.get("exit_code") not in (None, 0):
                        step_failure_summary += f" (exit_code={result.get('exit_code')})"
                    # Mémoire des échecs (persistante, rappelée aux runs suivants).
                    try:
                        record_fail = getattr(self.db, "add_failure_memory", None)
                        if callable(record_fail):
                            record_fail(name, _clip(summary, 200), task_text[:200])
                    except Exception:
                        pass
                    # Paquet Python manquant : proposer l'installation, jamais en silence.
                    if name in ("run_command", "run_python_file", "run_tests"):
                        blob_err = "\n".join(str(result.get(k) or "") for k in ("stderr", "stdout", "error"))
                        missing = re.search(r"ModuleNotFoundError: No module named ['\"]([\w.]+)['\"]", blob_err)
                        if missing:
                            pkg = missing.group(1).split(".")[0]
                            messages.append({
                                "role": "user",
                                "_synthetic": True,
                                "content": (
                                    f"Module Python manquant : {pkg}. Propose à l'utilisateur de l'installer avec run_command "
                                    f"(`pip install {pkg}`) ; en mode manuel il devra confirmer. Ne prétends jamais qu'il est déjà installé."
                                ),
                            })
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
                if name == "run_command" and not denied:
                    step_had_action = True
                    verification_attempted = True
                    commands_executed.append(
                        {
                            "command": str(args.get("command", "")),
                            "exit_code": result.get("exit_code"),
                            "ok": ok,
                        }
                    )
                    if ok:
                        step_had_useful_call = True
                    if _looks_like_test_run(name, args):
                        if ok and result.get("exit_code") in (None, 0):
                            tests_failed = 0
                            tests_passed = max(tests_passed, 1)
                        else:
                            tests_failed = max(1, _test_failure_count(result))
                    # Move 10: on error, inject stderr as a new user message so the model corrects.
                    # (Le résultat d'une commande en échec a ok=False : ce bloc doit
                    # donc s'exécuter aussi quand ok est faux.)
                    if result.get("exit_code") not in (None, 0):
                        stderr = str(result.get("stderr") or "")
                        cmd = str(args.get("command", ""))
                        if stderr:
                            inject = (
                                f"La commande a échoué (code {result.get('exit_code')}):\n"
                                f"$ {cmd}\n{stderr}\n"
                                "Corrige le tir et relance la commande (ou essaie une autre approche)."
                            )
                            messages.append({"role": "user", "content": inject, "_synthetic": True})
                elif name == "run_tests" and not denied:
                    verification_attempted = True
                    if ok:
                        step_had_action = True
                        lint_or_test_run = True
                        step_had_useful_call = True
                        tests_failed = 0
                        tests_passed = max(tests_passed, 1)
                    else:
                        tests_failed = max(1, int(result.get("failures") or _test_failure_count(result)))
                        step_had_action = True
                elif name in ("write_file", "edit_file", "edit_files") and ok and not denied:
                    step_had_action = True
                    step_had_useful_call = True
                    if result.get("dry_run"):
                        # Mode simulation : aucun fichier réellement modifié.
                        pass
                    else:
                        if name == "edit_files":
                            rels_out = [str(p) for p in (result.get("paths") or result.get("files") or []) if p]
                        else:
                            rels_out = [str(result.get("path", ""))]
                        for rel_out in rels_out:
                            if rel_out and rel_out not in files_modified:
                                files_modified.append(rel_out)
                            if rel_out.endswith(".py"):
                                python_files_modified.add(rel_out)
                                if rel_out not in step_python_files:
                                    step_python_files.append(rel_out)
                        if rels_out:
                            step_had_file_change = True
                            last_file_change_step = step
                            # Move 22: verify file exists and is readable.
                            self._verify_file_exists(rels_out[0], ctx)
                elif name == "delete_path" and ok and not denied:
                    step_had_action = True
                    step_had_file_change = True
                    step_had_useful_call = True
                    last_file_change_step = step
                    rel_out = str(result.get("path", ""))
                    if rel_out and rel_out not in deleted_paths:
                        deleted_paths.append(rel_out)
                elif name in ("lint_code", "run_python_file") and not denied:
                    verification_attempted = True
                    if ok:
                        step_had_action = True
                        lint_or_test_run = True
                        step_had_useful_call = True
                    if name == "run_python_file" and _looks_like_test_run(name, args):
                        if ok:
                            tests_failed = 0
                            tests_passed = max(tests_passed, 1)
                        else:
                            tests_failed = max(1, _test_failure_count(result))
                elif name == "update_plan":
                    step_had_useful_call = True
                elif ok and not denied and name not in (
                    "read_file",
                    "read_section",
                    "read_function",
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
                    step_had_action = True
                    step_had_useful_call = True
                elif ok and not denied:
                    # Exploration en lecture seule : une nouvelle lecture/liste
                    # apporte de l'information et compte comme un progrès. Une
                    # relecture compte aussi une fois si l'ancien résultat a été
                    # compacté ou si le fichier a changé depuis.
                    useful = call_sig not in seen_exploration_calls or _read_again_useful(
                        messages, call_sig, name, args
                    )
                    if useful:
                        seen_exploration_calls.add(call_sig)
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

                tool_msg: dict[str, Any] = {
                    "role": "tool",
                    "content": _tool_payload(name, result),
                    "tool_name": name,
                }
                if name in _READ_TOOL_NAMES and detail:
                    tool_msg["_detail"] = detail[:160]
                if name in _READ_TOOL_NAMES:
                    tool_msg["_call_sig"] = call_sig
                    stamp = _file_stamp_for_path(args.get("path") if isinstance(args, dict) else "")
                    if stamp:
                        tool_msg["_file_stamp"] = stamp
                messages.append(tool_msg)

            # Lint + tests associés : une seule fois par fichier Python modifié
            # dans l'étape (évite un aller-retour de vérifications par édition).
            if step_python_files:
                verification_attempted = True
            for rel_out in step_python_files:
                check = self._run_post_edit_checks(rel_out, ctx, messages) or {}
                lint_or_test_run = lint_or_test_run or bool(check.get("lint_or_test_run"))
                # Le dernier test automatique donne l'état courant : un test qui
                # passe après une correction efface les échecs précédents.
                if check.get("test_ran"):
                    tests_passed = int(check.get("tests_passed", 0))
                    tests_failed = int(check.get("tests_failed", 0))
                step_had_useful_call = True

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
                # Seule la répétition du MÊME échec compte comme boucle de
                # correction : une chaîne d'erreurs différentes (fichier absent,
                # 404, recherche indisponible…) ne doit pas tuer le run tout de
                # suite. Un plafond global d'étapes en erreur borne les dérives.
                consecutive_failed_steps += 1
                if step_failure_summary == last_failure_summary:
                    step_correction_attempts += 1
                else:
                    step_correction_attempts = 1
                last_failure_summary = step_failure_summary
                if (
                    step_correction_attempts <= MAX_CORRECTION_ATTEMPTS
                    and consecutive_failed_steps <= MAX_CONSECUTIVE_FAILED_STEPS
                ):
                    corrections_attempted += 1
                    inject = (
                        f"L'étape précédente a échoué : {step_failure_summary}\n"
                        "Corrige le tir et réessaie (relis le fichier, corrige le code, puis relance la vérification). "
                        "Si le même outil échoue encore, essaie une autre approche ou continue sans cet outil."
                    )
                    messages.append({"role": "user", "content": inject, "_synthetic": True})
                    ctx.emit(
                        "run_notice",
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
                    if step_correction_attempts > MAX_CORRECTION_ATTEMPTS:
                        note = (
                            f"\n\n> Échec après {MAX_CORRECTION_ATTEMPTS} tentatives de correction "
                            f"({step_failure_summary}). Arrêt du run."
                        )
                    else:
                        note = (
                            f"\n\n> Échec après {consecutive_failed_steps} étapes en erreur "
                            f"({step_failure_summary}). Arrêt du run."
                        )
                    ctx.assistant_text += note
                    ctx.emit("delta", text=note)
                    ctx.emit(
                        "run_error",
                        message=note.strip(),
                    )
                    run_status = "failed"
                    stop_reason = "failed"
                    break
            else:
                # Étape réussie : on remet les compteurs de correction à zéro.
                step_correction_attempts = 0
                consecutive_failed_steps = 0
                last_failure_summary = ""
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
                    # Avant d'arrêter le run, une seule chance : inviter le modèle
                    # à conclure (ou à changer d'approche) s'il ne fait que répéter
                    # les mêmes lectures après avoir déjà travaillé.
                    if block_nudges < MAX_BLOCK_NUDGES:
                        block_nudges += 1
                        consecutive_unproductive = 0
                        audit.log(
                            "wrapup_nudge",
                            conversation_id=ctx.conversation_id,
                            run_id=ctx.run_id,
                            step=step + 1,
                            count=block_nudges,
                        )
                        ctx.emit(
                            "run_notice",
                            message="Boucle détectée : le modèle est invité à conclure ou à changer d'approche.",
                        )
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "Tu répètes les mêmes appels sans progrès. "
                                    "Si le travail demandé est terminé et vérifié, arrête d'appeler des outils et donne maintenant ta réponse finale : "
                                    "liste les fichiers modifiés et le résultat des tests. "
                                    "Sinon, change d'approche : ne relance pas le même appel, fais autre chose ou explique ce qui bloque."
                                    + _next_action_hint(ctx.plan)
                                ),
                                "_synthetic": True,
                            }
                        )
                    else:
                        # V3 : passage à l'état bloqué.
                        self._transition_to(ctx, AgentState.BLOCKED)
                        block_msg = (
                            "Tu tournes en rond : deux étapes consécutives sans progrès (aucun changement de fichier, "
                            "aucune nouvelle information ni outil utile). "
                            "Essaie une autre approche (lis d'abord les fichiers, cherche les symboles, ou modifie le plan)."
                        )
                        self._emit(
                            "run_error",
                            conversation_id=ctx.conversation_id,
                            run_id=ctx.run_id,
                            message=block_msg,
                        )
                        ctx.assistant_text += f"\n\n{block_msg}"
                        stop_reason = "blocked"
                        break

            # ---- Garde anti-boucle d'exploration ----
            # Le modèle 9B relit parfois les mêmes fichiers en boucle (contenu
            # tronqué par la compaction) sans jamais passer à l'écriture. Après
            # quelques étapes d'exploration seule, on le pousse explicitement à agir.
            if step_had_action or step_had_failure:
                exploration_only_steps = 0
            elif tool_calls:
                exploration_only_steps += 1
                if (
                    exploration_only_steps >= EXPLORATION_ONLY_LIMIT
                    and exploration_nudges < MAX_EXPLORATION_NUDGES
                ):
                    exploration_nudges += 1
                    exploration_only_steps = 0
                    audit.log(
                        "exploration_nudge",
                        conversation_id=ctx.conversation_id,
                        run_id=ctx.run_id,
                        step=step + 1,
                        count=exploration_nudges,
                    )
                    ctx.emit(
                        "run_notice",
                        message="Exploration répétée : passage à l'action demandé au modèle.",
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Tu as listé ou relu des fichiers plusieurs fois de suite sans rien modifier. "
                                "Arrête d'explorer : tu as déjà les informations nécessaires. "
                                "Passe à l'action maintenant : modifie les fichiers concernés avec edit_file "
                                "ou write_file, puis exécute les tests. Ne relis pas un fichier déjà lu."
                                + _next_action_hint(ctx.plan)
                            ),
                            "_synthetic": True,
                        }
                    )
                    if exploration_nudges >= 2:
                        force_action_next = True

            # ---- Mode pas à pas : une seule étape productive par run.
            # Seule une action qui modifie l'état (écriture, commande, test…) arrête
            # le run ; les lectures et update_plan seuls ne déclenchent pas l'arrêt.
            if getattr(self, "_step_by_step", False) and step_had_action and not finished:
                note = (
                    "\n\n> Mode pas à pas : étape terminée. Cliquez sur Continuer "
                    "(ou écrivez « continue ») pour passer à la suite."
                )
                ctx.assistant_text += note
                ctx.emit("delta", text=note)
                stop_reason = "step_by_step"
                break

            # ---- Move 30: task done detection ----
            # Pour un projet, on attend toujours la réponse finale : elle passe
            # par les contrôles (plan coché, fichiers, tests verts).
            if (
                not plan_required
                and ctx.plan
                and ctx.plan.get("steps")
                and int(ctx.plan.get("done") or 0) >= len(ctx.plan["steps"])
            ):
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
            if stop_reason not in ("blocked", "failed", "idle", "step_by_step"):
                note = "\n\n> Budget ou étapes épuisé. Demandez-moi de continuer pour terminer la tâche."
                ctx.assistant_text += note
                ctx.emit("delta", text=note)
            if stop_reason not in ("failed", "step_by_step"):
                hint = _remaining_work_hint(ctx.plan, files_modified, tests_failed)
                if hint:
                    note = "\n\n> Pour continuer :" + hint
                    ctx.assistant_text += note
                    ctx.emit("delta", text=note)
        else:
            # Un run en échec ne doit pas afficher un plan entièrement coché.
            if run_status != "failed":
                ctx.complete_plan()
            if not run_had_any_failure and not task_check_issues:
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
            task_check_issues=list(task_check_issues),
            verification_attempted=verification_attempted,
        )
        try:
            meta_extra["definition_of_done"] = self._build_definition_of_done(
                ctx, files_modified, tests_passed, tests_failed, verification_attempted or lint_or_test_run, task_check_issues
            )
            if stop_reason == "step_by_step":
                meta_extra["step_by_step"] = True
                meta_extra["status"] = "en cours"
        except Exception:
            pass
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
    def _emit_tool_outcome(
        self,
        ctx: RunContext,
        event_id: str,
        name: str,
        label: str,
        detail: str,
        result: dict[str, Any],
        show: bool = True,
    ) -> None:
        """Emit tool_result (UI) and audit it (used for synthetic results)."""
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
        result = {"lint_or_test_run": False, "tests_passed": 0, "tests_failed": 0, "test_ran": False}
        # Run lint_code.
        try:
            lint_result = self.executor.execute("lint_code", {"path": rel_path}, ctx)
            result["lint_or_test_run"] = True
            lint_key = str(rel_path or "").replace("\\", "/")
            attempts_map = getattr(ctx, "_lint_attempts", None)
            if not isinstance(attempts_map, dict):
                attempts_map = {}
                ctx._lint_attempts = attempts_map
            if not lint_result.get("ok"):
                # Seules les vraies erreurs entrent dans le contexte ; un lint OK
                # reste dans l'audit sans ajouter de message au modèle.
                messages.append(
                    {"role": "tool", "content": _tool_payload("lint_code", lint_result), "tool_name": "lint_code"}
                )
                # Boucle auto-correction lint : 2 passes guidées, puis rollback.
                used = int(attempts_map.get(lint_key, 0)) + 1
                if used <= 2:
                    attempts_map[lint_key] = used
                    messages.append({
                        "role": "user",
                        "_synthetic": True,
                        "content": (
                            f"[Lint automatique] Le linter signale des erreurs dans {lint_key}. "
                            f"Corrige-les avec edit_file ou apply_patch (passe {used}/2), puis relance les tests."
                        ),
                    })
                    ctx.emit("run_notice", message=f"Lint en échec dans {lint_key} : correction automatique {used}/2.")
                else:
                    restored = self._auto_rollback_edit(lint_key, ctx)
                    attempts_map[lint_key] = 0
                    ctx.emit(
                        "run_notice",
                        message=(
                            f"Lint toujours en échec après 2 corrections : {lint_key} "
                            + ("restauré automatiquement." if restored else "à corriger manuellement.")
                        ),
                    )
            else:
                attempts_map[lint_key] = 0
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

        # Formatage automatique si un formateur est disponible.
        formatter = getattr(self.executor, "format_file", None)
        if callable(formatter):
            try:
                formatter(rel_path, ctx)
            except Exception:
                pass
        # Suite complète de tests si l'exécuteur réel est disponible.
        suite_runner = getattr(self.executor, "run_tests", None)
        if callable(suite_runner) and _workspace_has_tests():
            result["test_ran"] = True
            try:
                run_result = suite_runner(ctx)
            except Exception as exc:
                run_result = {"ok": False, "summary": f"Erreur tests : {exc}", "failures": 1}
            if run_result.get("ok"):
                result["tests_passed"] = 1
                result["lint_or_test_run"] = True
                audit.log(
                    "post_edit_test",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    path="suite",
                    ok=True,
                )
            else:
                result["tests_failed"] = max(1, int(run_result.get("failures") or 1))
                messages.append(
                    {
                        "role": "tool",
                        "content": _tool_payload("run_tests", run_result),
                        "tool_name": "run_tests",
                    }
                )
                audit.log(
                    "post_edit_test",
                    conversation_id=ctx.conversation_id,
                    run_id=ctx.run_id,
                    path="suite",
                    ok=False,
                    summary=str(run_result.get("summary")),
                )
                self._auto_rollback_edit(rel_path, ctx)
                self._offer_rollback(rel_path, ctx)
            return result

        # Sinon : chercher le fichier de test associé et l'exécuter.
        p = Path(rel_path)
        test_path = None
        for candidate in (
            f"tests/test_{p.stem}.py", f"tests/{p.stem}_test.py",
            f"test_{p.stem}.py", f"{p.stem}_test.py",
        ):
            try:
                tp = security.resolve_path(candidate, must_exist=True, for_write=False)
                if tp.exists() and not tp.is_dir():
                    test_path = candidate
                    break
            except Exception:
                continue

        if test_path:
            result["test_ran"] = True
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
                    self._auto_rollback_edit(rel_path, ctx)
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

    def _auto_rollback_edit(self, rel_path: str, ctx: RunContext) -> bool:
        """Restaure le contenu d'avant l'édition quand les tests deviennent rouges."""
        store = getattr(self, "_last_edit_content", None) or {}
        key = str(rel_path or "").replace("\\", "/")
        if key.startswith("workspace/"):
            key = key[len("workspace/"):]
        old = store.get(key)
        if old is None:
            return False
        try:
            target = security.resolve_path(key, must_exist=False, for_write=True)
            tmp = target.with_name(target.name + ".desk-rollback-tmp")
            tmp.write_text(old, encoding="utf-8", newline="\n")
            tmp.replace(target)
        except Exception:
            return False
        ctx.emit("run_notice", message=f"Tests rouges après édition : {key} restauré automatiquement.")
        audit.log(
            "edit_auto_rollback",
            conversation_id=ctx.conversation_id,
            run_id=ctx.run_id,
            path=key,
        )
        return True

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
        task_check_issues: list[str] | None = None,
        verification_attempted: bool = False,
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
            # La note ne concerne que de vrais fichiers Python modifiés sans
            # test/lint : pas question de l'afficher quand rien n'a été écrit.
            if python_files_modified and not lint_or_test_run:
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
            "task_check_issues": list(task_check_issues or []),
            "verification_attempted": bool(verification_attempted),
        }

    def _build_definition_of_done(
        self,
        ctx: RunContext,
        files_modified: list[str],
        tests_passed: int,
        tests_failed: int,
        verification: bool,
        task_check_issues: list[str],
    ) -> list[dict[str, Any]]:
        """Checklist « terminé » vérifiée avant la réponse finale."""
        plan = ctx.plan or {}
        steps = _plan_steps(plan)
        done = int(plan.get("done") or 0)
        checks = [
            {"label": "Fichiers modifiés", "ok": bool(files_modified), "detail": ", ".join(files_modified[:5])},
            {"label": "Vérification exécutée (tests ou lint)", "ok": bool(verification), "detail": ""},
            {"label": "Aucun test en échec", "ok": int(tests_failed) == 0, "detail": f"{int(tests_passed)} test(s) OK" if tests_passed else ""},
            {"label": "Plan coché", "ok": (not steps) or done >= len(steps), "detail": f"{done}/{len(steps)}" if steps else "aucun plan"},
            {"label": "Aucune vérification en attente", "ok": not task_check_issues, "detail": " ; ".join(task_check_issues)[:200]},
        ]
        return checks

    def _final_review(self, ctx: RunContext, files_modified: list[str]) -> str:
        """Second passage : relit le diff et signale les problèmes (chaîne vide si OK)."""
        try:
            diff_text = ""
            try:
                diff_res = git_ops.get_diff("")
                diff_text = str(diff_res.get("diff") or diff_res.get("text") or "")[:3500]
            except Exception:
                diff_text = ""
            if not diff_text:
                diff_text = "Fichiers modifiés : " + ", ".join(files_modified[:10])
            review_messages = [
                {
                    "role": "system",
                    "content": (
                        "Tu es un relecteur de code. Relis les modifications ci-dessous par rapport à la demande. "
                        "Réponds STRICTEMENT par « OK » s'il n'y a aucun problème bloquant. "
                        "Sinon, liste en 3 points maximum les problèmes concrets à corriger (bug, oubli, régression). "
                        "Pas de compliments, pas de reformulation."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        "Demande : " + str(getattr(self.mission_state, "objective", "") or "")[:800]
                        + "\nFichiers modifiés : " + ", ".join(files_modified[:10])
                        + "\nDiff :\n" + diff_text
                    ),
                },
            ]
            content, _calls, _stats = self.ollama.chat_stream(
                review_messages, [], ctx.cancel_event, lambda _c: None
            )
            reply = str(content or "").strip()
            if not reply:
                return ""
            if re.match(r"^(ok|oui|ras|aucun problème|aucun probleme)\b[.!\s]*$", reply, re.IGNORECASE):
                return ""
            if reply.upper().startswith("OK") and len(reply) <= 24:
                return ""
            return _clip(reply, 700)
        except Exception:
            return ""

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
                select_tool_specs(),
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
                select_tool_specs(),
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
            messages.append({"role": "user", "content": correction, "_synthetic": True})
        ctx.emit(
            "run_notice",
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
