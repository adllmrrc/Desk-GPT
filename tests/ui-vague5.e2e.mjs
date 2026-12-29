// Tests E2E vague 5 : boutons qui lancent une vraie génération et fichiers.
//
// Couvre dans la vraie fenêtre Electron :
//  - Continuer du plan (clic -> génération -> plan coché)
//  - Régénérer (suppression de la réponse -> nouvelle génération)
//  - envoi d'un message dans une nouvelle discussion
//  - export Markdown d'une discussion (téléchargement réel intercepté)
//  - prompt système : import TXT, export TXT, Annuler (sans Enregistrer)
//
// Un faux serveur Ollama local (port temporaire) répond en flux NDJSON :
// la génération est rapide et déterministe, et le vrai modèle n'est pas
// sollicité. La base SQLite, l'audit et les téléchargements sont dans un
// dossier temporaire : la vraie base et les vrais fichiers ne sont pas touchés.
//
// Usage : node tests/ui-vague5.e2e.mjs

import { _electron as electron } from 'playwright-core';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SHOTS = path.join(ROOT, 'tests', 'screenshots');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const PYTHON = path.join(ROOT, '.venv', 'Scripts', 'python.exe');
fs.mkdirSync(SHOTS, { recursive: true });

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), 'desk-ui-v5-'));
const dbPath = path.join(sandbox, 'desk.db');
const auditPath = path.join(sandbox, 'audit.jsonl');
const downloadsDir = path.join(sandbox, 'downloads');
fs.mkdirSync(downloadsDir, { recursive: true });

const PROMPT_FILES = [
  'backend/system_prompt.txt',
  'backend/system_prompt.txt.nexus-omega.original',
  'backend/system_prompt.txt.previous',
  'backend/system_prompt_dark.txt',
  'backend/system_prompt_dark.txt.nexus-omega.original',
  'backend/system_prompt_dark.txt.previous',
].map((p) => path.join(ROOT, p));

function hashIfExists(file) {
  try {
    if (!fs.existsSync(file)) return null;
    return createHash('sha256').update(fs.readFileSync(file)).digest('hex');
  } catch (_) {
    return null;
  }
}

const promptHashesBefore = Object.fromEntries(PROMPT_FILES.map((f) => [f, hashIfExists(f)]));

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
      setTimeout(sendNext, 220);
      return;
    }
    res.write(JSON.stringify({
      model: 'rana-local:latest',
      created_at: new Date().toISOString(),
      message: { role: 'assistant', content: '' },
      done: true,
      done_reason: 'stop',
      prompt_eval_count: 42,
      eval_count: 24,
      total_duration: 900000000,
      eval_duration: 600000000,
      prompt_eval_duration: 150000000,
    }) + '\n');
    res.end();
  };
  setTimeout(sendNext, 700);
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
      let scenario = 'other';
      if (userText.includes('phrase de test')) scenario = 'send';
      else if (userText.includes('Continue le plan')) scenario = 'continue';
      const prior = stub.chatCalls.filter((c) => c.scenario === scenario).length;
      stub.chatCalls.push({ scenario, prior, at: Date.now() });
      let reply = 'Réponse simulée.';
      if (scenario === 'continue') {
        reply = prior === 0
          ? 'Plan repris : les trois étapes sont terminées et cochées.'
          : 'Réponse régénérée : le plan est de nouveau terminé et coché.';
      } else if (scenario === 'send') {
        reply = prior === 0
          ? 'Voici la réponse du moteur simulé pour le test d’envoi.'
          : 'Seconde réponse simulée.';
      }
      streamReply(res, reply);
    });
    return;
  }
  json({ error: 'not found' }, 404);
});

await new Promise((resolve) => stubServer.listen(0, '127.0.0.1', resolve));
stubPort = stubServer.address().port;

// --------------------------------------------------------------------------- base de test
const seed = spawnSync(fs.existsSync(PYTHON) ? PYTHON : 'python', [
  path.join(ROOT, 'tests', 'fixtures', 'seed_ui_db.py'),
  dbPath,
], { cwd: ROOT, encoding: 'utf8', timeout: 30000 });
if (seed.status !== 0) {
  console.error('Échec de la préparation de la base de test :', seed.stderr || seed.stdout);
  stubServer.close();
  process.exit(1);
}
const seedIds = JSON.parse(String(seed.stdout || '{}').trim().split(/\r?\n/).pop());

