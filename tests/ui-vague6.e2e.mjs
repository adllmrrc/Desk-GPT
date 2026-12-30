// Tests E2E vague 6 : approbation des outils et exports.
//
// Couvre dans la vraie fenêtre Electron :
//  - outil à risque (run_command) : modale d'approbation, clic sur Autoriser
//    (la commande s'exécute, sortie « e2e-ok ») puis clic sur Refuser
//    (outil refusé, aucun effet) ;
//  - journal d'audit : export JSON (audit.jsonl) et export CSV (audit.csv) ;
//  - fichier diagnostic (logs/diagnostic-*.txt) et copie dans le presse-papiers.
//
// Un faux serveur Ollama local (port temporaire) répond en flux NDJSON et
// déclenche l'outil run_command. La base SQLite, l'audit et les téléchargements
// sont dans un dossier temporaire. La seule écriture hors bac à sable est le
// fichier diagnostic créé dans logs/ (comportement normal du bouton), supprimé
// à la fin du test.
//
// Usage : node tests/ui-vague6.e2e.mjs

import { _electron as electron } from 'playwright-core';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SHOTS = path.join(ROOT, 'tests', 'screenshots');
const LOGS_DIR = path.join(ROOT, 'logs');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
fs.mkdirSync(SHOTS, { recursive: true });

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), 'desk-ui-v6-'));
const dbPath = path.join(sandbox, 'desk.db');
const auditPath = path.join(sandbox, 'audit.jsonl');
const downloadsDir = path.join(sandbox, 'downloads');
fs.mkdirSync(downloadsDir, { recursive: true });

const diagnosticsBefore = fs.existsSync(LOGS_DIR)
  ? new Set(fs.readdirSync(LOGS_DIR).filter((n) => /^diagnostic-.*\.txt$/.test(n)))
  : new Set();

const TOOL_COMMAND = "Write-Output 'e2e-ok'";

// --------------------------------------------------------------------------- faux Ollama
const stub = { chatCalls: [] };
let stubPort = 0;

function splitChunks(text) {
  const words = String(text).split(' ');
  const count = Math.max(1, Math.min(3, Math.ceil(words.length / 4)));
  const size = Math.ceil(words.length / count);
  const parts = [];
  for (let i = 0; i < words.length; i += size) parts.push(words.slice(i, i + size).join(' '));
  return parts.length ? parts : [''];
}

function streamReply(res, reply) {
  res.writeHead(200, {
    'Content-Type': 'application/x-ndjson; charset=utf-8',
    'Cache-Control': 'no-cache',
    Connection: 'close',
  });
  const chunks = splitChunks(reply);
  let i = 0;
  const sendNext = () => {
    if (res.writableEnded || res.destroyed) return;
    if (i < chunks.length) {
      const content = chunks[i] + (i < chunks.length - 1 ? ' ' : '');
      res.write(JSON.stringify({
        model: 'rana-local:latest',
        created_at: new Date().toISOString(),
        message: { role: 'assistant', content },
        done: false,
      }) + '\n');
      i += 1;
      setTimeout(sendNext, 120);
      return;
    }
    res.write(JSON.stringify({
      model: 'rana-local:latest',
      created_at: new Date().toISOString(),
      message: { role: 'assistant', content: '' },
      done: true,
      done_reason: 'stop',
      prompt_eval_count: 30,
      eval_count: 12,
      total_duration: 500000000,
      eval_duration: 300000000,
      prompt_eval_duration: 100000000,
    }) + '\n');
    res.end();
  };
  setTimeout(sendNext, 200);
}

function streamToolCall(res, name, args) {
  res.writeHead(200, {
    'Content-Type': 'application/x-ndjson; charset=utf-8',
    'Cache-Control': 'no-cache',
    Connection: 'close',
  });
  setTimeout(() => {
    if (res.writableEnded || res.destroyed) return;
    res.write(JSON.stringify({
      model: 'rana-local:latest',
      created_at: new Date().toISOString(),
      message: {
        role: 'assistant',
        content: '',
        tool_calls: [{ function: { name, arguments: args } }],
      },
      done: false,
    }) + '\n');
    setTimeout(() => {
      if (res.writableEnded || res.destroyed) return;
      res.write(JSON.stringify({
        model: 'rana-local:latest',
        created_at: new Date().toISOString(),
        message: { role: 'assistant', content: '' },
        done: true,
        done_reason: 'stop',
        prompt_eval_count: 30,
        eval_count: 8,
        total_duration: 400000000,
        eval_duration: 200000000,
        prompt_eval_duration: 100000000,
      }) + '\n');
      res.end();
    }, 80);
  }, 250);
}

