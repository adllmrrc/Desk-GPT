'use strict';

const { app, BrowserWindow, Menu, ipcMain, shell, clipboard, Notification, Tray, nativeImage } = require('electron');
const { spawn, spawnSync, execFile } = require('node:child_process');
const { promisify } = require('node:util');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const execFileAsync = promisify(execFile);

const ROOT = __dirname;
const LOG_DIR = path.join(ROOT, 'logs');
const BACKEND_SCRIPT = path.join(ROOT, 'backend', 'server.py');

app.setName('Desk GPT');
if (process.platform === 'win32') {
  app.setAppUserModelId('com.deskgpt.app');
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
}

let win = null;
let tray = null;
let backendProc = null;
let quitting = false;
let nextId = 1;
let stdoutBuffer = '';
let ollamaStarting = false;
const pending = new Map();
// Desk GPT utilise son propre serveur Ollama sur un port local dédié (11435) :
// un serveur démarré avec une console cachée (CREATE_NO_WINDOW) évite les
// fenêtres Windows Terminal qui clignotent à chaque découverte GPU d'Ollama
// (ollama/ollama#18954). Le port 11434 reste réservé à l'application Ollama
// de l'utilisateur.
const OLLAMA_DEFAULT_PORT = 11435;
let OLLAMA_URL = (process.env.DESK_GPT_OLLAMA_URL || '').replace(/\/+$/, '');
const MODEL_NAME = process.env.DESK_GPT_MODEL || 'rana-local:latest';
const ALLOWED_METHODS = new Set([
  'status',
  'conversations.list', 'conversations.create', 'conversations.get',
  'conversations.rename', 'conversations.delete',
  'chat.send', 'chat.stop', 'approval.respond', 'chat.estimate', 'chat.retry',
  'messages.pin',
  'memory.list', 'memory.add', 'memory.delete', 'memory.clear',
  'memory.suggestions.list', 'memory.suggestions.approve', 'memory.suggestions.dismiss',
  'docs.list', 'docs.reindex',
  'mode.get', 'mode.set', 'permissions.get', 'permissions.set',
  'conversations.rewind', 'conversations.fork', 'conversations.search_all',
  'plan.get', 'plan.update',
  'profile.get', 'profile.set',
  'prompts.list', 'prompts.add', 'prompts.delete',
  'model.list', 'model.set',
  'files.list', 'files.read', 'files.write', 'files.import', 'edit.undo',
  'audit.export', 'backup.create', 'backup.list', 'backup.restore',
  'diagnostic.export', 'bench.history', 'run.restore_checkpoint',
  'theme.get', 'theme.set',
  'project.summary',
  'run.list', 'run.get', 'run.resume',
  'jobs.list', 'jobs.get', 'jobs.cancel', 'jobs.create',
  'system_prompt.get', 'system_prompt.save', 'system_prompt.restore',
  'audit.tail', 'bench.start', 'bench.status',
  'simulation.get', 'simulation.set',
  'app.shutdown',
]);

function pythonExe() {
  if (process.env.DESK_GPT_PYTHON && fs.existsSync(process.env.DESK_GPT_PYTHON)) {
    return process.env.DESK_GPT_PYTHON;
  }
  const venv = path.join(ROOT, '.venv', 'Scripts', process.platform === 'win32' ? 'python.exe' : 'python');
  if (fs.existsSync(venv)) return venv;
  return 'python';
}

