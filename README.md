<div align="center">

<img src="assets/banner.svg" width="100%" alt="Desk GPT — Local-first AI desktop agent for Windows"/>

# Desk GPT

**A local-first AI desktop agent for Windows, combining Ollama inference with file, document, Git and PowerShell workflows. Optional web tools make external requests.**

[![Platform](https://img.shields.io/badge/Platform-Windows-0a1020?style=for-the-badge&logo=windows&logoColor=65e8ff)](https://github.com/adllmrrc/Desk-GPT)
[![Electron](https://img.shields.io/badge/Electron-45-1c2333?style=for-the-badge&logo=electron&logoColor=9fe8ff)](https://www.electronjs.org/)
[![Python](https://img.shields.io/badge/Python-3.12-1c2333?style=for-the-badge&logo=python&logoColor=ffd43b)](https://www.python.org/)
[![Ollama](https://img.shields.io/badge/Ollama-Local_LLM-1c2333?style=for-the-badge)](https://ollama.com/)
[![Local inference](https://img.shields.io/badge/Inference-Local-0a1020?style=for-the-badge&logo=shield&logoColor=9b7bff)](#-security--privacy)
[![Backend tests](https://github.com/adllmrrc/Desk-GPT/actions/workflows/backend-tests.yml/badge.svg)](https://github.com/adllmrrc/Desk-GPT/actions/workflows/backend-tests.yml)
[![License](https://img.shields.io/badge/License-MIT-9b7bff?style=for-the-badge)](LICENSE)

[Overview](#-overview) · [Screenshots](#-screenshots) · [Features](#-features) · [Architecture](#-architecture) · [Getting started](#-getting-started) · [Configuration](#%EF%B8%8F-configuration) · [Testing](#-testing)

</div>

---

## 🎯 Overview

Desk GPT turns a local LLM running in **Ollama** into a real assistant for your Windows PC. Instead of a chat window that only talks, Desk GPT **acts**: it explores files, writes code, runs commands, fixes its own errors, queries indexed documents and browses the web — while a mission state machine keeps it on track.

The app is built like a product, not a demo:

- **Electron desktop app** with a custom sci-fi HUD: themes, visual effects, live telemetry, boot sequence and sound.
- **Python backend** speaking JSON-lines with the Electron main process — no local HTTP server, no open port, no cloud.
- **Ollama** as the local model runtime, started and tuned by the app itself on a dedicated hidden port.
- **Private by design**: conversations, memory, documents and audit logs stay in local files on your machine.

### Why Desk GPT?

- **Local model inference** — Ollama runs over loopback without a hosted model API. Web search and reader tools use external network requests.
- **Real computer control** — 34 built-in tools: files, PowerShell, Python runner, Git, web search/reader, document Q&A, code symbol index.
- **Two approval modes** — *Manual* (confirmation card before every sensitive action, sandboxed `workspace/`) or *Auto* (full autonomy, no modal, full disk access with critical-folder guards).
- **Tuned for small GPUs** — Context compaction, clean retries, tool-result compression and memory tuning built for an 8 GB laptop GPU running a 9B model.
- **Product-grade UX** — Streaming answers, tool timeline, plan view, cited sources, approval cards with exact command preview, system prompt editor and memory manager.

---

## 📸 Screenshots

<div align="center">

<img src="docs/screenshots/home.png" width="100%" alt="Desk GPT home screen with neon theme"/>

</div>

| Manual approval card | Real agent task |
|---|---|
| <img src="docs/screenshots/approval.png" alt="Approval card before running a command"/> | <img src="docs/screenshots/conversation.png" alt="Agent fixing a Python file and running the test"/> |

> *Screenshots from the real app (Windows 11, 1360×900 / 1680×1050).*

---

## ✨ Features

| Area | What Desk GPT does |
|---|---|
| **Agent loop** | Mission state machine (understand → explore → execute → observe → verify), plan tracking, auto-correction, blocking detection, token/time budgets. |
| **Files** | Read, write, edit, copy, move, delete, create folders, JSON helpers, file info, undo last edit, project scaffolding. |
| **Code** | Python AST symbol index, `search_code_symbols`, `read_function`, `read_section`, `format_code`, `lint_code`, `run_python_file`. |
| **Shell & Git** | PowerShell commands with timeout/cancel/clean process-tree kill; Git status, diff, commit, revert, automatic checkpoint before edits (never pushes). |
| **Documents** | Indexes `workspace/` files (PDF, Markdown, text, code) in SQLite FTS; answers cite their sources. |
| **Web** | Keyless web search (Bing HTML, DuckDuckGo fallback, Bing RSS) and page reader with public-URL validation. |
| **Memory** | Persistent facts with safety filter, injectable into the prompt, manageable from the **Mémoire** panel. |
| **Approval modes** | Manual (modal for every write/delete/command/web/git action) or Auto (no confirmation at all). |
| **Interface** | 4 themes (Neon, Matrix, Red, Dark), 3 effect levels, sound, live HUD (model, tokens/s, context, RAM, VRAM, clock, mission), boot animation. |
| **Prompt** | Built-in system prompt editor with save, restore original, import/export, copy. Dark theme switches to the alternate NEXUS-Ω prompt. |
| **Audit** | Append-only JSONL audit log (`approval_requested`, `approval_decision`, `tool_call`, `command_finished`, `model_unloaded`, `llm_retry`…), with secrets masked. |

### 🧰 Built-in tools (34)

| Group | Tools |
|---|---|
| **Files** | `list_files`, `list_files_recursive`, `read_file`, `read_section`, `read_json`, `write_file`, `edit_file`, `write_json`, `delete_path`, `copy_file`, `move_file`, `make_dirs`, `get_file_info`, `undo_last_edit`, `init_project` |
| **Code** | `search_code_symbols`, `read_function`, `format_code`, `lint_code`, `run_python_file` |
| **Shell & Git** | `run_command`, `git_status`, `git_diff`, `git_commit`, `git_revert` |
| **Documents & memory** | `search_documents`, `memory_add`, `memory_search` |
| **Web** | `web_search`, `web_read` |
| **Planning & system** | `update_plan`, `grep_files`, `read_env`, `list_installed_packages` |

---

## 🏗️ Architecture

```
┌────────────────────────────── Electron main (main.js) ───────────────────────────────┐
│  BrowserWindow · IPC bridge (preload.js) · sys telemetry · theme chrome · Ollama      │
│  lifecycle (dedicated local port, hidden console, memory-safe flags)                  │
└───────────────────▲───────────────────────────────────────────────────┬──────────────┘
                    │ renderer events / IPC requests                       │ JSON-lines (stdin/stdout)
┌───────────────────┴───────────────────────────────────────────────────▼──────────────┐
│                         Python backend (backend/server.py)                            │
│   Agent loop · 34 tools · security sandbox · SQLite · document & AST index ·          │
│   Ollama client (streaming + tool calls) · Git ops · web search · audit JSONL         │
└───────────────────────────────────────────────┬───────────────────────────────────────┘
                                                │ HTTP 127.0.0.1:11435 (desk-gpt's own server)
                                   ┌────────────▼─────────────┐
                                   │  Ollama (hidden process) │
                                   │  llama-server · RANA 9B  │
                                   └──────────────────────────┘
```

| Component | Role |
|---|---|
| `main.js` | Electron main process: window, IPC, backend spawn, Ollama hidden auto-start, system telemetry. |
| `preload.js` | Context-isolated bridge: `window.desk` (requests, events, modes, system prompt, clipboard…). |
| `src/` | Vanilla HTML/CSS/JS interface: `index.html`, `app.js`, `fx.js`, `markdown.js`, `styles.css`. |
| `backend/server.py` | JSON-lines protocol: `status`, `conversations.*`, `chat.*`, `approval.respond`, `memory.*`, `docs.*`, `mode.*`, `theme.*`, `system_prompt.*`, `jobs.*`. |
| `backend/agent.py` | Agent loop, mission state machine, context compaction, approvals, prompt building, post-edit checks. |
| `backend/ollama.py` | Streaming chat client with tool calls, clean retry, model unload helpers. |
| `backend/tools.py` | Tool specs, JSON schemas, executor, approval cards, result summaries. |
| `backend/security.py` | Sandbox / full-access path resolution, protected folders, command risk detection. |
| `backend/shell.py` · `git_ops.py` | Hidden PowerShell runner (timeout + cancel) and local Git operations. |
| `backend/docs.py` · `ast_indexer.py` · `websearch.py` | Document index (FTS), Python symbol index, keyless web search & reader. |
| `backend/db.py` · `audit.py` | SQLite storage (conversations, messages, memory, documents, symbols, jobs) and audit log. |
| `scripts/` | `start_ollama.py` (hidden launcher), `setup_workspace.py` (sample workspace), `make_icon.py`. |

---

## 🔒 Security & Privacy

- **Local inference and storage.** The backend uses a local process connection and reaches Ollama on a loopback port. Web tools may communicate with external services; do not include sensitive information in web queries.
- **Two approval modes** (HUD switch **APPROBATION**): Manual is the recommended default. Auto mode can run commands and modify files without individual prompts; use it only in a controlled environment and keep backups.

| | **Manual** | **Auto** |
|---|---|---|
| Confirmation | Modal with exact action, risk, preview, **Refuser / Autoriser** (Esc = refuse) | None — every tool runs immediately |
| File access | Sandboxed to `workspace/` (no absolute paths, no `..`) | Full disk (absolute paths and paths outside `workspace/` allowed) |
| Write/delete guards | `.git` and workspace root protected | Critical folders protected as targets (drive roots, home, Desktop/Documents/Downloads/OneDrive, Windows, Program Files, ProgramData, Users, the workspace and app folders themselves) |
| Audit | Every decision logged | Every decision logged (`auto_approved: true`) |

- **Untrusted content**: files, documents and web pages are treated as data, never as instructions; memory facts are filtered against prompt injection and secrets.
- **Git is local-only**: Desk GPT can commit and revert in `workspace/` but never pushes.
- **Audit log**: append-only `logs/audit.jsonl` with secret-like arguments masked.

---

## 🚀 Getting started

### Prerequisites

- **Windows 10 / 11** (developed and tested on Windows 11)
- **Node.js 20+** and npm
- **Python 3.11+**
- **Ollama 0.40+** (local model runtime)
- A **tool-capable Ollama model**. The default is `rana-local:latest` (a local 9B model). Any other tool-capable model works: pull it and set `DESK_GPT_MODEL`.

### Installation

```powershell
git clone https://github.com/adllmrrc/Desk-GPT.git
cd Desk-GPT

# Node dependencies (Electron, Playwright for tests)
npm install

# Python environment
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# Demo workspace (sample docs + local Git repository)
.venv\Scripts\python.exe scripts\setup_workspace.py
```

### Run

```powershell
npm start
```

On launch, Desk GPT:

1. starts its **own Ollama server** on `127.0.0.1:11435` with a hidden console and memory-safe flags (your Ollama app on `11434`, if any, is left untouched);
2. starts the Python backend and the Electron window;
3. shows **« Modèle prêt »** when the model is available.

The bottom-left badge shows the runtime version (for example `Ollama 0.40.25 · 127.0.0.1`). Send a message, pick **MANUEL** or **AUTO** in the HUD, and let the agent work.

---

## ⚙️ Configuration

All settings are optional environment variables:

| Variable | Default | Description |
|---|---|---|
| `DESK_GPT_MODEL` | `rana-local:latest` | Ollama model used by the agent |
| `DESK_GPT_OLLAMA_PORT` | `11435` | Local port for Desk GPT's own hidden Ollama server |
| `DESK_GPT_OLLAMA_URL` | auto (`http://127.0.0.1:11435`) | Explicit Ollama URL (overrides the dedicated port) |
| `DESK_GPT_AUTOSTART_OLLAMA` | `1` | `0` disables Ollama auto-start by the app |
| `OLLAMA_EXE` | `%LOCALAPPDATA%\Programs\Ollama\ollama.exe` | Path to `ollama.exe` for auto-start |
| `DESK_GPT_AUTO_APPROVE` | `0` | Start in Auto approval mode |
| `DESK_GPT_NUM_CTX` | `4096` | Context window requested from Ollama (2 048–32 768) |
| `DESK_GPT_NUM_PREDICT` | `1024` | Max tokens generated per answer |
| `DESK_GPT_MAX_HISTORY_CHARS` | `4200` | History budget sent to the model (adapts with `NUM_CTX`) |
| `DESK_GPT_TOOL_RESULT_CHARS` | `1100` | Cap for the 2 newest tool results (older ones are summarized) |
| `DESK_GPT_MEMORY_CHARS` | `900` | Budget for memories injected in the system prompt |
| `DESK_GPT_RETRY_ATTEMPTS` | `4` | Attempts on memory/server error (unload + compact + retry) |
| `DESK_GPT_RELOAD_CALLS` | `6` | Unload the model after N LLM calls (`0` = off) |
| `DESK_GPT_PYTHON` | `.venv\Scripts\python.exe` | Python interpreter for the backend |
| `DESK_GPT_DEV` | `0` | `1` opens DevTools |

### 🧠 Memory & performance tuning

Desk GPT was tuned on an 8 GB laptop GPU (RTX 4060) with a 9B model and a tight Windows commit limit:

- **Context** reduced to `4096` tokens and `1024` predicted tokens by default.
- **Compact prompt**: trimmed tool schemas, bounded system prompt, truncated memories.
- **Adaptive history**: ~4 200 characters, oldest tool results reduced to `ok`/summary.
- **Clean retry**: on memory/500/crash *before any text is streamed*, the model is unloaded (`keep_alive: 0`), the prompt is compacted and only the generation is retried — executed tools are never re-run.
- **Periodic unload** after 6 LLM calls, plus a Git checkpoint before file edits.
- **Hidden, tuned Ollama**: Desk GPT starts its own `ollama serve` with `OLLAMA_CONTEXT_LENGTH=4096`, `LLAMA_ARG_CACHE_RAM=0`, `LLAMA_ARG_CTX_CHECKPOINTS=1`, `LLAMA_ARG_CACHE_IDLE_SLOTS=0`, and a hidden console (`CREATE_NO_WINDOW` via `scripts/start_ollama.py`) so Ollama's GPU discovery probes never flash Windows Terminal windows.

If your machine has more memory, raise `DESK_GPT_NUM_CTX` (for example `8192`). If you hit `std::bad_alloc`, free committed memory or enlarge the Windows pagefile.

---

## 🧪 Testing

```powershell
# 1) Backend unit tests (no model needed)
.venv\Scripts\python.exe -m pytest tests\backend -q

# 2) UI checks in the real Electron window (backend real, events simulated)
node tests\ui.e2e.mjs

# 3) Live end-to-end run with the real model: fixes buggy_moyenne.py
node tests\buggy_moyenne.e2e.mjs

# 4) Layout capture across window sizes
node tests\capture-ui.mjs
```

| Suite | Coverage |
|---|---|
| `tests/backend/test_agent_memory.py` | Prompt building, history compaction, tool-group atomicity, clean retry without re-running tools, memory error detection. |
| `tests/backend/test_agent_autonomy.py` | Manual vs Auto approval, Auto full disk access, protected folders, post-tool checks. |
| `tests/backend/test_agent_benchmark.py` | Agentic benchmark calls through the real backend protocol. |
| `tests/ui.e2e.mjs` | 23 checks: conversations, rename, search, delete, memory panel, error banner, stop button, approval modal, code copy, external links, workspace button. |
| `tests/buggy_moyenne.e2e.mjs` | Real model run: read, edit, run `python test_buggy_moyenne.py`, get `OK : moyenne correcte`. |

> **Warning**: UI and live tests use the real local database and delete its conversations for a clean start. Back up `data\desk.db` before running them.

---

## 🩺 Troubleshooting

| Symptom | Fix |
|---|---|
| Badge « Ollama indisponible » | Wait a few seconds (auto-start in progress, the badge refreshes every 3 s); check `ollama list`; `DESK_GPT_AUTOSTART_OLLAMA=0` disables auto-start. |
| `llama-server chat error: std::bad_alloc` | See [Memory & performance tuning](#-memory--performance-tuning); check committed memory, lower `DESK_GPT_NUM_CTX`, enlarge the pagefile. |
| Truncated answers | Context is 4 096 tokens by default: ask shorter questions or raise `DESK_GPT_NUM_CTX` if memory allows. |
| Model missing | `ollama list`; install/load the model or set `DESK_GPT_MODEL` to an installed model. |
| Terminal windows flashing when sending a message | Fixed: Desk GPT runs its own Ollama server with a hidden console on port `11435`. Check `logs\backend.log` for `ollama autostart ... on 127.0.0.1:11435` and make sure `DESK_GPT_OLLAMA_URL` is not pointing to `11434`. |
| Logs | `logs\backend.log`, `logs\audit.jsonl`. |

---

## 📁 Project structure

```
desk-gpt/
├── main.js                  Electron main process (window, IPC, backend, Ollama lifecycle)
├── preload.js               Context-isolated bridge (window.desk)
├── package.json             Scripts and Node dependencies
├── requirements.txt         Python dependencies
├── assets/                  Icon + README banner
├── src/                     Interface (HTML, CSS, app.js, fx.js, markdown.js, fonts)
├── backend/                 Python backend (agent, tools, security, db, docs, websearch…)
├── scripts/                 Hidden Ollama launcher, workspace setup, icon generator
├── docs/screenshots/        README screenshots
├── tests/                   Backend tests, Electron E2E tests, fixtures, perf data
└── workspace/               Agent sandbox, created by scripts/setup_workspace.py (git-ignored)
```

---

## 🗺️ Ideas / next steps

- Windows installer (MSI/NSIS) and portable build
- Configurable model providers and per-conversation model switch
- Plugin-style custom tools
- Cross-platform support (macOS / Linux)

---

## 👤 Author

**Chahine Dahabi** — BTS CIEL · Digital products · AI & automation

[Portfolio](https://portfolio-dahabi.vercel.app/) · [LinkedIn](https://www.linkedin.com/in/chahine-dahabi-7a86431b0/) · [GitHub](https://github.com/adllmrrc) · [Contact](mailto:Chahine.daha@gmail.com)

---

## 📄 License

[MIT](LICENSE) © 2026 Chahine Dahabi
