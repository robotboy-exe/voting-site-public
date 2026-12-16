// Voter pages style 1: real-browser check of the :has()-gated voter page styling under the delivered CSP.
// usage: node voter_pages_style.js '<json args>'  -> prints one JSON object
// args: {A, B, phase, matrics: [...], adminToken, guards: {name: selector}}
// A serves the stylesheet without the voter-pages block (master), B the full stylesheet. Both share the
// database and, being the same host, the cookies.
const { chromium } = require('playwright');

const WIDTHS = [320, 360, 390, 768, 1280];
const SIZES = ['100%', '200%', '300%'];

// Overflow, clipping, text out of its box, overlapping text, tap targets and contrast, all measured.
const DETECT = () => {
  const vw = document.documentElement.clientWidth;
  const out = { vw, scrollWidth: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
    overflow: [], clipped: [], textOut: [], overlap: [], tap: [], contrast: [], minContrast: 99, taps: 0 };
  const visible = (el) => { const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || cs.display === 'none') return false;
    const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const name = (el) => el.tagName.toLowerCase() + (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\s+/).join('.') : '');
  const desc = (el) => name(el) + ' "' + (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 30) + '"';
  const lines = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = walker.nextNode())) {
    if (!n.textContent.trim()) continue;
    const el = n.parentElement; if (!visible(el) || el.closest('.visually-hidden')) continue;
    const range = document.createRange(); range.selectNodeContents(n);
    for (const r of range.getClientRects()) if (r.width >= 0.5 && r.height >= 0.5) lines.push({ el, r });
  }
  for (const { el, r } of lines) {
    if (r.right > vw + 0.5 || r.left < -0.5) out.overflow.push(desc(el));
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      const cs = getComputedStyle(a);
      if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') {
        const ar = a.getBoundingClientRect();
        if (r.right > ar.right + 0.5 || r.left < ar.left - 0.5 || r.bottom > ar.bottom + 0.5 || r.top < ar.top - 0.5) out.clipped.push(desc(el));
      }
    }
    const box = el.closest('button, a, .btn, .badge, .alert, .result-badge, .unopposed-mark, code, td, th, li, .card, .voter-identity');
    if (box) { const b = box.getBoundingClientRect(); if (r.right > b.right + 0.5 || r.left < b.left - 0.5) out.textOut.push(desc(el)); }
  }
  for (const el of document.querySelectorAll('body *')) {
    if (!visible(el) || el.closest('.visually-hidden')) continue;
    const r = el.getBoundingClientRect();
    if (r.right > vw + 0.5 || r.left < -0.5) out.overflow.push('box ' + name(el));
  }
  for (let i = 0; i < lines.length; i++) for (let j = i + 1; j < lines.length; j++) {
    const a = lines[i], b = lines[j]; if (a.el === b.el || a.el.contains(b.el) || b.el.contains(a.el)) continue;
    const w = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
    const h = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
    if (w > 1 && h > 2) out.overlap.push(desc(a.el) + ' x ' + desc(b.el));
  }
  for (const el of document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea')) {
    if (!visible(el) || el.closest('.visually-hidden')) continue;
    out.taps += 1;
    const r = el.getBoundingClientRect();
    if (r.height < 44 - 0.01 || r.width < 44 - 0.01) out.tap.push(desc(el) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
  }
  const parse = (c) => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number); return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }; };
  const lum = (c) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }; return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); };
  const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  const bgsOf = (el) => {
    for (let a = el; a; a = a.parentElement) {
      const cs = getComputedStyle(a);
      if (cs.backgroundImage.includes('linear-gradient')) return (cs.backgroundImage.match(/rgba?\([^)]+\)/g) || []).map(parse);
      const c = parse(cs.backgroundColor); if (c && c.a > 0.5) return [c];
    }
    return [{ r: 255, g: 255, b: 255, a: 1 }];
  };
  const seen = new Set();
  for (const { el } of lines) {
    if (seen.has(el)) continue; seen.add(el);
    const cs = getComputedStyle(el); const fg = parse(cs.color);
    const size = parseFloat(cs.fontSize); const bold = parseInt(cs.fontWeight, 10) >= 700;
    const need = (size >= 24 || (bold && size >= 18.66)) ? 3 : 4.5;
    for (const bg of bgsOf(el)) {
      const k = ratio(fg, bg); out.minContrast = Math.min(out.minContrast, Math.round(k * 100) / 100);
      if (k < need) out.contrast.push(desc(el) + ' ' + k.toFixed(2));
    }
  }
  for (const k of ['overflow', 'clipped', 'textOut', 'overlap', 'tap', 'contrast']) out[k] = [...new Set(out[k])];
  return out;
};

