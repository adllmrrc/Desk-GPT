import { _electron as electron } from 'playwright-core';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const executablePath = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const app = await electron.launch({
  executablePath,
  args: [ROOT],
  cwd: ROOT,
  env: { ...process.env, DESK_GPT_DEV: '0' },
  timeout: 60000,
});
try {
  const page = await app.firstWindow({ timeout: 30000 });
  const logs = [];
  page.on('console', (m) => logs.push(m.type() + ': ' + m.text()));
  page.on('pageerror', (e) => logs.push('PAGEERROR: ' + e.message));
  await page.waitForSelector('[data-testid="composer-input"]', { timeout: 15000 });
  await page
    .waitForFunction(() => !document.getElementById('boot-overlay') || document.body.classList.contains('booted'), null, {
      timeout: 15000,
    })
    .catch(() => {});
  await page.waitForTimeout(2400);
  console.log('title:', await page.title());
  console.log('status:', (await page.locator('[data-testid="server-status"]').innerText()).replace(/\n/g, ' | '));
  console.log('desk:', await page.evaluate(() => typeof window.desk));
  console.log('window:', await page.evaluate(() => ({ w: innerWidth, h: innerHeight, dpr: devicePixelRatio })));
  console.log('logs:', logs);
  await page.screenshot({ path: path.join(ROOT, 'tests', 'screenshots', '01-empty.png') });
} finally {
  await app.close();
}
