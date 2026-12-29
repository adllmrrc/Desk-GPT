"""Shared configuration for Desk GPT backend."""
from __future__ import annotations

import os
from pathlib import Path


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "oui")


ROOT = Path(os.environ.get("DESK_GPT_ROOT", Path(__file__).resolve().parent.parent)).resolve()
WORKSPACE = ROOT / "workspace"
DATA_DIR = ROOT / "data"
LOGS_DIR = ROOT / "logs"
DB_PATH = Path(os.environ.get("DESK_GPT_DB", str(DATA_DIR / "desk.db")))
AUDIT_LOG = Path(os.environ.get("DESK_GPT_AUDIT", str(LOGS_DIR / "audit.jsonl")))

OLLAMA_URL = os.environ.get("DESK_GPT_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
MODEL = os.environ.get("DESK_GPT_MODEL", "rana-local:latest")

# Memory budget on the 8 GB RTX 4060 laptop (host commit limit is ~16 GB with
# the fixed 1 GB pagefile): a 9B model needs ~6 GB of commit, so 4096 tokens of
# context is the largest value that loads reliably. 16384 used to push
# llama-server into std::bad_alloc. Keep these tunable via environment.
NUM_CTX = _env_int("DESK_GPT_NUM_CTX", 4096, 2048, 32768)
# 2048 rather than 1024: a long write_file was often cut mid-JSON (truncated
# tool arguments) before the file content was complete.
NUM_PREDICT = _env_int("DESK_GPT_NUM_PREDICT", 4096, 128, 8192)
# Lower creativity for tool/code work: fewer rewrites of files that only needed
# a small edit. Tunable via environment.
TEMPERATURE = _env_float("DESK_GPT_TEMPERATURE", 0.0, 0.0, 1.5)
PRESENCE_PENALTY = _env_float("DESK_GPT_PRESENCE_PENALTY", 0.0, 0.0, 2.0)
MAX_TOOL_STEPS = 10
MAX_READ_CHARS = 14000
MAX_TOOL_OUTPUT_CHARS = 6000

# Prompt budget (characters). Base prompt (system + core tool schemas) is now
# shorter (~1200 tokens); 5200 chars of history leaves room for the answer in
# 4096 ctx.
_BASE_HISTORY_CHARS = _env_int("DESK_GPT_MAX_HISTORY_CHARS", 5200, 1200, 60000)
MAX_HISTORY_CHARS = (
    _BASE_HISTORY_CHARS
    if "DESK_GPT_MAX_HISTORY_CHARS" in os.environ
    else min(60000, _BASE_HISTORY_CHARS + max(0, NUM_CTX - 4096) * 2)
)
MAX_MESSAGE_CHARS = max(800, int(MAX_HISTORY_CHARS * 0.8))

# Tool results kept in the model context are compacted: the newest ones are
# capped, the older ones are reduced to a tiny summary.
MAX_TOOL_RESULT_CHARS = _env_int("DESK_GPT_TOOL_RESULT_CHARS", 1100, 200, 6000)
MAX_OLD_TOOL_RESULT_CHARS = 240
KEEP_RECENT_TOOL_RESULTS = 2

# Clean retries of a failed LLM call (never re-runs an executed tool).
RETRY_ATTEMPTS = _env_int("DESK_GPT_RETRY_ATTEMPTS", 4, 1, 8)
# 0 = keep the model loaded between steps (reload only on memory errors).
# Reloading a 9B model every 6 calls cost tens of seconds per run.
RELOAD_AFTER_LLM_CALLS = _env_int("DESK_GPT_RELOAD_CALLS", 0, 0, 100)

MAX_MEMORY_IN_PROMPT = 40
MAX_MEMORY_PROMPT_CHARS = _env_int("DESK_GPT_MEMORY_CHARS", 900, 200, 4000)
APP_NAME = "Desk GPT"
APP_VERSION = "1.0.0"

# ------------------------------------------------------------------ bornes d'exécution d'un run autonome
# Délai maximal par step d'outil (si le modèle ne répond pas à temps).
MAX_STEP_TIMEOUT_S = _env_int("DESK_GPT_MAX_STEP_TIMEOUT_S", 120, 10, 900)
# Durée maximale d'un run complet (agent loop), au-delà de quoi on finalise.
MAX_TOTAL_RUNTIME_S = _env_int("DESK_GPT_MAX_TOTAL_RUNTIME_S", 600, 30, 3600)
# Plafond de commandes exécutées pendant un même run (garde-fou anti-dérive).
MAX_COMMANDS_PER_RUN = _env_int("DESK_GPT_MAX_COMMANDS", 60, 1, 500)
# Mode simulation : aucune action réelle (écriture, commande, git…), seulement un aperçu.
DRY_RUN = _env_bool("DESK_GPT_DRY_RUN", False)
# Relance automatique unique d'un run resté « en cours » (plan non coché).
AUTO_CONTINUE = _env_bool("DESK_GPT_AUTO_CONTINUE", True)
AUTO_CONTINUE_MAX = _env_int("DESK_GPT_AUTO_CONTINUE_MAX", 1, 0, 3)
# Une étape à la fois : l'agent s'arrête après chaque étape validée.
STEP_BY_STEP = _env_bool("DESK_GPT_STEP_BY_STEP", False)
# Relecture finale par un second passage du modèle avant la réponse finale.
FINAL_REVIEW = _env_bool("DESK_GPT_FINAL_REVIEW", True)
# Reprise automatique au démarrage d'un run laissé « running » par un crash.
AUTO_RESUME = _env_bool("DESK_GPT_AUTO_RESUME", True)
# Surveillance des fichiers du workspace (réindexation automatique).
FILE_WATCHER = _env_bool("DESK_GPT_FILE_WATCHER", True)
# Dossiers supplémentaires autorisés hors workspace (séparés par os.pathsep).
ALLOWED_DIRS: list[str] = [p for p in os.environ.get("DESK_GPT_ALLOWED_DIRS", "").split(os.pathsep) if p.strip()]

# ------------------------------------------------------------------ mode approbation
# Mode manuel (défaut) : chaque outil nécessite une confirmation explicite.
# Mode auto : TOUS les outils s'exécutent sans modale, quel que soit leur risque
# (écriture, suppression, commande shell, web, git, mémoire). Le bac à sable
# workspace reste actif.
AUTO_APPROVE_MODE = _env_bool("DESK_GPT_AUTO_APPROVE", False)

# Outils « sûrs » (lecture, écriture ciblée dans le workspace) : sert à la
# journalisation des échecs sans gravité. En mode auto, tous les outils sont
# approuvés automatiquement, pas seulement ceux de cette liste.
AUTO_APPROVE_TOOLS = {
    "list_files",
    "read_file",
    "search_documents",
    "git_status",
    "git_diff",
    "memory_search",
    "update_plan",
    "write_file",
    "edit_file",
    "edit_files",
    "rename_symbol",
    "run_tests",
    "search_code",
    "ask_user",
    # Écriture ciblée / navigation sûre (ajoutée pour l'autonomie).
    "make_dirs",
    "copy_file",
    "move_file",
    "read_json",
    "write_json",
    "run_python_file",
    "format_code",
    "lint_code",
    "get_file_info",
    "list_files_recursive",
    "grep_files",
    "search_code_symbols",
    "read_function",
    "read_section",
    "read_env",
    "list_installed_packages",
    "undo_last_edit",
    "read_files",
    "apply_patch",
    "wait_for_port",
    "create_document",
    "browser_check",
    "analyze_image",
}

# Aucun outil n'est exclu du mode auto (comportement agent autonome).
AUTO_APPROVE_NEVER: set[str] = set()


def ensure_dirs() -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
