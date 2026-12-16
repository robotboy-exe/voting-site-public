// Picture reuse: choose a picture already on the server for the first candidate, then Save.
// usage: node picture_reuse.js <baseUrl> <adminCookie>
const { chromium } = require('playwright');
(async () => {
  const [base, cookie] = process.argv.slice(2);
  const out = { errors: [], uploadCalls: 0 };
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
  await ctx.addCookies([{ name: 'a_session', value: cookie, url: base + '/admin' }]);
  const page = await ctx.newPage();
  page.on('pageerror', e => out.errors.push(String(e)));
  page.on('request', r => { if (r.url().includes('/admin/ballot/picture')) out.uploadCalls += 1; });
  await page.goto(base + '/admin/ballot');
  await page.waitForSelector('#ballot-editor');
  const row = page.locator('.editor-candidate').nth(0);
  await row.locator('[data-menu-toggle]').click();
  await row.locator('[data-act="choose-existing"]').click();
  out.choices = await row.locator('.picture-choice').count();
  await row.locator('.picture-choice').first().click();
  out.pathSet = await row.locator('input[name="cand_image_path"]').inputValue();
  out.shaSet = await row.locator('input[name="cand_image_sha256"]').inputValue();
  out.otherUntouched = await page.locator('.editor-candidate').nth(1).locator('input[name="cand_image_sha256"]').inputValue();
  out.note = await row.locator('.editor-note').textContent();
  out.panelGone = (await row.locator('.picture-chooser').count()) === 0;
  await page.locator('#ballot-editor button[type="submit"]').click();
  await page.waitForLoadState('load');
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.error(String(e)); process.exit(1); });