const stubServer = http.createServer((req, res) => {
  const url = String(req.url || '').split('?')[0];
  const json = (obj, code = 200) => {
    res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify(obj));
  };
  if (req.method === 'GET' && url === '/api/version') return json({ version: '0.1.0-e2e' });
  if (req.method === 'GET' && url === '/api/tags') {
    return json({ models: [{ name: 'rana-local:latest', model: 'rana-local:latest', size: 1, details: {} }] });
  }
  if (req.method === 'GET' && url === '/api/ps') return json({ models: [] });
  if (req.method === 'POST' && (url === '/api/generate' || url === '/api/show' || url === '/api/pull')) {
    req.resume();
    req.on('end', () => json({ model: 'rana-local:latest', response: '', done: true }));
    return;
  }
  if (req.method === 'POST' && url === '/api/chat') {
    let body = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => { body += chunk; });
    req.on('end', () => {
      let payload = {};
      try { payload = JSON.parse(body || '{}'); } catch (_) { payload = {}; }
      const messages = Array.isArray(payload.messages) ? payload.messages : [];
      const userText = messages
        .filter((m) => m && m.role === 'user')
        .map((m) => String(m.content || ''))
        .join('\n');
      const toolMessages = messages.filter((m) => m && m.role === 'tool');
      const lastTool = toolMessages.length ? String(toolMessages[toolMessages.length - 1].content || '') : '';
      let scenario = 'other';
      if (userText.includes('(test autoriser)')) scenario = 'allow';
      else if (userText.includes('(test refuser)')) scenario = 'deny';
      const prior = stub.chatCalls.filter((c) => c.scenario === scenario).length;
      stub.chatCalls.push({
        scenario,
        prior,
        hasToolResult: toolMessages.length > 0,
        lastTool: lastTool.slice(0, 800),
        at: Date.now(),
      });
      if (scenario === 'allow' || scenario === 'deny') {
        if (prior === 0) {
          streamToolCall(res, 'run_command', { command: TOOL_COMMAND, timeout: 15 });
        } else {
          streamReply(
            res,
            scenario === 'allow'
              ? 'Commande autorisée et terminée.'
              : 'Commande refusée, je m’arrête.'
          );
        }
        return;
      }
      streamReply(res, 'Réponse simulée.');
    });
    return;
  }
  json({ error: 'not found' }, 404);
});

await new Promise((resolve) => stubServer.listen(0, '127.0.0.1', resolve));
stubPort = stubServer.address().port;

const results = [];
let page;
let app;
let pageErrors = [];
let consoleErrors = [];
let obtainedCount = 0;
let csvCount = 0;
const createdDiagnostics = [];

const T = (id) => `[data-testid="${id}"]`;

function assert(cond, message) {
  if (!cond) throw new Error(message);
}

function norm(value) {
  return String(value == null ? '' : value).replace(/\s+/g, ' ').trim().toLowerCase();
}

async function waitFor(fn, label, timeout = 10000) {
  const start = Date.now();
  let lastErr = null;
  while (Date.now() - start < timeout) {
    try {
      if (await fn()) return;
    } catch (err) {
      lastErr = err;
    }
    await page.waitForTimeout(100);
  }
  throw new Error(`Délai dépassé en attendant : ${label}${lastErr ? ` (${lastErr.message})` : ''}`);
}

async function waitVisible(sel, timeout = 6000) {
  await page.locator(sel).first().waitFor({ state: 'visible', timeout });
}

async function waitHidden(sel, timeout = 10000) {
  await page.locator(sel).first().waitFor({ state: 'hidden', timeout });
}

function text(sel) {
  return page.locator(sel).first().innerText();
}

async function shot(name) {
  await page.screenshot({ path: path.join(SHOTS, name) });
}

async function waitToast(expected, timeout = 8000) {
  await waitVisible(T('toast'), timeout);
  if (expected) {
    await waitFor(async () => (await text(T('toast'))).includes(expected), `toast « ${expected} »`, timeout);
  }
}

