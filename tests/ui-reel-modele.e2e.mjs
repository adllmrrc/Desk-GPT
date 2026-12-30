// Test E2E avec le vrai modèle Ollama (RANA 9B) dans la vraie fenêtre Electron.
//
// Couvre trois actions réelles de l'interface, dans un bac à sable :
//  1. Envoyer : nouvelle discussion, question simple, réponse du vrai modèle.
//  2. Régénérer : la dernière réponse est remplacée par une nouvelle génération.
//  3. Continuer : discussion de test seedée (plan 1/3), clic sur Continuer.
//
// La base SQLite et l'audit sont dans un dossier temporaire. Toute demande
// d'approbation d'outil pendant le test est REFUSÉE automatiquement : le vrai
// workspace n'est jamais modifié (une empreinte des fichiers est comparée avant
// et après). Le serveur Ollama réel doit tourner (http://127.0.0.1:11435 par
// défaut) et le modèle rana-local:latest doit être installé. L'application
// réelle doit être fermée (verrou mono-instance).
//
// Usage : node tests/ui-reel-modele.e2e.mjs
//   DESK_GPT_UI_REEL_OLLAMA_URL  URL Ollama (défaut http://127.0.0.1:11435)
//   DESK_GPT_UI_REEL_DELAI_S     délai maximal par génération en secondes (défaut 240)

import { _electron as electron } from 'playwright-core';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SHOTS = path.join(ROOT, 'tests', 'screenshots');
const WORKSPACE = path.join(ROOT, 'workspace');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const PYTHON = path.join(ROOT, '.venv', 'Scripts', 'python.exe');
const OLLAMA_URL = process.env.DESK_GPT_UI_REEL_OLLAMA_URL || 'http://127.0.0.1:11435';
const DELAI_GENERATION_MS = Math.max(60, Number(process.env.DESK_GPT_UI_REEL_DELAI_S || 240)) * 1000;
fs.mkdirSync(SHOTS, { recursive: true });

function fingerprintWorkspace() {
  const files = [];
  const walk = (dir, rel) => {
    if (!fs.existsSync(dir)) return;
    for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      if (entry.name === '.git' || entry.name === 'node_modules' || entry.name === '__pycache__') continue;
      const full = path.join(dir, entry.name);
      const relPath = rel ? `${rel}/${entry.name}` : entry.name;
      if (entry.isDirectory()) {
        files.push(`${relPath}/`);
        walk(full, relPath);
      } else if (entry.isFile()) {
        const hash = createHash('sha256').update(fs.readFileSync(full)).digest('hex');
        files.push(`${relPath}:${hash}`);
      }
    }
  };
  walk(WORKSPACE, '');
  return files.join('\n');
}

// --------------------------------------------------------------------------- vérifications préalables
let modeles = [];
try {
  const resp = await fetch(`${OLLAMA_URL}/api/tags`, { signal: AbortSignal.timeout(8000) });
  const data = await resp.json();
  modeles = (data.models || []).map((m) => String(m.name || m.model || ''));
} catch (err) {
  console.error(`Ollama injoignable sur ${OLLAMA_URL} : ${err && err.message ? err.message : err}`);
  process.exit(1);
}
if (!modeles.includes('rana-local:latest')) {
  console.error(`Modèle rana-local:latest absent de ${OLLAMA_URL} (modèles : ${modeles.join(', ') || 'aucun'})`);
  process.exit(1);
}

const workspaceBefore = fingerprintWorkspace();

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), 'desk-ui-reel-'));
const dbPath = path.join(sandbox, 'desk.db');
const auditPath = path.join(sandbox, 'audit.jsonl');
const seed = spawnSync(fs.existsSync(PYTHON) ? PYTHON : 'python', [
  path.join(ROOT, 'tests', 'fixtures', 'seed_ui_db.py'),
  dbPath,
], { cwd: ROOT, encoding: 'utf8', timeout: 30000 });
if (seed.status !== 0) {
  console.error('Échec de la préparation de la base de test :', seed.stderr || seed.stdout);
  fs.rmSync(sandbox, { recursive: true, force: true });
  process.exit(1);
}
const seedIds = JSON.parse(String(seed.stdout || '{}').trim().split(/\r?\n/).pop());