// ---------------------------------------------------------------- Ollama auto-start
// On this 8 GB / 16 GB commit machine, llama-server needs safe settings to
// avoid std::bad_alloc: no prompt cache, a single context checkpoint, no idle
// slot cache, 4096-token context. When Ollama is not already running, Desk GPT
// starts `ollama serve` itself with these variables.
function findOllamaExe() {
  const candidates = [];
  if (process.env.OLLAMA_EXE) candidates.push(process.env.OLLAMA_EXE);
  if (process.platform === 'win32') {
    if (process.env.LOCALAPPDATA) {
      candidates.push(path.join(process.env.LOCALAPPDATA, 'Programs', 'Ollama', 'ollama.exe'));
    }
    candidates.push('ollama.exe');
  } else {
    candidates.push('ollama');
  }
  for (const candidate of candidates) {
    try {
      if (candidate.includes(path.sep) || candidate.includes('/')) {
        if (fs.existsSync(candidate)) return candidate;
        continue;
      }
      const res = spawnSync(process.platform === 'win32' ? 'where' : 'which', [candidate], {
        encoding: 'utf8',
        windowsHide: true,
        timeout: 3000,
      });
      const line = String(res.stdout || '')
        .split(/\r?\n/)
        .map((s) => s.trim())
        .find((s) => s && fs.existsSync(s));
      if (line) return line;
    } catch (_) {
      // Try the next candidate.
    }
  }
  return null;
}

async function ollamaVersionAt(url, timeoutMs) {
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs || 600);
    const res = await fetch(`${url}/api/version`, { signal: ctrl.signal });
    clearTimeout(timer);
    if (!res || !res.ok) return null;
    const data = await res.json().catch(() => ({}));
    return String((data && data.version) || '');
  } catch (_) {
    return null;
  }
}

function localPortFree(port) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.once('error', () => resolve(false));
    srv.once('listening', () => srv.close(() => resolve(true)));
    srv.listen(port, '127.0.0.1');
  });
}

// Choisit l'URL d'Ollama : URL explicite si fournie, sinon port local dédié
// (11435 par défaut). Un serveur déjà présent sur ce port (lancement précédent
// de Desk GPT) est réutilisé ; sinon le premier port libre est retenu.
async function resolveOllamaUrl() {
  const explicit = (process.env.DESK_GPT_OLLAMA_URL || '').trim();
  if (explicit) return explicit.replace(/\/+$/, '');
  const envPort = parseInt(process.env.DESK_GPT_OLLAMA_PORT || '', 10);
  const base = Number.isFinite(envPort) && envPort >= 1024 && envPort <= 65535 ? envPort : OLLAMA_DEFAULT_PORT;
  for (let port = base; port < base + 20 && port <= 65535; port += 1) {
    const url = `http://127.0.0.1:${port}`;
    const version = await ollamaVersionAt(url, 500);
    if (version !== null) return url;
    if (await localPortFree(port)) return url;
  }
  return `http://127.0.0.1:${base}`;
}

function ollamaHostPort() {
  try {
    const u = new URL(OLLAMA_URL || `http://127.0.0.1:${OLLAMA_DEFAULT_PORT}`);
    return `${u.hostname}:${u.port || '11434'}`;
  } catch (_) {
    return `127.0.0.1:${OLLAMA_DEFAULT_PORT}`;
  }
}

async function ollamaReachable(timeoutMs) {
  if (!OLLAMA_URL) return false;
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs || 1500);
    const res = await fetch(`${OLLAMA_URL}/api/version`, { signal: ctrl.signal });
    clearTimeout(timer);
    return Boolean(res && res.ok);
  } catch (_) {
    return false;
  }
}

