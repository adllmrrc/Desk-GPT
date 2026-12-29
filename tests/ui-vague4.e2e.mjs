// Tests E2E des fonctions ajoutées (vague 4) dans la vraie fenêtre Electron.
//
// Couvre : discussion chargée avec plan/outil, recherche dans la discussion
// (Ctrl+F), palette de commandes (Ctrl+K), explorateur de fichiers, prompts
// enregistrés, import par glisser-déposer, actions de message (Rapport,
// Épingler, Modifier, Forker), édition du plan, réglages de l'en-tête
// (pas à pas, simulation, permissions) et modales (runs, audit, banc,
// prompt système).
//
// La base SQLite et le journal d'audit sont créés dans un dossier temporaire :
// la vraie base n'est pas touchée. Seul workspace/imports reçoit un fichier
// de test, supprimé à la fin.
//
// Usage : node tests/ui-vague4.e2e.mjs

import { _electron as electron } from 'playwright-core';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SHOTS = path.join(ROOT, 'tests', 'screenshots');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const PYTHON = path.join(ROOT, '.venv', 'Scripts', 'python.exe');
const IMPORTS_DIR = path.join(ROOT, 'workspace', 'imports');
const IMPORTED_FILE = path.join(IMPORTS_DIR, 'e2e-import.txt');
fs.mkdirSync(SHOTS, { recursive: true });

