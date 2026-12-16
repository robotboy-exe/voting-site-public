// T293 real-browser check of the phone-shaped "Preview of the saved ballot" frame and the card order.
// usage: node t293_preview.js <baseUrl> <adminCookie>   (optional env SHOT_DIR writes screenshots, never committed)
const { chromium } = require('playwright');

(async () => {
  const [base, cookie] = process.argv.slice(2);
  const browser = await chromium.launch();
  const result = [];
  for (const [w, h] of [[360, 800], [390, 844]]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h }, hasTouch: true, isMobile: true });
    await ctx.addCookies([{ name: 'a_session', value: cookie, url: base + '/admin' }]);
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.goto(base + '/admin/ballot');
    await page.waitForSelector('#phone-preview');
    const o = { width: w, height: h, errors };

    // Card order, top to bottom (document positions).
    o.order = await page.evaluate(() => {
      const top = e => Math.round(e.getBoundingClientRect().top + window.scrollY);
      const cards = Array.from(document.querySelectorAll('main > .card'));
      return {
        overview: top(cards[0]), editor: top(document.getElementById('editor-card')),
        screens: top(document.getElementById('screens-card')), pictures: top(document.getElementById('pictures-card')),
        preview: top(document.getElementById('ballot-preview')), freeze: top(document.querySelector('.danger-zone')),
        overviewHeading: cards[0].querySelector('h2').textContent,
        freezeIsLastCard: cards[cards.length - 1] === document.querySelector('.danger-zone'),
        screensInsideForm: !!document.getElementById('ballot-editor').contains(document.getElementById('screens-card')),
        saveBarInForm: !!document.getElementById('ballot-editor').querySelector('.save-bar #editor-totp'),
      };
    });
    o.noOldList = await page.evaluate(() => !document.querySelector('.screen-index, .screen-preview') && !/Voter Screen Preview/.test(document.body.textContent));
    o.noSummary = await page.evaluate(() => !document.getElementById('screens-summary') && !/Screen 1: .*Screen 2: /.test(document.getElementById('screens-card').textContent));

    await page.$eval('#phone-preview', e => e.scrollIntoView({ block: 'start' }));
    o.pageOverflows = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    o.frame = await page.$eval('.phone-frame', f => { const r = f.getBoundingClientRect(); return { w: r.width, h: r.height, left: r.left, right: r.right, centred: Math.abs((r.left + r.right) / 2 - window.innerWidth / 2) <= 1.5 }; });
    o.frameVsWindow = o.frame.h / h;
    o.band = await page.$eval('.phone-band', b => { const cs = getComputedStyle(b); return { text: b.textContent.trim(), bg: cs.backgroundColor }; });

    // One screen at a time: step through every screen with Next, then back with Previous.
    o.total = await page.$eval('#phone-preview', e => parseInt(e.getAttribute('data-total'), 10));
    o.screens = [];
    // wait until the strip has finished its smooth scroll and rests on screen `index` (0-based)
    const settled = (index) => page.waitForFunction(n => { const s = document.getElementById('phone-screens'); return Math.abs(s.scrollLeft - n * s.clientWidth) < 1; }, index);
    const snap = async (k) => page.evaluate(() => {
      const strip = document.getElementById('phone-screens'), width = strip.clientWidth;
      const at = Math.round(strip.scrollLeft / width), slide = strip.children[at];
      const frame = document.querySelector('.phone-frame').getBoundingClientRect();
      const sr = slide.getBoundingClientRect();
      const chips = Array.from(slide.querySelectorAll('.chip'));
      const prev = document.querySelector('[data-preview-step="-1"]'), next = document.querySelector('[data-preview-step="1"]');
      const rect = b => { const r = b.getBoundingClientRect(); return { w: r.width, h: r.height, inView: r.left >= 0 && r.right <= window.innerWidth }; };
      return {
        count: document.getElementById('phone-count').textContent, at,
        dotsOn: Array.from(document.querySelectorAll('.phone-dot')).map(d => d.classList.contains('is-on')),
        prevDisabled: prev.disabled, nextDisabled: next.disabled, prev: rect(prev), next: rect(next),
        slideInsideFrame: sr.left >= frame.left - 1 && sr.right <= frame.right + 1,
        scrollsInside: getComputedStyle(slide).overflowY === 'auto', overflows: slide.scrollHeight > slide.clientHeight + 1,
        chipsClipped: chips.filter(c => { const r = c.getBoundingClientRect(); return r.right > sr.right + 0.5 || r.left < sr.left - 0.5; }).length,
        chipCount: chips.length, titles: Array.from(slide.querySelectorAll('h3')).map(t => t.textContent),
        pageOverflows: document.documentElement.scrollWidth > window.innerWidth,
      };
    });
    for (let k = 0; k < o.total; k++) {
      o.screens.push(await snap(k));
      if (process.env.SHOT_DIR) await page.screenshot({ path: `${process.env.SHOT_DIR}/${w}-preview-${k + 1}.png` });
      if (k < o.total - 1) {
        await page.click('[data-preview-step="1"]');
        await page.waitForFunction(n => document.getElementById('phone-count').textContent === 'Screen ' + n + ' of ' + document.getElementById('phone-preview').getAttribute('data-total'), k + 2);
        await settled(k + 1);
      }
    }
    await page.click('[data-preview-step="-1"]');
    await page.waitForFunction(n => document.getElementById('phone-count').textContent.startsWith('Screen ' + n + ' '), o.total - 1);
    await settled(o.total - 2);
    o.backOne = (await snap(0)).count;
    // Swiping sideways (scrolling the strip) moves the count and the dots with it.
    await page.evaluate(() => { const s = document.getElementById('phone-screens'); s.scrollTo({ left: 0 }); });
    await page.waitForFunction(() => document.getElementById('phone-count').textContent.startsWith('Screen 1 '));
    await page.evaluate(() => { const s = document.getElementById('phone-screens'); s.scrollTo({ left: s.clientWidth * 2 }); });
    await page.waitForFunction(() => document.getElementById('phone-count').textContent.startsWith('Screen 3 '));
    await settled(2);
    o.afterSwipe = await snap(0);
    result.push(o);
    await ctx.close();
  }
  await browser.close();
  console.log(JSON.stringify(result));
})().catch(e => { console.error(e); process.exit(1); });
