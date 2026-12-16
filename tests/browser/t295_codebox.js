// T295 real-browser check: refused for want of a code, the typed values stay, the code box has focus and fits a phone,
// and the same button finishes the job once the code is typed.
// usage: node t295_codebox.js <baseUrl> <totpCode> <cookie> <width> <height> <flow>   (flow: schedule | settings)
const { chromium } = require('playwright');

(async () => {
  const [base, code, cookie, width, height, flowName, futureIso] = process.argv.slice(2);
  const browser = await chromium.launch();
  const out = [];
  for (const [w, h] of [[parseInt(width, 10), parseInt(height, 10)]]) {
    for (const flow of [flowName]) {
      const ctx = await browser.newContext({ viewport: { width: w, height: h }, hasTouch: true, isMobile: true });
      await ctx.addCookies([{ name: 'a_session', value: cookie, url: base + '/admin' }]);
      const page = await ctx.newPage();
      const o = { width: w, flow };
      const cfg = flow === 'schedule'
        ? { path: '/admin/election', fill: { '#scheduled_opens_at': futureIso || '2026-11-20T09:30', '#window_minutes': '120' }, button: 'Save Schedule', box: '#schedule-totp', keep: ['#scheduled_opens_at', '#window_minutes'], done: 'full voting window will be 120 minutes' }
        : { path: '/admin/settings', fill: { '#session_minutes': '25', '#admin_idle_minutes': '40' }, button: 'Save Settings', box: '#settings-totp', keep: ['#session_minutes', '#admin_idle_minutes'], done: 'Time per voter is now 25 minutes.' };
      await page.goto(base + cfg.path);
      for (const [sel, val] of Object.entries(cfg.fill)) await page.fill(sel, val);
      await page.click(`button:has-text("${cfg.button}")`);
      await page.waitForSelector('.code-note');
      await page.waitForTimeout(300);
      o.note = (await page.textContent('.code-note')).trim();
      o.focusedId = await page.evaluate(() => document.activeElement && document.activeElement.id);
      o.kept = await page.evaluate(keep => keep.map(s => document.querySelector(s).value), cfg.keep);
      o.pageOverflows = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
      o.box = await page.$eval(cfg.box, e => { const r = e.getBoundingClientRect(); return { h: r.height, inView: r.top >= 0 && r.bottom <= window.innerHeight && r.left >= 0 && r.right <= window.innerWidth }; });
      o.button = await page.$eval(`button:has-text("${cfg.button}")`, e => { const r = e.getBoundingClientRect(); return { h: r.height }; });
      if (process.env.SHOT_DIR) await page.screenshot({ path: `${process.env.SHOT_DIR}/${w}-${flow}-asked.png` });
      await page.fill(cfg.box, code);
      await page.click(`button:has-text("${cfg.button}")`);
      await page.waitForSelector('.alert-success');
      o.success = (await page.textContent('.alert-success')).replace(/\s+/g, ' ').trim();
      o.keptAfter = await page.evaluate(keep => keep.map(s => document.querySelector(s).value), cfg.keep);
      o.noMoreNote = await page.$('.code-note') === null;
      out.push(o);
      await ctx.close();
    }
  }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