const importsExisted = fs.existsSync(IMPORTS_DIR);
const importsBefore = importsExisted ? new Set(fs.readdirSync(IMPORTS_DIR)) : new Set();

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), 'desk-ui-v4-'));
const dbPath = path.join(sandbox, 'desk.db');
const auditPath = path.join(sandbox, 'audit.jsonl');
const seed = spawnSync(fs.existsSync(PYTHON) ? PYTHON : 'python', [
  path.join(ROOT, 'tests', 'fixtures', 'seed_ui_db.py'),
  dbPath,
], { cwd: ROOT, encoding: 'utf8', timeout: 30000 });
if (seed.status !== 0) {
  console.error('Échec de la préparation de la base de test :', seed.stderr || seed.stdout);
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

// Les thèmes (Dark GPT notamment) affichent certains titres en majuscules via CSS.
function norm(value) {
  return String(value == null ? '' : value).replace(/\s+/g, ' ').trim().toLowerCase();
}

async function waitFor(fn, label, timeout = 8000) {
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

function visible(sel) {
  return page.locator(sel).first().isVisible();
}

async function waitVisible(sel, timeout = 6000) {
  await page.locator(sel).first().waitFor({ state: 'visible', timeout });
}

async function waitHidden(sel, timeout = 6000) {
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

async function step(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`  OK    ${name}`);
  } catch (err) {
    const message = (err && err.message) || String(err);
    results.push({ name, ok: false, error: message });
    console.log(`  ÉCHEC ${name} : ${message}`);
    await shot(`v4-echec-${name.replace(/[^a-z0-9]+/gi, '-').toLowerCase()}.png`).catch(() => {});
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

  // ---------------------------------------------------------------- 1. discussion de test
  console.log('Scénario 1 — discussion de test chargée');
  await step('la discussion de test s’affiche avec ses messages, son plan et son outil', async () => {
    await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface', 'titre de la discussion de test', 15000);
    await waitFor(async () => (await page.locator(T('message-user')).count()) === 1, '1 message utilisateur');
    await waitFor(async () => (await page.locator(T('message-assistant')).count()) === 1, '1 message assistant');
    await waitVisible(T('plan-card'));
    assert(norm(await text(T('plan-count'))) === '1/3 étapes', 'compteur du plan 1/3');
    assert((await page.locator(T('plan-step')).count()) === 3, '3 étapes de plan');
    assert((await page.locator(T('tool-item')).count()) === 1, '1 outil affiché');
    await waitVisible(T('plan-edit'));
    await waitVisible(T('plan-continue'));
    await shot('v4-01-seeded.png');
  });

  // ---------------------------------------------------------------- 2. recherche dans la discussion
  console.log('Scénario 2 — recherche dans la discussion (Ctrl+F)');
  await step('Ctrl+F ouvre la barre, « workspace » est surligné, flèches et fermeture marchent', async () => {
    await page.keyboard.press('Control+f');
    await waitVisible(T('find-bar'));
    await page.locator('#find-input').fill('workspace');
    await waitFor(
      async () => /^\d+\/\d+$/.test((await text('#find-count')).trim()) && (await page.locator('mark.find-hit').count()) >= 2,
      'occurrences surlignées'
    );
    const total = await page.locator('mark.find-hit').count();
    assert((await text('#find-count')).trim() === `1/${total}`, `compteur 1/${total}`);
    await page.locator('#find-next').click();
    await waitFor(async () => (await text('#find-count')).trim() === `2/${total}`, `occurrence 2/${total}`);
    await page.locator('#find-prev').click();
    await waitFor(async () => (await text('#find-count')).trim() === `1/${total}`, `retour occurrence 1/${total}`);
    await page.locator('#find-close').click();
    await waitHidden(T('find-bar'));
    await waitFor(async () => (await page.locator('mark.find-hit').count()) === 0, 'surlignage nettoyé');
  });

  // ---------------------------------------------------------------- 3. palette de commandes
  console.log('Scénario 3 — palette de commandes (Ctrl+K)');
  await step('Ctrl+K ouvre la palette, filtre, Échap ferme', async () => {
    await page.keyboard.press('Control+k');
    await waitVisible(T('palette-overlay'));
    await waitFor(async () => (await page.locator('.palette-item').count()) > 10, 'commandes listées');
    await page.locator(T('palette-input')).fill('introuvable-xyz');
    await waitFor(async () => (await text(T('palette-list'))).includes('Aucune commande trouvée.'), 'message aucune commande');
    await page.keyboard.press('Escape');
    await waitHidden(T('palette-overlay'));
  });
  await step('la recherche de la palette trouve la discussion passée et y mène', async () => {
    await page.keyboard.press('Control+k');
    await waitVisible(T('palette-overlay'));
    await page.locator(T('palette-input')).fill('vérifier');
    await waitFor(
      async () => (await page.locator('.palette-item').allInnerTexts()).some((t) => norm(t).includes('[test interface]')),
      'résultat de discussion dans la palette'
    );
    await page.locator('.palette-item', { hasText: /test interface/i }).first().click();
    await waitHidden(T('palette-overlay'));
    assert(norm(await text(T('chat-title'))) === 'test interface', 'discussion de test toujours active');
  });
  await step('Entrée exécute une commande de la palette (Journal d’audit)', async () => {
    await page.keyboard.press('Control+k');
    await waitVisible(T('palette-overlay'));
    await page.locator(T('palette-input')).fill('audit');
    await waitFor(
      async () =>
        (await page.locator('.palette-item').count()) >= 1 &&
        norm(await page.locator('.palette-item').first().innerText()).includes("journal d'audit"),
      'commande Journal d’audit'
    );
    await page.keyboard.press('Enter');
    await waitHidden(T('palette-overlay'));
    await waitVisible(T('audit-overlay'));
    await waitFor(async () => (await page.locator('.audit-item').count()) > 0, 'événements d’audit listés');
    await page.locator(T('audit-done')).click();
    await waitHidden(T('audit-overlay'));
  });

  // ---------------------------------------------------------------- 4. explorateur de fichiers
  console.log('Scénario 4 — explorateur de fichiers');
  await step('ouvrir les fichiers, créer un brouillon, naviguer dans un dossier, fermer', async () => {
    await page.locator(T('files-btn')).click();
    await waitVisible(T('files-overlay'));
    await waitFor(async () => (await page.locator(`${T('files-list')} .file-row`).count()) >= 1, 'fichiers listés');
    await page.locator('#files-new').click();
    await waitFor(async () => (await page.locator('#files-current').inputValue()).endsWith('nouveau.txt'), 'brouillon nouveau.txt');
    assert((await page.locator('#files-editor').inputValue()) === '', 'éditeur vide pour le brouillon');
    const dirs = page.locator(`${T('files-list')} .file-row.file-dir`);
    if (await dirs.count()) {
      const dirName = (await dirs.first().innerText()).replace(/^📁\s*/, '').trim();
      await dirs.first().click();
      await waitFor(async () => norm(await text('#files-state')).includes(`dossier : ${norm(dirName)}`), 'dossier ouvert');
      await page.locator('#files-up').click();
      await waitFor(async () => norm(await text('#files-state')) === 'dossier : .', 'retour au dossier racine');
    }
    await page.locator('#files-close').click();
    await waitHidden(T('files-overlay'));
  });

  // ---------------------------------------------------------------- 5. bibliothèque de prompts
  console.log('Scénario 5 — bibliothèque de prompts');
  await step('ajouter un prompt, l’utiliser, le supprimer', async () => {
    await page.locator(T('prompts-btn')).click();
    await waitVisible(T('prompts-overlay'));
    await waitFor(async () => norm(await text(T('prompts-list'))).includes('aucun prompt enregistré'), 'liste vide');
    await page.locator('#prompt-title').fill('Résumé E2E');
    await page.locator('#prompt-content').fill('Résume ce document en trois points.');
    await page.locator('#prompt-save').click();
    await waitFor(async () => norm(await text(T('prompts-list'))).includes('résumé e2e'), 'prompt listé');
    await waitToast('Prompt enregistré.');
    await page.locator(`${T('prompts-list')} button`, { hasText: /Utiliser/i }).first().click();
    await waitHidden(T('prompts-overlay'));
    assert(
      (await page.locator(T('composer-input')).inputValue()) === 'Résume ce document en trois points.',
      'prompt placé dans le composer'
    );
    await page.locator(T('composer-input')).fill('');
    await page.locator(T('prompts-btn')).click();
    await waitVisible(T('prompts-overlay'));
    await waitFor(async () => norm(await text(T('prompts-list'))).includes('résumé e2e'), 'prompt toujours listé');
    await page.locator(`${T('prompts-list')} button`, { hasText: /Supprimer/i }).first().click();
    await waitFor(async () => norm(await text(T('prompts-list'))).includes('aucun prompt enregistré'), 'prompt supprimé');
    await page.locator('#prompts-done').click();
    await waitHidden(T('prompts-overlay'));
  });

  // ---------------------------------------------------------------- 6. import par glisser-déposer
  console.log('Scénario 6 — import par glisser-déposer');
  await step('déposer un fichier l’importe dans workspace/imports et remplit le composer', async () => {
    await page.evaluate(() => {
      const dt = new DataTransfer();
      dt.items.add(new File(['Bonjour import E2E'], 'e2e-import.txt', { type: 'text/plain' }));
      window.__e2eDt = dt;
      window.dispatchEvent(new DragEvent('dragenter', { bubbles: true, cancelable: true, dataTransfer: dt }));
    });
    await waitVisible('#drop-overlay');
    const inspect = await page.evaluate(() => {
      window.__e2eDropInspect = null;
      window.addEventListener('drop', (e) => {
        window.__e2eDropInspect = {
          files: e.dataTransfer ? e.dataTransfer.files.length : -1,
          types: e.dataTransfer ? Array.from(e.dataTransfer.types || []) : [],
        };
      }, { once: true });
      window.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: window.__e2eDt }));
      delete window.__e2eDt;
      return window.__e2eDropInspect;
    });
    await waitHidden('#drop-overlay');
    try {
      await waitFor(
        async () => {
          const value = await page.locator(T('composer-input')).inputValue();
          return value.includes('Fichiers importés dans le workspace') && value.includes('imports/e2e-import.txt');
        },
        'mention du fichier importé'
      );
    } catch (err) {
      const toastText = await text(T('toast')).catch(() => '');
      throw new Error(`${err.message} (drop=${JSON.stringify(inspect)}, toast=« ${toastText} »)`);
    }
    await waitToast('1 fichier(s) importé(s)');
    assert(fs.existsSync(IMPORTED_FILE), 'fichier importé présent dans workspace/imports');
    assert(fs.readFileSync(IMPORTED_FILE, 'utf-8') === 'Bonjour import E2E', 'contenu importé correct');
    await page.locator(T('composer-input')).fill('');
  });

  // ---------------------------------------------------------------- 7. actions sur les messages
  console.log('Scénario 7 — actions sur les messages');
  await step('Rapport copie le rapport structuré dans le presse-papiers', async () => {
    const btn = page.locator(`${T('messages')} .msg-action`, { hasText: /^Rapport$/ }).first();
    await btn.click();
    await waitToast('Rapport copié.');
    const clip = await app.evaluate(({ clipboard }) => clipboard.readText());
    assert(clip.includes('# Rapport de run') && clip.includes('Vérifier le dossier workspace'), 'rapport dans le presse-papiers');
    await waitToast('Rapport copié.');
  });
  await step('Épingler puis désépingler le message assistant', async () => {
    await page.locator(`${T('message-assistant')} .msg-action`, { hasText: /^Épingler$/ }).first().click();
    await waitToast('Message épinglé');
    await waitFor(async () => (await page.locator(`${T('message-assistant')}.msg-pinned`).count()) === 1, 'message épinglé visuellement');
    await page.locator(`${T('message-assistant')} .msg-action`, { hasText: /^Désépingler$/ }).first().click();
    await waitToast('Message désépinglé.');
    await waitFor(async () => (await page.locator(`${T('message-assistant')}.msg-pinned`).count()) === 0, 'message désépinglé');
  });
  await step('Modifier un message : la modale s’ouvre préremplie, Annuler ne change rien', async () => {
    await page.locator(`${T('messages')} .msg-action`, { hasText: /^Modifier$/ }).first().click();
    await waitVisible(T('edit-msg-overlay'));
    assert(
      (await page.locator('#edit-msg-input').inputValue()) === "Peux-tu vérifier le dossier workspace s'il te plaît ?",
      'message prérempli'
    );
    await page.locator('#edit-msg-cancel').click();
    await waitHidden(T('edit-msg-overlay'));
    assert((await page.locator(T('message-user')).count()) === 1, 'message conservé');
  });
  await step('Forker duplique la discussion jusqu’au message', async () => {
    await page.locator(`${T('messages')} .msg-action`, { hasText: /^Forker$/ }).last().click();
    await waitToast("Discussion dupliquée jusqu'ici.");
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 2, '2 discussions après duplication');
    await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface (copie)', 'discussion dupliquée active');
    assert(
      (await page.locator(T('message-user')).count()) === 1 && (await page.locator(T('message-assistant')).count()) === 1,
      'messages copiés'
    );
  });
  await step('supprimer la copie ramène sur la discussion d’origine', async () => {
    await page.locator(T('delete-chat')).click();
    await waitVisible(T('confirm-overlay'));
    await page.locator(T('confirm-ok')).click();
    await waitHidden(T('confirm-overlay'));
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 1, 'copie supprimée');
    await waitFor(async () => norm(await text(T('chat-title'))) === 'test interface', 'discussion d’origine active');
    await waitToast('Discussion supprimée.');
  });

  // ---------------------------------------------------------------- 8. édition du plan
  console.log('Scénario 8 — édition du plan');
  await step('Modifier le plan : 4 étapes enregistrées et affichées', async () => {
    await page.locator(T('plan-edit')).first().click();
    await waitVisible(T('plan-edit-overlay'));
    assert((await page.locator('#plan-edit-input').inputValue()).split('\n').length === 3, '3 étapes préremplies');
    await page.locator('#plan-edit-input').fill('Lister le dossier\nVérifier les fichiers\nRésumer\nVérifier le résultat');
    await page.locator('#plan-edit-save').click();
    await waitHidden(T('plan-edit-overlay'));
    await waitToast('Plan enregistré.');
    await waitFor(async () => norm(await text(T('plan-count'))) === '1/4 étapes', 'plan affiché à 4 étapes');
    const plan = await page.evaluate(
      async (cid) => (await window.desk.request('plan.get', { conversation_id: cid })).plan,
      seedIds.conversation_id
    );
    assert(plan && plan.steps.length === 4 && plan.steps[3] === 'Vérifier le résultat', 'plan enregistré côté backend');
  });

  // ---------------------------------------------------------------- 9. réglages de l'en-tête
  console.log('Scénario 9 — réglages de l’en-tête');
  await step('Mode pas à pas : ON puis OFF', async () => {
    await page.locator(T('step-toggle')).click();
    await waitFor(async () => (await page.locator(T('step-toggle')).getAttribute('aria-pressed')) === 'true', 'pas à pas activé');
    assert(norm(await text('#step-label')) === 'on', 'libellé ON');
    await waitToast('Mode pas à pas activé');
    await page.locator(T('step-toggle')).click();
    await waitFor(async () => (await page.locator(T('step-toggle')).getAttribute('aria-pressed')) === 'false', 'pas à pas désactivé');
    assert(norm(await text('#step-label')) === 'off', 'libellé OFF');
    await waitToast('Mode pas à pas désactivé.');
  });
  await step('Mode simulation : ON puis OFF', async () => {
    await page.locator(T('sim-toggle')).click();
    await waitFor(async () => (await page.locator(T('sim-toggle')).getAttribute('aria-pressed')) === 'true', 'simulation activée');
    assert(norm(await text('#sim-label')) === 'simu on', 'libellé SIMU ON');
    await waitToast('Mode simulation activé');
    await page.locator(T('sim-toggle')).click();
    await waitFor(async () => (await page.locator(T('sim-toggle')).getAttribute('aria-pressed')) === 'false', 'simulation désactivée');
    assert(norm(await text('#sim-label')) === 'simu off', 'libellé SIMU OFF');
    await waitToast('Mode simulation désactivé.');
  });
  await step('Permissions : MANUEL → AUTO → LECTURE → MANUEL', async () => {
    const label = async () => norm(await text('#mode-label'));
    await waitFor(async () => (await label()) === 'manuel', 'mode manuel au départ');
    await page.locator(T('mode-toggle')).click();
    await waitFor(async () => (await label()) === 'auto', 'mode auto');
    await page.locator(T('mode-toggle')).click();
    await waitFor(async () => (await label()) === 'lecture', 'mode lecture');
    await page.locator(T('mode-toggle')).click();
    await waitFor(async () => (await label()) === 'manuel', 'retour manuel');
  });

  // ---------------------------------------------------------------- 10. modales
  console.log('Scénario 10 — modales historique, audit, banc, prompt système');
  await step('Historique des runs : ouverture, rafraîchissement, fermeture', async () => {
    await page.locator(T('runs-btn')).click();
    await waitVisible(T('runs-overlay'));
    await waitFor(async () => (await text(T('runs-list'))).trim().length > 0, 'contenu de l’historique');
    await page.locator(T('runs-refresh')).click();
    await page.locator(T('runs-close')).click();
    await waitHidden(T('runs-overlay'));
  });
  await step('Journal d’audit : filtre par événement puis fermeture', async () => {
    await page.locator(T('audit-btn')).click();
    await waitVisible(T('audit-overlay'));
    await waitFor(async () => (await page.locator('.audit-item').count()) > 0, 'événements affichés');
    await page.locator(T('audit-event')).fill('app_started');
    await page.locator(T('audit-refresh')).click();
    await waitFor(async () => {
      const items = await page.locator('.audit-item').allInnerTexts();
      return items.length > 0 && items.every((t) => norm(t).includes('app_started'));
    }, 'filtre app_started appliqué');
    await page.locator(T('audit-done')).click();
    await waitHidden(T('audit-overlay'));
  });
  await step('Diagnostic (banc) : ouverture et fermeture sans lancer', async () => {
    await page.locator(T('bench-btn')).click();
    await waitVisible(T('bench-overlay'));
    await waitFor(async () => await page.locator(T('bench-start')).isEnabled(), 'bouton Lancer actif');
    await page.locator(T('bench-close')).click();
    await waitHidden(T('bench-overlay'));
  });
  await step('Prompt système : lecture, copie, fermeture sans modifier', async () => {
    await page.locator(T('system-prompt-btn')).click();
    await waitVisible(T('system-prompt-overlay'));
    await waitFor(async () => (await page.locator(T('system-prompt-content')).inputValue()).length > 100, 'prompt chargé');
    const content = await page.locator(T('system-prompt-content')).inputValue();
    await page.locator(T('system-prompt-copy')).click();
    await waitFor(async () => norm(await text('#system-prompt-success')).includes('prompt copié'), 'confirmation de copie');
    const clip = await app.evaluate(({ clipboard }) => clipboard.readText());
    assert(clip === content, 'presse-papiers identique au prompt affiché');
    await page.locator(T('system-prompt-cancel')).click();
    await page.locator(T('system-prompt-close')).click();
    await waitHidden(T('system-prompt-overlay'));
  });

  // ---------------------------------------------------------------- 11. nettoyage
  console.log('Scénario 11 — nettoyage');
  await step('suppression de la discussion de test et état vide', async () => {
    await page.locator(T('delete-chat')).click();
    await waitVisible(T('confirm-overlay'));
    await page.locator(T('confirm-ok')).click();
    await waitHidden(T('confirm-overlay'));
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 0, 'plus aucune discussion');
    await waitVisible(T('empty-state'));
    const state = await page.evaluate(async () => {
      const convs = await window.desk.request('conversations.list', {});
      const prompts = await window.desk.request('prompts.list', {});
      return { convs: convs.length, prompts: (prompts.prompts || []).length };
    });
    assert(state.convs === 0, `${state.convs} discussion(s) restante(s)`);
    assert(state.prompts === 0, `${state.prompts} prompt(s) restant(s)`);
  });
} catch (err) {
  console.error('Erreur fatale du test UI vague 4 :', err);
  results.push({ name: 'erreur fatale', ok: false, error: String(err && err.message ? err.message : err) });
} finally {
  try {
    if (app) await app.close();
  } catch (_) {
    // ignore
  }
  try {
    if (fs.existsSync(IMPORTS_DIR)) {
      for (const name of fs.readdirSync(IMPORTS_DIR)) {
        if (/^e2e-import(-\d+)?\.txt$/.test(name) && !importsBefore.has(name)) {
          fs.rmSync(path.join(IMPORTS_DIR, name), { force: true });
        }
      }
      if (!importsExisted && fs.readdirSync(IMPORTS_DIR).length === 0) fs.rmdirSync(IMPORTS_DIR);
    }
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
  console.log('\n================ RÉSUMÉ UI VAGUE 4 ================');
  console.log(`Étapes réussies : ${results.length - failed.length}/${results.length}`);
  if (failed.length) {
    for (const f of failed) console.log(`  - ${f.name} : ${f.error}`);
    if (pageErrors.length) console.log('Erreurs page :', pageErrors);
    process.exitCode = 1;
  } else {
    console.log('Tous les contrôles UI vague 4 sont passés.');
  }
  if (consoleErrors.length) {
    console.log('Messages console.error (informatif) :', consoleErrors.slice(0, 5));
  }
}
