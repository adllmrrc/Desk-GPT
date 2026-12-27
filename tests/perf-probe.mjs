// Sonde de performance de l'interface Desk GPT (Electron réel).
//
// Mesure, fenêtre ouverte et au repos :
//   - CPU des processus Electron (app.getAppMetrics) et charge CPU système ;
//   - mémoire de travail des processus Electron + RAM système engagée/libre ;
//   - GPU / VRAM via nvidia-smi (sinon N/A) ;
//   - images par seconde (requestAnimationFrame) dans le renderer.
//
// Usage : node tests/perf-probe.mjs [--seconds=10] [--theme=neon] [--effects=max|normal|off]
//                                   [--out=fichier.json] [--label=avant]
//
// La sonde n'écrit aucune donnée de test dans la base : elle reste sur l'écran d'accueil.

import { _electron as electron } from 'playwright-core';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const args = Object.fromEntries(
  process.argv.slice(2).map((a) => {
    const m = a.match(/^--([^=]+)(?:=(.*))?$/);
    return m ? [m[1], m[2] === undefined ? '1' : m[2]] : [a, '1'];
  })
);
const SECONDS = Math.max(3, Number(args.seconds || 10));
const TAG = args.label || 'mesure';

function nvidia() {
  try {
    const r = spawnSync(
      'nvidia-smi',
      ['--query-gpu=utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu', '--format=csv,noheader,nounits'],
      { encoding: 'utf8', timeout: 4000, windowsHide: true }
    );
    if (r.status !== 0 || !r.stdout) return null;
    const [util, used, total, power, temp] = r.stdout.trim().split(',').map((s) => Number(s.trim()));
    return { utilPct: util, vramUsedMB: used, vramTotalMB: total, powerW: power, tempC: temp };
  } catch (_) {
    return null;
  }
}

function sysCpuLoad() {
  try {
    const r = spawnSync(
      'powershell',
      ['-NoProfile', '-Command', '(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average'],
      { encoding: 'utf8', timeout: 4000, windowsHide: true }
    );
    const v = Number(String(r.stdout || '').trim().replace(',', '.'));
    return Number.isFinite(v) ? v : null;
  } catch (_) {
    return null;
  }
}

function stats(nums) {
  const clean = nums.filter((n) => typeof n === 'number' && Number.isFinite(n));
  if (!clean.length) return { avg: null, max: null, min: null };
  const avg = clean.reduce((a, b) => a + b, 0) / clean.length;
  return { avg: Number(avg.toFixed(1)), max: Number(Math.max(...clean).toFixed(1)), min: Number(Math.min(...clean).toFixed(1)) };
}