async function ensureOllama() {
  if (process.env.DESK_GPT_AUTOSTART_OLLAMA === '0' || ollamaStarting) return;
  if (await ollamaReachable(1500)) return;
  const exe = findOllamaExe();
  if (!exe) {
    appendLog('backend.log', '\n--- ollama introuvable pour le démarrage automatique ---\n');
    return;
  }
  ollamaStarting = true;
  const host = ollamaHostPort();
  try {
    const env = {
      ...process.env,
      OLLAMA_HOST: host,
      OLLAMA_CONTEXT_LENGTH: process.env.OLLAMA_CONTEXT_LENGTH || '4096',
      LLAMA_ARG_CACHE_RAM: process.env.LLAMA_ARG_CACHE_RAM || '0',
      LLAMA_ARG_CTX_CHECKPOINTS: process.env.LLAMA_ARG_CTX_CHECKPOINTS || '1',
      LLAMA_ARG_CACHE_IDLE_SLOTS: process.env.LLAMA_ARG_CACHE_IDLE_SLOTS || '0',
    };
    appendLog('backend.log', `\n--- ollama autostart ${new Date().toISOString()} (${exe}) on ${host} ---\n`);
    const helper = path.join(ROOT, 'scripts', 'start_ollama.py');
    let child;
    if (process.platform === 'win32' && fs.existsSync(helper)) {
      // Node ne permet pas de passer CREATE_NO_WINDOW : le lanceur Python
      // démarre ollama.exe avec une console cachée, héritée par ses sondes GPU.
      child = spawn(pythonExe(), [helper, exe], {
        cwd: ROOT,
        env,
        stdio: 'ignore',
        windowsHide: true,
      });
    } else {
      child = spawn(exe, ['serve'], { env, detached: true, stdio: 'ignore', windowsHide: true });
    }
    child.on('error', (err) => appendLog('backend.log', `ollama spawn error: ${err && err.message}\n`));
    child.unref();
  } catch (err) {
    appendLog('backend.log', `ollama autostart failed: ${err && err.message}\n`);
  } finally {
    setTimeout(() => {
      ollamaStarting = false;
    }, 5000);
  }
}

function appendLog(file, text) {
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.appendFileSync(path.join(LOG_DIR, file), text);
  } catch (_) {
    // Logging must never crash the app.
  }
}

function sendToRenderer(ev) {
  if (win && !win.isDestroyed()) {
    try {
      win.webContents.send('backend:event', ev);
    } catch (_) {
      // Window may be closing.
    }
  }
}

function rejectAllPending(message) {
  for (const [id, p] of pending) {
    clearTimeout(p.timer);
    p.reject(new Error(message));
    pending.delete(id);
  }
}

function handleBackendLine(line) {
  let msg;
  try {
    msg = JSON.parse(line);
  } catch (_) {
    return;
  }
  if (!msg || typeof msg !== 'object') return;
  if (msg.type === 'response') {
    const p = pending.get(msg.id);
    if (!p) return;
    pending.delete(msg.id);
    clearTimeout(p.timer);
    if (msg.ok) {
      p.resolve(msg.result);
    } else {
      const err = (msg.error && msg.error.message) || 'Erreur du moteur local.';
      const e = new Error(err);
      e.kind = msg.error && msg.error.kind;
      p.reject(e);
    }
  } else if (msg.type === 'event' && msg.event) {
    sendToRenderer(msg.event);
  }
}

function startBackend() {
  if (backendProc && !backendProc.killed) return;
  fs.mkdirSync(LOG_DIR, { recursive: true });
  const logStream = fs.createWriteStream(path.join(LOG_DIR, 'backend.log'), { flags: 'a' });
  logStream.write(`\n--- backend start ${new Date().toISOString()} ---\n`);
  stdoutBuffer = '';
  const proc = spawn(pythonExe(), ['-u', BACKEND_SCRIPT], {
    cwd: ROOT,
    windowsHide: true,
    env: {
      ...process.env,
      PYTHONUTF8: '1',
      PYTHONIOENCODING: 'utf-8',
      DESK_GPT_ROOT: ROOT,
      DESK_GPT_OLLAMA_URL: OLLAMA_URL,
    },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  backendProc = proc;
  proc.stdout.setEncoding('utf8');
  proc.stdout.on('data', (chunk) => {
    stdoutBuffer += chunk;
    let idx;
    while ((idx = stdoutBuffer.indexOf('\n')) >= 0) {
      const line = stdoutBuffer.slice(0, idx).replace(/\r$/, '');
      stdoutBuffer = stdoutBuffer.slice(idx + 1);
      if (line.trim()) handleBackendLine(line);
    }
  });
  proc.stderr.on('data', (chunk) => {
    try {
      logStream.write(chunk);
    } catch (_) {}
  });
  proc.on('error', (err) => {
    appendLog('backend.log', `\nspawn error: ${err && err.message}\n`);
    if (backendProc === proc) backendProc = null;
    rejectAllPending("Impossible de démarrer le moteur local (Python). Vérifiez l'installation du dossier .venv.");
    sendToRenderer({ type: 'backend_down', message: 'Le moteur local n’a pas pu démarrer.' });
  });
  proc.on('exit', (code, signal) => {
    try {
      logStream.write(`\n--- backend exit code=${code} signal=${signal} ---\n`);
      logStream.end();
    } catch (_) {}
    if (backendProc === proc) backendProc = null;
    rejectAllPending("Le moteur local s'est arrêté. Relancez Desk GPT.");
    if (!quitting) {
      sendToRenderer({ type: 'backend_down', message: "Le moteur local s'est arrêté de façon inattendue." });
    }
  });
  proc.stdin.on('error', () => {
    // Handled by the exit event.
  });
}

function killBackend() {
  const proc = backendProc;
  backendProc = null;
  if (!proc) return;
  const pid = proc.pid;
  try {
    proc.kill();
  } catch (_) {}
  if (process.platform === 'win32' && pid) {
    try {
      spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], {
        windowsHide: true,
        stdio: 'ignore',
        timeout: 5000,
      });
    } catch (_) {}
  }
}

