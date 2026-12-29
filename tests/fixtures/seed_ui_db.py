"""Crée une discussion de test dans une base SQLite isolée (test UI vague 4).

Usage : python tests/fixtures/seed_ui_db.py <chemin_desk.db>
Sortie : une ligne JSON {conversation_id, user_id, assistant_id}.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from backend.db import Database  # noqa: E402

USER_TEXT = "Peux-tu vérifier le dossier workspace s'il te plaît ?"
ASSISTANT_TEXT = "J'ai vérifié le dossier workspace : tout est en ordre. Résumé : 2 éléments."


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"error": "chemin de base manquant"}))
        return 1
    db = Database(sys.argv[1])
    conv = db.create_conversation("Test interface")
    user = db.add_message(conv["id"], "user", USER_TEXT, {})
    plan = {"steps": ["Lister le dossier", "Vérifier les fichiers", "Résumer"], "done": 1}
    meta = {
        "events": [
            {
                "type": "tool",
                "id": "seed-t1",
                "name": "list_files",
                "label": "Lister les fichiers",
                "detail": "workspace",
                "ok": True,
                "denied": False,
                "summary": "2 élément(s)",
                "output_preview": "test_folder\nd Ultitool",
            }
        ],
        "plan": plan,
        "session_summary": {
            "objective": "Vérifier le dossier workspace",
            "status": "terminé",
            "files_modified": [],
            "tests_passed": 0,
            "tests_failed": 0,
            "steps_taken": 1,
            "definition_of_done": [],
        },
        "sources": [],
    }
    assistant = db.add_message(conv["id"], "assistant", ASSISTANT_TEXT, meta)
    db.save_plan(conv["id"], plan)
    db.close()
    print(json.dumps({
        "conversation_id": conv["id"],
        "user_id": user["id"],
        "assistant_id": assistant["id"],
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