const app = await electron.launch({
  executablePath,
  args: [ROOT],
  cwd: ROOT,
  env: { ...process.env, DESK_GPT_DEV: '0' },
  timeout: 60000,
});
let out = { label: TAG, seconds: SECONDS, ts: new Date().toISOString(), samples: 0 };
try {
  const page = await app.firstWindow({ timeout: 30000 });
  await page.waitForSelector('[data-testid="composer-input"]', { timeout: 15000 });
  // Attendre la fin du démarrage animé s'il existe (nouvelle interface).
  await page
    .waitForFunction(() => !document.body.classList.contains('booting'), null, { timeout: 12000 })
    .catch(() => {});
  await page.waitForTimeout(2500);
  await page.setViewportSize({ width: 1360, height: 900 }).catch(() => {});

  // Réglages optionnels (nouvelle interface uniquement).
  if (args.effects) {
    await page.evaluate((mode) => window.DeskFX && window.DeskFX.setEffects(mode, { silent: true }), args.effects).catch(() => {});
  }
  if (args.theme) {
    await page.evaluate((th) => window.DeskFX && window.DeskFX.setTheme(th, { silent: true }), args.theme).catch(() => {});
  }
  await page.waitForTimeout(1200);
  out.ui = await page.evaluate(() => ({
    theme: document.documentElement.dataset.theme || null,
    effects: document.documentElement.dataset.effects || null,
    booted: document.body.classList.contains('booted'),
    hasFx: Boolean(window.DeskFX),
    canvas: Boolean(document.getElementById('fx-canvas')),
  }));

  const samples = [];
  const t0 = Date.now();
  let tick = 0;
  while (Date.now() - t0 < SECONDS * 1000) {
    tick += 1;
    const metrics = await app.evaluate(({ app: electronApp }) => {
      const m = electronApp.getAppMetrics();
      const cpu = m.reduce((a, p) => a + (p.cpu && p.cpu.percentCPUUsage ? p.cpu.percentCPUUsage : 0), 0);
      const wsKB = m.reduce((a, p) => a + (p.memory ? p.memory.workingSetSize || 0 : 0), 0);
      const privKB = m.reduce((a, p) => a + (p.memory ? p.memory.privateBytes || 0 : 0), 0);
      let mem = null;
      try {
        mem = process.getSystemMemoryInfo();
      } catch (_) {}
      return { cpu, workingSetMB: wsKB / 1024, privateMB: privKB / 1024, procs: m.length, mem };
    });
    const fps = await page
      .evaluate(
        () =>
          new Promise((resolve) => {
            let frames = 0;
            const start = performance.now();
            function step(now) {
              frames += 1;
              if (now - start < 700) requestAnimationFrame(step);
              else resolve(Math.round((frames * 1000) / (now - start)));
            }
            requestAnimationFrame(step);
          })
      )
      .catch(() => null);
    const gpu = nvidia();
    const cpuLoad = tick % 2 === 1 ? sysCpuLoad() : null;
    samples.push({
      t: ((Date.now() - t0) / 1000).toFixed(1),
      appCpuPct: Number(metrics.cpu.toFixed(1)),
      appWsMB: Number(metrics.workingSetMB.toFixed(0)),
      appPrivMB: Number(metrics.privateMB.toFixed(0)),
      procs: metrics.procs,
      ramFreeGB: metrics.mem ? Number((metrics.mem.free / 1048576).toFixed(2)) : null,
      ramTotalGB: metrics.mem ? Number((metrics.mem.total / 1048576).toFixed(2)) : null,
      fps,
      sysCpuPct: cpuLoad,
      gpuUtilPct: gpu ? gpu.utilPct : null,
      vramUsedMB: gpu ? gpu.vramUsedMB : null,
      vramTotalMB: gpu ? gpu.vramTotalMB : null,
      gpuPowerW: gpu ? gpu.powerW : null,
      gpuTempC: gpu ? gpu.tempC : null,
    });
    await page.waitForTimeout(450);
  }
  out.samples = samples.length;
  // Ignorer les 2 premiers échantillons (stabilisation).
  const use = samples.slice(2);
  out.summary = {
    appCpuPct: stats(use.map((s) => s.appCpuPct)),
    appWsMB: stats(use.map((s) => s.appWsMB)),
    appPrivMB: stats(use.map((s) => s.appPrivMB)),
    ramFreeGB: stats(use.map((s) => s.ramFreeGB)),
    fps: stats(use.map((s) => s.fps)),
    sysCpuPct: stats(use.map((s) => s.sysCpuPct)),
    gpuUtilPct: stats(use.map((s) => s.gpuUtilPct)),
    vramUsedMB: stats(use.map((s) => s.vramUsedMB)),
    gpuPowerW: stats(use.map((s) => s.gpuPowerW)),
    gpuTempC: stats(use.map((s) => s.gpuTempC)),
  };
  out.raw = samples;
  const s = out.summary;
  console.log(`Sonde [${TAG}] — ${out.samples} échantillons sur ${SECONDS}s — UI ${JSON.stringify(out.ui)}`);
  console.log(
    `  Electron : CPU ${s.appCpuPct.avg}% (max ${s.appCpuPct.max}%), WS ${s.appWsMB.avg} Mo, privé ${s.appPrivMB.avg} Mo`
  );
  console.log(`  FPS renderer : ${s.fps.avg} (min ${s.fps.min}, max ${s.fps.max})`);
  console.log(`  Système : CPU ${s.sysCpuPct.avg}%, RAM libre ${s.ramFreeGB.avg} Go, GPU ${s.gpuUtilPct.avg}%, VRAM ${s.vramUsedMB.avg} Mo`);
  if (args.out) {
    fs.mkdirSync(path.dirname(path.resolve(args.out)), { recursive: true });
    fs.writeFileSync(path.resolve(args.out), JSON.stringify(out, null, 2));
    console.log(`  → ${args.out}`);
  }
} catch (err) {
  console.error('Échec de la sonde :', err);
  process.exitCode = 1;
} finally {
  await app.close().catch(() => {});
}
