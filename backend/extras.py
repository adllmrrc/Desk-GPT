"""Utilitaires purs ajoutés pour les améliorations (sans état, testables)."""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape


# --------------------------------------------------------------------------- JSON d'outils
def repair_json(raw: Any) -> Any | None:
    """Répare un JSON d'appel d'outil tronqué ou mal formé ; None si impossible."""
    if not isinstance(raw, str):
        return raw if isinstance(raw, (dict, list)) else None
    text = raw.strip()
    if not text:
        return {}
    # Retire les blocs markdown ```json ... ```
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    start = min((text.find(c) for c in "{[" if text.find(c) >= 0), default=-1)
    if start < 0:
        return None
    text = text[start:]
    # 1) Tronque au dernier caractère de fermeture cohérent (en ignorant les chaînes).
    stack: list[str] = []
    in_str = False
    esc = False
    out: list[str] = []
    last_top_close = -1
    for ch in text:
        out.append(ch)
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack and ch == stack[-1]:
                stack.pop()
                if not stack:
                    last_top_close = len(out)
    if last_top_close > 0:
        candidate = "".join(out[:last_top_close])
        try:
            return json.loads(candidate)
        except Exception:
            text = candidate
    # 2) Ferme la chaîne et les structures ouvertes, retire les virgules finales.
    body = "".join(out)
    if in_str:
        if esc:
            body = body[:-1]
        body += '"'
    else:
        body = re.sub(r"[,:\s]+$", "", body)
    closers = "".join(reversed(stack))
    for attempt in (body + closers, re.sub(r",(\s*[}\]])", r"\1", body) + closers):
        try:
            return json.loads(attempt)
        except Exception:
            continue
    return None


def repair_json_str(raw: str) -> str:
    """Retourne une chaîne JSON valide (best effort) pour les arguments d'outil."""
    parsed = repair_json(raw)
    if parsed is None:
        return raw
    try:
        return json.dumps(parsed, ensure_ascii=False)
    except Exception:
        return raw


# --------------------------------------------------------------------------- sorties commande
_ANSI_RE = re.compile(r"\x1B(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_SPINNER_RE = re.compile(r"^[\s\-\\|/⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]+$")


def clean_command_output(text: str | None) -> str:
    """Retire couleurs ANSI, réécritures \\r, progress bars et bruit répétitif."""
    if not text:
        return ""
    text = _ANSI_RE.sub("", str(text)).replace("\r\n", "\n")
    lines: list[str] = []
    for raw_line in text.split("\n"):
        # Les barres de progression utilisent \r : on garde le dernier état.
        if "\r" in raw_line:
            raw_line = raw_line.split("\r")[-1]
        line = raw_line.rstrip()
        low = line.strip().lower()
        if "downloading" in low and "%" in low and ("/" in low):
            continue
        if _SPINNER_RE.match(line.strip()) and line.strip():
            continue
        if line.count("█") + line.count("▓") + line.count("#") > 20 and len(line) > 25:
            continue
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# --------------------------------------------------------------------------- secrets
_SECRET_PATTERNS = [
    re.compile(r"\b(sk-[A-Za-z0-9_-]{12,})\b"),
    re.compile(r"\b(ghp_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
    re.compile(r"\b(AIza[0-9A-Za-z_-]{20,})\b"),
    re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{10,})\b"),
    re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._-]{16,})"),
    re.compile(
        r"(?i)\b((?:api[_-]?key|secret|password|passwd|pwd|token|access[_-]?token|private[_-]?key)\s*[:=]\s*['\"]?)([^\s'\";,]{6,})"
    ),
]


def redact_secrets(text: str | None) -> str:
    """Masque les secrets courants dans un texte."""
    if not text:
        return ""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(lambda m: m.group(1) + "***", out)
        else:
            out = pat.sub("***", out)
    return out


def looks_secret_name(name: str) -> bool:
    low = (name or "").lower()
    if low == ".env" or low.startswith(".env.") or low.endswith("/.env"):
        return True
    return any(k in low for k in ("key", "token", "secret", "password", "passwd", "pwd", "credential"))