async function waitAppReady() {
  const hasBoot = await page.locator('#boot-overlay').count();
  if (!hasBoot) return;
  await page.waitForFunction(() => document.body.classList.contains('booted'), null, { timeout: 15000 });
  await page.waitForFunction(
    () => {
      const b = document.getElementById('boot-overlay');
      return !b || b.classList.contains('hidden') || getComputedStyle(b).display === 'none';
    },
    null,
    { timeout: 6000 }
  );
}

async function waitRunFinished(timeout = 20000) {
  await waitHidden(T('stop-btn'), timeout);
  await waitFor(
    async () => norm(await page.locator(T('composer-input')).getAttribute('placeholder')).includes('écrivez un message'),
    'placeholder normal après génération',
    10000
  );
}

async function waitDownload(namePattern, label, timeout = 8000) {
  let found = null;
  await waitFor(async () => {
    const names = fs.readdirSync(downloadsDir);
    const match = names.find((n) => namePattern.test(n));
    if (!match) return false;
    const full = path.join(downloadsDir, match);
    const stat = fs.statSync(full);
    if (!stat.size) return false;
    found = full;
    return true;
  }, label, timeout);
  await page.waitForTimeout(150);
  return found;
}

async function step(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`  OK    ${name}`);
  } catch (err) {
    const message = (err && err.message) || String(err);
    results.push({ name, ok: false, error: message });
    console.log(`  ÉCHEC ${name} : ${message}`);
    await shot(`v6-echec-${name.replace(/[^a-z0-9]+/gi, '-').toLowerCase().slice(0, 60)}.png`).catch(() => {});
  }
}

async function sendToolPrompt(message) {
  await page.locator(T('new-chat')).click();
  await waitVisible(T('empty-state'));
  const convId = await page.locator(`${T('conv-item')}.active`).getAttribute('data-id');
  assert(Boolean(convId), 'nouvelle discussion active');
  await page.locator(T('composer-input')).fill(message);
  await waitFor(async () => await page.locator(T('send-btn')).isEnabled(), 'bouton Envoyer actif');
  await page.locator(T('send-btn')).click();
  await waitVisible(T('stop-btn'), 6000);
  await waitVisible(T('approval-overlay'), 8000);
  return convId;
}

let allowConvId = null;
let denyConvId = null;

