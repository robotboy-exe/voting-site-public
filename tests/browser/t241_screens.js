// T241 real-browser check of grouped ballot screens: usage  node t241_screens.js <baseUrl> <matric>
// Seed shape: screen 1 = President + General Secretary (non-contiguous group), screen 2 = Vice President,
// with a vetted picture on one candidate of each screen. Prints one JSON object of observations.
const { chromium } = require('playwright');

(async () => {
  const [base, matric] = process.argv.slice(2);
  const out = {};
  const browser = await chromium.launch();
  const ctx = await browser.newContext();
  const page = await ctx.newPage();
  const posts = [];
  const images = [];
  const violations = [];
  page.on('console', m => { if (/Content Security Policy|Refused to/i.test(m.text())) violations.push(m.text()); });
  page.on('request', r => {
    if (r.method() === 'POST') posts.push(new URL(r.url()).pathname);
    if (/\/static\/candidates\//.test(r.url())) images.push(new URL(r.url()).pathname);
  });

  await page.goto(base + '/');
  await page.fill('input[name=matric_number]', matric);
  await Promise.all([page.waitForURL('**/ballot'), page.click('button[type=submit]')]);

  const titles = () => page.$$eval('.position-card', n => n.filter(x => x.offsetParent !== null).map(x => x.getAttribute('data-position-title')));
  const segs = () => page.$$eval('.screen-seg', n => n.map(li => ({
    status: li.querySelector('.screen-seg-status').textContent.trim(),
    current: li.querySelector('button').getAttribute('aria-current'),
    disabled: li.querySelector('button').disabled,
    checkVisible: getComputedStyle(li.querySelector('.screen-seg-check')).visibility === 'visible',
  })));
  const pickVisible = async () => {
    for (const card of await page.$$('.position-card')) {
      if (!(await card.isVisible()) || (await card.getAttribute('data-unopposed'))) continue;
      await (await card.$('input[type=radio]')).check();
    }
  };
  const checkedCount = () => page.$$eval('.position-card:not([data-unopposed]) input[type=radio]:checked', n => n.length);
  const imgSrcSet = () => page.$$eval('.ballot-screen', n => n.map(s => Array.from(s.querySelectorAll('img.candidate-img')).filter(i => i.getAttribute('src')).length));

  out.initial = {
    titles: await titles(), segs: await segs(),
    hint: (await page.textContent('#screen-hint')).trim(),
    nextDisabled: await page.isDisabled('#btn-next'), prevVisible: await page.isVisible('#btn-prev'),
    reviewVisible: await page.isVisible('#btn-review'),
    progressText: (await page.textContent('#screen-progress')).replace(/\s+/g, ' ').trim(),
    domCards: (await page.$$('#ballot-form .position-card')).length, forms: (await page.$$('form#ballot-form')).length,
    autocomplete: await page.getAttribute('#ballot-form', 'autocomplete'),
    imgSrcPerScreen: await imgSrcSet(), imageRequests: images.length,
  };

  // No skipping ahead: a hash for a later screen is clamped to the first incomplete one, and the later
  // segment cannot be activated.
  await page.evaluate(() => { location.hash = '#screen-2'; });
  await page.reload();
  out.skip_hash = { titles: await titles(), segs: await segs() };
  await page.click('.screen-seg-btn[data-seg-button="2"]', { force: true, timeout: 1500 }).catch(() => {});
  out.skip_click = { titles: await titles() };

  await pickVisible();
  out.s1_done = { nextDisabled: await page.isDisabled('#btn-next'), hintVisible: await page.isVisible('#screen-hint'), segs: await segs() };
  // The picture request for screen 2 starts after the click handler returns, so wait for it together with the click
  // instead of reading the list straight away. The wait is armed before the click; no sleeps.
  const seenBeforeNext = new Set(images);
  const IMG_WAIT_MS = 5000;
  const secondImage = page.waitForRequest(
    r => /\/static\/candidates\//.test(r.url()) && !seenBeforeNext.has(new URL(r.url()).pathname),
    { timeout: IMG_WAIT_MS }).then(() => null, e => e);
  await page.click('#btn-next');
  const imgWaitError = await secondImage;
  if (imgWaitError) throw new Error('no new candidate image request within ' + IMG_WAIT_MS + ' ms after clicking Next (screen 2 image never requested): ' + imgWaitError.message);
  out.s2 = {
    titles: await titles(), segs: await segs(), prevVisible: await page.isVisible('#btn-prev'),
    nextVisible: await page.isVisible('#btn-next'), reviewVisible: await page.isVisible('#btn-review'),
    focus: await page.evaluate(() => document.activeElement && document.activeElement.id),
    imgSrcPerScreen: await imgSrcSet(), imageRequests: Array.from(new Set(images)).length,
  };

  await page.click('#btn-prev');
  out.back_to_s1 = { titles: await titles(), kept: await checkedCount() };
  await page.click('.screen-seg-btn[data-seg-button="2"]');
  out.reopen = { titles: await titles() };
  await page.click('.screen-seg-btn[data-seg-button="1"]');
  out.reopen_completed = { titles: await titles(), kept: await checkedCount() };

  // History restoration: a pick made on screen 2 does not come back after leaving and returning.
  await page.click('#btn-next');
  await pickVisible();
  const pickBefore = await checkedCount();
  await page.goto(base + '/static/app.css');
  await page.goBack();
  await page.waitForSelector('#ballot-form');
  out.history = { before: pickBefore, after: await checkedCount(), titles: await titles(), segs: await segs() };

  // Server rejection: submit one pick short straight to /review; the server echoes the valid picks and the page
  // opens and focuses the first incomplete screen.
  await pickVisible();            // screen 1 first (history restored the first screen)
  await page.click('#btn-next');
  await pickVisible();
  await page.evaluate(() => {
    document.querySelectorAll('.ballot-screen:nth-of-type(2) input[type=radio]:checked').forEach(r => { r.checked = false; });
    const f = document.getElementById('ballot-form'); f.action = '/review'; f.submit();
  });
  await page.waitForURL('**/review');
  out.rejected = {
    error: (await page.textContent('#ballot-error')).trim(),
    titles: await titles(), kept: await checkedCount(),
    focus: await page.evaluate(() => document.activeElement && document.activeElement.id),
    segs: await segs(),
  };

  // Complete it and submit; the only ballot-writing POST is the single final /vote.
  const sinceReject = posts.length;
  await pickVisible();
  await page.click('#btn-review');
  out.review = { rows: await page.$$eval('#review-list .review-item', n => n.length), submitDisabled: await page.isDisabled('#btn-submit'),
                 postsDuringReview: posts.length - sinceReject };
  await Promise.all([page.waitForURL('**/done'), page.click('#btn-submit')]);
  out.final = { url: new URL(page.url()).pathname, posts: posts.slice(sinceReject), violations };

  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.error('BROWSER-SCRIPT-ERROR', e.message); process.exit(2); });