# --------------------------------------------------------------------------- tests
_FAIL_LINE_RE = re.compile(r"^(FAIL:|ERROR:|FAILED |={3,}.*(?:FAILURES|ERRORS)|Traceback \(most recent call last\)|AssertionError)", re.IGNORECASE)


def extract_test_failures(output: str | None, limit: int = 1800) -> str:
    """Ne garde que les extraits utiles des tests en échec (pas toute la sortie)."""
    text = clean_command_output(output or "")
    if not text:
        return ""
    lines = text.split("\n")
    keep: set[int] = set()
    for idx, line in enumerate(lines):
        if _FAIL_LINE_RE.search(line.strip()):
            for j in range(max(0, idx - 1), min(len(lines), idx + 14)):
                keep.add(j)
        elif "E       " in line or line.strip().startswith("E "):
            for j in range(max(0, idx - 2), min(len(lines), idx + 3)):
                keep.add(j)
    if not keep:
        tail = text[-limit:]
        return tail
    out: list[str] = []
    last = -2
    for idx in sorted(keep):
        if idx != last + 1:
            out.append("…")
        out.append(lines[idx])
        last = idx
    excerpt = "\n".join(out)
    return excerpt[:limit] + ("\n… (extrait tronqué)" if len(excerpt) > limit else "")


# --------------------------------------------------------------------------- diff unifié
_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def apply_unified_diff(original: str, patch: str) -> tuple[str | None, dict[str, Any]]:
    """Applique un patch unifié à un texte. Retourne (nouveau_texte | None, infos)."""
    orig_lines = original.replace("\r\n", "\n").split("\n")
    patch_lines = (patch or "").replace("\r\n", "\n").split("\n")
    hunks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw in patch_lines:
        line = raw
        m = _HUNK_RE.match(line)
        if m:
            current = {
                "old_start": int(m.group(1)),
                "old_len": int(m.group(2) or 1),
                "new_start": int(m.group(3)),
                "new_len": int(m.group(4) or 1),
                "lines": [],
            }
            hunks.append(current)
            continue
        if current is None:
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("+"):
            current["lines"].append(("+", line[1:]))
        elif line.startswith("-"):
            current["lines"].append(("-", line[1:]))
        elif line.startswith(" "):
            current["lines"].append((" ", line[1:]))
        elif line == "":
            # ligne vide de contexte (fin de patch) : ignorée
            continue
    if not hunks:
        # Patch sans en-tête @@ : suite de -/+ = remplacement complet.
        minus = [l[1:] for l in patch_lines if l.startswith("-") and not l.startswith("---")]
        plus = [l[1:] for l in patch_lines if l.startswith("+") and not l.startswith("+++")]
        if minus or plus:
            hunks = [{
                "old_start": 1, "old_len": len(orig_lines), "new_start": 1, "new_len": len(plus),
                "lines": [("-", l) for l in minus] + [("+", l) for l in plus],
            }]
        else:
            return None, {"error": "Aucun hunk trouvé dans le patch (format @@ -a,b +c,d @@ attendu)."}

    result = list(orig_lines)
    delta = 0
    added = 0
    removed = 0
    for hunk in hunks:
        idx = max(0, hunk["old_start"] - 1 + delta)
        # Ajuste si le contexte ne correspond pas exactement à la position attendue.
        old_part = [txt for op, txt in hunk["lines"] if op in (" ", "-")]
        new_part = [txt for op, txt in hunk["lines"] if op in (" ", "+")]
        anchor = next((txt for op, txt in hunk["lines"] if op == " "), None)
        if idx > len(result) or (result[idx:idx + len(old_part)] != old_part):
            found = -1
            if anchor is not None:
                for j in range(0, max(0, len(result) - len(old_part) + 1)):
                    if result[j:j + len(old_part)] == old_part:
                        found = j
                        break
            if found >= 0:
                idx = found
            elif not old_part and 0 <= idx <= len(result):
                pass
            else:
                return None, {
                    "error": f"Hunk à la ligne {hunk['old_start']} : le contenu attendu ne correspond pas au fichier.",
                }
        result[idx:idx + len(old_part)] = new_part
        delta += len(new_part) - len(old_part)
        added += sum(1 for op, _ in hunk["lines"] if op == "+")
        removed += sum(1 for op, _ in hunk["lines"] if op == "-")
    return "\n".join(result), {"added": added, "removed": removed, "hunks": len(hunks)}