try {
  app = await electron.launch({
    executablePath,
    args: [ROOT],
    cwd: ROOT,
    env: {
      ...process.env,
      DESK_GPT_DEV: '0',
      DESK_GPT_DB: dbPath,
      DESK_GPT_AUDIT: auditPath,
      DESK_GPT_OLLAMA_URL: `http://127.0.0.1:${stubPort}`,
      DESK_GPT_AUTOSTART_OLLAMA: '0',
      DESK_GPT_AUTO_CONTINUE: '0',
    },
    timeout: 60000,
  });
  page = await app.firstWindow({ timeout: 30000 });
  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  await page.waitForSelector(T('composer-input'), { timeout: 15000 });
  await waitAppReady();
  await page.setViewportSize({ width: 1360, height: 900 }).catch(() => {});

  // Intercepte les téléchargements de la fenêtre et les écrit dans le bac à sable.
  await app.evaluate(({ BrowserWindow }, dir) => {
    const ses = BrowserWindow.getAllWindows()[0].webContents.session;
    globalThis.__e2eDownloads = [];
    ses.on('will-download', (event, item) => {
      // Chemin natif Windows : des séparateurs « / » dans setSavePath interrompent le téléchargement.
      const dest = String(dir) + '\\' + item.getFilename();
      item.setSavePath(dest);
      globalThis.__e2eDownloads.push(dest);
    });
  }, downloadsDir);

  // ---------------------------------------------------------------- 1. Autoriser
  console.log('Scénario 1 — outil run_command : clic sur Autoriser');
  await step('la modale s’affiche avec la commande exacte, Autoriser exécute la commande', async () => {
    allowConvId = await sendToolPrompt('Lance une commande de test (test autoriser).');
    assert(norm(await text(T('approval-title'))).includes('lancer une commande'), 'titre de la modale');
    assert((await text(T('approval-exact'))).includes(TOOL_COMMAND), 'commande exacte affichée');
    assert(norm(await text(T('approval-risk'))) === 'attention', 'badge de risque Attention');
    assert(norm(await text(T('approval-allow'))) === 'lancer la commande', 'libellé du bouton Autoriser');
    const details = norm(await text(T('approval-details')));
    assert(details.includes('dossier') && details.includes('workspace'), 'dossier affiché');
    assert(details.includes('délai maximum'), 'délai affiché');
    await shot('v6-01-approval.png');
    await page.locator(T('approval-allow')).click();
    await waitHidden(T('approval-overlay'), 6000);
    await waitRunFinished(25000);
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 1, '1 message assistant');
    await waitFor(
      async () => norm(await text(T('message-assistant'))).includes('commande autorisée et terminée'),
      'réponse finale affichée'
    );
    const tool = page.locator(`${T('message-assistant')} ${T('tool-item')}`).first();
    await waitVisible(`${T('message-assistant')} ${T('tool-item')}`);
    assert((await tool.getAttribute('data-state')) === 'ok', 'outil marqué réussi (ok)');
    assert((await tool.getAttribute('data-tool')) === 'run_command', 'outil run_command');
    await waitFor(async () => norm(await tool.innerText()).includes('e2e-ok'), 'sortie de commande e2e-ok dans l’outil');
    const conv = await page.evaluate(
      async (cid) => window.desk.request('conversations.get', { id: cid }),
      allowConvId
    );
    assert(conv.messages.length === 2, `${conv.messages.length} message(s) en base (2 attendus)`);
    const meta = conv.messages[1].meta || {};
    const toolEv = (meta.events || []).find((e) => e.type === 'tool' && e.name === 'run_command');
    assert(toolEv && toolEv.ok === true && toolEv.denied === false, 'événement outil ok dans le message');
    assert(String(toolEv.output_preview || '').includes('e2e-ok'), 'sortie e2e-ok enregistrée');
    const allowCalls = stub.chatCalls.filter((c) => c.scenario === 'allow');
    assert(allowCalls.length >= 2, `${allowCalls.length} appel(s) simulé(s) pour Autoriser (2 attendus au minimum)`);
    assert(allowCalls[0].hasToolResult === false, 'premier appel sans résultat d’outil');
    assert(
      allowCalls.slice(1).some((c) => c.hasToolResult && c.lastTool.includes('e2e-ok')),
      'le modèle simulé a reçu la sortie e2e-ok'
    );
    await shot('v6-02-allow-done.png');
  });

  // ---------------------------------------------------------------- 2. Refuser
  console.log('Scénario 2 — outil run_command : clic sur Refuser');
  await step('Refuser ferme la modale, marque l’outil refusé et la commande ne s’exécute pas', async () => {
    denyConvId = await sendToolPrompt('Lance une commande de test (test refuser).');
    assert(norm(await text(T('approval-title'))).includes('lancer une commande'), 'titre de la modale');
    assert((await text(T('approval-exact'))).includes(TOOL_COMMAND), 'commande exacte affichée');
    await page.locator(T('approval-deny')).click();
    await waitHidden(T('approval-overlay'), 6000);
    await waitRunFinished(15000);
    await waitFor(
      async () => norm(await text(T('message-assistant'))).includes('commande refusée'),
      'réponse finale affichée après refus'
    );
    const tool = page.locator(`${T('message-assistant')} ${T('tool-item')}`).first();
    await waitVisible(`${T('message-assistant')} ${T('tool-item')}`);
    assert((await tool.getAttribute('data-state')) === 'denied', 'outil marqué refusé (denied)');
    assert((await tool.getAttribute('data-tool')) === 'run_command', 'outil run_command');
    const conv = await page.evaluate(
      async (cid) => window.desk.request('conversations.get', { id: cid }),
      denyConvId
    );
    assert(conv.messages.length === 2, `${conv.messages.length} message(s) en base (2 attendus)`);
    const meta = conv.messages[1].meta || {};
    const toolEv = (meta.events || []).find((e) => e.type === 'tool' && e.name === 'run_command');
    assert(toolEv && toolEv.denied === true && toolEv.ok === false, 'événement outil refusé dans le message');
    const denyCalls = stub.chatCalls.filter((c) => c.scenario === 'deny');
    assert(denyCalls.length >= 2, `${denyCalls.length} appel(s) simulé(s) pour Refuser (2 attendus au minimum)`);
    assert(
      denyCalls.slice(1).some((c) => c.hasToolResult && /"denied"\s*:\s*true/.test(c.lastTool)),
      'le modèle simulé a reçu le refus (denied) et aucune sortie e2e-ok'
    );
    assert(!denyCalls.some((c) => c.lastTool.includes('e2e-ok')), 'aucune exécution de la commande refusée');
    await shot('v6-03-deny-done.png');
  });

  // ---------------------------------------------------------------- 3. Audit JSON
  console.log('Scénario 3 — export du journal d’audit en JSON');
  await step('l’export JSON télécharge audit.jsonl avec les événements d’approbation', async () => {
    await page.locator(T('audit-btn')).click();
    await waitVisible(T('audit-overlay'));
    await waitFor(async () => (await page.locator('.audit-item').count()) > 0, 'événements d’audit listés');
    await page.locator(T('audit-export-json')).click();
    await waitFor(
      async () => /Audit exporté \(\d+ événements?\)\./.test(await text(T('toast'))),
      'toast d’export JSON'
    );
    const toastText = await text(T('toast'));
    const m = toastText.match(/Audit exporté \((\d+) événements?\)/);
    obtainedCount = Number(m[1]);
    const file = await waitDownload(/^audit\.jsonl$/, 'fichier audit.jsonl téléchargé');
    const raw = fs.readFileSync(file, 'utf8');
    const lines = raw.split(/\r?\n/).filter((l) => l.trim());
    assert(lines.length === obtainedCount, `${lines.length} lignes JSON pour ${obtainedCount} événement(s) annoncé(s)`);
    const events = lines.map((l) => JSON.parse(l));
    const names = events.map((e) => e.event);
    assert(names.includes('app_started'), 'événement app_started présent');
    assert(names.includes('approval_decision'), 'événement approval_decision présent');
    const decisions = events.filter((e) => e.event === 'approval_decision' && e.tool === 'run_command');
    assert(decisions.some((e) => e.approved === true), 'décision approuvée présente');
    assert(decisions.some((e) => e.approved === false), 'décision refusée présente');
    assert(names.includes('command_finished'), 'événement command_finished présent');
    const resolved = events.filter((e) => e.event === 'approval_resolved' && e.tool === 'run_command');
    assert(resolved.some((e) => e.approved === true), 'approbation résolue (true) présente');
    assert(resolved.some((e) => e.approved === false), 'approbation résolue (false) présente');
    assert(events.every((e) => typeof e.event === 'string' && e.ts), 'chaque événement a un nom et une date');
    await shot('v6-04-audit-json.png');
  });

  // ---------------------------------------------------------------- 4. Audit CSV
  console.log('Scénario 4 — export du journal d’audit en CSV');
  await step('l’export CSV télécharge audit.csv avec en-tête et une ligne par événement', async () => {
    await page.locator(T('audit-export-csv')).click();
    const file = await waitDownload(/^audit\.csv$/, 'fichier audit.csv téléchargé');
    await waitFor(
      async () => /Audit exporté \(\d+ événements?\)\./.test(await text(T('toast'))),
      'toast d’export CSV'
    );
    const toastText = await text(T('toast'));
    const m = toastText.match(/Audit exporté \((\d+) événements?\)/);
    csvCount = Number(m[1]);
    assert(csvCount === obtainedCount, `CSV : ${csvCount} événement(s) contre ${obtainedCount} en JSON`);
    const raw = fs.readFileSync(file, 'utf8');
    const lines = raw.split(/\r?\n/).filter((l) => l.length > 0);
    assert(
      lines[0] === 'ts,event,conversation_id,run_id,tool,approved,summary,error,path,level,model,theme,reason',
      `en-tête CSV inattendu : ${lines[0]}`
    );
    assert(lines.length - 1 === csvCount, `${lines.length - 1} ligne(s) CSV pour ${csvCount} événement(s)`);
    const approvalRows = lines.filter((l) => l.includes('approval_decision'));
    assert(approvalRows.length >= 2, 'lignes approval_decision présentes');
    assert(approvalRows.some((l) => l.includes(',True,')), 'décision True présente dans le CSV');
    assert(approvalRows.some((l) => l.includes(',False,')), 'décision False présente dans le CSV');
    assert(lines.some((l) => l.includes('app_started')), 'ligne app_started présente');
    assert(
      lines.some((l) => l.includes('approval_resolved') && l.includes(',False,')),
      'ligne approval_resolved refusée présente'
    );
  });

  // ---------------------------------------------------------------- 5. Diagnostic
  console.log('Scénario 5 — fichier diagnostic');
  await step('Diagnostic écrit logs/diagnostic-*.txt, copie le texte et le toast donne le chemin', async () => {
    await page.locator(T('diag-export-btn')).click();
    await waitFor(
      async () => (await text(T('toast'))).includes('Diagnostic copié et enregistré'),
      'toast de diagnostic'
    );
    const toastText = await text(T('toast'));
    const m = toastText.match(/Diagnostic copié et enregistré\s*:\s*(.+)$/m);
    assert(Boolean(m), `chemin absent du toast : « ${toastText} »`);
    const filePath = m[1].trim();
    assert(fs.existsSync(filePath), `fichier diagnostic introuvable : ${filePath}`);
    const base = path.basename(filePath);
    assert(/^diagnostic-\d{8}-\d{6}\.txt$/.test(base), `nom de fichier inattendu : ${base}`);
    if (!diagnosticsBefore.has(base)) createdDiagnostics.push(filePath);
    const content = fs.readFileSync(filePath, 'utf8');
    assert(content.includes('Desk GPT') && content.includes('diagnostic'), 'titre du diagnostic présent');
    assert(content.includes('rana-local:latest'), 'modèle présent');
    assert(content.includes(`127.0.0.1:${stubPort}`), 'adresse Ollama présente');
    assert(content.includes('Audit récent :'), 'section audit récent présente');
    assert(content.includes('approval_decision'), 'décisions d’approbation dans l’audit récent');
    const normText = content.replace(/\\/g, '/').toLowerCase();
    assert(normText.includes(dbPath.replace(/\\/g, '/').toLowerCase()), 'chemin de la base de test présent');
    const clip = await app.evaluate(({ clipboard }) => clipboard.readText());
    assert(
      clip.replace(/\r\n/g, '\n').trim() === content.replace(/\r\n/g, '\n').trim(),
      'presse-papiers identique au fichier diagnostic'
    );
    const newFiles = fs
      .readdirSync(LOGS_DIR)
      .filter((n) => /^diagnostic-.*\.txt$/.test(n) && !diagnosticsBefore.has(n));
    assert(newFiles.length === 1, `${newFiles.length} nouveau(x) fichier(s) diagnostic (1 attendu)`);
    await shot('v6-05-diagnostic.png');
  });

  await step('la modale d’audit se ferme et aucun fichier inattendu n’a été téléchargé', async () => {
    await page.locator(T('audit-done')).click();
    await waitHidden(T('audit-overlay'), 6000);
    const downloads = fs.readdirSync(downloadsDir).sort();
    assert(
      downloads.join(',') === 'audit.csv,audit.jsonl',
      `téléchargements inattendus : ${downloads.join(', ')}`
    );
  });
} catch (err) {
  console.error('Erreur fatale du test UI vague 6 :', err);
  results.push({ name: 'erreur fatale', ok: false, error: String(err && err.message ? err.message : err) });
} finally {
  try {
    if (app) await app.close();
  } catch (_) {
    // ignore
  }
  try {
    stubServer.close();
  } catch (_) {
    // ignore
  }
  for (const file of createdDiagnostics) {
    try {
      fs.rmSync(file, { force: true });
    } catch (_) {
      // ignore
    }
  }
  try {
    fs.rmSync(sandbox, { recursive: true, force: true });
  } catch (_) {
    // ignore
  }
  if (pageErrors.length) {
    results.push({ name: 'erreurs JavaScript de la page', ok: false, error: pageErrors.join(' | ') });
  }
  const failed = results.filter((r) => !r.ok);
  console.log('\n================ RÉSUMÉ UI VAGUE 6 ================');
  console.log(`Étapes réussies : ${results.length - failed.length}/${results.length}`);
  if (failed.length) {
    for (const f of failed) console.log(`  - ${f.name} : ${f.error}`);
    if (pageErrors.length) console.log('Erreurs page :', pageErrors);
    process.exitCode = 1;
  } else {
    console.log('Tous les contrôles UI vague 6 sont passés.');
  }
  if (consoleErrors.length) {
    console.log('Messages console.error (informatif) :', consoleErrors.slice(0, 5));
  }
}
