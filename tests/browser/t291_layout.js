// T291 real-browser layout check of the positions editor at phone widths.
// usage: node t291_layout.js <baseUrl> <adminCookie>   (optional env SHOT_DIR writes screenshots, never committed)
// Prints one JSON object per viewport; the Python test asserts on it.
const { chromium } = require('playwright');

(async () => {
  const [base, cookie] = process.argv.slice(2);
  const browser = await chromium.launch();
  const result = [];
  for (const [w, h] of [[360, 800], [390, 844]]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h }, hasTouch: true, isMobile: true });
    await ctx.addCookies([{ name: 'a_session', value: cookie, url: base + '/admin' }]);
    const page = await ctx.newPage();
    await page.goto(base + '/admin/ballot');
    await page.waitForSelector('#ballot-editor');
    const o = { width: w, height: h };

    o.pageOverflows = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    o.candidateCounts = await page.$$eval('.editor-position', cs => cs.map(c => c.querySelectorAll('.editor-candidate').length));

    // Nothing inside the editor sticks out sideways, and no visible label or button text is cut off.
    o.offscreen = await page.evaluate(() => {
      const bad = [];
      document.querySelectorAll('#ballot-editor *').forEach(e => {
        const r = e.getBoundingClientRect();
        if (r.width && r.height && (r.left < -0.5 || r.right > window.innerWidth + 0.5)) bad.push((e.className || e.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
      });
      return bad;
    });
    o.clipped = await page.evaluate(() => {
      const bad = [];
      document.querySelectorAll('#ballot-editor .btn, #ballot-editor .pos-name, #ballot-editor .screen-label, #ballot-editor .switch-row span, #ballot-editor .field-label, #ballot-editor .code-hint').forEach(e => {
        if (e.offsetParent !== null && e.scrollWidth > e.clientWidth + 1) bad.push(e.textContent.trim().slice(0, 40));
      });
      return bad;
    });

    // Touch targets: every visible button, picture tile and switch row is at least 44 px each way.
    o.small = await page.evaluate(() => {
      const bad = [];
      document.querySelectorAll('#ballot-editor button, #ballot-editor .editor-tile, #ballot-editor .switch-row, #ballot-editor input[type=text]').forEach(e => {
        if (e.offsetParent === null) return;
        const r = e.getBoundingClientRect();
        if (r.height < 43.5 || (e.tagName === 'BUTTON' && r.width < 43.5)) bad.push((e.getAttribute('aria-label') || e.className || e.tagName) + ' ' + r.width.toFixed(0) + 'x' + r.height.toFixed(0));
      });
      return bad;
    });
    o.tileSize = await page.$eval('.editor-tile', e => { const r = e.getBoundingClientRect(); return [r.width, r.height]; });
    o.iconButtonsWithoutName = await page.$$eval('#ballot-editor .icon-btn', bs => bs.filter(b => !(b.getAttribute('aria-label') || '').trim()).length);
    o.iconButtons = await page.$$eval('#ballot-editor .icon-btn', bs => bs.length);

    // The Screens card: one row per position in order, a link toggle between neighbours, joined rows in one box.
    o.screens = await page.evaluate(() => ({
      rows: document.querySelectorAll('#screens-list .screen-row').length,
      links: Array.from(document.querySelectorAll('#screens-list .link-toggle')).map(b => b.textContent.trim().split(' ').slice(0, 2).join(' ')),
      boxes: Array.from(document.querySelectorAll('#screens-list .screen-box')).map(b => ({ label: b.querySelector('.screen-box-label').textContent, rows: b.querySelectorAll('.screen-row').length })),
      rowButtonsNamed: Array.from(document.querySelectorAll('#screens-list .icon-btn')).every(b => /^Move .+ (up|down)$/.test(b.getAttribute('aria-label'))),
      rowsHeight: Math.min(...Array.from(document.querySelectorAll('#screens-list .screen-row')).map(r => r.getBoundingClientRect().height)),
      cardHeightScreens: document.getElementById('screens-card').getBoundingClientRect().height / window.innerHeight,
    }));

    // Height: the tallest card needs at most 1.5 screens.
    o.tallestCardScreens = await page.$$eval('.editor-position', cs => Math.max(...cs.map(c => c.getBoundingClientRect().height))) / h;

    // Sticky bar: sits on the bottom edge while the form is on screen ...
    await page.$eval('.editor-position:nth-child(3)', e => e.scrollIntoView({ block: 'start' }));
    o.barAtBottomEdge = await page.$eval('.save-bar', b => Math.abs(b.getBoundingClientRect().bottom - window.innerHeight) <= 1.5);
    o.barHoldsCodeAndSave = await page.$eval('.save-bar', b => !!b.querySelector('#editor-totp') && /Save Ballot/.test(b.textContent));
    // ... and at the end of the form it rests below the last content, covering none of it.
    await page.evaluate(() => {
      const f = document.getElementById('ballot-editor').getBoundingClientRect();
      window.scrollTo(0, f.bottom + window.scrollY - window.innerHeight + 24);
    });
    o.barOverlaps = await page.evaluate(() => {
      const bar = document.querySelector('.save-bar').getBoundingClientRect();
      const bad = [];
      document.querySelectorAll('#ballot-editor .btn-add, #ballot-editor .code-hint, #ballot-editor .editor-position:last-of-type').forEach(e => {
        const r = e.getBoundingClientRect();
        if (r.bottom > bar.top + 0.5 && r.top < bar.bottom) bad.push(e.className);
      });
      return bad;
    });
    if (process.env.SHOT_DIR) await page.screenshot({ path: `${process.env.SHOT_DIR}/${w}-end.png` });

    // Menus: each opens inside the viewport and its items are 44 px high.
    o.menus = [];
    for (const sel of ['.editor-position:nth-child(1) .pos-tools .menu', '.editor-position:nth-child(3) .editor-candidate:nth-child(6) .menu', '.editor-position:nth-child(4) .pos-tools .menu']) {
      await page.$eval(sel, e => e.scrollIntoView({ block: 'center' }));
      await page.click(sel + ' [data-menu-toggle]');
      o.menus.push(await page.$eval(sel + ' .menu-panel', p => {
        const r = p.getBoundingClientRect();
        const items = Array.from(p.querySelectorAll('.menu-item')).filter(i => i.offsetParent !== null);
        return { inView: r.left >= 0 && r.right <= window.innerWidth, items: items.length,
                 minItem: Math.min(...items.map(i => i.getBoundingClientRect().height)),
                 clipped: items.filter(i => i.scrollWidth > i.clientWidth + 1).length };
      }));
      if (process.env.SHOT_DIR) await page.screenshot({ path: `${process.env.SHOT_DIR}/${w}-menu${o.menus.length}.png` });
      await page.keyboard.press('Escape');
    }
    result.push(o);
    await ctx.close();
  }
  await browser.close();
  console.log(JSON.stringify(result));
})().catch(e => { console.error(e); process.exit(1); });
