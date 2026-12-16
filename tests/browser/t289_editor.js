// T286-T290 real-browser check of the ballot editor at phone width.
// usage: node t289_editor.js <baseUrl> <adminCookie> <totpCode> <webpFile>
// Prints one JSON object of observations; the Python test asserts on it.
const { chromium } = require('playwright');

(async () => {
  const [base, cookie, code, webp] = process.argv.slice(2);
  const out = { violations: [], consoleErrors: [] };
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
  await ctx.addCookies([{ name: 'a_session', value: cookie, url: base + '/admin' }]);
  const page = await ctx.newPage();
  page.on('console', m => {
    if (/Content Security Policy|Refused to/i.test(m.text())) out.violations.push(m.text());
    if (m.type() === 'error') out.consoleErrors.push(m.text());
  });
  page.on('pageerror', e => out.consoleErrors.push(String(e)));

  await page.goto(base + '/admin/ballot');
  await page.waitForSelector('#ballot-editor');

  // --- navigation and page width
  const shot = async (name) => { if (process.env.SHOT_DIR) await page.screenshot({ path: process.env.SHOT_DIR + '/' + name + '.png' }); };
  await shot('1-top');
  out.nav = await page.$$eval('.admin-nav a', a => a.map(x => ({ text: x.textContent.trim(), current: x.getAttribute('aria-current') })));
  const navBox = await page.$eval('.admin-nav', n => { const r = n.getBoundingClientRect(); return { top: r.top, bottom: r.bottom }; });
  out.navInFirstScreen = navBox.bottom <= 844;
  out.pageOverflowsSideways = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

  // --- T291: the phone editor stacks compact cards (no swipe strip, no counter)
  out.cardCount = await page.$$eval('.editor-position', n => n.length);
  out.noStrip = await page.evaluate(() => !document.getElementById('position-bar') && !document.querySelector('.position-strip')
    && getComputedStyle(document.getElementById('editor-positions')).overflowX === 'visible');
  await page.waitForTimeout(100);
  await shot('2-card2');

  // --- screens: switches, labels, block moves
  const state = () => page.$$eval('.editor-position', cs => cs.map(c => ({
    title: c.querySelector('input[name="pos_title"]').value,
    joined: c.querySelector('input[name="pos_join"]').checked,
    disabled: c.querySelector('input[name="pos_join"]').disabled,
    screen: c.querySelector('.screen-label').textContent.trim(),
    num: c.querySelector('.pos-num').textContent.trim(),
    value: c.querySelector('input[name="pos_join"]').value,
  })));
  // Screens card controls: row `i` (0-based) arrows and the link between row i and the row above it.
  // What the Screens card's boxes say, written out as "Screen 1: A + B. Screen 2: C." (T293: the card has no summary text)
  const summary = () => page.$$eval('#screens-list .screen-box', boxes => boxes.map(b =>
    b.querySelector('.screen-box-label').textContent + ': ' + Array.from(b.querySelectorAll('.row-title')).map(t => t.textContent).join(' + ') + '.').join(' '));
  const arrow = (i, dir) => page.click(`#screens-list [data-screen-act="${dir}"][data-index="${i}"]`);
  const link = (i) => page.click(`#screens-list [data-screen-act="toggle"][data-index="${i}"]`);
  const titles = async () => (await state()).map(c => c.title);
  const stepCols = async () => (await state()).map(c => c.screen);
  out.s0 = await state();
  out.sum0 = await summary();
  out.rowTitles0 = await page.$$eval('#screens-list .row-title', n => n.map(x => x.textContent));
  // The arrows are the one way to reorder: row 2 down swaps it with row 3, row 3 up brings it back.
  await arrow(1, 'down');
  out.arrowAfterDown = await titles();
  await arrow(2, 'up');
  out.arrowAfterUp = await titles();
  // The link between rows 1 and 2 joins them into one screen.
  await link(1);
  out.s1 = await state();
  out.sum1 = await summary();
  out.linkLabelJoined = await page.$eval('#screens-list [data-screen-act="toggle"][data-index="1"]', b => b.getAttribute('aria-label'));
  // Secretary (row 3, alone) moves up: it jumps over the whole box and never lands inside it.
  await arrow(2, 'up');
  out.s2 = await state();
  out.sum2 = await summary();
  // Vice President (row 3, inside the box) moves up: it moves inside the box and stays in it.
  await arrow(2, 'up');
  out.s3 = await state();
  // Moved up again from the top of the box: it leaves the box as a screen of its own.
  await arrow(1, 'up');
  out.s3b = await state();
  // Join Vice President and President again, then remove the head of that box from its position card.
  await link(2);
  out.s3c = await state();
  await page.click('.editor-position:nth-child(2) .pos-tools .menu [data-menu-toggle]');
  await page.click('.editor-position:nth-child(2) [data-act="remove-pos-ask"]');
  out.confirmShown = await page.$eval('.editor-position:nth-child(2) .menu-confirm', e => !e.hidden);
  await page.click('.editor-position:nth-child(2) [data-act="remove-pos"]');
  out.s4 = await state();
  out.sum4 = await summary();
  // President moves to the top: the first card's hidden link box is disabled and never joined.
  await arrow(1, 'up');
  out.s5 = await state();
  out.firstCardSwitchDisabled = out.s5[0].disabled;
  out.cardControlsLeft = await page.$$eval('.editor-position', cs => cs.map(c => c.querySelectorAll('[data-act="pos-up"],[data-act="pos-down"],[data-act="to-previous"],[data-act="to-next"],[data-act="screen-up"],[data-act="screen-down"],.switch-row,input[name="pos_join"]:not([hidden])').length));

  // --- upload without a fresh code: a code box opens beside the picture; the file is kept
  await page.evaluate(() => window.scrollTo(0, 0));
  const row = '.editor-position:nth-child(1) .editor-candidate:nth-child(1)';
  await page.setInputFiles(row + ' input.editor-file', webp);
  await page.waitForSelector(row + ' .code-prompt input');
  out.promptText = (await page.textContent(row + ' .editor-note')).trim();
  await page.fill(row + ' .code-prompt input', code);
  await page.click(row + ' .code-prompt button');
  await page.waitForFunction(r => !!document.querySelector(r + ' input[name="cand_image_sha256"]').value, row);
  out.pictureSet = await page.$eval(row + ' input[name="cand_image_sha256"]', i => i.value.length === 64);
  out.rowButtonText = (await page.textContent(row + ' .pick-text')).trim();
  out.noteAfterUpload = (await page.textContent(row + ' .editor-note')).trim();
  out.thumbShown = await page.$eval(row + ' .editor-thumb img', i => !!i.getAttribute('src'));
  // the new file shows in the pictures card with draft usage, Replace/Remove, and no Delete while used
  const item = '#pictures-card .picture-item:last-child';
  out.cardDraftUse = (await page.textContent(item + ' [data-draft-use]')).trim();
  out.cardButtons = await page.$$eval(item + ' [data-pic-act], ' + item + ' .picture-replace', n => n.map(b => b.hidden));
  await page.$eval('#pictures-card', e => e.scrollIntoView());
  await shot('4-pictures');
  await page.$eval('.editor-bottom', e => e.scrollIntoView());
  await shot('5-bottom');
  // Remove from candidate (in the form only), then Delete is offered
  await page.click(item + ' [data-pic-act="remove"]');
  out.afterRemoveDraftUse = (await page.textContent(item + ' [data-draft-use]')).trim();
  out.rowAfterRemove = await page.$eval(row + ' input[name="cand_image_sha256"]', i => i.value);
  out.deleteVisible = !(await page.$eval(item + ' [data-pic-act="delete"]', b => b.hidden));
  // The fresh-code period is still open (the upload used it), so Delete needs no code now.
  await page.click(item + ' [data-pic-act="delete"]');
  await page.waitForFunction(() => document.querySelectorAll('#pictures-card .picture-item').length === 0);
  out.picturesLeft = await page.$$eval('#pictures-card .picture-item', n => n.length);
  out.pageOverflowsSidewaysAfter = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

  await shot('3-after');
  // --- the link set in the Screens card is what gets saved: join rows 2 and 3, save, read the page back
  await link(2);
  out.beforeSave = await summary();
  await page.click('.save-bar button[type=submit]');
  await page.waitForSelector('#screens-list .screen-row');
  out.afterSaveSummary = await summary();
  out.afterSaveBadges = (await state()).map(c => c.screen);
  out.afterSaveNotice = (await page.textContent('.alert-success')).trim().slice(0, 60);
  out.afterSaveUrl = page.url().slice(page.url().indexOf('/admin'));
  await page.waitForTimeout(300);
  out.previewTopAfterSave = await page.$eval('#ballot-preview', e => Math.round(e.getBoundingClientRect().top));
  out.noteInPreview = await page.$eval('#ballot-preview .alert-success', e => !!e);

  // --- wide screen: cards stack too
  await page.setViewportSize({ width: 1100, height: 900 });
  out.wide = await page.evaluate(() => ({ overflowX: getComputedStyle(document.getElementById('editor-positions')).overflowX,
    pageOverflows: document.documentElement.scrollWidth > window.innerWidth }));
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