const results = [];
let page;
let app;
const pageErrors = [];
const consoleErrors = [];
const deniedApprovals = [];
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
    await page.waitForTimeout(150);
  }
  throw new Error(`Délai dépassé en attendant : ${label}${lastErr ? ` (${lastErr.message})` : ''}`);
}

async function waitVisible(sel, timeout = 10000) {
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

async function waitAppReady() {
  const hasBoot = await page.locator('#boot-overlay').count();
  if (!hasBoot) return;
  await page.waitForFunction(() => document.body.classList.contains('booted'), null, { timeout: 30000 });
  await page.waitForFunction(
    () => {
      const b = document.getElementById('boot-overlay');
      return !b || b.classList.contains('hidden') || getComputedStyle(b).display === 'none';
    },
    null,
    { timeout: 10000 }
  );
}

async function handleApprovalIfOpen(label) {
  const overlay = page.locator(T('approval-overlay'));
  if (!(await overlay.isVisible().catch(() => false))) return false;
  const title = await text(T('approval-title')).catch(() => '');
  const exact = await text(T('approval-exact')).catch(() => '');
  const risk = norm(await text(T('approval-risk')).catch(() => ''));
  deniedApprovals.push({ label, title, exact: exact.slice(0, 200), risk });
  console.log(`    approbation refusée (${label}) : ${title} — ${exact.slice(0, 120)}`);
  await shot(`reel-approval-refus-${deniedApprovals.length}.png`).catch(() => {});
  await page.locator(T('approval-deny')).click();
  await waitHidden(T('approval-overlay'), 6000).catch(() => {});
  return true;
}

// Attend la fin du run ; refuse toute demande d'approbation d'outil.
async function finishRun(label, maxMs) {
  const deadline = Date.now() + maxMs;
  let idleCount = 0;
  while (Date.now() < deadline) {
    if (await handleApprovalIfOpen(label)) {
      idleCount = 0;
      continue;
    }
    const stopVisible = await page.locator(T('stop-btn')).isVisible().catch(() => false);
    if (!stopVisible) {
      const ph = norm(await page.locator(T('composer-input')).getAttribute('placeholder').catch(() => ''));
      if (ph.includes('écrivez un message')) {
        idleCount += 1;
        if (idleCount >= 3) return true;
      }
    } else {
      idleCount = 0;
    }
    await page.waitForTimeout(150);
  }
  await handleApprovalIfOpen(label).catch(() => {});
  return false;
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
    await shot(`reel-echec-${name.replace(/[^a-z0-9]+/gi, '-').toLowerCase().slice(0, 60)}.png`).catch(() => {});
  }
}

async function getConv(id) {
  return page.evaluate(async (cid) => window.desk.request('conversations.get', { id: cid }), id);
}

let newConvId = null;
let premierReponse = '';
let secondeReponse = '';