# --------------------------------------------------------------------------- livrables
def _xml(text: Any) -> str:
    return xml_escape(str(text or ""))


def make_pdf_bytes(title: str, content: str) -> bytes:
    """PDF simple et lisible (reportlab si présent, sinon PDF minimal)."""
    lines = [ln for ln in (content or "").replace("\r\n", "\n").split("\n")]
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer

        buf = io.BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm, bottomMargin=18 * mm, title=title or "Document")
        styles = getSampleStyleSheet()
        body = ParagraphStyle("BodyFR", parent=styles["BodyText"], fontSize=10.5, leading=14)
        h1 = ParagraphStyle("H1FR", parent=styles["Heading1"], fontSize=18, leading=22)
        story = []
        if title:
            story.append(Paragraph(_xml(title), h1))
            story.append(Spacer(1, 8))
        for raw in lines:
            if not raw.strip():
                story.append(Spacer(1, 6))
                continue
            safe = _xml(raw).replace("\t", "    ")
            story.append(Paragraph(safe, body))
        doc.build(story)
        return buf.getvalue()
    except Exception:
        pass
    # Fallback : PDF minimal valide (texte ASCII uniquement).
    def esc(t: str) -> str:
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    ascii_lines = [(title or "").encode("ascii", "replace").decode()] + [ln.encode("ascii", "replace").decode() for ln in lines]
    ascii_lines = ascii_lines[:48]
    stream = "BT /F1 11 Tf 50 800 Td 15 TL\n" + "\n".join(f"({esc(ln)}) Tj T*" for ln in ascii_lines) + "\nET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream.encode('latin-1', 'replace'))} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1", "replace"))
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_docx_bytes(title: str, content: str) -> bytes:
    """DOCX minimal valide (OOXML) sans dépendance externe."""
    paragraphs: list[str] = []
    if title:
        paragraphs.append(str(title))
    paragraphs.extend((content or "").replace("\r\n", "\n").split("\n"))
    para_xml = []
    for p in paragraphs:
        para_xml.append(
            "<w:p><w:r><w:t xml:space=\"preserve\">" + _xml(p) + "</w:t></w:r></w:p>"
        )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>" + "".join(para_xml) + "<w:sectPr/></w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)
    return buf.getvalue()


def _col_letter(n: int) -> str:
    s = ""
    n += 1
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def make_xlsx_bytes(rows: list[list[Any]], sheet_name: str = "Feuille1") -> bytes:
    """XLSX minimal valide (OOXML) sans dépendance externe."""
    safe_name = re.sub(r"[\\/*?:\[\]]", "_", (sheet_name or "Feuille1"))[:31] or "Feuille1"
    row_xml: list[str] = []
    for r_idx, row in enumerate(rows or [], start=1):
        cells = []
        for c_idx, val in enumerate(row or []):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{1 if val else 0}</v></c>')
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_xml(val)}</t></is></c>')
        row_xml.append(f'<row r="{r_idx}">' + "".join(cells) + "</row>")
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(row_xml) + "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{_xml(safe_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def make_csv_text(rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for row in rows or []:
        writer.writerow(["" if v is None else v for v in (row or [])])
    return buf.getvalue()


