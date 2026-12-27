"""Create / refresh the sample documents and the baseline Git repository of Desk GPT."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WS = ROOT / "workspace"

STARTER_FILES: dict[str, str] = {
    "README.md": """# Desk GPT workspace

This folder is Desk GPT's work area.
The assistant can read, create and edit files here — with your confirmation in
manual mode, or automatically in Auto mode.

- `docs/`: sample documents (notes, code, PDF report) for document search.
- `notes/`: free space for your own notes.

This folder is a local Git repository. Desk GPT can view diffs, create commits
and revert a commit, but never pushes.
""",
    "docs/notes.md": """# Meeting notes — December 12, 2026

## Decisions

- The domain name stays atelier-lumen.example.
- The online store will ship in two steps: catalog, then payment.
- The visual identity uses terracotta and midnight blue.

## Actions

- Nadia prepares the detailed schedule before December 20.
- Inès drafts the home page mockups.
- Plan an accessibility test before the March 15, 2027 delivery.
""",
    "docs/guide-projet.md": """# Atelier Lumen project — guide

## Overview

Atelier Lumen is a handmade ceramics workshop based in Tunis.
The project covers a showcase website redesign and a simple online store.

## Team and schedule

- Project lead: Nadia Ben Salah
- Developer: Inès Martin
- Planned delivery: March 15, 2027
- First follow-up meeting: January 10, 2027

## Budget

- Approved budget: 4,500 EUR
- Contingency reserve: 500 EUR

The website uses fast static pages and an order form backed by a local database.
Product photos are optimized to stay light on mobile.
""",
    "docs/exemple.py": """\"\"\"Sample Python script inside the workspace.\"\"\"


def moyenne(notes: list[float]) -> float:
    if not notes:
        return 0.0
    return sum(notes) / len(notes)


if __name__ == "__main__":
    valeurs = [12, 15, 9, 18]
    print("Moyenne :", moyenne(valeurs))
""",
}


def make_pdf(path: Path) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    path.parent.mkdir(parents=True, exist_ok=True)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("TitleFr", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=20, leading=25)
    h2 = ParagraphStyle("H2Fr", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=13, leading=17)
    body = ParagraphStyle("BodyFr", parent=styles["BodyText"], fontName="Helvetica", fontSize=11, leading=16)

    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=2.2 * cm, rightMargin=2.2 * cm, topMargin=2.2 * cm, bottomMargin=2.2 * cm, title="Rapport ventes 2025 - Atelier Lumen", author="Atelier Lumen")
    story = [
        Paragraph("Rapport ventes 2025 — Atelier Lumen", title),
        Spacer(1, 0.5 * cm),
        Paragraph("Synthèse annuelle", h2),
        Spacer(1, 0.2 * cm),
        Paragraph("Le chiffre d'affaires annuel 2025 de l'Atelier Lumen s'élève à 3 200 EUR, en progression par rapport à 2024.", body),
        Spacer(1, 0.25 * cm),
        Paragraph("Nombre de clients actifs : 42. Panier moyen : 76 EUR.", body),
        Spacer(1, 0.25 * cm),
        Paragraph("Objectif de chiffre d'affaires 2026 : 5 000 EUR.", body),
        Spacer(1, 0.5 * cm),
        Paragraph("Perspectives", h2),
        Spacer(1, 0.2 * cm),
        Paragraph("La boutique en ligne doit ouvrir au premier trimestre 2027. Les ventes d'atelier restent le cœur de l'activité.", body),
    ]
    doc.build(story)


def run_git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(WS),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def main() -> None:
    WS.mkdir(parents=True, exist_ok=True)
    (WS / "docs").mkdir(exist_ok=True)
    (WS / "notes").mkdir(exist_ok=True)
    for rel, content in STARTER_FILES.items():
        target = WS / rel
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
    notes_dir = WS / "notes"
    if not any(notes_dir.iterdir()):
        (notes_dir / ".gitkeep").write_text("", encoding="utf-8")
    pdf = WS / "docs" / "rapport-ventes.pdf"
    if not pdf.exists():
        make_pdf(pdf)
    if not (WS / ".git").exists():
        run_git(["init", "-b", "main"])
        run_git(["config", "user.name", "Desk GPT"])
        run_git(["config", "user.email", "desk-gpt@local"])
        run_git(["config", "core.autocrlf", "false"])
        run_git(["config", "core.quotepath", "false"])
        run_git(["add", "-A"])
        run_git(["commit", "-m", "État initial du workspace Desk GPT"])
    print("workspace baseline:", run_git(["log", "-1", "--format=%h %s"]).stdout.strip())


if __name__ == "__main__":
    main()
