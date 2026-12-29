// Tests E2E de l'interface Desk GPT dans la vraie fenêtre Electron.
//
// - Les clics, saisies et modales sont pilotés dans la fenêtre réelle (Playwright).
// - Le backend Python réel est utilisé (vraies conversations, vraie mémoire).
// - Les événements rares (erreur du moteur, arrêt en cours, demande de
//   confirmation) sont injectés par le processus principal Electron via
//   `webContents.send('backend:event', ...)` pour tester les réactions de
//   l'interface sans attendre le modèle. Les tests avec le vrai modèle sont
//   dans `tests/buggy_moyenne.e2e.mjs`.
//
// Usage : node tests/ui.e2e.mjs

import { _electron as electron } from 'playwright-core';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SHOTS = path.join(ROOT, 'tests', 'screenshots');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
fs.mkdirSync(SHOTS, { recursive: true });

const results = [];
let page;
let app;
let activeId = null;

const T = (id) => `[data-testid="${id}"]`;

function assert(cond, message) {
  if (!cond) throw new Error(message);
}

// Les thèmes (Dark GPT notamment) affichent certains titres en majuscules via CSS :
// on compare le texte rendu sans tenir compte de la casse ni des espaces multiples.
function norm(value) {
  return String(value == null ? '' : value).replace(/\s+/g, ' ').trim().toLowerCase();
}

