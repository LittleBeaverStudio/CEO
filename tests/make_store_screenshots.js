// Light-theme store screenshot client. Reads URL + company id from the Python server process.
const { chromium } = require('C:/Users/Administrator/.workbuddy/binaries/node/workspace/node_modules/playwright');
const fs = require('fs');
const path = require('path');

const url = process.argv[2];
const companyId = process.argv[3];
const flag = process.argv[4];
const out = 'D:/python/首席执行官/microsoft_store_v1.0.9/screenshots';

const shots = [
  ['06-ai-assistant.png', 'import', null, 'assistant'],
];

(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: 'C:/Users/Administrator/AppData/Local/ms-playwright/chromium-1234/chrome-win64/chrome.exe'
  });
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1 });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await page.evaluate(() => localStorage.setItem('ceo-theme', 'light'));
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(400);
  const isLight = await page.evaluate(() => document.body.classList.contains('light'));
  if (!isLight) throw new Error('light theme not active');
  await page.selectOption('#companySelectDash', companyId);
  await page.waitForTimeout(300);
  for (const [file, tab, anchor, action] of shots) {
    await page.click(`[data-tab="${tab}"]`);
    await page.waitForTimeout(600);
    if (action === 'detail') {
      await page.locator('#ctRows tr button[data-act="edit"]').first().click();
      await page.locator('#contractDetailDialog').waitFor({ state: 'visible' });
      await page.waitForTimeout(400);
    } else if (action === 'assistant') {
      await page.click('#assistantLauncher');
      await page.locator('#assistantPanel').waitFor({ state: 'visible' });
      await page.waitForTimeout(400);
    } else if (action === 'invoice-items') {
      await page.selectOption('#invoiceLedgerMode', 'items');
      await page.waitForTimeout(500);
    } else if (tab === 'dashboard') {
      await page.waitForSelector('#usageCoverageChart canvas');
      if (anchor === 'BOTTOM' || anchor === 'TOP') {
        await page.evaluate(a => window.scrollTo(0, a === 'TOP' ? 0 : document.body.scrollHeight), anchor);
      } else {
        let target;
        if (anchor.startsWith('#')) {
          target = page.locator(anchor);
          await target.waitFor({ state: 'visible' });
        } else {
          target = page.locator('h2').filter({ hasText: anchor }).first();
          await target.waitFor();
        }
        await target.scrollIntoViewIfNeeded();
        await page.evaluate(() => window.scrollBy(0, -20));
      }
      await page.waitForTimeout(500);
      // Charts render lazily; force a redraw after scrolling.
      await page.evaluate(() => window.dispatchEvent(new Event('resize')));
      await page.waitForTimeout(1200);
    } else {
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.waitForTimeout(300);
    }
    await page.screenshot({ path: path.join(out, file), fullPage: false });
    console.log('saved', file, anchor || '');
    if (action === 'detail') {
      await page.locator('#contractDetailDialog [data-close]').click();
      await page.waitForTimeout(200);
    }
  }
  await browser.close();
  if (flag) fs.writeFileSync(flag, 'done');
  if (errors.length) throw new Error('page errors: ' + errors.slice(0, 3).join(' | '));
  console.log('SHOTS_OK');
})().catch(e => { console.error(e); process.exit(1); });
