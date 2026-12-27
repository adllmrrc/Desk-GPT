"""Append-only local audit log."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from . import config

_lock = threading.Lock()


def log(event: str, **fields: Any) -> None:
    """Write one JSON line to logs/audit.jsonl. Never raise into the app."""
    try:
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event,
            **fields,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with _lock:
            with config.AUDIT_LOG.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass
