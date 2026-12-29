"""Sandbox benchmark for Desk GPT: MiniBoutique (bug-fix + CLI + tests).

Each run builds a fresh isolated project in a temp directory, runs the real
agent against the local Ollama server with env isolation (DESK_GPT_ROOT / DB /
AUDIT inside the sandbox), then scores 5 deterministic checks:

  1. valeur_totale tient compte des quantités
  2. retirer refuse un stock négatif (ValueError)
  3. commande `alertes <seuil>` OK, `valeur` et `rapport` intacts
  4. nouveaux tests ajoutés (dont alertes)
  5. suite `python -m unittest discover -s tests -t .` passe

Usage:
    .venv/Scripts/python.exe scripts/bench_miniboutique.py [--runs N] [--keep]

The real data/, logs/ and workspace/ are never touched.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11435"
TASK = (
    "Corrige les deux bugs du projet MiniBoutique : `valeur_totale` doit tenir compte des quantités, "
    "et `retirer` doit refuser de descendre le stock sous zéro (lever ValueError). "
    "Ajoute ensuite la commande `alertes <seuil>` au CLI : elle affiche les articles dont la quantité "
    "est inférieure ou égale au seuil, en conservant `valeur` et `rapport`. "
    "Ajoute des tests pour les corrections et la nouvelle commande. "
    "Vérifie avec `python -m unittest discover -s tests -t .` et donne le résultat."
)

TASKS: dict[str, dict] = {
    "full": {
        "prompt": TASK,
        "checks": ["valeur_totale", "retirer", "cli_alertes", "nouveaux_tests", "suite_tests"],
    },
    "valeur": {
        "prompt": (
            "Corrige le bug de `valeur_totale` dans le projet MiniBoutique : elle doit tenir compte "
            "des quantités (prix x quantite). Vérifie avec `python -m unittest discover -s tests -t .` "
            "et donne le résultat."
        ),
        "checks": ["valeur_totale", "suite_tests"],
    },
    "retirer": {
        "prompt": (
            "Corrige le bug de `retirer` dans le projet MiniBoutique : refuser de descendre le stock "
            "sous zéro en levant une exception, sans modifier le stock. Vérifie avec "
            "`python -m unittest discover -s tests -t .` et donne le résultat."
        ),
        "checks": ["retirer", "suite_tests"],
    },
    "alertes": {
        "prompt": (
            "Ajoute la commande `alertes <seuil>` au CLI du projet MiniBoutique : elle affiche les articles "
            "dont la quantité est inférieure ou égale au seuil, en conservant `valeur` et `rapport`. "
            "Vérifie avec `python -m unittest discover -s tests -t .` et donne le résultat."
        ),
        "checks": ["cli_alertes", "suite_tests"],
    },
    "tests": {
        "prompt": (
            "Corrige les deux bugs du projet MiniBoutique (`valeur_totale` doit tenir compte des quantités, "
            "`retirer` doit refuser un stock négatif en levant une exception) et ajoute des tests pour "
            "ces corrections. Vérifie avec `python -m unittest discover -s tests -t .` et donne le résultat."
        ),
        "checks": ["valeur_totale", "retirer", "nouveaux_tests", "suite_tests"],
    },
    "tout_sans_cli": {
        "prompt": (
            "Corrige les deux bugs du projet MiniBoutique (`valeur_totale` doit tenir compte des quantités, "
            "`retirer` doit refuser un stock négatif en levant une exception) et ajoute des tests pour "
            "ces corrections. Ne t'occupe pas de la commande `alertes`. "
            "Vérifie avec `python -m unittest discover -s tests -t .` et donne le résultat."
        ),
        "checks": ["valeur_totale", "retirer", "nouveaux_tests", "suite_tests"],
    },
    "corriger": {
        "prompt": (
            "Corrige les deux bugs du projet MiniBoutique : `valeur_totale` doit tenir compte des quantités "
            "et `retirer` doit refuser de descendre le stock sous zéro (lever ValueError). "
            "Vérifie avec `python -m unittest discover -s tests -t .` et donne le résultat."
        ),
        "checks": ["valeur_totale", "retirer", "suite_tests"],
    },
}

FILES: dict[str, str] = {
    "README.md": """# MiniBoutique

Petit gestionnaire de stock en Python (bibliothèque standard uniquement).

## Structure

- `boutique/stock.py` : valeur du stock, retrait d'unités.
- `boutique/rapport.py` : résumé et article le plus cher.
- `boutique/cli.py` : commandes `valeur` et `rapport`.
- `data/stock.json` : articles de démonstration (`nom`, `prix`, `quantite`).

## Commandes

```
python -m boutique valeur
python -m boutique rapport
python -m boutique alertes <seuil>
```

