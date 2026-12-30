// Captures visuelles de la nouvelle interface (après refonte) + contrôles de
// débordement. Tout est simulé côté événements backend (aucune génération réelle) :
//   node tests/capture-ui.mjs
// Sorties : tests/screenshots/after/*.png et tests/screenshots/after/layout-report.json

import { _electron as electron } from 'playwright-core';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUT = path.join(ROOT, 'tests', 'screenshots', 'after');
fs.mkdirSync(OUT, { recursive: true });
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const T = (id) => `[data-testid="${id}"]`;

const app = await electron.launch({ executablePath, args: [ROOT], cwd: ROOT, env: { ...process.env, DESK_GPT_DEV: '0' }, timeout: 60000 });
const page = await app.firstWindow({ timeout: 30000 });
// Préférences réelles de l'utilisateur : remises à la fin pour ne pas changer son thème.
const savedTheme = await page.evaluate(() => window.localStorage.getItem('deskgpt.theme')).catch(() => null);
const savedEffects = await page.evaluate(() => window.localStorage.getItem('deskgpt.effects')).catch(() => null);
const logs = [];
page.on('console', (m) => { if (m.type() === 'error' || m.type() === 'warning') logs.push(m.type() + ': ' + m.text()); });
page.on('pageerror', (e) => logs.push('PAGEERROR: ' + e.message));

const report = { shots: [], layout: [], logs: [] };

async function shot(name) {
  const file = path.join(OUT, name);
  await page.screenshot({ path: file });
  report.shots.push(name);
  console.log('  capture', name);
}
async function sendEvent(ev) {
  await app.evaluate(({ BrowserWindow }, event) => {
    const w = BrowserWindow.getAllWindows()[0];
    if (!w) throw new Error('Fenêtre introuvable');
    w.webContents.send('backend:event', event);
  }, ev);
}
async function checkLayout(label) {
  const res = await page.evaluate(() => {
    const issues = [];
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    if (document.documentElement.scrollWidth > vw + 1) issues.push(`scrollWidth document ${document.documentElement.scrollWidth} > ${vw}`);
    if (document.documentElement.scrollHeight > vh + 1) issues.push(`scrollHeight document ${document.documentElement.scrollHeight} > ${vh}`);
    const rect = (el) => el.getBoundingClientRect();
    const hud = document.getElementById('hud');
    const stats = document.querySelector('.hud-stats');
    const controls = document.querySelector('.hud-controls');
    const rHud = rect(hud);
    if (rHud.right > vw + 1) issues.push('HUD dépasse à droite');
    if (controls) {
      const rc = rect(controls);
      if (rc.right > vw - 4) issues.push(`contrôles HUD trop à droite (${Math.round(rc.right)} / ${vw})`);
      if (rc.left < 4) issues.push('contrôles HUD collés à gauche');
      for (const el of controls.querySelectorAll('button')) {
        const r = rect(el);
        if (r.right > vw - 2 || r.left < 0) issues.push(`bouton HUD hors écran: ${el.textContent.trim().slice(0, 14)}`);
        if (r.width < 14 || r.height < 14) issues.push(`bouton HUD écrasé: ${el.textContent.trim().slice(0, 14)}`);
      }
    }
    if (stats) {
      const visibleChips = Array.from(stats.children).filter((c) => getComputedStyle(c).display !== 'none');
      const first = rect(visibleChips[0]);
      const last = rect(visibleChips[visibleChips.length - 1]);
      const rc = rect(controls);
      if (last.right > rc.left - 2) issues.push(`chips HUD chevauchent les réglages (${Math.round(last.right)} > ${Math.round(rc.left)})`);
      if (last.right > vw) issues.push('dernière chip HUD hors écran');
      for (const c of visibleChips) {
        const r = rect(c);
        if (r.width < 30 || r.left < 0) issues.push(`chip HUD écrasée: ${c.id || c.textContent.trim().slice(0, 12)}`);
        const val = c.querySelector('.hud-value');
        if (val && val.scrollWidth > val.clientWidth + 2) issues.push(`valeur tronquée dans ${c.id}: ${val.textContent}`);
      }
      if (stats.scrollWidth > stats.clientWidth + 1) issues.push(`hud-stats déborde (${stats.scrollWidth} > ${stats.clientWidth})`);
      void first;
    }
    const titlebar = document.querySelector('.titlebar-right');
    if (titlebar) {
      const rt = rect(titlebar);
      if (rt.right > vw - 138) issues.push(`titlebar empiète sur les contrôles natifs (${Math.round(rt.right)} > ${vw - 138})`);
      if (rt.left < 0) issues.push('titlebar déborde à gauche');
    }
    const empty = document.getElementById('empty-state');
    if (empty && !empty.classList.contains('hidden') && getComputedStyle(empty).display !== 'none') {
      const sc = document.getElementById('chat-scroll');
      if (empty.scrollWidth > sc.clientWidth + 1) issues.push(`empty-state déborde horizontalement (${empty.scrollWidth} > ${sc.clientWidth})`);
      const re = rect(empty);
      if (re.height > sc.clientHeight + 2) issues.push(`empty-state plus haut que la zone de chat (${Math.round(re.height)} > ${sc.clientHeight}) → défilement requis`);
    }
    const composer = document.getElementById('composer');
    if (composer) {
      const r = rect(composer);
      if (r.right > vw - 4 || r.left < 0) issues.push('composer hors écran');
      if (r.bottom > vh + 1) issues.push('composer sous le bord bas');
    }
    const sidebar = document.getElementById('sidebar');
    if (sidebar) {
      const r = rect(sidebar);
      if (r.right > vw) issues.push('sidebar hors écran');
    }
    const modal = document.querySelector('.modal-overlay:not(.hidden) .modal');
    if (modal) {
      const r = rect(modal);
      if (r.left < 0 || r.right > vw || r.top < 0 || r.bottom > vh) issues.push('modale hors écran');
    }
    return { vw, vh, scrollTop: document.getElementById('chat-scroll')?.scrollTop ?? 0, issues };
  });
  report.layout.push({ label, ...res });
  console.log(`  layout ${label}: ${res.vw}x${res.vh} → ${res.issues.length ? 'PROBLÈMES: ' + res.issues.join(' ; ') : 'OK'}`);
}

async function setTheme(name) {
  await page.locator(`[data-theme-btn="${name}"]`).click();
  await page.waitForTimeout(1050);
}
async function setEffects(mode) {
  await page.locator(`[data-effects-btn="${mode}"]`).click();
  await page.waitForTimeout(250);
}

try {
  // ---------------------------------------------------------------- 1. démarrage
  await page.waitForSelector('#boot-overlay', { timeout: 15000 });
  await page.waitForTimeout(280);
  await shot('after-01-boot-trace.png');
  await page.waitForTimeout(850);
  await shot('after-02-boot-checks.png');
  await page.waitForTimeout(1050);
  await shot('after-03-boot-progress.png');
  await page.waitForFunction(() => document.body.classList.contains('booted'), null, { timeout: 15000 });
  await page.waitForTimeout(180);
  await shot('after-04-boot-reveal.png');
  await page.waitForFunction(() => {
    const b = document.getElementById('boot-overlay');
    return !b || b.classList.contains('hidden') || getComputedStyle(b).display === 'none';
  }, null, { timeout: 6000 });
  await page.waitForTimeout(400);

  // ---------------------------------------------------------------- 2. accueil, thèmes
  await setTheme('neon');
  await page.waitForTimeout(250);
  await checkLayout('accueil-néon-1362');
  await shot('after-05-home-neon.png');
  await setTheme('matrix');
  await shot('after-06-home-matrix.png');
  await setTheme('red');
  await shot('after-07-home-red.png');
  await setTheme('neon');
  await setEffects('max');
  await page.waitForTimeout(350);
  await shot('after-08-home-effects-max.png');
  await setEffects('normal');

  // ---------------------------------------------------------------- 3. largeur minimale 1000×660
  await page.setViewportSize({ width: 1000, height: 660 });
  await page.waitForTimeout(450);
  await checkLayout('accueil-néon-1000x660');
  await shot('after-09-home-1000x660.png');
  await setTheme('matrix');
  await checkLayout('accueil-matrix-1000x660');
  await setTheme('neon');
  await page.setViewportSize({ width: 1362, height: 864 });
  await page.waitForTimeout(400);

  // ---------------------------------------------------------------- 4. conversation simulée (streaming, outils, autorisation, réponse)
  await page.locator(T('new-chat')).click();
  await page.waitForSelector(`${T('conv-item')}.active[data-id]`, { timeout: 8000 });
  const convId = await page.evaluate(() => document.querySelector('[data-testid="conv-item"].active')?.dataset.id);
  const runId = 'cap-run-1';
  const ev = (o) => sendEvent({ conversation_id: convId, run_id: runId, ...o });

  await ev({ type: 'run_started' });
  await page.waitForSelector('.message.assistant.streaming', { timeout: 5000 });
  await page.waitForTimeout(350);
  await shot('after-10-thinking.png');

  const partial =
    'Je vais corriger la fonction `moyenne` dans `buggy_moyenne.py`.\n\n```python\ndef moyenne(notes):\n    return sum(notes) / len(notes)\n```\n\nJe lance maintenant le test pour vérifier';
  await ev({ type: 'delta', text: partial });
  await page.waitForTimeout(650);
  await shot('after-11-streaming-curseur.png');

  await ev({ type: 'plan', plan: { steps: ['Lire le fichier buggy_moyenne.py', 'Corriger la division', 'Lancer le test de validation'], done: 1 } });
  await ev({ type: 'tool_start', id: 't1', name: 'read_file', label: 'Lire un fichier', detail: 'buggy_moyenne.py' });
  await page.waitForTimeout(420);
  await shot('after-12-outil-en-cours.png');
  await ev({
    type: 'tool_result', id: 't1', name: 'read_file', label: 'Lire un fichier', detail: 'buggy_moyenne.py', ok: true, summary: '10 ligne(s) lue(s)',
    output_preview: 'def moyenne(notes):\n    return sum(notes) / (len(notes) + 1)',
  });
  await page.waitForTimeout(200);
  await ev({ type: 'tool_start', id: 't2', name: 'edit_file', label: 'Modifier un fichier', detail: 'buggy_moyenne.py' });
  await ev({ type: 'tool_start', id: 't3', name: 'run_command', label: 'Lancer une commande', detail: 'python test_buggy_moyenne.py' });
  await page.waitForTimeout(160);
  await ev({ type: 'tool_result', id: 't2', name: 'edit_file', label: 'Modifier un fichier', detail: 'buggy_moyenne.py', ok: true, summary: 'Fichier modifié : workspace/buggy_moyenne.py', output_preview: 'Remplacement effectué.' });
  await ev({ type: 'tool_result', id: 't3', name: 'run_command', label: 'Lancer une commande', detail: 'python test_buggy_moyenne.py', ok: false, summary: 'Code de sortie 1 (0.42 s)', output_preview: 'AssertionError: moyenne([10, 15, 20]) != 15.0' });
  await page.waitForTimeout(800);
  await shot('after-13-outils-ok-et-echec.png');

  await ev({
    type: 'sources', sources: [{ source: 'docs/rapport-ventes.pdf', page: 3, snippet: 'Chiffre d’affaires 2025' }, { source: 'workspace/buggy_moyenne.py' }],
  });
  await ev({
    type: 'approval_request', approval_id: 'cap-ap-1',
    action: {
      tool: 'run_command', title: 'Lancer une commande', exact: 'Lancer python test_buggy_moyenne.py dans le workspace',
      command: 'python test_buggy_moyenne.py', risk: 'danger',
      details: [{ label: 'Dossier', value: 'workspace' }, { label: 'Délai maximum', value: '120 s' }],
      preview: 'OK : moyenne correcte', preview_label: 'Sortie prévue', note: 'Vérifiez la commande avant de l’autoriser.',
    },
  });
  await page.waitForTimeout(650);
  await checkLayout('autorisation-néon-1362');
  await shot('after-14-approval-neon.png');
  await page.locator(T('approval-deny')).click();
  await page.waitForTimeout(450);

  const finalContent = [
    '### Correction appliquée',
    '',
    'La fonction `moyenne` divisait par `len(notes) + 1`. Elle divise désormais par `len(notes)` :',
    '',
    '```python',
    'def moyenne(notes):',
    '    if not notes:',
    '        return 0.0',
    '    return sum(notes) / len(notes)',
    '```',
    '',
    '| Cas | Avant | Après |',
    '| --- | --- | --- |',
    '| `[10, 15, 20]` | 11.25 | **15.0** |',
    '| `[]` | erreur | 0.0 |',
    '',
    'Le test `python test_buggy_moyenne.py` affiche **OK : moyenne correcte** [source: workspace/buggy_moyenne.py].',
    '',
    'Documentation utile : [Python — operator](https://docs.python.org/3/library/operator.html).',
  ].join('\n');
  const toolsMeta = [
    { type: 'tool', id: 't1', name: 'read_file', label: 'Lire un fichier', detail: 'buggy_moyenne.py', ok: true, summary: '10 ligne(s) lue(s)', output_preview: 'def moyenne(notes):\n    return sum(notes) / (len(notes) + 1)' },
    { type: 'tool', id: 't2', name: 'edit_file', label: 'Modifier un fichier', detail: 'buggy_moyenne.py', ok: true, summary: 'Fichier modifié : workspace/buggy_moyenne.py', output_preview: 'Remplacement effectué.' },
    { type: 'tool', id: 't3', name: 'run_command', label: 'Lancer une commande', detail: 'python test_buggy_moyenne.py', ok: true, summary: 'Code de sortie 0 (0.39 s)', output_preview: 'OK : moyenne correcte' },
  ];
  await ev({
    type: 'assistant_done',
    message: {
      role: 'assistant', content: finalContent,
      meta: {
        events: toolsMeta,
        sources: [{ source: 'docs/rapport-ventes.pdf', page: 3 }],
        plan: { steps: ['Lire le fichier buggy_moyenne.py', 'Corriger la division', 'Lancer le test de validation'], done: 3 },
        usage: [
          { prompt_eval_count: 1280, eval_count: 40, eval_duration_ms: 1000 },
          { prompt_eval_count: 2400, eval_count: 135, eval_duration_ms: 3700 },
        ],
      },
    },
  });
  await ev({ type: 'run_ended' });
  await page.waitForTimeout(750);
  await checkLayout('réponse-finale-néon-1362');
  await shot('after-15-reponse-finale.png');

  // ---------------------------------------------------------------- 5. erreur
  await ev({ type: 'run_started', run_id: 'cap-run-err' });
  await ev({ type: 'run_error', run_id: 'cap-run-err', message: 'Connexion à Ollama interrompue : le serveur local ne répond pas.' });
  await page.waitForTimeout(450);
  await checkLayout('erreur-néon-1362');
  await shot('after-16-erreur.png');
  await page.locator('#error-close').click();

  // ---------------------------------------------------------------- 6. modale mémoire
  await page.locator(T('memory-btn')).click();
  await page.waitForTimeout(450);
  await shot('after-17-memoire.png');
  await page.keyboard.press('Escape');

  // ---------------------------------------------------------------- 7. même écran en Matrix et Alerte rouge
  await setTheme('matrix');
  await shot('after-18-chat-matrix.png');
  await setTheme('red');
  await shot('after-19-chat-red.png');
  await ev({
    type: 'approval_request', approval_id: 'cap-ap-2',
    action: {
      tool: 'write_file', title: 'Écrire dans un fichier', exact: 'Créer workspace/notes/bienvenue.md', risk: 'warning',
      details: [{ label: 'Chemin', value: 'workspace/notes/bienvenue.md' }, { label: 'Taille', value: '1,2 Ko' }],
      preview: '# Bienvenue\n\n- Point 1', preview_label: 'Contenu à écrire', note: 'Cette action crée un nouveau fichier dans le workspace.',
    },
  });
  await page.waitForTimeout(650);
  await shot('after-20-approval-red-warning.png');
  await page.locator(T('approval-deny')).click();
  await setTheme('neon');

  // ---------------------------------------------------------------- 8. largeur minimale avec conversation
  await page.setViewportSize({ width: 1000, height: 660 });
  await page.waitForTimeout(450);
  await checkLayout('conversation-néon-1000x660');
  await shot('after-21-chat-1000x660.png');
  await page.setViewportSize({ width: 1362, height: 864 });
  await page.waitForTimeout(300);

  // ---------------------------------------------------------------- 9. effets Off + nettoyage
  await setEffects('off');
  await page.waitForTimeout(300);
  await shot('after-22-effets-off.png');
  await setEffects('normal');

  await page.evaluate(async (id) => { try { await window.desk.request('conversations.delete', { id }); } catch (_) {} }, convId);
  await page.waitForTimeout(300);
} catch (err) {
  report.error = (err && err.stack) || String(err);
  console.error('ERREUR capture:', report.error);
  try { await page.screenshot({ path: path.join(OUT, 'after-erreur-capture.png') }); } catch (_) {}
} finally {
  report.logs = logs;
  fs.writeFileSync(path.join(OUT, 'layout-report.json'), JSON.stringify(report, null, 2), 'utf8');
  const problems = report.layout.filter((l) => l.issues.length);
  console.log(`\nRésumé : ${report.shots.length} captures, ${report.layout.length} contrôles de mise en page, ${problems.length} avec problèmes, ${logs.length} message(s) console.`);
  if (logs.length) console.log('Console :', logs.slice(0, 10));
  try {
    await page.evaluate(([theme, effects]) => {
      if (theme !== null) window.localStorage.setItem('deskgpt.theme', theme);
      else window.localStorage.removeItem('deskgpt.theme');
      if (effects !== null) window.localStorage.setItem('deskgpt.effects', effects);
      else window.localStorage.removeItem('deskgpt.effects');
    }, [savedTheme, savedEffects]);
  } catch (_) {}
  await app.close();
}
