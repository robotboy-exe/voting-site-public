// T336: the ballot countdown must follow the SERVER clock, not the phone's. Logs in through the real
// app, then loads the ballot on phones whose Date.now() is fast or slow and reads what the timer shows.
const { chromium } = require('playwright');

(async () => {
  const [base, matric] = process.argv.slice(2);
  const browser = await chromium.launch();
  try {
    const result = {};
    for (const [label, skewMinutes] of [['accurate', 0], ['fast_20min', 20], ['slow_20min', -20]]) {
      const context = await browser.newContext();
      const page = await context.newPage();
      const errors = [];
      const visited = [];
      page.on('pageerror', error => errors.push(error.message));
      page.on('framenavigated', frame => {
        if (frame === page.mainFrame()) visited.push(new URL(frame.url()).pathname + new URL(frame.url()).search);
      });
      await page.addInitScript(offset => {
        const nativeNow = Date.now;
        Date.now = () => nativeNow() + offset;
      }, skewMinutes * 60 * 1000);

      await page.goto(base + '/');
      await page.fill('input[name=matric_number]', matric);
      await Promise.all([page.waitForURL('**/ballot'), page.click('button[type=submit]')]);
      // Let the timer run a couple of ticks and reload once: a skewed phone used to lose time or loop to login.
      await page.waitForTimeout(2500);
      await page.reload({ waitUntil: 'domcontentloaded' });
      await page.waitForTimeout(2500);

      const expiry = await page.getAttribute('#voting-timer', 'data-expires-at').catch(() => null);
      const shown = await page.textContent('#voting-timer-remaining').catch(() => null);
      const warningVisible = await page.locator('#voting-timer-warning').isVisible().catch(() => false);
      // Node and the app share one machine clock, so the true remaining time is expiry minus node's own now.
      const trueRemaining = expiry ? (Date.parse(expiry) - Date.now()) / 1000 : null;
      result[label] = {
        path: new URL(page.url()).pathname,
        visited,
        shown,
        shownSeconds: shown ? shown.split(':').reduce((acc, part) => acc * 60 + Number(part), 0) : null,
        trueRemaining,
        warningVisible,
        errors,
      };
      await context.close();
    }
    console.log(JSON.stringify(result));
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error.stack || error);
  process.exit(1);
});