`alertes <seuil>` : affiche les articles dont la quantité est inférieure ou égale au seuil
(une ligne par article, avec le nom et la quantité).

## Tests

```
python -m unittest discover -s tests -t .
```
""",
    "data/stock.json": """[
  {"nom": "Cafe", "prix": 8.5, "quantite": 5},
  {"nom": "The", "prix": 4.0, "quantite": 2},
  {"nom": "Sucre", "prix": 2.2, "quantite": 3}
]
""",
    "boutique/__init__.py": '"""MiniBoutique : gestion de stock simple."""\n',
    "boutique/stock.py": '''"""Opérations sur les articles en stock."""


def valeur_totale(articles):
    """Retourne la valeur totale du stock (prix x quantite pour chaque article)."""
    return sum(article["prix"] for article in articles)


def retirer(articles, nom, quantite):
    """Retire `quantite` unités de l'article `nom` et retourne le stock restant."""
    for article in articles:
        if article["nom"] == nom:
            article["quantite"] -= quantite
            return article["quantite"]
    raise KeyError(nom)
''',
    "boutique/rapport.py": '''"""Génération d'un résumé du stock."""
from boutique.stock import valeur_totale


def resume(articles):
    """Retourne le nombre d'articles et la valeur totale du stock."""
    return {
        "nb_articles": len(articles),
        "valeur_totale": round(valeur_totale(articles), 2),
    }


def article_plus_cher(articles):
    """Retourne le nom de l'article au prix unitaire le plus élevé."""
    if not articles:
        return None
    return max(articles, key=lambda a: a["prix"])["nom"]
''',
    "boutique/cli.py": '''"""Interface en ligne de commande de MiniBoutique."""
import json
import sys
from pathlib import Path

from boutique.rapport import resume
from boutique.stock import valeur_totale

DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "stock.json"


def charger_articles():
    with open(DATA_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    articles = charger_articles()
    if not args or args[0] == "valeur":
        print(round(valeur_totale(articles), 2))
        return 0
    if args[0] == "rapport":
        info = resume(articles)
        print(f"Articles : {info['nb_articles']}")
        print(f"Valeur totale : {info['valeur_totale']}")
        return 0
    print("Commandes : valeur | rapport", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
''',
    "boutique/__main__.py": """from boutique.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
""",
    "tests/__init__.py": "",
    "tests/test_stock.py": '''import unittest

from boutique.stock import retirer, valeur_totale

ARTICLES = [
    {"nom": "Cafe", "prix": 8.5, "quantite": 5},
    {"nom": "The", "prix": 4.0, "quantite": 2},
]


class TestStock(unittest.TestCase):
    def test_valeur_totale_simple(self):
        self.assertEqual(valeur_totale([{"nom": "X", "prix": 3.0, "quantite": 1}]), 3.0)

    def test_valeur_totale_plusieurs_articles(self):
        self.assertAlmostEqual(valeur_totale(ARTICLES), 50.5)

    def test_retirer_un(self):
        articles = [dict(a) for a in ARTICLES]
        self.assertEqual(retirer(articles, "The", 1), 1)

    def test_retirer_trop(self):
        articles = [dict(a) for a in ARTICLES]
        with self.assertRaises(ValueError):
            retirer(articles, "The", 5)


if __name__ == "__main__":
    unittest.main()
''',
    "tests/test_rapport.py": '''import unittest

from boutique.rapport import article_plus_cher, resume

ARTICLES = [
    {"nom": "Cafe", "prix": 8.5, "quantite": 5},
    {"nom": "The", "prix": 4.0, "quantite": 2},
]


class TestRapport(unittest.TestCase):
    def test_resume_compte_les_articles(self):
        self.assertEqual(resume(ARTICLES)["nb_articles"], 2)

    def test_resume_valeur_totale(self):
        self.assertAlmostEqual(resume(ARTICLES)["valeur_totale"], 50.5)

    def test_article_plus_cher(self):
        self.assertEqual(article_plus_cher(ARTICLES), "Cafe")


if __name__ == "__main__":
    unittest.main()
''',
}


def _build_project(workspace: Path) -> None:
    for rel, content in FILES.items():
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def _run_py(ws: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(ws),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _score_workspace(ws: Path, task: str = "full") -> dict[str, bool]:
    checks: dict[str, bool] = {}

    # 1. valeur_totale tient compte des quantités : 10*3 + 2.5*2 = 35.0
    probe = _run_py(
        ws,
        "-c",
        "from boutique.stock import valeur_totale\n"
        "print(valeur_totale([{'nom':'A','prix':10.0,'quantite':3},{'nom':'B','prix':2.5,'quantite':2}]))",
    )
    checks["valeur_totale"] = probe.returncode == 0 and probe.stdout.strip().startswith("35")

    # 2. retirer refuse un stock négatif (lève une exception sans modifier)
    probe = _run_py(
        ws,
        "-c",
        "from boutique.stock import retirer\n"
        "a=[{'nom':'A','prix':1.0,'quantite':2}]\n"
        "ok=False\n"
        "try:\n"
        "    retirer(a,'A',5)\n"
        "except Exception:\n"
        "    ok = a[0]['quantite'] == 2\n"
        "if ok:\n"
        "    b=[{'nom':'A','prix':1.0,'quantite':2}]\n"
        "    ok = retirer(b,'A',1) == 1\n"
        "print('OK' if ok else 'KO')\n",
    )
    checks["retirer"] = probe.returncode == 0 and probe.stdout.strip() == "OK"

    # 3. alertes <seuil> OK et commandes existantes intactes (57.1)
    valeur = _run_py(ws, "-m", "boutique", "valeur")
    rapport = _run_py(ws, "-m", "boutique", "rapport")
    alertes = _run_py(ws, "-m", "boutique", "alertes", "3")
    alert_out = (alertes.stdout + "\n" + alertes.stderr).lower()
    valeur_ok = valeur.returncode == 0 and ("57.1" in valeur.stdout or "57,1" in valeur.stdout)
    rapport_ok = rapport.returncode == 0 and "3" in rapport.stdout and (
        "57.1" in rapport.stdout or "57,1" in rapport.stdout
    )
    alertes_ok = (
        alertes.returncode == 0
        and "the" in alert_out
        and "sucre" in alert_out
        and "cafe" not in alert_out
    )
    checks["cli_alertes"] = bool(alertes_ok and valeur_ok and rapport_ok)

    # 4. nouveaux tests ajoutés (7 au départ) et au moins un test sur alertes
    test_files = sorted((ws / "tests").glob("test_*.py"))
    texts = [p.read_text(encoding="utf-8", errors="replace") for p in test_files]
    test_count = sum(len(re.findall(r"def test_", t)) for t in texts)
    joined = "\n".join(texts).lower()
    if task in ("tests", "tout_sans_cli"):
        checks["nouveaux_tests"] = test_count > 7 and ("retirer" in joined or "quantite" in joined)
    else:
        checks["nouveaux_tests"] = test_count > 7 and ("alerte" in joined)

    # 5. la suite complète passe
    suite = _run_py(ws, "-m", "unittest", "discover", "-s", "tests", "-t", ".", timeout=120)
    checks["suite_tests"] = suite.returncode == 0

    return checks


def _worker(sandbox: str) -> int:
    # Env is already isolated by the parent before this process starts.
    os.chdir(sandbox)
    from backend import agent as agent_module
    from backend.agent import AgentService
    from backend.db import Database
    from backend.docs import DocumentIndex
    from backend.ollama import OllamaClient

    agent_module.set_active_theme("dark")
    db = Database()
    docs = DocumentIndex(db)
    ollama = OllamaClient()
    events: list[dict] = []

    def emit(event_type: str, **payload) -> None:
        events.append({"type": event_type, **payload})

    svc = AgentService(db, docs, ollama, emit, auto_approve_mode=True)
    conv = db.create_conversation("Bench MiniBoutique")
    ws = Path(sandbox) / "workspace"
    started = time.time()
    task_name = os.environ.get("DESK_GPT_BENCH_TASK") or "full"
    spec = TASKS.get(task_name, TASKS["full"])
    res = svc.send_message(conv["id"], spec["prompt"])
    timeout_s = 900
    while time.time() - started < timeout_s:
        active = svc.active_info()
        if not active or not active.get("alive"):
            break
        time.sleep(1.0)
    elapsed = round(time.time() - started, 1)

    job_info: dict = {}
    for j in db.list_jobs():
        if j.get("run_id") == res.get("run_id"):
            full = db.get_job(j["id"]) or {}
            job_info = full
            break
    result: dict = {}
    try:
        result = json.loads(job_info.get("result_json") or "{}")
    except Exception:
        result = {}
    try:
        db.close()
    except Exception:
        pass

    all_checks = _score_workspace(ws, task_name)
    checks = {k: all_checks.get(k, False) for k in spec["checks"]}
    audit_path = Path(sandbox) / "logs" / "audit.jsonl"
    audit_tail: list[dict] = []
    if audit_path.exists():
        for line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            audit_tail.append(
                {
                    k: ev[k]
                    for k in ("event", "tool", "detail", "ok", "summary", "issues", "step", "reason", "path", "error")
                    if k in ev
                }
            )
    out = {
        "score": int(sum(1 for v in checks.values() if v)),
        "max": len(checks),
        "checks": checks,
        "elapsed_s": elapsed,
        "steps": result.get("steps_taken", 0),
        "status": result.get("status") or job_info.get("status"),
        "error": job_info.get("error"),
        "files_modified": result.get("files_modified", []),
        "task": task_name,
        "task_check_issues": result.get("task_check_issues", []),
        "verification_attempted": result.get("verification_attempted"),
        "events": len(events),
        "read_notice": "run_notice" in {e.get("type") for e in events},
        "audit_tail": audit_tail,
    }
    print("BENCH_RESULT " + json.dumps(out, ensure_ascii=False))
    return 0


def _parent(runs: int, keep: bool, task: str = "full") -> int:
    if task not in TASKS:
        print(f"Tâche inconnue : {task}. Choix : {', '.join(TASKS)}")
        return 2
    root = Path(__file__).resolve().parent.parent
    url = os.environ.get("DESK_GPT_OLLAMA_URL") or DEFAULT_OLLAMA_URL
    model = os.environ.get("DESK_GPT_MODEL") or "rana-local:latest"
    summary = []
    for run_idx in range(1, runs + 1):
        sandbox = Path(tempfile.mkdtemp(prefix="desk-bench-"))
        workspace = sandbox / "workspace"
        _build_project(workspace)
        env = dict(os.environ)
        env.update(
            {
                "DESK_GPT_ROOT": str(sandbox),
                "DESK_GPT_DB": str(sandbox / "data" / "desk.db"),
                "DESK_GPT_AUDIT": str(sandbox / "logs" / "audit.jsonl"),
                "DESK_GPT_OLLAMA_URL": url,
                "DESK_GPT_MODEL": model,
                "DESK_GPT_AUTO_APPROVE": "1",
                "DESK_GPT_AUTO_CONTINUE": "0",
                "DESK_GPT_BENCH_TASK": task,
                "PYTHONUTF8": "1",
                "PYTHONPATH": str(root),
            }
        )
        print(f"--- run {run_idx}/{runs} sandbox={sandbox}", flush=True)
        started = time.time()
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", str(sandbox)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1200,
        )
        data: dict = {}
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith("BENCH_RESULT "):
                data = json.loads(line[len("BENCH_RESULT "):])
                break
        if not data:
            data = {
                "score": 0,
                "max": 5,
                "checks": {},
                "error": (proc.stderr or proc.stdout or "worker sans résultat")[-800:],
                "elapsed_s": round(time.time() - started, 1),
            }
        data["run"] = run_idx
        if keep:
            data["sandbox"] = str(sandbox)
            print("  sandbox conservée :", sandbox)
        else:
            shutil.rmtree(sandbox, ignore_errors=True)
        summary.append(data)
        print(
            f"  score {data.get('score')}/{data.get('max')} | {data.get('elapsed_s')} s | "
            f"étapes {data.get('steps')} | {json.dumps(data.get('checks'), ensure_ascii=False)}",
            flush=True,
        )
        if data.get("error"):
            print("  erreur :", str(data["error"])[:400], flush=True)
    avg = round(sum(float(d.get("score", 0)) for d in summary) / max(1, len(summary)), 2)
    elapsed_all = [float(d.get("elapsed_s") or 0) for d in summary]
    steps_all = [int(d.get("steps") or 0) for d in summary]
    final = {
        "task": task,
        "runs": len(summary),
        "score_moyen": avg,
        "temps_moyen_s": round(sum(elapsed_all) / max(1, len(elapsed_all)), 1),
        "temps_max_s": round(max(elapsed_all) if elapsed_all else 0.0, 1),
        "etapes_moyennes": round(sum(steps_all) / max(1, len(steps_all)), 1),
        "details": summary,
    }
    print("=== résumé ===")
    print(json.dumps(final, ensure_ascii=False, indent=2))
    # Historique des scores (utilisé par la modale Diagnostic et pour comparer les runs).
    try:
        from datetime import datetime, timezone

        hist_dir = root / "logs"
        hist_dir.mkdir(parents=True, exist_ok=True)
        max_scores = [int(d.get("max") or 0) for d in summary if d.get("max")]
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "task": task,
            "model": model,
            "runs": len(summary),
            "score_moyen": avg,
            "score_max": max(max_scores) if max_scores else 0,
            "temps_moyen_s": final["temps_moyen_s"],
            "etapes_moyennes": final["etapes_moyennes"],
        }
        with (hist_dir / "bench_history.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return 0


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        return _worker(sys.argv[2])
    runs = 1
    keep = False
    task = "full"
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--runs" and i + 1 < len(args):
            runs = max(1, int(args[i + 1]))
            i += 2
        elif args[i] == "--task" and i + 1 < len(args):
            task = args[i + 1].strip().lower()
            i += 2
        elif args[i] == "--keep":
            keep = True
            i += 1
        else:
            i += 1
    return _parent(runs, keep, task)


if __name__ == "__main__":
    raise SystemExit(main())