# --------------------------------------------------------------------------- profil / mémoire
_FACT_PATTERNS = [
    re.compile(r"\b(je m'appelle\s+[A-ZÀ-Ýa-zà-ÿ][\w'’-]*(?:\s+[A-ZÀ-Ýa-zà-ÿ][\w'’-]*)?)", re.IGNORECASE),
    re.compile(r"\b(mon nom est\s+[A-ZÀ-Ýa-zà-ÿ][\w'’-]*)", re.IGNORECASE),
    re.compile(r"\b(j'habite\s+(?:à|au|en)\s+[^.,!?\n]{2,40})", re.IGNORECASE),
    re.compile(r"\b(je vis\s+(?:à|au|en)\s+[^.,!?\n]{2,40})", re.IGNORECASE),
    re.compile(r"\b(je (?:préfère|prefere|veux que tu (?:utilises|répondes en))\s+[^.!?\n]{3,80})", re.IGNORECASE),
    re.compile(r"\b(je travaille\s+(?:sur|dans|chez|comme)\s+[^.!?\n]{3,60})", re.IGNORECASE),
    re.compile(r"\b(mon projet s'appelle\s+[^.,!?\n]{2,50})", re.IGNORECASE),
    re.compile(r"\b(j'utilise\s+[^.!?\n]{2,60})", re.IGNORECASE),
    re.compile(r"\b(retiens que\s+[^.!?\n]{4,120})", re.IGNORECASE),
    re.compile(r"\b(souviens-toi que\s+[^.!?\n]{4,120})", re.IGNORECASE),
]


def extract_profile_facts(text: str | None) -> list[str]:
    """Extrait des faits durables simples d'un message utilisateur (à valider ensuite)."""
    src = " ".join(str(text or "").split())
    if not src or len(src) > 4000:
        return []
    found: list[str] = []
    for pat in _FACT_PATTERNS:
        for m in pat.finditer(src):
            fact = m.group(1).strip(" .,!?;:")
            if len(fact) < 6 or len(fact) > 160:
                continue
            if any(k in fact.lower() for k in ("password", "mot de passe", "token", "api_key", "secret")):
                continue
            norm = fact[:1].upper() + fact[1:]
            if norm.lower() not in [f.lower() for f in found]:
                found.append(norm)
    return found[:4]


def _norm_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[0-9A-Za-zÀ-ÿ_']{2,}", (text or "").lower())}


_PROFILE_KEY_RE = re.compile(
    r"^(je m'appelle|mon nom est|j'habite|je vis|je préfère|je prefere|je travaille|mon projet s'appelle|j'utilise)\b\s*(.*)$",
    re.IGNORECASE,
)


def _profile_key_value(text: str) -> tuple[str, str] | None:
    m = _PROFILE_KEY_RE.match(" ".join((text or "").split()))
    if not m:
        return None
    key = m.group(1).lower().replace("prefere", "préfère")
    if key.startswith("je vis"):
        key = "j'habite"
    value = m.group(2).strip().lower()
    return key, value


def memory_conflict(text: str, existing: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Retourne le premier souvenir qui contredit `text`, sinon None."""
    new_norm = " ".join((text or "").split())
    new_kv = _profile_key_value(new_norm)
    new_tokens = _norm_tokens(new_norm)
    for mem in existing or []:
        old = str(mem.get("text") or "")
        old_norm = " ".join(old.split())
        if not old_norm or old_norm.lower() == new_norm.lower():
            continue
        old_kv = _profile_key_value(old_norm)
        if new_kv and old_kv and new_kv[0] == old_kv[0] and new_kv[1] and old_kv[1] and new_kv[1] != old_kv[1]:
            return {"id": mem.get("id"), "text": old, "reason": "même sujet, valeur différente"}
        old_tokens = _norm_tokens(old_norm)
        if len(new_tokens) >= 4 and len(old_tokens) >= 4:
            inter = len(new_tokens & old_tokens)
            union = len(new_tokens | old_tokens)
            if union and inter / union >= 0.8 and old_norm.lower() not in new_norm.lower() and new_norm.lower() not in old_norm.lower():
                return {"id": mem.get("id"), "text": old, "reason": "souvenir très proche mais différent"}
    return None