async function waitFor(fn, label, timeout = 6000) {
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

async function sendEvent(ev) {
  await app.evaluate(({ BrowserWindow }, event) => {
    const w = BrowserWindow.getAllWindows()[0];
    if (!w) throw new Error('Fenêtre introuvable');
    w.webContents.send('backend:event', event);
  }, ev);
}

async function waitAppReady() {
  // Nouvelle interface : écran de démarrage (≈3 s, passable) puis volets ouverts.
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

async function waitToast(expected) {
  await waitVisible(T('toast'));
  if (expected) {
    await waitFor(async () => (await text(T('toast'))).includes(expected), `toast « ${expected} »`);
  }
}

async function closeAnyModal() {
  for (let i = 0; i < 3; i += 1) {
    const open = await page.evaluate(() => {
      const ids = ['confirm-overlay', 'rename-overlay', 'memory-overlay'];
      return ids.filter((id) => {
        const el = document.querySelector(`[data-testid="${id}"]`);
        return el && !el.classList.contains('hidden');
      }).length;
    });
    if (!open) break;
    await page.keyboard.press('Escape');
    await page.waitForTimeout(120);
  }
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
    await shot(`echec-${name.replace(/[^a-z0-9]+/gi, '-').toLowerCase()}.png`).catch(() => {});
    await closeAnyModal().catch(() => {});
  }
}

function slug(name) {
  return name.replace(/[^a-z0-9]+/gi, '-').toLowerCase();
}

// --------------------------------------------------------------------------- lancement
app = await electron.launch({
  executablePath,
  args: [ROOT],
  cwd: ROOT,
  env: { ...process.env, DESK_GPT_DEV: '0' },
  timeout: 60000,
});

let pageErrors = [];
const consoleErrors = [];
try {
  page = await app.firstWindow({ timeout: 30000 });
  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  await page.waitForSelector(T('composer-input'), { timeout: 15000 });
  await waitAppReady();
  await page.setViewportSize({ width: 1360, height: 900 }).catch(() => {});

  // Nettoyage de sécurité des données de test d'une exécution précédente.
  await page.evaluate(async () => {
    const convs = await window.desk.request('conversations.list', {});
    for (const c of convs) await window.desk.request('conversations.delete', { id: c.id });
    const mems = await window.desk.request('memory.list', {});
    if (mems.length) await window.desk.request('memory.clear', {});
  });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForSelector(T('composer-input'), { timeout: 15000 });
  await waitAppReady();

  // ---------------------------------------------------------------- 1. état initial
  console.log('Scénario 1 — état initial et statut');
  await step('statut « Modèle prêt » affiché (Ollama réel)', async () => {
    await waitFor(
      async () => (await text('#title-status-text')).trim() === 'Modèle prêt',
      'badge Modèle prêt',
      20000
    );
    assert((await text('#server-title')).includes('RANA 9B prêt'), 'titre serveur inattendu');
    assert(
      (await page.locator(T('server-status')).locator('.status-dot').getAttribute('class')).includes('ok'),
      'pastille de statut pas verte'
    );
  });
  await step('état vide : 4 suggestions, aucune discussion', async () => {
    await waitVisible(T('empty-state'));
    assert((await page.locator('.suggestion').count()) === 4, '4 suggestions attendues');
    assert((await text(T('conversation-list'))).includes('Aucune discussion'), 'liste vide attendue');
    assert(await page.locator(T('send-btn')).isDisabled(), 'Envoyer doit être désactivé sans texte');
    assert(await page.locator(T('rename-chat')).isDisabled(), 'Renommer doit être désactivé sans discussion');
    assert(await page.locator(T('delete-chat')).isDisabled(), 'Supprimer doit être désactivé sans discussion');
    await shot('01-empty.png');
  });

  // ---------------------------------------------------------------- 2. suggestions
  console.log('Scénario 2 — boutons de suggestion');
  await step('les 4 suggestions remplissent le composer sans envoyer', async () => {
    const buttons = page.locator('.suggestion');
    const n = await buttons.count();
    assert(n === 4, `4 suggestions attendues, trouvé ${n}`);
    for (let i = 0; i < n; i += 1) {
      const btn = buttons.nth(i);
      const suggest = await btn.getAttribute('data-suggest');
      assert(Boolean(suggest), 'data-suggest manquant');
      await btn.click();
      await waitFor(
        async () => (await page.locator(T('composer-input')).inputValue()) === suggest,
        `suggestion ${i + 1} recopiée`
      );
      assert(await page.locator(T('send-btn')).isEnabled(), 'Envoyer doit s’activer avec du texte');
      assert((await page.locator(T('message-user')).count()) === 0, 'aucun message ne doit être envoyé');
      if (i === 0) await shot('02-suggestion.png');
      await page.locator(T('composer-input')).fill('');
      await waitFor(async () => await page.locator(T('send-btn')).isDisabled(), 'Envoyer désactivé après effacement');
    }
    await page.locator('.suggestion').first().click();
    await waitFor(async () => (await page.locator(T('composer-input')).inputValue()).length > 20, 'suggestion remplie');
    await page.locator(T('composer-input')).fill('');
  });

  // ---------------------------------------------------------------- 3. nouvelle discussion + renommage
  console.log('Scénario 3 — nouvelle discussion et renommage');
  await step('Nouvelle discussion crée et active une discussion', async () => {
    await page.locator(T('new-chat')).click();
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 1, '1 discussion');
    assert(norm(await text(T('chat-title'))) === 'nouvelle discussion', 'titre par défaut attendu');
    assert(await page.locator(T('rename-chat')).isEnabled(), 'Renommer actif');
    assert(await page.locator(T('delete-chat')).isEnabled(), 'Supprimer actif');
    await waitVisible(T('empty-state'));
    activeId = await page.locator(`${T('conv-item')}.active`).getAttribute('data-id');
    assert(Boolean(activeId), 'identifiant de discussion introuvable');
  });

  await step('modale de renommage : Échap ferme sans modifier', async () => {
    await page.locator(T('rename-chat')).click();
    await waitVisible(T('rename-overlay'));
    assert((await page.locator(T('rename-input')).inputValue()) === 'Nouvelle discussion', 'titre prérempli');
    await page.keyboard.press('Escape');
    await waitHidden(T('rename-overlay'));
    assert(norm(await text(T('chat-title'))) === 'nouvelle discussion', 'titre inchangé après Échap');
  });

  await step('renommage par le bouton du header (Enregistrer)', async () => {
    await page.locator(T('rename-chat')).click();
    await waitVisible(T('rename-overlay'));
    await page.locator(T('rename-input')).fill('Calcul de moyenne');
    await page.locator(T('rename-save')).click();
    await waitHidden(T('rename-overlay'));
    await waitFor(async () => norm(await text(T('chat-title'))) === 'calcul de moyenne', 'titre du header');
    await waitToast('Discussion renommée.');
    assert(
      norm(await page.locator(`${T('conv-item')} .conv-title`).first().innerText()) === 'calcul de moyenne',
      'titre dans la liste'
    );
    await shot('03-renamed.png');
  });

  await step('renommage par la liste : Annuler ne change rien, Entrée enregistre', async () => {
    const item = page.locator(T('conv-item')).first();
    await item.hover();
    await item.locator(T('conv-rename')).click();
    await waitVisible(T('rename-overlay'));
    assert((await page.locator(T('rename-input')).inputValue()) === 'Calcul de moyenne', 'titre prérempli depuis la liste');
    await page.locator(T('rename-input')).fill('Titre abandonné');
    await page.locator(T('rename-cancel')).click();
    await waitHidden(T('rename-overlay'));
    assert(norm(await text(T('chat-title'))) === 'calcul de moyenne', 'titre inchangé après Annuler');
    await item.hover();
    await item.locator(T('conv-rename')).click();
    await waitVisible(T('rename-overlay'));
    await page.locator(T('rename-input')).fill('Calcul de moyenne');
    await page.locator(T('rename-input')).press('Enter');
    await waitHidden(T('rename-overlay'));
    await waitFor(async () => norm(await text(T('chat-title'))) === 'calcul de moyenne', 'titre après Entrée');
  });

  // ---------------------------------------------------------------- 4. recherche
  console.log('Scénario 4 — recherche de discussions');
  await step('création de 2 discussions supplémentaires puis recherche', async () => {
    // Créer "Discussion A" puis la renommer.
    await page.locator(T('new-chat')).click();
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 2, '2 discussions');
    await page.locator(T('rename-chat')).click();
    await waitVisible(T('rename-overlay'));
    await page.locator(T('rename-input')).fill('Discussion A');
    await page.locator(T('rename-save')).click();
    await waitHidden(T('rename-overlay'));
    await waitFor(async () => norm(await text(T('chat-title'))) === 'discussion a', 'titre Discussion A');
    // Créer "Recette de crêpes".
    await page.locator(T('new-chat')).click();
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 3, '3 discussions');
    await page.locator(T('rename-chat')).click();
    await waitVisible(T('rename-overlay'));
    await page.locator(T('rename-input')).fill('Recette de crêpes');
    await page.locator(T('rename-input')).press('Enter');
    await waitHidden(T('rename-overlay'));
    await waitFor(async () => norm(await text(T('chat-title'))) === 'recette de crêpes', 'titre Recette');

    // Recherche "moyenne" -> seule "Calcul de moyenne" reste.
    const search = page.locator(T('conversation-search'));
    await search.fill('moyenne');
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 1, '1 résultat pour « moyenne »');
    assert(
      norm(await page.locator(T('conv-item')).first().innerText()).includes('calcul de moyenne'),
      'résultat attendu Calcul de moyenne'
    );
    await shot('04-search.png');

    // Recherche sans résultat.
    await search.fill('introuvable-xyz');
    await waitFor(
      async () => (await page.locator(T('conversation-list')).innerText()).includes('Aucune discussion ne correspond'),
      'message aucun résultat'
    );
    assert((await page.locator(T('conv-item')).count()) === 0, 'aucun élément attendu');

    // Effacer la recherche -> les 3 discussions reviennent.
    await search.fill('');
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 3, '3 discussions après effacement');
  });

  // ---------------------------------------------------------------- 5. suppression de discussion
  console.log('Scénario 5 — suppression de discussion (Annuler, Échap, Confirmer)');
  await step('supprimer une discussion de la liste : Annuler puis Échap puis Confirmer', async () => {
    const target = page.locator(T('conv-item')).filter({ hasText: 'Discussion A' });
    await target.hover();
    await target.locator(T('conv-delete')).click();
    await waitVisible(T('confirm-overlay'));
    assert((await text('#confirm-title')).trim() === 'Supprimer cette discussion ?', 'titre de confirmation');
    assert((await text(T('confirm-ok'))).trim() === 'Supprimer', 'libellé du bouton Confirmer');
    assert((await text('#confirm-message')).includes('Discussion A'), 'message de confirmation');
    await shot('05-confirm-delete.png');

    await page.locator(T('confirm-cancel')).click();
    await waitHidden(T('confirm-overlay'));
    assert((await page.locator(T('conv-item')).count()) === 3, 'Annuler ne supprime pas');

    await target.hover();
    await target.locator(T('conv-delete')).click();
    await waitVisible(T('confirm-overlay'));
    await page.keyboard.press('Escape');
    await waitHidden(T('confirm-overlay'));
    assert((await page.locator(T('conv-item')).count()) === 3, 'Échap ne supprime pas');

    await target.hover();
    await target.locator(T('conv-delete')).click();
    await waitVisible(T('confirm-overlay'));
    await page.locator(T('confirm-ok')).click();
    await waitHidden(T('confirm-overlay'));
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 2, '2 discussions restantes');
    await waitToast('Discussion supprimée.');
    assert(norm(await text(T('conversation-list'))).includes('discussion a') === false, 'Discussion A supprimée');
  });

  await step('supprimer la discussion active par le bouton du header', async () => {
    assert(norm(await text(T('chat-title'))) === 'recette de crêpes', 'discussion active attendue');
    await page.locator(T('delete-chat')).click();
    await waitVisible(T('confirm-overlay'));
    assert((await text('#confirm-message')).includes('Recette de crêpes'), 'message attendu');
    await page.locator(T('confirm-cancel')).click();
    await waitHidden(T('confirm-overlay'));
    assert(norm(await text(T('chat-title'))) === 'recette de crêpes', 'Annuler conserve la discussion active');
    await page.locator(T('delete-chat')).click();
    await waitVisible(T('confirm-overlay'));
    await page.locator(T('confirm-ok')).click();
    await waitHidden(T('confirm-overlay'));
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 1, '1 discussion restante');
    await waitFor(async () => norm(await text(T('chat-title'))) === 'calcul de moyenne', 'sélection automatique');
    await waitToast('Discussion supprimée.');
    activeId = await page.locator(`${T('conv-item')}.active`).getAttribute('data-id');
    assert(Boolean(activeId), 'discussion active attendue');
  });

  // ---------------------------------------------------------------- 6. mémoire
  console.log('Scénario 6 — mémoire persistante');
  await step('ouvrir la mémoire, ajouter par bouton puis par Entrée, supprimer un souvenir', async () => {
    await page.locator(T('memory-btn')).click();
    await waitVisible(T('memory-overlay'));
    await waitVisible(T('memory-empty'));
    assert(await page.locator(T('memory-clear')).isDisabled(), 'Tout effacer désactivé quand vide');
    await page.locator(T('memory-input')).fill("Je m'appelle Chahine");
    await page.locator(T('memory-add-btn')).click();
    await waitFor(async () => (await page.locator(T('memory-item')).count()) === 1, '1 souvenir');
    await waitToast('Souvenir ajouté.');
    assert((await page.locator(T('memory-input')).inputValue()) === '', 'champ vidé après ajout');
    assert((await text(T('memory-count'))).trim() === '1', 'compteur mémoire = 1');
    await page.locator(T('memory-input')).fill('Mon éditeur préféré est VS Code');
    await page.locator(T('memory-input')).press('Enter');
    await waitFor(async () => (await page.locator(T('memory-item')).count()) === 2, '2 souvenirs');
    assert((await text(T('memory-count'))).trim() === '2', 'compteur mémoire = 2');
    await shot('06-memory.png');

    await page.locator(T('memory-item')).first().locator(T('memory-delete')).click();
    await waitFor(async () => (await page.locator(T('memory-item')).count()) === 1, '1 souvenir après suppression');
    await waitToast('Souvenir supprimé.');
    assert((await text(T('memory-count'))).trim() === '1', 'compteur mémoire = 1 après suppression');
  });

  await step('Tout effacer : Annuler puis Confirmer', async () => {
    await page.locator(T('memory-clear')).click();
    await waitVisible(T('confirm-overlay'));
    assert((await text('#confirm-title')).trim() === 'Effacer toute la mémoire ?', 'titre de confirmation mémoire');
    assert((await text(T('confirm-ok'))).trim() === 'Tout effacer', 'libellé Tout effacer');
    await page.locator(T('confirm-cancel')).click();
    await waitHidden(T('confirm-overlay'));
    assert((await page.locator(T('memory-item')).count()) === 1, 'Annuler conserve les souvenirs');

    await page.locator(T('memory-clear')).click();
    await waitVisible(T('confirm-overlay'));
    await page.locator(T('confirm-ok')).click();
    await waitHidden(T('confirm-overlay'));
    await waitVisible(T('memory-empty'));
    await waitToast('Mémoire effacée.');
    assert((await text(T('memory-count'))).trim() === '0', 'compteur mémoire = 0');
    assert(await page.locator(T('memory-clear')).isDisabled(), 'Tout effacer désactivé');
  });

  await step('fermeture de la modale mémoire : Échap, ×, Fermer, clic sur le fond', async () => {
    await page.locator(T('memory-input')).fill('Souvenir temporaire');
    await page.locator(T('memory-add-btn')).click();
    await waitFor(async () => (await page.locator(T('memory-item')).count()) === 1, 'souvenir temporaire ajouté');
    await page.keyboard.press('Escape');
    await waitHidden(T('memory-overlay'));
    assert((await text(T('memory-count'))).trim() === '1', 'souvenir conservé après Échap');

    await page.locator(T('memory-btn')).click();
    await waitVisible(T('memory-overlay'));
    await waitVisible(T('memory-item'));
    await page.locator(T('memory-close')).click();
    await waitHidden(T('memory-overlay'));

    await page.locator(T('memory-btn')).click();
    await waitVisible(T('memory-overlay'));
    await page.locator(T('memory-done')).click();
    await waitHidden(T('memory-overlay'));

    await page.locator(T('memory-btn')).click();
    await waitVisible(T('memory-overlay'));
    await page.locator(T('memory-overlay')).click({ position: { x: 6, y: 6 } });
    await waitHidden(T('memory-overlay'));

    await page.locator(T('memory-btn')).click();
    await waitVisible(T('memory-item'));
    await page.locator(T('memory-item')).first().locator(T('memory-delete')).click();
    await waitVisible(T('memory-empty'));
    await page.locator(T('memory-done')).click();
    await waitHidden(T('memory-overlay'));
    assert((await text(T('memory-count'))).trim() === '0', 'mémoire vidée à la fin');
  });

  // ---------------------------------------------------------------- 7. dossier workspace
  console.log('Scénario 7 — bouton Dossier workspace');
  await step('Dossier workspace appelle shell.openPath(workspace) sans erreur', async () => {
    await app.evaluate(({ shell }) => {
      globalThis.__openedWorkspace = null;
      globalThis.__origOpenPath = shell.openPath;
      shell.openPath = async (p) => {
        globalThis.__openedWorkspace = p;
        return '';
      };
    });
    await page.locator(T('workspace-btn')).click();
    await waitFor(
      async () => Boolean(await app.evaluate(() => globalThis.__openedWorkspace)),
      'shell.openPath appelé',
      4000
    );
    const opened = await app.evaluate(() => globalThis.__openedWorkspace);
    const expected = path.join(ROOT, 'workspace');
    assert(path.resolve(opened) === path.resolve(expected), `chemin ouvert inattendu : ${opened}`);
    assert(!(await visible(T('toast'))) || !(await page.locator(T('toast')).getAttribute('class')).includes('error'),
      'toast d’erreur inattendu');
    await app.evaluate(({ shell }) => {
      if (globalThis.__origOpenPath) shell.openPath = globalThis.__origOpenPath;
    });
  });

  // ---------------------------------------------------------------- 8. bannière d'erreur
  console.log('Scénario 8 — bannière d’erreur');
  await step('run_error affiche la bannière ; Réessayer la ferme (Ollama disponible)', async () => {
    await sendEvent({
      type: 'run_error',
      conversation_id: activeId,
      run_id: 'fake-run-err',
      message: 'Erreur simulée : mémoire insuffisante.',
    });
    await waitVisible(T('error-banner'));
    assert((await text('#error-text')).includes('Erreur simulée'), 'texte de la bannière');
    await shot('07-error-banner.png');
    await page.locator('#error-retry').click();
    await waitHidden(T('error-banner'));
  });

  await step('bouton × ferme la bannière d’erreur', async () => {
    await sendEvent({
      type: 'run_error',
      conversation_id: activeId,
      run_id: 'fake-run-err-2',
      message: 'Seconde erreur simulée.',
    });
    await waitVisible(T('error-banner'));
    await page.locator('#error-close').click();
    await waitHidden(T('error-banner'));
  });

  // ---------------------------------------------------------------- 9. bouton Arrêter
  console.log('Scénario 9 — bouton Arrêter');
  await step('run en cours simulé : Arrêter, libellé « Arrêt… », puis retour à l’état normal', async () => {
    await sendEvent({
      type: 'run_started',
      conversation_id: activeId,
      run_id: 'fake-run-1',
      user_message: { id: 'u1', role: 'user', content: 'Question factice' },
    });
    await waitVisible(T('stop-btn'));
    await waitVisible(`${T('messages')} .message.assistant.streaming`);
    assert(
      norm(await page.locator(T('composer-input')).getAttribute('placeholder')).includes('répond'),
      'placeholder pendant la génération'
    );
    await waitFor(async () => await page.locator(T('send-btn')).isDisabled(), 'Envoyer désactivé pendant la génération');
    await shot('08-streaming.png');

    await page.locator(T('stop-btn')).click();
    await waitFor(async () => (await text('#stop-label')).trim() === 'Arrêt…', 'libellé Arrêt…');
    assert(await page.locator(T('stop-btn')).isDisabled(), 'bouton Arrêter désactivé après clic');

    await sendEvent({ type: 'run_cancelled', conversation_id: activeId, run_id: 'fake-run-1' });
    await waitHidden(`${T('messages')} .message.assistant.streaming`);
    await sendEvent({ type: 'run_ended', conversation_id: activeId, run_id: 'fake-run-1' });
    await waitHidden(T('stop-btn'));
    await waitToast('Réponse arrêtée.');
    await waitFor(
      async () =>
        (await page.locator(T('composer-input')).getAttribute('placeholder')).includes('Écrivez un message'),
      'placeholder normal rétabli'
    );
    assert((await text('#stop-label')).trim() === 'Arrêter', 'libellé Arrêter rétabli');
  });

  // ---------------------------------------------------------------- 10. modale de confirmation (approbation)
  console.log('Scénario 10 — modale de confirmation d’action');
  const fakeApproval = (id) => ({
    type: 'approval_request',
    conversation_id: activeId,
    run_id: 'fake-run-ap',
    approval_id: id,
    action: {
      tool: 'run_command',
      title: 'Lancer une commande',
      exact: 'Lancer python test_buggy_moyenne.py dans le workspace',
      command: 'python test_buggy_moyenne.py',
      risk: 'danger',
      details: [
        { label: 'Dossier', value: 'workspace' },
        { label: 'Délai maximum', value: '120 s' },
      ],
      preview: 'OK : moyenne correcte',
      preview_label: 'Sortie prévue',
      note: 'Vérifiez la commande avant de l’autoriser.',
    },
  });

  await step('Échap équivaut à Refuser et ferme la modale', async () => {
    await sendEvent(fakeApproval('fake-ap-esc'));
    await waitVisible(T('approval-overlay'));
    assert((await text(T('approval-title'))).trim() === 'Lancer une commande', 'titre de la demande');
    assert(
      (await text(T('approval-exact'))).trim() === 'Lancer python test_buggy_moyenne.py dans le workspace',
      'action exacte'
    );
    await waitVisible(T('approval-command'));
    assert((await text(T('approval-command'))).includes('python test_buggy_moyenne.py'), 'commande affichée');
    assert((await text(T('approval-risk'))).trim() === 'Risque élevé', 'badge de risque');
    assert((await text(T('approval-details'))).includes('workspace'), 'détails affichés');
    assert((await text(T('approval-preview'))).includes('OK : moyenne correcte'), 'aperçu affiché');
    assert((await text(T('approval-allow'))).trim() === 'Autoriser', 'libellé Autoriser');
    assert((await text(T('approval-deny'))).trim() === 'Refuser', 'libellé Refuser');
    await shot('09-approval.png');
    await page.keyboard.press('Escape');
    await waitHidden(T('approval-overlay'));
  });

  await step('bouton Refuser ferme la modale', async () => {
    await sendEvent(fakeApproval('fake-ap-deny'));
    await waitVisible(T('approval-overlay'));
    await page.locator(T('approval-deny')).click();
    await waitHidden(T('approval-overlay'));
  });

  await step('bouton Autoriser ferme la modale', async () => {
    await sendEvent(fakeApproval('fake-ap-allow'));
    await waitVisible(T('approval-overlay'));
    await page.locator(T('approval-allow')).click();
    await waitHidden(T('approval-overlay'));
  });

  // ---------------------------------------------------------------- 11. copie de code + lien externe
  console.log('Scénario 11 — copie d’un bloc de code et lien externe');
  await step('bouton Copier et lien externe d’un message assistant', async () => {
    await app.evaluate(({ shell }) => {
      globalThis.__openedExternal = null;
      globalThis.__origOpenExternal = shell.openExternal;
      shell.openExternal = async (url) => {
        globalThis.__openedExternal = url;
      };
    });
    await sendEvent({
      type: 'assistant_done',
      conversation_id: activeId,
      run_id: 'fake-run-msg',
      message: {
        id: 'fake-msg-1',
        role: 'assistant',
        content: "Voici un exemple :\n\n```python\nprint('bonjour')\n```\n\n[Site exemple](https://example.com/page)",
        meta: { events: [], plan: null, sources: [] },
      },
    });
    await waitVisible(`${T('messages')} ${T('copy-btn')}`);
    assert((await text(`${T('messages')} code`)).includes("print('bonjour')"), 'bloc de code rendu');
    await shot('10-code-copy.png');
    await page.locator(`${T('messages')} ${T('copy-btn')}`).first().click();
    await waitFor(
      async () => (await page.locator(`${T('messages')} .copy-label`).first().innerText()).trim() === 'Copié',
      'libellé Copié'
    );
    const copied = await app.evaluate(({ clipboard }) => clipboard.readText());
    assert(copied.includes("print('bonjour')"), `presse-papiers inattendu : ${copied.slice(0, 80)}`);

    await page.locator(`${T('messages')} a[data-external]`).first().click();
    await waitFor(async () => Boolean(await app.evaluate(() => globalThis.__openedExternal)), 'shell.openExternal appelé');
    const ext = await app.evaluate(() => globalThis.__openedExternal);
    assert(ext === 'https://example.com/page', `URL externe inattendue : ${ext}`);
    await app.evaluate(({ shell }) => {
      if (globalThis.__origOpenExternal) shell.openExternal = globalThis.__origOpenExternal;
    });
  });

  // ---------------------------------------------------------------- 12. suppression finale
  console.log('Scénario 12 — suppression de la dernière discussion');
  await step('supprimer la dernière discussion ramène l’état vide', async () => {
    await page.locator(T('delete-chat')).click();
    await waitVisible(T('confirm-overlay'));
    await page.locator(T('confirm-ok')).click();
    await waitHidden(T('confirm-overlay'));
    await waitFor(async () => (await page.locator(T('conv-item')).count()) === 0, 'aucune discussion');
    await waitVisible(T('empty-state'));
    await waitToast('Discussion supprimée.');
    const expectedBrand = await page.evaluate(() => {
      try {
        return (window.DeskFX && window.DeskFX.getBrand && window.DeskFX.getBrand().name) || 'Desk GPT';
      } catch (_) {
        return 'Desk GPT';
      }
    });
    assert(norm(await text(T('chat-title'))) === norm(expectedBrand), 'titre header réinitialisé');
    assert(await page.locator(T('rename-chat')).isDisabled(), 'Renommer désactivé');
    assert(await page.locator(T('delete-chat')).isDisabled(), 'Supprimer désactivé');
    assert((await text(T('conversation-list'))).includes('Aucune discussion'), 'liste vide');
    await shot('11-final-empty.png');
  });

  await step('nettoyage final : base sans discussion ni souvenir', async () => {
    const state = await page.evaluate(async () => {
      const convs = await window.desk.request('conversations.list', {});
      const mems = await window.desk.request('memory.list', {});
      return { convs: convs.length, mems: mems.length };
    });
    assert(state.convs === 0, `${state.convs} discussion(s) restante(s)`);
    assert(state.mems === 0, `${state.mems} souvenir(s) restant(s)`);
  });
} catch (err) {
  console.error('Erreur fatale du test UI :', err);
  results.push({ name: 'erreur fatale', ok: false, error: String(err && err.message ? err.message : err) });
} finally {
  try {
    await app.close();
  } catch (_) {
    // ignore
  }
  if (pageErrors.length) {
    results.push({ name: 'erreurs JavaScript de la page', ok: false, error: pageErrors.join(' | ') });
  }
  const failed = results.filter((r) => !r.ok);
  console.log('\n================ RÉSUMÉ UI ================');
  console.log(`Étapes réussies : ${results.length - failed.length}/${results.length}`);
  if (failed.length) {
    for (const f of failed) console.log(`  - ${f.name} : ${f.error}`);
    if (pageErrors.length) console.log('Erreurs page :', pageErrors);
    process.exitCode = 1;
  } else {
    console.log('Tous les contrôles UI sont passés.');
  }
  if (consoleErrors.length) {
    console.log('Messages console.error (informatif) :', consoleErrors.slice(0, 5));
  }
}
