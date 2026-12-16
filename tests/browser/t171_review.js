// T171 real-browser check: usage  node t171_review.js <baseUrl> <matricJs> <matricNoJs>
// Prints one JSON object of observations. Needs the globally installed playwright.
const { chromium } = require('playwright');

async function login(page, base, matric) {
  await page.goto(base + '/');
  await page.fill('input[name=matric_number]', matric);
  await Promise.all([page.waitForURL('**/ballot'), page.click('button[type=submit]')]);
}

async function pickAll(page) {
  const cards = await page.$$('.position-card');
  for (const card of cards) {
    if (await card.getAttribute('data-unopposed')) continue;
    await (await card.$('input[type=radio]')).check();
  }
}

async function pickVisible(page) {
  const cards = await page.$$('.position-card');
  for (const card of cards) {
    if (!(await card.isVisible()) || (await card.getAttribute('data-unopposed'))) continue;
    await (await card.$('input[type=radio]')).check();
  }
}

(async () => {
  const [base, matricJs, matricNoJs] = process.argv.slice(2);
  const out = {};
  const browser = await chromium.launch();

  // ---- JavaScript enabled, under the delivered CSP ----
  {
    const ctx = await browser.newContext();
    const page = await ctx.newPage();
    const violations = [];
    const posts = [];
    page.on('console', m => { if (/Content Security Policy|Refused to/i.test(m.text())) violations.push(m.text()); });
    page.on('request', r => { if (r.method() === 'POST') posts.push(new URL(r.url()).pathname); });
    await login(page, base, matricJs);
    const postsAfterLogin = posts.length;
    const vis = async s => page.isVisible(s);

    out.js_initial = { ballot: await vis('#ballot-section'), review: await vis('#review-section') };
    // T241: the seed ballot has two screens (President; then the grouped Vice President and General
    // Secretary). Next stays disabled and names what is missing; Review exists on the last screen only.
    out.js_missing = {
      nextDisabled: await page.isDisabled('#btn-next'),
      hint: (await page.textContent('#screen-hint')).trim(),
      reviewVisible: await vis('#btn-review'),
      visibleCards: await page.$$eval('.position-card', n => n.filter(x => x.offsetParent !== null).length),
      ballot: await vis('#ballot-section'), review: await vis('#review-section'),
      url: new URL(page.url()).pathname,
    };
    await pickVisible(page);
    await page.click('#btn-next');
    out.js_second = {
      hint: (await page.textContent('#screen-hint')).trim(),
      reviewVisible: await vis('#btn-review'),
      reviewDisabled: await page.isDisabled('#btn-review'),
      nextVisible: await vis('#btn-next'),
      visibleCards: await page.$$eval('.position-card', n => n.filter(x => x.offsetParent !== null).length),
    };
    await pickVisible(page);
    out.js_ready = { reviewDisabled: await page.isDisabled('#btn-review'), hintVisible: await vis('#screen-hint') };
    await page.click('#btn-review');
    out.js_review = {
      ballot: await vis('#ballot-section'), review: await vis('#review-section'),
      items: await page.$$eval('#review-list .review-item', n => n.map(x => x.textContent.trim())),
      changeLinks: await page.$$eval('#review-list a.review-change', n => n.map(x => x.getAttribute('href'))),
      submitDisabled: await page.isDisabled('#btn-submit'),
      url: new URL(page.url()).pathname,
      postsSinceLogin: posts.length - postsAfterLogin,
    };
    await page.click('#btn-edit');
    out.js_edit = {
      ballot: await vis('#ballot-section'), review: await vis('#review-section'),
      kept: await page.$$eval('.position-card:not([data-unopposed]) input[type=radio]:checked', n => n.length),
    };
    await page.click('#btn-review');
    // The direct Change link reopens its own screen with the pick kept.
    await page.click('#review-list a.review-change >> nth=0');
    out.js_change_link = {
      ballot: await vis('#ballot-section'), review: await vis('#review-section'),
      visibleCards: await page.$$eval('.position-card', n => n.filter(x => x.offsetParent !== null).map(x => x.getAttribute('data-position-title'))),
      kept: await page.$$eval('.position-card:not([data-unopposed]) input[type=radio]:checked', n => n.length),
    };
    await page.click('#btn-next');
    await page.click('#btn-review');
    await Promise.all([page.waitForURL('**/done'), page.click('#btn-submit')]);
    out.js_final = { url: new URL(page.url()).pathname, posts: posts.slice(postsAfterLogin), violations };
    await ctx.close();
  }

  // ---- JavaScript disabled: server-side review ----
  {
    const ctx = await browser.newContext({ javaScriptEnabled: false });
    const page = await ctx.newPage();
    await login(page, base, matricNoJs);
    out.nojs_initial = {
      reviewSubmit: await page.isVisible('#btn-review'),
      finalSubmitVisible: await page.isVisible('#btn-submit'),
      submitButtonsVisible: (await page.$$('#ballot-form button[type=submit]:visible')).length,
    };
    await Promise.all([page.waitForURL('**/review'), page.click('#btn-review')]);
    out.nojs_missing = { url: new URL(page.url()).pathname, error: (await page.textContent('#ballot-error')).trim() };
    await pickAll(page);
    await Promise.all([page.waitForURL('**/review'), page.click('#btn-review')]);
    out.nojs_review = {
      items: await page.$$eval('.review-item', n => n.map(x => x.textContent.trim())),
      hasConfirm: await page.isVisible('text=Confirm & Send Vote'),
    };
    await Promise.all([page.waitForURL('**/review'), page.click('text=Change Choices')]);
    out.nojs_edit = {
      kept: await page.$$eval('.position-card:not([data-unopposed]) input[type=radio]:checked', n => n.length),
      ballotVisible: await page.isVisible('#ballot-section'),
    };
    await Promise.all([page.waitForURL('**/review'), page.click('#btn-review')]);
    await Promise.all([page.waitForURL('**/done'), page.click('text=Confirm & Send Vote')]);
    out.nojs_final = { url: new URL(page.url()).pathname };
    await ctx.close();
  }

  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.error('BROWSER-SCRIPT-ERROR', e.message); process.exit(2); });