const results = [];
let page;
let app;
let pageErrors = [];
let consoleErrors = [];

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

async function waitToast(expected) {
  await waitVisible(T('toast'));
  if (expected) {
    await waitFor(async () => (await text(T('toast'))).includes(expected), `toast « ${expected} »`);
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

async function waitRunFinished() {
  await waitHidden(T('stop-btn'), 15000);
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
    await shot(`v5-echec-${name.replace(/[^a-z0-9]+/gi, '-').toLowerCase().slice(0, 60)}.png`).catch(() => {});
  }
}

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

  // ---------------------------------------------------------------- 1. état de départ
  console.log('Scénario 1 — discussion de test chargée');
  await step('la discussion de test s’affiche avec son plan 1/3 et le bouton Continuer', async () => {
    await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface', 'titre de la discussion de test', 15000);
    await waitFor(async () => (await page.locator(T('message-user')).count()) === 1, '1 message utilisateur');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 1, '1 message assistant');
    await waitVisible(T('plan-card'));
    assert(norm(await text(T('plan-count'))) === '1/3 étapes', 'compteur du plan 1/3');
    await waitVisible(T('plan-continue'));
    await shot('v5-01-seeded.png');
  });

  // ---------------------------------------------------------------- 2. Continuer du plan
  console.log('Scénario 2 — Continuer du plan (génération réelle simulée)');
  await step('Continuer envoie la consigne, affiche la génération en cours puis la réponse et coche le plan', async () => {
    const before = stub.chatCalls.length;
    await page.locator(T('plan-continue')).first().click();
    await waitVisible(T('stop-btn'), 5000);
    await waitRunFinished();
    await waitFor(async () => (await page.locator(T('message-user')).count()) === 2, '2 messages utilisateur');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 2, '2 messages assistant');
    const lastAssistant = page.locator(T('message-assistant')).last();
    await waitFor(
      async () => norm(await lastAssistant.innerText()).includes('plan repris : les trois étapes sont terminées et cochées'),
      'réponse du plan affichée'
    );
    assert(
      norm(await page.locator(T('message-user')).last().innerText()).includes('continue le plan là où il s'),
      'message utilisateur « Continue le plan » ajouté'
    );
    assert(norm(await lastAssistant.locator(T('plan-count')).innerText()) === '3/3 étapes', 'plan coché à 3/3');
    assert((await lastAssistant.locator(T('plan-continue')).count()) === 0, 'bouton Continuer retiré du plan terminé');
    assert(stub.chatCalls.length === before + 1, 'un appel au moteur simulé');
    assert(stub.chatCalls[stub.chatCalls.length - 1].scenario === 'continue', 'consigne « Continue le plan » envoyée');
    const conv = await page.evaluate(
      async (cid) => window.desk.request('conversations.get', { id: cid }),
      seedIds.conversation_id
    );
    assert(conv.messages.length === 4, `${conv.messages.length} message(s) en base (4 attendus)`);
    const lastMsg = conv.messages[conv.messages.length - 1];
    assert(lastMsg.role === 'assistant', 'dernier message assistant en base');
    assert(lastMsg.meta && lastMsg.meta.plan && lastMsg.meta.plan.done === 3, 'plan done=3 enregistré avec la réponse');
    assert(lastMsg.meta.session_summary, 'résumé de session présent');
    await shot('v5-02-continue.png');
  });

  // ---------------------------------------------------------------- 3. Régénérer
  console.log('Scénario 3 — Régénérer une réponse');
  await step('Régénérer remplace la dernière réponse par une nouvelle génération', async () => {
    const before = stub.chatCalls.length;
    await page
      .locator(`${T('message-assistant')} .msg-action`, { hasText: /^Régénérer$/ })
      .last()
      .click();
    await waitVisible(T('stop-btn'), 5000);
    await waitRunFinished();
    await waitFor(
      async () => norm(await page.locator(T('message-assistant')).last().innerText()).includes('réponse régénérée : le plan est de nouveau terminé'),
      'nouvelle réponse affichée'
    );
    assert((await page.locator(T('message-user')).count()) === 2, 'toujours 2 messages utilisateur');
    assert((await page.locator(T('message-assistant')).count()) === 2, 'toujours 2 messages assistant');
    const allText = norm(await text(T('messages')));
    assert(!allText.includes('plan repris : les trois étapes'), 'ancienne réponse retirée de l’interface');
    assert(allText.includes('plan est de nouveau terminé'), 'nouvelle réponse présente');
    assert(stub.chatCalls.length === before + 1, 'un nouvel appel au moteur simulé');
    const conv = await page.evaluate(
      async (cid) => window.desk.request('conversations.get', { id: cid }),
      seedIds.conversation_id
    );
    assert(conv.messages.length === 4, '4 messages en base après régénération');
    assert(
      conv.messages[conv.messages.length - 1].content.includes('Réponse régénérée'),
      'nouvelle réponse enregistrée en base'
    );
    await shot('v5-03-regenerate.png');
  });

  // ---------------------------------------------------------------- 4. Envoi d'un message
  console.log('Scénario 4 — Envoi d’un message dans une nouvelle discussion');
  let newConvId = null;
  await step('Nouvelle discussion, saisie puis clic sur Envoyer : réponse affichée et enregistrée', async () => {
    const before = stub.chatCalls.length;
    await page.locator(T('new-chat')).click();
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 2, '2 discussions');
    await waitVisible(T('empty-state'));
    newConvId = await page.locator(`${T('conv-item')}.active`).getAttribute('data-id');
    assert(Boolean(newConvId), 'nouvelle discussion active');
    await page.locator(T('composer-input')).fill('Donne-moi une phrase de test.');
    await waitFor(async () => await page.locator(T('send-btn')).isEnabled(), 'bouton Envoyer actif');
    await page.locator(T('send-btn')).click();
    await waitVisible(T('stop-btn'), 5000);
    await waitRunFinished();
    await waitFor(async () => (await page.locator(T('message-user')).count()) === 1, '1 message utilisateur');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 1, '1 message assistant');
    await waitFor(
      async () => norm(await text(T('message-assistant'))).includes('voici la réponse du moteur simulé pour le test d’envoi'),
      'réponse affichée'
    );
    assert((await page.locator(T('composer-input')).inputValue()) === '', 'composer vidé après envoi');
    assert(stub.chatCalls.length === before + 1, 'un appel au moteur simulé');
    assert(stub.chatCalls[stub.chatCalls.length - 1].scenario === 'send', 'message envoyé au moteur');
    const conv = await page.evaluate(
      async (cid) => window.desk.request('conversations.get', { id: cid }),
      newConvId
    );
    assert(conv.messages.length === 2, '2 messages en base');
    assert(conv.messages[0].role === 'user' && conv.messages[0].content === 'Donne-moi une phrase de test.', 'message utilisateur en base');
    assert(conv.messages[1].role === 'assistant' && conv.messages[1].content.includes('moteur simulé'), 'réponse assistant en base');
    await shot('v5-04-send.png');
  });

  // ---------------------------------------------------------------- 5. Export Markdown
  console.log('Scénario 5 — Export Markdown de la discussion');
  await step('le bouton d’export télécharge un fichier .md avec le titre et les messages', async () => {
    await page.locator(T('conv-item'), { hasText: /test interface/i }).first().click();
    await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface', 'retour sur la discussion de test');
    await waitFor(async () => await page.locator(T('export-chat')).isEnabled(), 'bouton export actif');
    await page.locator(T('export-chat')).click();
    await waitToast('Discussion exportée en Markdown.');
    const file = await waitDownload(/^discussion-\d{12}\.md$/, 'fichier Markdown téléchargé');
    const content = fs.readFileSync(file, 'utf8');
    assert(content.startsWith('# Test interface'), 'titre de la discussion en tête du fichier');
    assert(content.includes('## Vous'), 'section utilisateur présente');
    assert(content.includes('Continue le plan là où il s’est arrêté') || content.includes("Continue le plan là où il s'est arrêté"), 'message utilisateur présent');
    assert(content.includes('Réponse régénérée : le plan est de nouveau terminé et coché.'), 'réponse assistant régénérée présente');
    assert(!content.includes('Plan repris : les trois étapes'), 'ancienne réponse absente du fichier');
    await shot('v5-05-export-md.png');
  });

  // ---------------------------------------------------------------- 6. Prompt système
  console.log('Scénario 6 — Prompt système : import TXT, export TXT, Annuler');
  await step('Importer un TXT remplit l’éditeur, l’export TXT le télécharge, Annuler restaure le prompt', async () => {
    const importPath = path.join(sandbox, 'prompt-e2e.txt');
    const importedText = 'Instructions importées par le test E2E.\nRéponds toujours en une phrase courte.\n';
    fs.writeFileSync(importPath, importedText, 'utf8');

    await page.locator(T('system-prompt-btn')).click();
    await waitVisible(T('system-prompt-overlay'));
    await waitFor(async () => (await page.locator(T('system-prompt-content')).inputValue()).length > 100, 'prompt chargé');
    const originalContent = await page.locator(T('system-prompt-content')).inputValue();
    const restoreDisabledBefore = await page.locator(T('system-prompt-restore')).isDisabled();
    assert(await page.locator(T('system-prompt-save')).isDisabled(), 'Enregistrer désactivé sans modification');

    const chooserPromise = page.waitForEvent('filechooser', { timeout: 10000 });
    await page.locator(T('system-prompt-import')).click();
    const chooser = await chooserPromise;
    await chooser.setFiles(importPath);

    await waitFor(
      async () => (await page.locator(T('system-prompt-content')).inputValue()) === importedText,
      'contenu importé dans l’éditeur'
    );
    assert(
      norm(await text(T('system-prompt-counter'))) === norm(`${importedText.length} caractère(s)`),
      'compteur de caractères mis à jour'
    );
    assert(await page.locator(T('system-prompt-save')).isEnabled(), 'Enregistrer actif après import');
    assert(await page.locator(T('system-prompt-restore')).isEnabled(), 'Restaurer actif après import');
    await shot('v5-06-prompt-import.png');

    await page.locator(T('system-prompt-export')).click();
    await waitFor(
      async () => norm(await text('#system-prompt-success')).includes('prompt exporté en txt'),
      'confirmation export TXT'
    );
    const exported = await waitDownload(/^system_prompt\.txt$/, 'fichier TXT du prompt téléchargé');
    assert(fs.readFileSync(exported, 'utf8') === importedText, 'fichier TXT identique au contenu importé');

    await page.locator(T('system-prompt-cancel')).click();
    await waitFor(
      async () => (await page.locator(T('system-prompt-content')).inputValue()) === originalContent,
      'prompt original restauré par Annuler'
    );
    assert(await page.locator(T('system-prompt-save')).isDisabled(), 'Enregistrer désactivé après Annuler');
    assert(
      (await page.locator(T('system-prompt-restore')).isDisabled()) === restoreDisabledBefore,
      'état de Restaurer identique à l’ouverture après Annuler'
    );
    await page.locator(T('system-prompt-close')).click();
    await waitHidden(T('system-prompt-overlay'));
  });

  // ---------------------------------------------------------------- 7. nettoyage / vérifications
  console.log('Scénario 7 — vérifications finales');
  await step('aucun fichier de prompt du projet modifié et appels simulés conformes', async () => {
    for (const file of PROMPT_FILES) {
      const after = hashIfExists(file);
      assert(after === promptHashesBefore[file], `${path.basename(file)} modifié par le test`);
    }
    const scenarios = stub.chatCalls.map((c) => c.scenario).join(',');
    assert(scenarios === 'continue,continue,send', `appels simulés inattendus : ${scenarios}`);
    const downloads = await app.evaluate(() => globalThis.__e2eDownloads || []);
    assert(downloads.length === 2, `${downloads.length} téléchargement(s) intercepté(s) (2 attendus)`);
  });
} catch (err) {
  console.error('Erreur fatale du test UI vague 5 :', err);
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
  try {
    fs.rmSync(sandbox, { recursive: true, force: true });
  } catch (_) {
    // ignore
  }
  if (pageErrors.length) {
    results.push({ name: 'erreurs JavaScript de la page', ok: false, error: pageErrors.join(' | ') });
  }
  const failed = results.filter((r) => !r.ok);
  console.log('\n================ RÉSUMÉ UI VAGUE 5 ================');
  console.log(`Étapes réussies : ${results.length - failed.length}/${results.length}`);
  if (failed.length) {
    for (const f of failed) console.log(`  - ${f.name} : ${f.error}`);
    if (pageErrors.length) console.log('Erreurs page :', pageErrors);
    process.exitCode = 1;
  } else {
    console.log('Tous les contrôles UI vague 5 sont passés.');
  }
  if (consoleErrors.length) {
    console.log('Messages console.error (informatif) :', consoleErrors.slice(0, 5));
  }
}