// Page-specific measurements, per view. The closed page's results link: the full stop that follows it in
// the markup must sit on the link's last line, right after it (not stranded beside a button or on a line of
// its own). The no-script review's Change controls: pills (round ends, 2px edge) that never stretch across
// their row.
const EXTRAS = () => {
  const out = {};
  const link = document.querySelector('.card p > a[href="/"]');
  if (link) {
    const dot = link.nextSibling;
    const r = document.createRange(); r.selectNodeContents(dot);
    const d = r.getBoundingClientRect(); const last = [...link.getClientRects()].pop();
    const t = document.createRange(); t.selectNodeContents(link); const lastText = [...t.getClientRects()].pop();
    out.fullStop = { text: dot.textContent, gap: Math.round((d.left - last.right) * 10) / 10,
      fromText: Math.round((d.left - lastText.right) * 10) / 10,
      sameLine: d.top >= last.top - 0.5 && d.bottom <= last.bottom + 0.5 };
  }
  const pills = [...document.querySelectorAll('.review-item > .review-change')];
  if (pills.length) {
    out.change = pills.map((e) => { const cs = getComputedStyle(e); const li = e.parentElement; const lcs = getComputedStyle(li);
      const inner = li.clientWidth - parseFloat(lcs.paddingLeft) - parseFloat(lcs.paddingRight);
      return { radius: cs.borderTopLeftRadius, edge: cs.borderTopWidth, w: Math.round(e.getBoundingClientRect().width), inner: Math.round(inner) }; });
  }
  return out;
};