try {
  console.log(`Ollama : ${OLLAMA_URL} (modèle rana-local:latest), délai max ${DELAI_GENERATION_MS / 1000} s par génération.`);
  app = await electron.launch({
    executablePath,
    args: [ROOT],
    cwd: ROOT,
    env: {
      ...process.env,
      DESK_GPT_DEV: '0',
      DESK_GPT_DB: dbPath,
      DESK_GPT_AUDIT: auditPath,
      DESK_GPT_OLLAMA_URL: OLLAMA_URL,
      DESK_GPT_AUTOSTART_OLLAMA: '0',
      DESK_GPT_AUTO_CONTINUE: '0',
      DESK_GPT_NUM_PREDICT: '512',
      DESK_GPT_MAX_TOTAL_RUNTIME_S: '180',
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
  await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface', 'discussion seedée chargée', 20000);

  // ---------------------------------------------------------------- 1. Envoi réel
  console.log('Scénario 1 — Envoyer avec le vrai modèle');
  await step('une question simple dans une nouvelle discussion reçoit une réponse non vide enregistrée', async () => {
    await page.locator(T('new-chat')).click();
    await waitVisible(T('empty-state'));
    newConvId = await page.locator(`${T('conv-item')}.active`).getAttribute('data-id');
    assert(Boolean(newConvId), 'nouvelle discussion active');
    const question = 'Quelle est la capitale de la France ? Réponds en un mot.';
    await page.locator(T('composer-input')).fill(question);
    await waitFor(async () => await page.locator(T('send-btn')).isEnabled(), 'bouton Envoyer actif');
    const t0 = Date.now();
    await page.locator(T('send-btn')).click();
    await waitVisible(T('stop-btn'), 15000);
    const finished = await finishRun('envoi', DELAI_GENERATION_MS);
    const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
    assert(finished, `génération non terminée après ${elapsed} s`);
    await waitFor(async () => (await page.locator(T('message-user')).count()) === 1, '1 message utilisateur');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 1, '1 message assistant');
    await waitFor(async () => norm(await text(T('message-assistant'))).length > 0, 'réponse affichée');
    const conv = await getConv(newConvId);
    assert(conv.messages.length === 2, `${conv.messages.length} message(s) en base (2 attendus)`);
    assert(conv.messages[0].role === 'user' && conv.messages[0].content === question, 'question enregistrée');
    assert(conv.messages[1].role === 'assistant', 'réponse assistant en base');
    premierReponse = String(conv.messages[1].content || '').trim();
    assert(premierReponse.length > 0, 'réponse assistant vide');
    console.log(`      réponse (${elapsed} s, ${premierReponse.length} caractères) : ${premierReponse.replace(/\s+/g, ' ').slice(0, 180)}`);
    await shot('reel-01-envoi.png');
  });

  // ---------------------------------------------------------------- 2. Régénérer réel
  console.log('Scénario 2 — Régénérer avec le vrai modèle');
  await step('Régénérer remplace la réponse par une nouvelle génération non vide', async () => {
    assert(Boolean(newConvId), 'discussion créée au scénario 1');
    const t0 = Date.now();
    await page
      .locator(`${T('message-assistant')} .msg-action`, { hasText: /^Régénérer$/ })
      .last()
      .click();
    await waitVisible(T('stop-btn'), 15000);
    const finished = await finishRun('régénérer', DELAI_GENERATION_MS);
    const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
    assert(finished, `régénération non terminée après ${elapsed} s`);
    await waitFor(async () => (await page.locator(T('message-user')).count()) === 1, 'toujours 1 message utilisateur');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 1, 'toujours 1 message assistant');
    const conv = await getConv(newConvId);
    assert(conv.messages.length === 2, `${conv.messages.length} message(s) en base après régénération (2 attendus)`);
    assert(conv.messages[1].role === 'assistant', 'dernier message assistant en base');
    secondeReponse = String(conv.messages[1].content || '').trim();
    assert(secondeReponse.length > 0, 'nouvelle réponse assistant vide');
    console.log(`      nouvelle réponse (${elapsed} s, ${secondeReponse.length} caractères) : ${secondeReponse.replace(/\s+/g, ' ').slice(0, 180)}`);
    console.log(`      identique à la première : ${secondeReponse === premierReponse ? 'oui' : 'non'}`);
    await shot('reel-02-regenerer.png');
  });

  // ---------------------------------------------------------------- 3. Continuer réel
  console.log('Scénario 3 — Continuer le plan avec le vrai modèle');
  await step('Continuer sur la discussion seedée lance une vraie génération et enregistre la réponse', async () => {
    await page.locator(T('conv-item'), { hasText: /test interface/i }).first().click();
    await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface', 'retour sur la discussion de test');
    await waitVisible(T('plan-card'));
    await waitFor(async () => norm(await text(T('plan-count'))) === '1/3 étapes', 'plan 1/3 affiché');
    await waitVisible(T('plan-continue'));
    const before = await getConv(seedIds.conversation_id);
    assert(before.messages.length === 2, '2 messages seedés avant Continuer');
    const beforeDenied = deniedApprovals.length;
    const t0 = Date.now();
    await page.locator(T('plan-continue')).first().click();
    await waitVisible(T('stop-btn'), 15000);
    const finished = await finishRun('continuer', DELAI_GENERATION_MS + 60000);
    const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
    assert(finished, `génération Continuer non terminée après ${elapsed} s`);
    await waitFor(async () => (await page.locator(T('message-user')).count()) >= 2, 'message Continue ajouté');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) >= 2, 'réponse assistant ajoutée', 15000);
    const conv = await getConv(seedIds.conversation_id);
    assert(conv.messages.length >= 3, `${conv.messages.length} message(s) en base après Continuer (3 minimum)`);
    const newMsgs = conv.messages.slice(2);
    const userMsg = newMsgs.find((m) => m.role === 'user');
    assert(userMsg && norm(userMsg.content).startsWith('continue le plan'), 'consigne Continue enregistrée');
    const assistantMsg = [...newMsgs].reverse().find((m) => m.role === 'assistant');
    assert(assistantMsg, 'réponse assistant enregistrée après Continuer');
    const contenu = String(assistantMsg.content || '').trim();
    assert(contenu.length > 0, 'réponse assistant vide après Continuer');
    const meta = assistantMsg.meta || {};
    const tools = (meta.events || []).filter((e) => e.type === 'tool').map((e) => ({
      name: e.name,
      state: e.denied ? 'refusé' : e.ok ? 'ok' : 'échec',
      summary: String(e.summary || '').slice(0, 80),
    }));
    const planTxt = await text(T('plan-count')).catch(() => '?');
    console.log(`      durée ${elapsed} s, ${conv.messages.length} messages en base, plan affiché : ${planTxt}`);
    console.log(`      outils : ${tools.length ? JSON.stringify(tools) : 'aucun'}`);
    console.log(`      approbations refusées : ${deniedApprovals.length - beforeDenied}`);
    console.log(`      réponse : ${contenu.replace(/\s+/g, ' ').slice(0, 220)}`);
    await shot('reel-03-continuer.png');
  });

  // ---------------------------------------------------------------- 4. Intégrité
  console.log('Scénario 4 — intégrité du workspace et du bac à sable');
  await step('le vrai workspace est inchangé et la base de test contient les messages', async () => {
    const workspaceAfter = fingerprintWorkspace();
    assert(workspaceAfter === workspaceBefore, 'le contenu du workspace a changé pendant le test');
    const auditRaw = fs.existsSync(auditPath) ? fs.readFileSync(auditPath, 'utf8') : '';
    const events = auditRaw.split(/\r?\n/).filter((l) => l.trim()).map((l) => {
      try { return JSON.parse(l); } catch (_) { return {}; }
    });
    const decisions = events.filter((e) => e.event === 'approval_decision');
    assert(
      decisions.every((e) => e.approved === false || e.approved === true),
      'décisions d’approbation lisibles dans l’audit'
    );
    assert(
      events.some((e) => e.event === 'app_started'),
      'événement app_started dans l’audit de test'
    );
  });
} catch (err) {
  console.error('Erreur fatale du test UI réel :', err);
  results.push({ name: 'erreur fatale', ok: false, error: String(err && err.message ? err.message : err) });
} finally {
  try {
    if (app) await app.close();
  } catch (_) {
    // ignore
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
  console.log('\n================ RÉSUMÉ UI RÉEL (RANA 9B) ================');
  console.log(`Étapes réussies : ${results.length - failed.length}/${results.length}`);
  if (failed.length) {
    for (const f of failed) console.log(`  - ${f.name} : ${f.error}`);
    process.exitCode = 1;
  } else {
    console.log('Tous les contrôles UI réels sont passés.');
  }
  if (consoleErrors.length) {
    console.log('Messages console.error (informatif) :', consoleErrors.slice(0, 5));
  }
}
