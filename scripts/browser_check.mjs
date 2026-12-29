// Test navigateur headless (Edge) via playwright-core.
// Usage : node scripts/browser_check.mjs <payload.json>
// Sortie : une ligne JSON {ok, title, finalUrl, text, consoleErrors, screenshot, error}
import fs from 'node:fs';
import path from 'node:path';

const payloadPath = process.argv[2];
function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

async function main() {
  if (!payloadPath) {
    emit({ ok: false, error: 'Payload manquant.' });
    return;
  }
  let payload = {};
  try {
    payload = JSON.parse(fs.readFileSync(payloadPath, 'utf-8'));
  } catch (err) {
    emit({ ok: false, error: 'Payload illisible : ' + String(err && err.message ? err.message : err) });
    return;
  }
  const { chromium } = await import('playwright-core');
  const candidates = [
    process.env.DESK_BROWSER_PATH,
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
  ].filter(Boolean);
  const executablePath = candidates.find((p) => {
    try { return fs.existsSync(p); } catch { return false; }
  });
  if (!executablePath) {
    emit({ ok: false, error: 'Aucun navigateur compatible trouvé (Edge ou Chrome).' });
    return;
  }
  let browser;
  const consoleErrors = [];
  try {
    browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox', '--disable-gpu'] });
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const page = await context.newPage();
    page.on('console', (msg) => {
      if (msg.type() === 'error') consoleErrors.push(msg.text().slice(0, 400));
    });
    page.on('pageerror', (err) => consoleErrors.push(String(err && err.stack ? err.stack : err).slice(0, 400)));
    await page.goto(payload.url, { waitUntil: 'domcontentloaded', timeout: 25000 });
    await page.waitForTimeout(Math.max(0, Number(payload.waitMs || 800)));
    if (payload.fill && payload.fillValue != null) {
      await page.fill(payload.fill, String(payload.fillValue), { timeout: 8000 });
    }
    if (payload.click) {
      await page.click(payload.click, { timeout: 8000 });
      await page.waitForTimeout(500);
    }
    if (payload.selector) {
      await page.waitForSelector(payload.selector, { timeout: 8000 });
    }
    const title = await page.title();
    const finalUrl = page.url();
    let text = '';
    try {
      text = (await page.locator('body').innerText({ timeout: 4000 })).replace(/\s+\n/g, '\n').trim().slice(0, 2200);
    } catch (_) {}
    let screenshot = '';
    if (payload.screenshot) {
      const safeName = String(payload.screenshot).replace(/[^a-zA-Z0-9._-]/g, '_');
      const root = payload.root || process.cwd();
      const dir = path.join(root, '.desk-jobs');
      fs.mkdirSync(dir, { recursive: true });
      const target = path.join(dir, safeName.endsWith('.png') ? safeName : safeName + '.png');
      await page.screenshot({ path: target, fullPage: false });
      screenshot = path.relative(root, target).replace(/\\/g, '/');
    }
    emit({ ok: true, title, finalUrl, text, consoleErrors, screenshot });
  } catch (err) {
    emit({ ok: false, error: String(err && err.message ? err.message : err).slice(0, 600), consoleErrors });
  } finally {
    try { if (browser) await browser.close(); } catch (_) {}
  }
}

main().catch((err) => {
  emit({ ok: false, error: String(err && err.message ? err.message : err).slice(0, 600) });
  process.exitCode = 0;
});