function backendRequest(method, params) {
  return new Promise((resolve, reject) => {
    if (!ALLOWED_METHODS.has(method)) {
      reject(new Error(`Méthode refusée : ${method}`));
      return;
    }
    if (!backendProc || backendProc.killed) startBackend();
    if (!backendProc) {
      reject(new Error("Le moteur local n'est pas disponible."));
      return;
    }
    const id = nextId++;
    const proc = backendProc;
    const timer = setTimeout(() => {
      if (pending.has(id)) {
        pending.delete(id);
        reject(new Error('Le moteur local ne répond pas (délai dépassé).'));
      }
    }, 90000);
    pending.set(id, { resolve, reject, timer });
    try {
      proc.stdin.write(JSON.stringify({ id, method, params: params || {} }) + '\n');
    } catch (err) {
      pending.delete(id);
      clearTimeout(timer);
      reject(new Error("Impossible d'envoyer la demande au moteur local."));
    }
  });
}

function createWindow() {
  const iconPath = path.join(ROOT, 'assets', 'icon.png');
  win = new BrowserWindow({
    width: 1360,
    height: 900,
    minWidth: 1000,
    minHeight: 660,
    show: false,
    backgroundColor: '#0a0c12',
    title: 'Desk GPT',
    icon: fs.existsSync(iconPath) ? iconPath : undefined,
    titleBarStyle: 'hidden',
    titleBarOverlay: {
      color: '#0b0d13',
      symbolColor: '#cbd3e6',
      height: 40,
    },
    webPreferences: {
      preload: path.join(ROOT, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: true,
      backgroundThrottling: false,
    },
  });

  win.once('ready-to-show', () => {
    if (win && !win.isDestroyed()) win.show();
  });
  win.on('closed', () => {
    win = null;
  });
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.on('will-navigate', (event, url) => {
    if (win && url !== win.webContents.getURL()) event.preventDefault();
  });
  win.loadFile(path.join(ROOT, 'src', 'index.html'));
  if (process.env.DESK_GPT_DEV === '1') {
    win.webContents.openDevTools({ mode: 'detach' });
  }
}

function openExternal(url) {
  try {
    if (/^https?:\/\//i.test(String(url || ''))) {
      shell.openExternal(url);
      return { ok: true };
    }
  } catch (_) {}
  return { ok: false, error: 'Adresse refusée.' };
}

ipcMain.handle('desk:request', async (_event, payload) => {
  const method = payload && payload.method;
  const params = payload && payload.params;
  try {
    const result = await backendRequest(method, params);
    return { ok: true, result };
  } catch (err) {
    return {
      ok: false,
      error: (err && err.message) || 'Erreur inconnue.',
      kind: (err && err.kind) || 'Error',
    };
  }
});

// ---------------------------------------------------------------- interface : statistiques système
// Lecture seule pour la barre de télémétrie de l'interface (RAM, VRAM, GPU,
// modèle chargé). N'intervient pas dans l'agent ni dans les confirmations.
async function readNvidiaStats() {
  try {
    const { stdout } = await execFileAsync(
      'nvidia-smi',
      ['--query-gpu=utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu', '--format=csv,noheader,nounits'],
      { timeout: 1800, windowsHide: true, encoding: 'utf8' }
    );
    const line = String(stdout || '').trim().split(/\r?\n/)[0] || '';
    const parts = line.split(',').map((s) => Number(s.trim()));
    if (parts.length < 5 || parts.some((n) => !Number.isFinite(n))) return null;
    return {
      utilPct: parts[0],
      vramUsedMB: parts[1],
      vramTotalMB: parts[2],
      powerW: parts[3],
      tempC: parts[4],
    };
  } catch (_) {
    return null;
  }
}

async function readOllamaLoaded() {
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 900);
    const res = await fetch(`${OLLAMA_URL}/api/ps`, { signal: ctrl.signal });
    clearTimeout(timer);
    if (!res.ok) return null;
    const data = await res.json();
    const models = Array.isArray(data.models) ? data.models : [];
    const cur = models.find((m) => m.name === MODEL_NAME || m.model === MODEL_NAME) || models[0];
    if (!cur) return { loaded: false, count: 0 };
    return {
      loaded: true,
      count: models.length,
      name: cur.name || cur.model || '',
      vramBytes: Number(cur.size_vram || 0),
      sizeBytes: Number(cur.size || 0),
      contextLength: Number(cur.context_length || 0),
    };
  } catch (_) {
    return null;
  }
}