// The voter-pages rules set aside in place: does anything on this page compute differently without them?
const OWN_RULES_INERT = () => {
  const sig = () => [...document.querySelectorAll('html, html *')].map((el) => { const cs = getComputedStyle(el); const p = [];
    for (let i = 0; i < cs.length; i++) if (!cs[i].startsWith('--')) p.push(cs[i] + ':' + cs.getPropertyValue(cs[i]));
    return el.tagName + '|' + p.join(';'); });
  const before = sig(); let removed = 0;
  const strip = (list) => { for (let i = list.cssRules.length - 1; i >= 0; i--) { const r = list.cssRules[i];
    if (r.selectorText && /^(body:not\(\[class\]\):has\(|body\.entry:not\(:has\(form\)\))/.test(r.selectorText)) { list.deleteRule(i); removed += 1; }
    else if (r.cssRules) strip(r); } };
  for (const sh of document.styleSheets) strip(sh);
  const after = sig();
  return { removed, same: before.length === after.length && before.every((x, i) => x === after[i]) };
};

// Remove every rule whose selector uses :has(), as a browser without :has() would, then fingerprint the
// computed style of every element.
const NO_HAS_STYLES = () => {
  const strip = (list) => { for (let i = list.cssRules.length - 1; i >= 0; i--) { const r = list.cssRules[i];
    if (r.selectorText && r.selectorText.includes(':has(')) list.deleteRule(i); else if (r.cssRules) strip(r); } };
  for (const s of document.styleSheets) strip(s);
  return [...document.querySelectorAll('body, body *')].map((el) => {
    const cs = getComputedStyle(el); const parts = [];
    for (let i = 0; i < cs.length; i++) { const p = cs[i]; if (!p.startsWith('--')) parts.push(p + ':' + cs.getPropertyValue(p)); }
    return el.tagName + '|' + parts.join(';');
  });
};

(async () => {
  const args = JSON.parse(process.argv[2]);
  const { A, B, phase, matrics, adminToken, guards } = args;
  const browser = await chromium.launch();
  const out = { phase, pages: [], csp: [], errors: [] };
  const track = (page) => {
    page.on('console', (m) => { if (/Content Security Policy|Refused to/i.test(m.text())) out.csp.push(m.text()); });
    page.on('pageerror', (e) => out.errors.push(e.message));
  };
  const newCtx = async (js = true, admin = true) => {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 800 }, deviceScaleFactor: 1, javaScriptEnabled: js });
    if (admin) await ctx.addCookies([{ name: 'a_session', value: adminToken, domain: 'localhost', path: '/admin', httpOnly: true, secure: true, sameSite: 'Strict' }]);
    const page = await ctx.newPage(); track(page);
    return { ctx, page };
  };
  const matched = (page) => page.evaluate((g) => Object.keys(g).filter((k) => document.body.matches(g[k])), guards);
  const ready = (page) => page.evaluate(() => document.fonts.ready.then(() => true));
  const record = async (page, label, extra = {}) => {
    await ready(page);
    const info = await page.evaluate(() => ({ path: location.pathname, h2: (document.querySelector('h2') || {}).textContent || '',
      alert: (document.querySelector('.main-content > .alert') || {}).textContent || '' }));
    const entry = { label, ...info, guards: await matched(page), ...extra };
    out.pages.push(entry);
    return entry;
  };
  // Restyled page: the look applies, then every width and text size goes through the detectors.
  const layout = async (page, entry, label = entry.label) => {
    entry.look = await page.evaluate(() => {
      const cs = (s) => { const e = document.querySelector(s); return e ? getComputedStyle(e) : null; };
      return { cardRadius: cs('.card').borderTopLeftRadius, headerImage: cs('.site-header').backgroundImage.startsWith('linear-gradient'),
        bodyBg: cs('body').backgroundColor };
    });
    entry.views = {};
    for (const w of WIDTHS) {
      await page.setViewportSize({ width: w, height: 800 });
      for (const s of SIZES) {
        await page.evaluate((v) => { document.documentElement.style.fontSize = v; }, s);
        entry.views[`${w}@${s}`] = await page.evaluate(DETECT);
        entry.views[`${w}@${s}`].extras = await page.evaluate(EXTRAS);
        if (args.shots) await page.screenshot({ path: `${args.shots}/${phase}-${label.replace(/[^a-z0-9]+/gi, '_')}-${w}-${s.replace('%', '')}.png`, fullPage: true });
      }
      await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
    }
    await page.setViewportSize({ width: 390, height: 800 });
  };
  // Without :has(), page B computes exactly what page A (master) computes.
  const fallback = async (pageA, pageB, entry) => {
    const [a, b] = [await pageA.evaluate(NO_HAS_STYLES), await pageB.evaluate(NO_HAS_STYLES)];
    entry.noHasSame = a.length === b.length && a.every((x, i) => x === b[i]);
    entry.noHasElements = a.length;
  };
  // A page that must not change: on one loaded page (same DOM, same data), a screenshot with the branch
  // stylesheet, then with master's, then with the branch's again. Master's is loaded once as a second,
  // disabled <link> to /static/app-master.css (same origin, so the CSP allows it); a swap flips both
  // sheets' disabled flags in one step, so the page is never unstyled in between. The two branch shots
  // must agree (a settled page) and equal the master shot, at two widths.
  const addMaster = (page) => page.evaluate(() => new Promise((resolve) => {
    const link = document.createElement('link');
    link.rel = 'stylesheet'; link.href = '/static/app-master.css'; link.id = 'master-css';
    link.addEventListener('load', () => { link.disabled = true; resolve(true); }, { once: true });
    document.head.appendChild(link);
  }));
  const swapCss = (page, master) => page.evaluate((m) => {
    const own = document.querySelector('link[rel=stylesheet]:not(#master-css)');
    const other = document.getElementById('master-css');
    own.disabled = m; other.disabled = !m;
    return document.fonts.ready.then(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r(true)))));
  }, master);
  const pixel = async (page, url, entry, mask = []) => {
    entry.pixel = {};
    await page.goto(B + url); await ready(page);
    // Settle what changes by itself, identically for both stylesheets: the autofocused field's focus ring
    // (blurred) and lazy pictures that a full-page shot would start loading (loaded now).
    await page.evaluate(() => Promise.all([...document.images].map((img) => { img.loading = 'eager'; return img.decode().catch(() => null); }))
      .then(() => { if (document.activeElement) document.activeElement.blur(); }));
    await addMaster(page);
    for (const w of [390, 1280]) {
      // A viewport as tall as the page, so no shot resizes it (a resize re-snaps the admin phone preview).
      await page.setViewportSize({ width: w, height: 800 });
      await page.setViewportSize({ width: w, height: await page.evaluate(() => document.documentElement.scrollHeight) });
      await page.waitForTimeout(200);
      const shoot = () => page.screenshot({ animations: 'disabled', mask: mask.map((m) => page.locator(m)) });
      let ok = false;
      for (let attempt = 0; attempt < 4 && !ok; attempt++) {
        await page.waitForTimeout(100);
        const b1 = await shoot();
        await swapCss(page, true);
        const a = await shoot();
        await swapCss(page, false);
        const b2 = await shoot();
        if (!b1.equals(b2)) { entry.unsettled = (entry.unsettled || 0) + 1; continue; } // the page moved: shoot again
        ok = a.equals(b1);
        if (!ok) {
          entry.differs = w;
          if (args.shots) { const f = `${args.shots}/DIFF-${phase}-${entry.label.replace(/[^a-z0-9]+/gi, '_')}-${w}`;
            require('fs').writeFileSync(f + '-branch.png', b1); require('fs').writeFileSync(f + '-master.png', a); }
          break;
        }
      }
      entry.pixel[w] = ok;
    }
    await page.setViewportSize({ width: 390, height: 800 });
  };
  const login = async (page, base, matric) => {
    await page.goto(base + '/');
    await page.fill('input[name=matric_number]', matric);
    await Promise.all([page.waitForNavigation(), page.click('form[action="/login"] button[type=submit]')]);
  };
  const adminPages = ['/admin/', '/admin/roster', '/admin/ballot', '/admin/election', '/admin/settings', '/admin/actions',
    '/admin/results', '/admin/reconciliation', '/admin/reconciliation/addendum', '/admin/step-up', '/admin/no-such-page'];
  const unchanged = async (page, url, label, mask) => {
    await page.goto(B + url);
    const entry = await record(page, label);
    await pixel(page, url, entry, mask);
    return entry;
  };
  const restyled = async (pageB, pageA, label, reachA) => {
    const entry = await record(pageB, label);
    await reachA(pageA); await ready(pageA);
    await fallback(pageA, pageB, entry);
    await pageB.reload(); // fallback removed the rules from this document; start clean
    await layout(pageB, entry);
    return entry;
  };

  const { ctx, page } = await newCtx(true);
  const pageA = await ctx.newPage(); track(pageA); // same context: same cookies, served by A
  const gotoA = (url) => async (p) => { await p.goto(A + url); };

  // Pages present in every phase.
  await unchanged(page, '/', 'login');
  await unchanged(page, '/no-such-page', 'error 404 (voter)');
  await unchanged(page, '/admin/login', 'admin login');
  for (const url of adminPages) await unchanged(page, url, 'admin ' + url);
  {
    // Without an admin session: the admin login form itself, and a refused voter login.
    const { ctx: c2, page: p2 } = await newCtx(true, false);
    await unchanged(p2, '/admin/login', 'admin login form');
    await p2.goto(B + '/');
    await p2.fill('input[name=matric_number]', 'NO/SUCH/MATRIC');
    await Promise.all([p2.waitForNavigation(), p2.click('form[action="/login"] button[type=submit]')]);
    await record(p2, 'login refused');
    await c2.close();
  }
  await page.goto(B + '/verify');
  await restyled(page, pageA, 'verify ' + phase, gotoA('/verify'));

  if (phase === 'draft') {
    await page.goto(B + '/not-open');
    await restyled(page, pageA, 'not open', gotoA('/not-open'));
    await login(page, B, matrics[0]);
    await record(page, 'login while not open');
  }

  if (phase === 'open') {
    await page.goto(B + '/closed');
    await restyled(page, pageA, 'closed page while open', gotoA('/closed'));
    // The ballot (with JavaScript), pixel-compared with the timer masked.
    await login(page, B, matrics[0]);
    await unchanged(page, '/ballot', 'ballot', ['#voting-timer-remaining']);
    // No-script flow: ballot -> server review -> confirm -> done -> already voted.
    const { ctx: nctx, page: np } = await newCtx(false);
    const npA = await nctx.newPage(); track(npA);
    await login(np, B, matrics[1]);
    await record(np, 'ballot without JavaScript');
    const pick = async (p) => {
      for (const card of await p.$$('.position-card:not([data-unopposed])')) {
        const radios = await card.$$('input[type=radio]'); await radios[radios.length - 1].check();
      }
    };
    await pick(np);
    await Promise.all([np.waitForNavigation(), np.click('#btn-review')]);
    const reachReviewA = async (p) => { await p.goto(A + '/ballot'); await pick(p); await Promise.all([p.waitForNavigation(), p.click('#btn-review')]); };
    // Use the B review page for the guard and fallback checks, then rebuild it for the layout run.
    const rv = await record(np, 'review without JavaScript');
    await reachReviewA(npA); await ready(npA);
    await fallback(npA, np, rv);
    await np.goto(B + '/ballot'); await pick(np); await Promise.all([np.waitForNavigation(), np.click('#btn-review')]);
    await layout(np, rv);
    rv.stored = await np.$$eval('input[type=hidden][name^=choice_]', (xs) => xs.map((x) => x.name + '=' + x.value));
    // A Change button goes back to the ballot page (no restyle there).
    await Promise.all([np.waitForNavigation(), np.click('.review-change >> nth=0')]);
    await record(np, 'ballot after Change');
    await pick(np);
    await Promise.all([np.waitForNavigation(), np.click('#btn-review')]);
    await Promise.all([np.waitForNavigation(), np.click('.review-actions button:not(.btn-secondary)')]);
    await restyled(np, npA, 'done', gotoA('/done'));
    await Promise.all([np.waitForNavigation(), np.click('.voter-identity button[type=submit]')]);
    await login(np, B, matrics[1]);
    await record(np, 'login after voting');
    await np.goto(B + '/already-voted');
    await restyled(np, npA, 'already voted', gotoA('/already-voted'));
    await nctx.close();
    // The three stale-form pages (master 0c853ba): a review, vote and logout form posted with an out-of-date
    // token. They must match no guard and compute exactly the same with the voter-pages rules set aside.
    const { ctx: sctx, page: sp } = await newCtx(false);
    await login(sp, B, matrics[2]);
    const stale = async (label, form, submit) => {
      await sp.$eval(form + ' input[name=csrf_token]', (e) => { e.value = 'stale-token'; });
      const [resp] = await Promise.all([sp.waitForNavigation(), sp.click(submit)]);
      const e = await record(sp, label, { status: resp.status() });
      e.ownRules = await sp.evaluate(OWN_RULES_INERT);
      e.startAgain = await sp.$$eval('.main-content > a.btn[href="/"]', (x) => x.length);
    };
    await stale('stale review form', '#ballot-form', '#btn-review');
    await sp.goto(B + '/ballot');
    await pick(sp);
    await Promise.all([sp.waitForNavigation(), sp.click('#btn-review')]);
    await stale('stale vote form', '#ballot-form', '.review-actions button:not(.btn-secondary)');
    await sp.goto(B + '/ballot');
    await stale('stale logout form', '.voter-identity form', '.voter-identity button[type=submit]');
    await sctx.close();
  }

  if (phase === 'closed') {
    await page.goto(B + '/closed');
    await restyled(page, pageA, 'closed, results not shown', gotoA('/closed'));
    await login(page, B, matrics[0]);
    await record(page, 'login after close, results not shown');
  }

  if (phase === 'results') {
    await page.goto(B + '/closed');
    await restyled(page, pageA, 'closed, results ready', gotoA('/closed'));
    await login(page, B, matrics[0]);
    await restyled(page, pageA, 'results', gotoA('/results'));
  }

  await ctx.close();
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
