// Ballot redesign 1: real-browser check of the :has()-gated ballot styling under the delivered CSP.
// usage: node ballot_redesign.js <baseUrl> <matric>   -> prints one JSON object
const { chromium } = require('playwright');

(async () => {
  const [base, matric] = process.argv.slice(2);
  const browser = await chromium.launch();
  const out = { ballot: {}, overflow: {}, other: {}, csp: [], errors: [] };
  const track = (page) => {
    page.on('console', (m) => { if (/Content Security Policy|Refused to/i.test(m.text())) out.csp.push(m.text()); });
    page.on('pageerror', (e) => out.errors.push(e.message));
  };
  const login = async (page) => {
    await page.goto(base + '/');
    await page.fill('input[name=matric_number]', matric);
    await Promise.all([page.waitForURL('**/ballot'), page.click('button[type=submit]')]);
    await page.evaluate(() => document.fonts.ready);
  };
  const geo = () => {
    const de = document.documentElement;
    const spill = Array.from(document.querySelectorAll('.choice-label')).filter((l) => l.offsetParent !== null).map((l) => {
      const lr = l.getBoundingClientRect();
      const t = l.querySelector('.choice-text').getBoundingClientRect();
      return Math.round(Math.max(t.right - lr.right, lr.left - t.left) * 10) / 10;
    });
    return { vw: de.clientWidth, scrollWidth: Math.max(de.scrollWidth, document.body.scrollWidth), maxSpill: Math.max(0, ...spill) };
  };
  const firstTile = '.ballot-screen.is-current .position-card:not([data-unopposed]) .choice-label';
  // Pick a candidate on every screen and open the on-page review.
  const toReview = async (page) => {
    const screens = await page.$$eval('.ballot-screen', (n) => n.length);
    for (let i = 1; i <= screens; i++) {
      for (const card of await page.$$('.ballot-screen.is-current .position-card:not([data-unopposed])')) {
        const radios = await card.$$('input[type=radio]');
        await radios[radios.length - 1].check();
      }
      if (i < screens) await page.click('#btn-next');
    }
    await page.click('#btn-review');
    await page.waitForSelector('#review-section:not(.hidden)');
  };
  const setText = (page, v) => page.evaluate((x) => { document.documentElement.style.fontSize = x; }, v);
  // Text extent from a Range, so text that runs out of its own box is caught.
  const RECTS = () => {
    window.__textBox = (el) => { const r = document.createRange(); r.selectNodeContents(el); const rs = [...r.getClientRects()];
      return { left: Math.min(...rs.map((x) => x.left)), right: Math.max(...rs.map((x) => x.right)), lines: new Set(rs.map((x) => Math.round(x.top))).size }; };
  };

  // 1. The ballot page carries the new look; the selected tile changes edge width and background.
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    out.ballot = await page.evaluate((sel) => {
      const cs = (s) => getComputedStyle(document.querySelector(s));
      const before = getComputedStyle(document.querySelector(sel));
      return {
        cardRadius: cs('.position-card').borderTopLeftRadius, cardTop: cs('.position-card').borderTopWidth,
        headerImage: cs('.site-header').backgroundImage.startsWith('linear-gradient'),
        tileRadius: before.borderTopLeftRadius, tileEdgeBefore: before.borderTopWidth, tileBgBefore: before.backgroundColor,
        nextColor: cs('#btn-next').color, buttonFont: cs('button.btn').fontFamily,
      };
    }, firstTile);
    await page.check(firstTile + ' input[type=radio]');
    Object.assign(out.ballot, await page.evaluate((sel) => {
      const cs = getComputedStyle(document.querySelector(sel));
      return { tileEdgeAfter: cs.borderTopWidth, tileColorAfter: cs.borderTopColor, tileBgAfter: cs.backgroundColor };
    }, firstTile));
    await ctx.close();
  }

  // 2. No sideways scroll and no name spilling out of its tile at 320 and 360 px, at 100% and 200% text.
  for (const w of [320, 360]) {
    for (const size of ['100%', '200%']) {
      const ctx = await browser.newContext({ viewport: { width: w, height: 800 } });
      const page = await ctx.newPage(); track(page);
      await login(page);
      await page.evaluate((v) => { document.documentElement.style.fontSize = v; }, size);
      out.overflow[`${w}-${size}`] = await page.evaluate(geo);
      await ctx.close();
    }
  }

  // R3: progress segment numbers. For each segment: the rendered ::before text and box (from a DOM
  // snapshot), whether the check shows, the button's inner box and its accessible name.
  const SEGSTATE = async (page) => {
    const segs = await page.evaluate(() => Array.from(document.querySelectorAll('#screen-progress .screen-seg-btn')).map((b) => {
      const r = b.getBoundingClientRect(), cs = getComputedStyle(b);
      return { check: getComputedStyle(b.querySelector('.screen-seg-check')).visibility === 'visible',
        current: b.getAttribute('aria-current') === 'step',
        box: [r.left + parseFloat(cs.borderLeftWidth) + scrollX, r.top + parseFloat(cs.borderTopWidth) + scrollY,
              r.right - parseFloat(cs.borderRightWidth) + scrollX, r.bottom - parseFloat(cs.borderBottomWidth) + scrollY] };
    }));
    const cdp = await page.context().newCDPSession(page);
    const snap = await cdp.send('DOMSnapshot.captureSnapshot', { computedStyles: [] });
    const ax = await cdp.send('Accessibility.getFullAXTree');
    await cdp.detach();
    const str = snap.strings, doc = snap.documents[0], nums = [];
    doc.layout.nodeIndex.forEach((ni, k) => {
      const t = doc.layout.text[k];
      if (t !== -1 && t !== undefined && str[doc.nodes.nodeName[ni]] === '::before') nums.push({ text: str[t], b: doc.layout.bounds[k] });
    });
    const byId = new Map(ax.nodes.map((n) => [n.nodeId, n]));
    const nav = ax.nodes.find((n) => n.role && n.role.value === 'navigation' && n.name && n.name.value === 'Ballot progress');
    const names = [];
    const walk = (n) => { if (!n) return; if (!n.ignored && n.role.value === 'button') names.push(n.name.value); (n.childIds || []).forEach((c) => walk(byId.get(c))); };
    walk(nav);
    return segs.map((s, i) => {
      const mine = nums.filter((x) => { const cx = x.b[0] + x.b[2] / 2, cy = x.b[1] + x.b[3] / 2; return cx >= s.box[0] && cx <= s.box[2] && cy >= s.box[1] && cy <= s.box[3]; });
      const n = mine[0];
      return { check: s.check, current: s.current, num: n ? n.text : null, nums: mine.length, name: names[i],
        fits: n ? n.b[0] >= s.box[0] - 0.5 && n.b[1] >= s.box[1] - 0.5 && n.b[0] + n.b[2] <= s.box[2] + 0.5 && n.b[1] + n.b[3] <= s.box[3] + 0.5 : null };
    });
  };
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    const pickAll = async (nth) => {
      for (const card of await page.$$('.ballot-screen.is-current .position-card:not([data-unopposed])')) {
        const r = await card.$$('input[type=radio]'); await r[Math.min(nth, r.length - 1)].check();
      }
    };
    const states = {};
    states.initial = await SEGSTATE(page);
    await pickAll(0); states.s1Picked = await SEGSTATE(page);
    await page.click('#btn-next'); states.onS2 = await SEGSTATE(page);
    await pickAll(0); states.s2Complete = await SEGSTATE(page);   // the unopposed screen 3 becomes reachable
    await page.click('#btn-next'); states.onS3 = await SEGSTATE(page);
    await page.click('#screen-progress [data-seg-button="1"]'); states.backOnS1 = await SEGSTATE(page);
    await pickAll(1); states.s1Changed = await SEGSTATE(page);   // a changed pick keeps the screen complete
    await page.click('#btn-next'); await pickAll(1); states.s2Changed = await SEGSTATE(page);
    out.segNumbers = states;
    await ctx.close();
  }
  out.segFit = {};
  for (const [w, size] of [[320, '300%'], [320, '200%'], [1280, '300%']]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    await setText(page, size);
    out.segFit[`${w}-${size}`] = await SEGSTATE(page);
    await ctx.close();
  }

  // R2 checks, one per round 2 fix.
  // D1: 768 px, 300% text: nothing in the review card (or the ballot's action card) passes the card edge.
  {
    const ctx = await browser.newContext({ viewport: { width: 768, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    const inside = (sel) => page.evaluate((cardSel) => {
      const card = document.querySelector(cardSel); const cr = card.getBoundingClientRect();
      return Array.from(card.querySelectorAll('*')).filter((e) => e.getClientRects().length && !e.closest('.hidden')).map((e) => {
        const r = e.getBoundingClientRect(); return Math.round(Math.max(r.right - cr.right, cr.left - r.left, 0) * 10) / 10;
      });
    }, sel);
    await setText(page, '300%');
    out.d1 = { ballotActions: Math.max(0, ...(await inside('#ballot-section > .card'))) };
    await setText(page, '');
    await toReview(page);
    await setText(page, '300%');
    out.d1.reviewCard = Math.max(0, ...(await inside('#review-section .card')));
    await ctx.close();
  }
  // D2: 320 px, 300% text: each Change label stays inside its pill, and the pill inside its row.
  // D3: 390 px, 100% text: the (Unopposed) mark is one line.
  for (const [w, size, key] of [[320, '300%', 'd2'], [390, '', 'd3']]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    await toReview(page);
    await setText(page, size);
    await page.evaluate(RECTS);
    out[key] = await page.evaluate(() => ({
      change: Array.from(document.querySelectorAll('.review-change')).map((a) => {
        const t = window.__textBox(a), pr = a.getBoundingClientRect(), row = a.closest('.review-item').getBoundingClientRect();
        return { textOut: Math.round(Math.max(t.right - pr.right, pr.left - t.left, 0)), pillOut: Math.round(Math.max(pr.right - row.right, 0)) };
      }),
      unopposedLines: Array.from(document.querySelectorAll('.unopposed-mark')).map((m) => window.__textBox(m).lines),
    }));
    await ctx.close();
  }
  // D4 and D5: 320 px on screen 2 (screen 1 completed, so its check shows), at 200% and 300% text.
  out.d45 = {};
  for (const size of ['200%', '300%']) {
    const ctx = await browser.newContext({ viewport: { width: 320, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    for (const card of await page.$$('.ballot-screen.is-current .position-card:not([data-unopposed])')) {
      const radios = await card.$$('input[type=radio]'); await radios[0].check();
    }
    await page.click('#btn-next');
    await setText(page, size);
    out.d45[size] = await page.evaluate(() => Array.from(document.querySelectorAll('.screen-seg-btn')).map((b) => {
      const br = b.getBoundingClientRect(), cs = getComputedStyle(b), chk = b.querySelector('.screen-seg-check');
      const inner = br.width - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
      return { w: br.width, h: br.height, checkShown: getComputedStyle(chk).visibility === 'visible', checkW: chk.getBoundingClientRect().width, inner };
    }));
    await ctx.close();
  }

  // 3. The on-page review at 360 px and 300% text: every row stacks, nothing leaves its row and no text
  //    is squeezed into a column narrower than three characters.
  {
    const ctx = await browser.newContext({ viewport: { width: 360, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await login(page);
    const screens = await page.$$eval('.ballot-screen', (n) => n.length);
    for (let i = 1; i <= screens; i++) {
      for (const card of await page.$$('.ballot-screen.is-current .position-card:not([data-unopposed])')) {
        const radios = await card.$$('input[type=radio]');
        await radios[radios.length - 1].check();
      }
      if (i < screens) await page.click('#btn-next');
    }
    await page.click('#btn-review');
    await page.waitForSelector('#review-section:not(.hidden)');
    await page.evaluate(() => { document.documentElement.style.fontSize = '300%'; });
    out.review300 = await page.evaluate(() => {
      const de = document.documentElement;
      const rows = Array.from(document.querySelectorAll('.review-item')).map((item) => {
        const ir = item.getBoundingClientRect();
        const kids = Array.from(item.children).map((k) => {
          const r = k.getBoundingClientRect();
          const fs = parseFloat(getComputedStyle(k).fontSize);
          return { out: r.right > ir.right + 0.5 || r.left < ir.left - 0.5,
                   sliver: k.textContent.trim().length >= 8 && r.width < 3 * fs };
        });
        return { out: kids.some((k) => k.out), sliver: kids.some((k) => k.sliver) };
      });
      return { vw: de.clientWidth, scrollWidth: Math.max(de.scrollWidth, document.body.scrollWidth), rows };
    });
    await ctx.close();
  }

  // 4. Pages without #ballot-section keep their previous look: /verify and the no-script review page.
  // These two pages have their own restyle since voter-pages-style-1 (its rules start with
  // body:not([class]):has( or body.entry:not(:has(form))). Those rules are set aside in the page first, so
  // what is measured is what the ballot block alone does there: nothing.
  const asideVoterPages = () => {
    let n = 0;
    const strip = (list) => { for (let i = list.cssRules.length - 1; i >= 0; i--) { const r = list.cssRules[i];
      if (r.selectorText && /^(body:not\(\[class\]\):has\(|body\.entry:not\(:has\(form\)\))/.test(r.selectorText)) { list.deleteRule(i); n += 1; }
      else if (r.cssRules) strip(r); } };
    for (const sheet of document.styleSheets) strip(sheet);
    return n;
  };
  out.other.voterPagesRulesSetAside = [];
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 800 } });
    const page = await ctx.newPage(); track(page);
    await page.goto(base + '/verify');
    out.other.voterPagesRulesSetAside.push(await page.evaluate(asideVoterPages));
    out.other.verify = await page.evaluate(() => ({
      cardRadius: getComputedStyle(document.querySelector('.card')).borderTopLeftRadius,
      bodyBg: getComputedStyle(document.body).backgroundColor,
    }));
    await ctx.close();
  }
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 800 }, javaScriptEnabled: false });
    const page = await ctx.newPage(); track(page);
    await login(page);
    for (const card of await page.$$('.position-card:not([data-unopposed])')) {
      const radios = await card.$$('input[type=radio]');
      await radios[0].check();
    }
    await Promise.all([page.waitForNavigation(), page.click('#btn-review')]);
    out.other.voterPagesRulesSetAside.push(await page.evaluate(asideVoterPages));
    out.other.reviewNoScript = await page.evaluate(() => ({
      hasBallotSection: !!document.getElementById('ballot-section'),
      cardRadius: getComputedStyle(document.querySelector('.card')).borderTopLeftRadius,
      itemDisplay: getComputedStyle(document.querySelector('.review-item')).display,
      headerImage: getComputedStyle(document.querySelector('.site-header')).backgroundImage,
    }));
    await ctx.close();
  }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e.stack || e); process.exit(1); });