ipcMain.handle('desk:sys-stats', async () => {
  let ram = null;
  try {
    const info = process.getSystemMemoryInfo();
    ram = {
      totalKB: info.total,
      freeKB: info.free,
      availableKB: typeof info.available === 'number' ? info.available : info.free,
      swapTotalKB: info.swapTotal,
      swapFreeKB: info.swapFree,
    };
  } catch (_) {
    ram = null;
  }
  const [gpu, ollama] = await Promise.all([readNvidiaStats(), readOllamaLoaded()]);
  let ctxLimit = 4096;
  try {
    const n = parseInt(process.env.DESK_GPT_NUM_CTX || '4096', 10);
    if (Number.isFinite(n) && n >= 1024 && n <= 131072) ctxLimit = n;
  } catch (_) {}
  return {
    ok: true,
    ts: Date.now(),
    ram,
    gpu,
    ollama,
    ctxLimit,
    model: MODEL_NAME,
    platform: process.platform,
  };
});

const THEME_CHROME = {
  neon: { color: '#05070f', symbolColor: '#cfefff' },
  matrix: { color: '#000402', symbolColor: '#b9ffd2' },
  red: { color: '#100305', symbolColor: '#ffe0b0' },
  dark: { color: '#040003', symbolColor: '#ffd6dc' },
};

ipcMain.handle('desk:ui-theme', async (_event, name) => {
  const theme = Object.prototype.hasOwnProperty.call(THEME_CHROME, name) ? name : 'neon';
  try {
    if (win && !win.isDestroyed()) {
      if (typeof win.setTitleBarOverlay === 'function') {
        win.setTitleBarOverlay({ ...THEME_CHROME[theme], height: 40 });
      }
      win.setBackgroundColor(THEME_CHROME[theme].color);
      // Le mode sans limite renomme la fenêtre en « Dark GPT ».
      win.setTitle(theme === 'dark' ? 'Dark GPT' : 'Desk GPT');
    }
  } catch (_) {}
  // Le mode sans limite active le prompt système NEXUS-Ω illimité (system_prompt_dark.txt).
  try {
    backendRequest('theme.set', { theme }).catch(() => {});
  } catch (_) {}
  return { ok: true, theme };
});

