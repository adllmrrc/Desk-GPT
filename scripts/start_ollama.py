"""Démarre `ollama serve` avec une console cachée (Windows : CREATE_NO_WINDOW).

Appelé par main.js quand Ollama ne répond pas sur le port local de Desk GPT.
Node ne permet pas de passer CREATE_NO_WINDOW : sans ce drapeau, Ollama lance
ses sondes de découverte GPU sans console cachée et Windows Terminal ouvre
plusieurs fenêtres à chaque chargement de modèle (ollama/ollama#18954).
Avec CREATE_NO_WINDOW, ollama.exe garde une console invisible ; ses processus
enfants en héritent et aucune fenêtre n'apparaît.
"""
from __future__ import annotations

import os
import subprocess
import sys

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def main() -> int:
    exe = sys.argv[1] if len(sys.argv) > 1 else "ollama"
    try:
        subprocess.Popen(
            [exe, "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=os.environ.copy(),
            creationflags=CREATE_NO_WINDOW,
            close_fds=True,
        )
    except OSError as exc:
        print(f"start_ollama: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
