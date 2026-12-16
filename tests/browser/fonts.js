// Real-browser check of the self-hosted font under the delivered CSP: usage  node fonts.js <baseUrl>
// Prints one JSON object: font load status, CSP violations, requests to other origins, digit advance widths.
const { chromium } = require('playwright');

(async () => {
  const base = process.argv[2];
  const browser = await chromium.launch();
  const page = await (await browser.newContext()).newPage();
  const violations = [];
  const foreign = [];
  const fontRequests = [];
  page.on('console', (m) => { if (/Content Security Policy|Refused to/i.test(m.text())) violations.push(m.text()); });
  page.on('request', (r) => {
    const u = new URL(r.url());
    if (u.origin !== new URL(base).origin) foreign.push(r.url());
    if (u.pathname.startsWith('/static/fonts/')) fontRequests.push(u.pathname);
  });
  await page.goto(base + '/');
  await page.evaluate(() => document.fonts.ready);
  const out = await page.evaluate(() => {
    const faces = Array.from(document.fonts).map((f) => ({ family: f.family, status: f.status }));
    const width = (text, tabular) => {
      const s = document.createElement('span');
      s.style.cssText = 'position:absolute;white-space:pre;font-size:100px;font-weight:400;font-family:var(--font-family);' +
        'font-variant-numeric:' + (tabular ? 'tabular-nums' : 'normal');
      s.textContent = text;
      document.body.appendChild(s);
      const w = s.getBoundingClientRect().width;
      s.remove();
      return Math.round(w * 100) / 100;
    };
    const digits = '0123456789'.split('');
    return {
      faces,
      bodyFamily: getComputedStyle(document.body).fontFamily,
      tabularDigitWidths: Array.from(new Set(digits.map((d) => width(d, true)))),
    };
  });
  out.cspViolations = violations;
  out.foreignRequests = foreign;
  out.fontRequests = fontRequests;
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
