"""Append-only local audit log."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from . import config
from .extras import redact_secrets

_lock = threading.Lock()
MAX_AUDIT_BYTES = 2_000_000


def rotate_if_needed() -> bool:
    """Fait tourner le journal d'audit au-delà de 2 Mo (garde un fichier .1)."""
    try:
        path = config.AUDIT_LOG
        if path.exists() and path.stat().st_size > MAX_AUDIT_BYTES:
            backup = path.with_name(path.name + ".1")
            if backup.exists():
                backup.unlink()
            path.replace(backup)
            return True
    except Exception:
        pass
    return False


def log(event: str, **fields: Any) -> None:
    """Write one JSON line to logs/audit.jsonl. Never raise into the app."""
    try:
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event,
            **fields,
        }
        line = redact_secrets(json.dumps(record, ensure_ascii=False, default=str))
        with _lock:
            rotate_if_needed()
            with config.AUDIT_LOG.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass
