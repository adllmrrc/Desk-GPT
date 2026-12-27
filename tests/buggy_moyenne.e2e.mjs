// Test E2E « correction de buggy_moyenne.py » dans la vraie fenêtre Electron,
// avec le vrai backend Python et le vrai modèle Ollama (RANA 9B).
//
// Pour chaque exécution :
//   0. attend la fin de l'écran de démarrage (s'il existe) ;
//   1. crée une discussion et envoie d'abord « Initialisation. » : le prompt
//      système actuel (NEXUS-Ω) impose une première réponse de mise en route ;
//   2. remet le fixture buggy_moyenne.py (buggé) et son test dans workspace/ ;
//   3. envoie la vraie demande (bouton Envoyer pour l'exécution 1, touche
//      Entrée pour les suivantes) ;
//   4. clique sur « Autoriser » dans la modale de confirmation à chaque demande ;
//   5. vérifie la réponse finale, les outils, puis que le fichier est corrigé et
//      que `python test_buggy_moyenne.py` affiche « OK : moyenne correcte » ;
//   6. supprime la discussion via l'interface (bouton corbeille + Confirmer).
//
// Le test exige RUNS réussites consécutives (3 par défaut), mesure le débit réel
// (tokens/s via eval_count / eval_duration_ms) et nettoie ses fixtures dans
// workspace/ à la fin en cas de succès.
//
// Usage : node tests/buggy_moyenne.e2e.mjs
//   DESK_GPT_E2E_RUNS=3   nombre d'exécutions consécutives
//   DESK_GPT_E2E_EFFECTS=max|normal|off   réglage d'effets à appliquer (nouvelle UI)

import { _electron as electron } from 'playwright-core';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SHOTS = path.join(ROOT, 'tests', 'screenshots');
const FIXTURES = path.join(ROOT, 'tests', 'fixtures');
const WORKSPACE = path.join(ROOT, 'workspace');
const PERF_DIR = path.join(ROOT, 'tests', 'perf');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const RUNS = Math.max(1, Number(process.env.DESK_GPT_E2E_RUNS || 3));
const EFFECTS = process.env.DESK_GPT_E2E_EFFECTS || '';
const PRIME_TEXT = 'Initialisation.';
const PROMPT =
  "Le fichier buggy_moyenne.py contient un bug dans la fonction moyenne. Corrige-le, lance `python test_buggy_moyenne.py` pour vérifier, puis réponds brièvement en français.";
const T = (id) => `[data-testid="${id}"]`;
fs.mkdirSync(SHOTS, { recursive: true });

function assert(cond, message) {
  if (!cond) throw new Error(message);
}

function resetFixture() {
  fs.copyFileSync(path.join(FIXTURES, 'buggy_moyenne.buggy.py'), path.join(WORKSPACE, 'buggy_moyenne.py'));
  fs.copyFileSync(path.join(FIXTURES, 'test_buggy_moyenne.py'), path.join(WORKSPACE, 'test_buggy_moyenne.py'));
}

function removeFixture() {
  for (const name of ['buggy_moyenne.py', 'test_buggy_moyenne.py', '__pycache__']) {
    const p = path.join(WORKSPACE, name);
    try {
      fs.rmSync(p, { recursive: true, force: true });
    } catch (_) {
      // ignore
    }
  }
}

function runPythonTest() {
  const res = spawnSync('python', ['test_buggy_moyenne.py'], {
    cwd: WORKSPACE,
    encoding: 'utf8',
    timeout: 30000,
    windowsHide: true,
  });
  return {
    status: res.status,
    stdout: String(res.stdout || ''),
    stderr: String(res.stderr || ''),
    error: res.error ? String(res.error.message) : '',
  };
}

let app = null;
let page = null;
let failed = false;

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

async function snap() {
  return page.evaluate(() => {
    const evs = window.__e2e ? window.__e2e.events : [];
    const last = (type) => evs.filter((e) => e.type === type).slice(-1)[0] || null;
    return {
      count: evs.length,
      types: evs.map((e) => e.type),
      done: evs.some((e) => e.type === 'run_ended'),
      started: evs.some((e) => e.type === 'run_started'),
      runError: (last('run_error') || {}).message || null,
      runCancelled: evs.some((e) => e.type === 'run_cancelled'),
      tools: evs
        .filter((e) => e.type === 'tool_result')
        .map((e) => ({ name: e.name, ok: Boolean(e.ok), denied: Boolean(e.denied), summary: e.summary || '' })),
      approvals: evs
        .filter((e) => e.type === 'approval_request')
        .map((e) => ({
          tool: (e.action || {}).tool || '',
          title: (e.action || {}).title || '',
          exact: (e.action || {}).exact || '',
        })),
      resolutions: evs
        .filter((e) => e.type === 'approval_resolved')
        .map((e) => ({ approved: Boolean(e.approved), cancelled: Boolean(e.cancelled) })),
      assistant: last('assistant_done') ? last('assistant_done').message : null,
    };
  });
}

async function deleteActiveConversation() {
  await page.locator(T('delete-chat')).click();
  await page.locator(T('confirm-overlay')).waitFor({ state: 'visible', timeout: 5000 });
  await page.locator(T('confirm-ok')).click();
  await page.locator(T('confirm-overlay')).waitFor({ state: 'hidden', timeout: 5000 });
  await waitFor(async () => (await page.locator(T('conv-item')).count()) === 0, 'discussion supprimée');
  await page.locator(T('empty-state')).waitFor({ state: 'visible', timeout: 5000 });
}

// Envoie un message via l'interface puis attend la fin de la génération en
// autorisant chaque confirmation. Les événements sont remis à zéro avant l'envoi.
async function sendAndWait(runNo, label, method, prompt, opts = {}) {
  const startedAt = Date.now();
  await page.evaluate(() => {
    window.__e2e.events = [];
  });
  await page.locator(T('composer-input')).fill(prompt);
  assert(await page.locator(T('send-btn')).isEnabled(), `${label} : bouton Envoyer désactivé après saisie`);
  if (method === 'button') await page.locator(T('send-btn')).click();
  else await page.locator(T('composer-input')).press('Enter');
  console.log(`  [run ${runNo}] ${label} envoyé (${method === 'button' ? 'bouton Envoyer' : 'touche Entrée'})`);

  let approvalsSeen = 0;
  let lastLog = 0;
  const deadline = Date.now() + 300000;
  let state = null;
  while (Date.now() < deadline) {
    if (await page.locator(T('approval-overlay')).isVisible()) {
      const title = (await page.locator(T('approval-title')).innerText()).trim();
      const exact = (await page.locator(T('approval-exact')).innerText()).trim();
      const risk = (await page.locator(T('approval-risk')).innerText()).trim();
      assert(title.length > 0 && exact.length > 0, `${label} : modale de confirmation incomplète`);
      approvalsSeen += 1;
      if (opts.shotOnFirstApproval && approvalsSeen === 1) {
        await page.screenshot({ path: path.join(SHOTS, opts.shotOnFirstApproval) });
      }
      console.log(`  [run ${runNo}] confirmation #${approvalsSeen} : ${title} — ${exact.slice(0, 90)} (${risk}) → Autoriser`);
      assert(await page.locator(T('approval-allow')).isEnabled(), `${label} : bouton Autoriser désactivé`);
      await page.locator(T('approval-allow')).click();
      await page.locator(T('approval-overlay')).waitFor({ state: 'hidden', timeout: 8000 });
    }
    state = await snap();
    if (state.runError) {
      await page.screenshot({ path: path.join(SHOTS, `${opts.shotPrefix || `buggy-run${runNo}`}-error.png`) }).catch(() => {});
      throw new Error(`run_error (${label}) : ${state.runError}`);
    }
    if (state.done) break;
    if (await page.locator(T('error-banner')).isVisible()) {
      const banner = (await page.locator('#error-text').innerText()).trim();
      await page.screenshot({ path: path.join(SHOTS, `${opts.shotPrefix || `buggy-run${runNo}`}-error.png`) }).catch(() => {});
      throw new Error(`bannière d'erreur (${label}) : ${banner}`);
    }
    if (Date.now() - lastLog > 15000) {
      lastLog = Date.now();
      const elapsed = ((Date.now() - startedAt) / 1000).toFixed(0);
      console.log(`  [run ${runNo}] ${label} … ${elapsed}s, ${state.tools.length} outil(s), ${approvalsSeen} confirmation(s)`);
    }
    await page.waitForTimeout(150);
  }
  if (!state || !state.done) {
    await page.screenshot({ path: path.join(SHOTS, `${opts.shotPrefix || `buggy-run${runNo}`}-timeout.png`) }).catch(() => {});
    throw new Error(`${label} : délai dépassé (5 min) sans fin de génération`);
  }
  state.elapsed = Date.now() - startedAt;
  state.approvalsSeen = approvalsSeen;
  return state;
}

async function runOnce(runNo) {
  const startedAt = Date.now();
  // Nouvelle discussion via l'interface.
  await page.locator(T('new-chat')).click();
  await waitFor(async () => (await page.locator(T('conv-item')).count()) === 1, 'nouvelle discussion créée');
  await waitFor(async () => (await page.locator(T('chat-title')).innerText()).trim() === 'Nouvelle discussion', 'titre par défaut');
  const activeId = await page.locator(`${T('conv-item')}.active`).getAttribute('data-id');
  assert(Boolean(activeId), 'discussion active introuvable');

  // --- Phase 1 : amorce (protocole de démarrage du prompt système actuel).
  const before = await snap();
  assert(before.done === false, 'événements non réinitialisés avant l’amorce');
  const primeState = await sendAndWait(runNo, 'amorce', runNo === 1 ? 'button' : 'enter', PRIME_TEXT, {
    shotPrefix: `buggy-run${runNo}-prime`,
  });
  const primeText = String((primeState.assistant && primeState.assistant.content) || '').trim();
  assert(primeText.length > 0, 'aucune réponse à l’amorce');
  assert(primeState.tools.length === 0, `l’amorce ne doit pas exécuter d’outil : ${JSON.stringify(primeState.tools)}`);
  console.log(`  [run ${runNo}] amorce terminée en ${(primeState.elapsed / 1000).toFixed(1)}s : « ${primeText.replace(/\s+/g, ' ').slice(0, 70)} »`);

  // --- Phase 2 : vraie demande, fixture buggée réinitialisée juste avant.
  const taskStartedAt = Date.now();
  resetFixture();
  assert(
    fs.readFileSync(path.join(WORKSPACE, 'buggy_moyenne.py'), 'utf8').includes('len(notes) + 1'),
    'fixture buggée non réinitialisée'
  );
  const failing = runPythonTest();
  assert(failing.status !== 0, 'le test doit échouer sur la fixture buggée');

  const state = await sendAndWait(runNo, 'demande', runNo === 1 ? 'button' : 'enter', PROMPT, {
    shotOnFirstApproval: `buggy-run${runNo}-approval.png`,
    shotPrefix: `buggy-run${runNo}`,
  });

  // --- Vérifications de la réponse et des outils
  assert(!state.runError, `erreur de génération : ${state.runError}`);
  assert(!state.runCancelled, 'génération annulée de façon inattendue');
  assert(state.assistant && state.assistant.role === 'assistant', 'message assistant final manquant');
  const finalText = String(state.assistant.content || '').trim();
  assert(finalText.length > 15, `réponse finale trop courte : « ${finalText} »`);
  assert(/moyenne|corrig|OK/i.test(finalText), `réponse finale hors sujet : « ${finalText.slice(0, 200)} »`);

  const toolsOk = state.tools.filter((t) => t.ok && !t.denied);
  assert(toolsOk.some((t) => ['read_file', 'search_documents', 'list_files'].includes(t.name)), 'aucune lecture du fichier');
  assert(toolsOk.some((t) => ['edit_file', 'write_file'].includes(t.name)), 'aucune correction écrite');
  const runCmd = toolsOk.find((t) => t.name === 'run_command');
  assert(runCmd, 'aucune commande de vérification exécutée');
  assert(state.approvals.length >= 2, `confirmations attendues >= 2, vu ${state.approvals.length}`);
  assert(
    state.resolutions.length >= state.approvals.length && state.resolutions.every((r) => r.approved),
    'toutes les confirmations devaient être autorisées'
  );
  const requestedTools = new Set(state.approvals.map((a) => a.tool));
  assert(
    requestedTools.has('run_command') && (requestedTools.has('edit_file') || requestedTools.has('write_file')),
    `confirmations attendues pour écriture + commande, vu : ${[...requestedTools].join(', ')}`
  );

  const usage = ((state.assistant.meta || {}).usage) || [];
  assert(usage.length >= 2, 'au moins 2 appels LLM attendus');
  const maxTotal = Math.max(...usage.map((u) => Number(u.prompt_eval_count || 0) + Number(u.eval_count || 0)));
  const lengths = usage.filter((u) => u.done_reason === 'length').length;
  const evalTokens = usage.reduce((a, u) => a + Number(u.eval_count || 0), 0);
  const evalMs = usage.reduce((a, u) => a + Number(u.eval_duration_ms || 0), 0);
  const tps = evalMs > 0 ? evalTokens / (evalMs / 1000) : null;
  console.log(
    `  [run ${runNo}] ${usage.length} appels LLM, max prompt+eval = ${maxTotal} tokens (contexte max 4096), done_reason=length : ${lengths}` +
      (tps ? `, débit génération = ${tps.toFixed(1)} tokens/s (${evalTokens} tokens en ${(evalMs / 1000).toFixed(1)}s)` : '')
  );
  assert(maxTotal <= 4096, `dépassement du contexte : ${maxTotal} tokens`);

  // --- Vérifications disque (le vrai fichier a été corrigé)
  const fixed = fs.readFileSync(path.join(WORKSPACE, 'buggy_moyenne.py'), 'utf8');
  const buggy = fs.readFileSync(path.join(FIXTURES, 'buggy_moyenne.buggy.py'), 'utf8');
  assert(fixed !== buggy, 'buggy_moyenne.py n’a pas été modifié');
  assert(!fixed.includes('len(notes) + 1'), 'le bug (len(notes) + 1) est toujours présent');
  const after = runPythonTest();
  assert(
    after.status === 0 && after.stdout.includes('OK : moyenne correcte'),
    `test Python en échec : status=${after.status} stdout=${after.stdout} stderr=${after.stderr} ${after.error}`
  );
  const taskElapsed = Date.now() - taskStartedAt;

  // --- Vérifications de l'interface
  assert((await page.locator(T('message-user')).count()) === 2, '2 messages utilisateur attendus (amorce + demande)');
  assert((await page.locator(T('message-assistant')).count()) === 2, '2 messages assistant attendus (amorce + réponse)');
  assert((await page.locator('.message.assistant.streaming').count()) === 0, 'réponse encore en streaming');
  const toolEls = page.locator(T('messages')).locator(T('tool-item'));
  const toolStates = await toolEls.evaluateAll((els) => els.map((e) => ({ tool: e.dataset.tool, state: e.dataset.state })));
  assert(toolStates.length >= 3, `timeline d'outils trop courte : ${toolStates.length}`);
  assert(toolStates.every((t) => t.state === 'ok'), `outils en échec dans la timeline : ${JSON.stringify(toolStates)}`);
  assert(await page.locator(T('stop-btn')).isHidden(), 'bouton Arrêter encore visible après la fin');
  assert(await page.locator(T('error-banner')).isHidden(), 'bannière d’erreur visible après la fin');
  const assistantUiText = await page.locator(`${T('message-assistant')} .msg-content`).last().innerText().catch(async () => {
    return page.locator(T('message-assistant')).last().innerText();
  });
  assert(assistantUiText.trim().length > 15, 'réponse assistant absente de l’interface');
  await page.screenshot({ path: path.join(SHOTS, `buggy-run${runNo}-done.png`) });

  // --- Nettoyage : suppression de la discussion via l'interface
  await deleteActiveConversation();
  await waitFor(async () => (await page.locator(T('chat-title')).innerText()).trim() === 'Desk GPT', 'retour à l’état vide');
  const elapsed = ((Date.now() - startedAt) / 1000).toFixed(1);
  console.log(
    `  [run ${runNo}] RÉUSSI en ${elapsed}s (dont ${(primeState.elapsed / 1000).toFixed(1)}s d’amorce) — ${state.tools.length} outils, ${state.approvals.length} confirmations, réponse : « ${finalText.replace(/\s+/g, ' ').slice(0, 120)} »`
  );
  return {
    run: runNo,
    elapsed: Number(elapsed),
    primeMs: primeState.elapsed,
    taskMs: taskElapsed,
    calls: usage.length,
    approvals: state.approvals.length,
    maxTotal,
    evalTokens,
    evalMs,
    tps: tps ? Number(tps.toFixed(2)) : null,
    tools: state.tools.length,
    effects: await page.evaluate(() => document.documentElement.dataset.effects || null),
    theme: await page.evaluate(() => document.documentElement.dataset.theme || null),
  };
}

try {
  app = await electron.launch({
    executablePath,
    args: [ROOT],
    cwd: ROOT,
    env: { ...process.env, DESK_GPT_DEV: '0' },
    timeout: 60000,
  });
  page = await app.firstWindow({ timeout: 30000 });
  const pageErrors = [];
  page.on('pageerror', (err) => pageErrors.push(err.message));
  await page.waitForSelector(T('composer-input'), { timeout: 15000 });
  await waitAppReady();

  if (EFFECTS && (await page.evaluate(() => Boolean(window.DeskFX)))) {
    await page.evaluate((mode) => window.DeskFX.setEffects(mode, { silent: true }), EFFECTS);
    await page.waitForTimeout(300);
  }

  // Nettoyage de sécurité (données d'une exécution précédente éventuelle).
  await page.evaluate(async () => {
    const convs = await window.desk.request('conversations.list', {});
    for (const c of convs) await window.desk.request('conversations.delete', { id: c.id });
  });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForSelector(T('composer-input'), { timeout: 15000 });
  await waitAppReady();
  if (EFFECTS && (await page.evaluate(() => Boolean(window.DeskFX)))) {
    await page.evaluate((mode) => window.DeskFX.setEffects(mode, { silent: true }), EFFECTS);
    await page.waitForTimeout(300);
  }

  // Le statut « Modèle prêt » garantit qu'Ollama répond (sinon l'app tente de le démarrer).
  await waitFor(
    async () => (await page.locator('#title-status-text').innerText()).trim() === 'Modèle prêt',
    'Ollama prêt',
    30000
  );

  // Enregistreur d'événements du backend (une seule souscription pour tout le test).
  await page.evaluate(() => {
    window.__e2e = { events: [] };
    window.desk.onEvent((ev) => window.__e2e.events.push(ev));
  });

  const existing = await page.locator(T('conv-item')).count();
  assert(existing === 0, `${existing} discussion(s) présente(s) avant le test`);

  console.log(`Test correction de buggy_moyenne.py — ${RUNS} exécutions consécutives dans la vraie fenêtre`);
  const summaries = [];
  for (let i = 1; i <= RUNS; i += 1) {
    console.log(`Exécution ${i}/${RUNS}`);
    summaries.push(await runOnce(i));
  }
  if (pageErrors.length) throw new Error(`Erreurs JavaScript de la page : ${pageErrors.join(' | ')}`);

  // Vérification finale de la base (via le backend réel) puis nettoyage des fixtures.
  const finalState = await page.evaluate(async () => {
    const convs = await window.desk.request('conversations.list', {});
    const mems = await window.desk.request('memory.list', {});
    return { convs: convs.length, mems: mems.length };
  });
  assert(finalState.convs === 0, `${finalState.convs} discussion(s) restante(s)`);
  assert(finalState.mems === 0, `${finalState.mems} souvenir(s) restant(s)`);
  removeFixture();

  // Métriques pour le suivi de performance (tests/perf/last-live-run.json).
  try {
    fs.mkdirSync(PERF_DIR, { recursive: true });
    const totalTokens = summaries.reduce((a, s) => a + s.evalTokens, 0);
    const totalEvalMs = summaries.reduce((a, s) => a + s.evalMs, 0);
    fs.writeFileSync(
      path.join(PERF_DIR, 'last-live-run.json'),
      JSON.stringify(
        {
          ts: new Date().toISOString(),
          runs: summaries.length,
          effects: summaries[0] && summaries[0].effects,
          theme: summaries[0] && summaries[0].theme,
          totalEvalTokens: totalTokens,
          totalEvalMs: Math.round(totalEvalMs),
          weightedTps: totalEvalMs > 0 ? Number((totalTokens / (totalEvalMs / 1000)).toFixed(2)) : null,
          elapsedTotalS: Number(summaries.reduce((a, s) => a + s.elapsed, 0).toFixed(1)),
          summaries,
        },
        null,
        2
      )
    );
  } catch (_) {
    // Les métriques ne doivent pas faire échouer le test.
  }

  console.log('\n================ RÉSUMÉ ================');
  for (let i = 0; i < summaries.length; i += 1) {
    const s = summaries[i];
    console.log(
      `Exécution ${i + 1} : RÉUSSIE en ${s.elapsed}s (amorce ${(s.primeMs / 1000).toFixed(1)}s, ${s.calls} appels LLM, ${s.approvals} confirmations, max ${s.maxTotal} tokens` +
        (s.tps ? `, ${s.tps} tokens/s` : '') +
        ')'
    );
  }
  console.log(`${RUNS}/${RUNS} réussites consécutives — fixtures retirées de workspace/.`);
  console.log('Captures : tests/screenshots/buggy-run*-approval.png et buggy-run*-done.png');
} catch (err) {
  failed = true;
  console.error(`\nÉCHEC du test buggy_moyenne : ${(err && err.message) || err}`);
  if (page) {
    try {
      await page.screenshot({ path: path.join(SHOTS, 'buggy-failure.png') });
      const st = await snap();
      console.error('Dernier état :', JSON.stringify({
        tools: st.tools,
        approvals: st.approvals,
        resolutions: st.resolutions,
        runError: st.runError,
        done: st.done,
        typesTail: st.types.slice(-12),
      }));
    } catch (_) {
      // ignore
    }
  }
  process.exitCode = 1;
} finally {
  if (app) {
    try {
      await app.close();
    } catch (_) {
      // ignore
    }
  }
  if (failed) {
    console.error('Les fixtures sont laissées dans workspace/ pour diagnostic.');
  }
}
