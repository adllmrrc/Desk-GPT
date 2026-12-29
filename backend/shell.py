"""Run PowerShell commands inside the workspace, with timeout and cancel support."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import config

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0


def _truncate(text: str, limit: int = config.MAX_TOOL_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = limit * 2 // 3
    tail = limit - head
    return text[:head] + "\n… [sortie tronquée] …\n" + text[-tail:], True


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _wrapped_command(command: str) -> str:
    return (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$ErrorActionPreference = 'Continue'; " + command
    )


def start_shell_background(command: str, cwd: Path, log_path: Path) -> dict[str, Any]:
    """Lance une commande PowerShell en arrière-plan ; sa sortie va dans log_path."""
    command = (command or "").strip()
    if not command:
        raise ValueError("Commande vide.")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    try:
        log_fh = log_path.open("ab")
        proc = subprocess.Popen(
            [
                powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-Command", _wrapped_command(command),
            ],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=flags,
        )
        log_fh.close()
    except OSError as exc:
        return {"ok": False, "error": f"Lancement en arrière-plan impossible : {exc}"}
    return {"ok": True, "pid": proc.pid}


def run_shell(
    command: str,
    cwd: Path,
    timeout: int,
    cancel_event: threading.Event,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    command = (command or "").strip()
    if not command:
        raise ValueError("Commande vide.")
    if len(command) > 4000:
        raise ValueError("Commande trop longue (4000 caractères maximum).")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    # Force UTF-8 console output for Python and PowerShell text.
    wrapped = _wrapped_command(command)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if env_extra:
        for key, value in env_extra.items():
            if value:
                env[str(key)] = str(value)
    flags = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=flags,
        )
    except OSError as exc:
        return {
            "ok": False,
            "exit_code": None,
            "stdout": "",
            "stderr": f"Impossible de lancer PowerShell : {exc}",
            "timed_out": False,
            "cancelled": False,
            "duration_s": 0.0,
        }
    timed_out = False
    cancelled = False
    deadline = started + max(5, min(int(timeout), 600))
    out_b = b""
    err_b = b""
    while True:
        if cancel_event.is_set():
            cancelled = True
            _kill_tree(proc)
            break
        if time.monotonic() > deadline:
            timed_out = True
            _kill_tree(proc)
            break
        try:
            out_b, err_b = proc.communicate(timeout=0.15)
            break
        except subprocess.TimeoutExpired:
            continue
        except Exception:
            break
    if timed_out or cancelled:
        try:
            out_b, err_b = proc.communicate(timeout=5)
        except Exception:
            pass
    stdout = (out_b or b"").decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    stderr = (err_b or b"").decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    stdout, out_trunc = _truncate(stdout)
    stderr, err_trunc = _truncate(stderr)
    duration = round(time.monotonic() - started, 2)
    exit_code = proc.returncode
    ok = (not timed_out) and (not cancelled) and exit_code == 0
    return {
        "ok": ok,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "truncated": out_trunc or err_trunc,
        "duration_s": duration,
    }
