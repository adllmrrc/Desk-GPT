"""Contrôle de non-régression avant mise à jour.

1) Lance la suite de tests backend (hors banc Ollama).
2) Vérifie que le projet MiniBoutique initial ne valide aucun critère du banc
   (détecte un scoring cassé ou une fuite de solution).
Sortie : code 0 si tout passe, 1 sinon.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    print("== Tests backend ==")
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "tests/backend",
        "-q",
        "--ignore=tests/backend/test_agent_benchmark.py",
    ]
    tests = subprocess.run(cmd, cwd=str(ROOT))
    if tests.returncode != 0:
        print("ECHEC : la suite de tests backend ne passe pas.")
        return 1

    print("== Banc : projet initial ==")
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import bench_miniboutique as bench
    except Exception as exc:
        print(f"ECHEC : import du banc impossible : {exc}")
        return 1
    with tempfile.TemporaryDirectory(prefix="desk-regression-") as tmp:
        ws = Path(tmp) / "workspace"
        bench._build_project(ws)
        checks = bench._score_workspace(ws, "full")
        score = sum(1 for v in checks.values() if v)
        print("score initial :", score, "/", len(checks), checks)
        if score != 0:
            print("ECHEC : le projet initial valide déjà des critères (scoring suspect).")
            return 1
    print("OK : non-régression validée.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
