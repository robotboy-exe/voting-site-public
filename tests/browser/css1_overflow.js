// css-1 real-browser check: usage  node css1_overflow.js <baseUrl> <matric>
// Prints one JSON object. /verify at 320 and 360 px (document overflow, hashes inside their card, a hash
// copied with Ctrl+C is the exact 64-character string), the voter ballot at 320 and 360 px (a long unbroken
// candidate name stays inside its label), and the computed font of the shared button rule.
const { chromium } = require('playwright');

(async () => {
  const [base, matric] = process.argv.slice(2);
  const browser = await chromium.launch();
  const out = { verify: {}, ballot: {}, buttonFont: null };

  for (const w of [320, 360]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: 800 }, permissions: ['clipboard-read', 'clipboard-write'] });
    const page = await ctx.newPage();
    await page.goto(base + '/verify');
    await page.evaluate(() => document.fonts.ready);
    const geo = await page.evaluate(() => {
      const de = document.documentElement;
      const hashes = Array.from(document.querySelectorAll('td code')).map((c) => {
        const card = c.closest('.card').getBoundingClientRect();
        const rects = Array.from(c.getClientRects());
        return { text: c.textContent, right: Math.max(...rects.map((r) => r.right)), cardRight: card.right, lineBoxes: rects.length };
      });
      return { vw: de.clientWidth, scrollWidth: Math.max(de.scrollWidth, document.body.scrollWidth), hashes };
    });
    const copied = [];
    for (const el of await page.$$('td code')) {
      await el.evaluate((e) => { const s = getSelection(); s.removeAllRanges(); const r = document.createRange(); r.selectNodeContents(e); s.addRange(r); });
      await page.keyboard.press('Control+C');
      copied.push({ clip: await page.evaluate(() => navigator.clipboard.readText()), dom: await el.evaluate((e) => e.textContent) });
    }
    out.verify[w] = { ...geo, copied };
    await ctx.close();
  }

  for (const w of [320, 360]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: 800 } });
    const page = await ctx.newPage();
    await page.goto(base + '/');
    await page.fill('input[name=matric_number]', matric);
    await Promise.all([page.waitForURL('**/ballot'), page.click('button[type=submit]')]);
    await page.evaluate(() => document.fonts.ready);
    out.ballot[w] = await page.evaluate(() => {
      const de = document.documentElement;
      const spills = Array.from(document.querySelectorAll('.choice-label')).filter((l) => l.offsetParent !== null).map((l) => {
        const lr = l.getBoundingClientRect();
        const t = l.querySelector('.choice-text').getBoundingClientRect();
        return { text: l.querySelector('.choice-text').textContent, spill: Math.round((t.right - lr.right) * 10) / 10 };
      });
      return { vw: de.clientWidth, scrollWidth: Math.max(de.scrollWidth, document.body.scrollWidth), spills };
    });
    if (w === 320) out.buttonFont = await page.evaluate(() => getComputedStyle(document.querySelector('button.btn')).fontFamily);
    await ctx.close();
  }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e.stack || e); process.exit(1); });