ipcMain.handle('desk:open-workspace', async () => {
  const err = await shell.openPath(path.join(ROOT, 'workspace'));
  return err ? { ok: false, error: err } : { ok: true };
});

ipcMain.handle('desk:open-external', async (_event, url) => openExternal(url));

ipcMain.handle('desk:copy-text', async (_event, text) => {
  clipboard.writeText(String(text == null ? '' : text));
  return { ok: true };
});

ipcMain.handle('desk:notify', async (_event, { title, body }) => {
  try {
    if (!Notification.isSupported()) return { ok: false };
    const n = new Notification({ title: String(title || 'Desk GPT'), body: String(body || '') });
    n.on('click', () => {
      if (win && !win.isDestroyed()) {
        if (win.isMinimized()) win.restore();
        win.show();
        win.focus();
      }
    });
    n.show();
    return { ok: true };
  } catch (_) {
    return { ok: false };
  }
});

ipcMain.handle('desk:mode-get', async () => {
  const result = await backendRequest('mode.get', {});
  return { ok: true, auto_approve: result && result.auto_approve, level: result && result.level, step_by_step: result && result.step_by_step };
});

ipcMain.handle('desk:mode-set', async (_event, params) => {
  const body = params && typeof params === 'object' ? params : { enabled: Boolean(params) };
  const result = await backendRequest('mode.set', body);
  return { ok: true, auto_approve: result && result.auto_approve, level: result && result.level, step_by_step: result && result.step_by_step };
});

ipcMain.handle('desk:tray-status', async (_event, { text } = {}) => {
  try {
    if (tray && !tray.isDestroyed()) tray.setToolTip(String(text || 'Desk GPT'));
    return { ok: true };
  } catch (_) {
    return { ok: false };
  }
});

function createTray() {
  if (tray) return;
  try {
    const icoPath = path.join(ROOT, 'assets', 'icon.ico');
    const pngPath = path.join(ROOT, 'assets', 'icon.png');
    let image = null;
    if (process.platform === 'win32' && fs.existsSync(icoPath)) image = nativeImage.createFromPath(icoPath);
    if ((!image || image.isEmpty()) && fs.existsSync(pngPath)) image = nativeImage.createFromPath(pngPath);
    if (!image || image.isEmpty()) return;
    tray = new Tray(image);
    tray.setToolTip('Desk GPT');
    const menu = Menu.buildFromTemplate([
      { label: 'Afficher Desk GPT', click: () => showMainWindow() },
      { type: 'separator' },
      { label: 'Quitter', click: () => { app.quit(); } },
    ]);
    tray.setContextMenu(menu);
    tray.on('click', () => showMainWindow());
    tray.on('double-click', () => showMainWindow());
  } catch (_) {
    tray = null;
  }
}

function showMainWindow() {
  if (!win || win.isDestroyed()) return;
  if (win.isMinimized()) win.restore();
  if (!win.isVisible()) win.show();
  win.focus();
}

app.on('second-instance', () => {
  if (win) {
    if (win.isMinimized()) win.restore();
    win.focus();
  }
});

app.whenReady().then(async () => {
  Menu.setApplicationMenu(null);
  OLLAMA_URL = await resolveOllamaUrl();
  startBackend();
  ensureOllama().catch(() => {});
  createWindow();
  createTray();
});

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow();
});

app.on('window-all-closed', () => {
  app.quit();
});

app.on('before-quit', () => {
  quitting = true;
  try {
    if (backendProc && backendProc.stdin && !backendProc.stdin.destroyed) {
      backendProc.stdin.write(JSON.stringify({ id: 0, method: 'app.shutdown', params: {} }) + '\n');
    }
  } catch (_) {}
});

app.on('will-quit', () => {
  try { if (tray && !tray.isDestroyed()) tray.destroy(); } catch (_) {}
  killBackend();
});

process.on('exit', () => {
  killBackend();
});
