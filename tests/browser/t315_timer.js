const { chromium } = require('playwright');

(async () => {
  const [base, matric] = process.argv.slice(2);
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    const dialogs = [];
    const errors = [];
    const violations = [];
    page.on('dialog', async dialog => {
      dialogs.push(dialog.type());
      await dialog.dismiss();
    });
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', message => {
      if (/Content Security Policy|Refused to/i.test(message.text())) violations.push(message.text());
    });

    await page.goto(base + '/');
    await page.fill('input[name=matric_number]', matric);
    await Promise.all([page.waitForURL('**/ballot'), page.click('button[type=submit]')]);

    const expiry = await page.getAttribute('#voting-timer', 'data-expires-at');
    // T336: the countdown follows the server clock, so shifting the phone clock no longer brings the
    // expiry closer. The pytest side makes the real session expiry a few seconds away instead.
    if (!Number.isFinite(Date.parse(expiry))) throw new Error('ballot has no parseable absolute expiry');

    await page.reload({ waitUntil: 'domcontentloaded' });
    const warning = page.locator('#voting-timer-warning');
    await warning.waitFor({ state: 'visible', timeout: 5000 });
    const warningText = (await warning.textContent()).trim();

    await page.waitForURL(url => url.pathname === '/' && url.search === '', { timeout: 10000 });
    const notice = page.getByText('Your time ran out. Log in again.', { exact: true });
    await notice.waitFor({ state: 'visible', timeout: 5000 });
    const noticeShown = await notice.isVisible();
    const loginHeading = await page.getByRole('heading', { name: 'Voter Login' }).isVisible();

    await page.reload({ waitUntil: 'domcontentloaded' });
    const noticeCleared = await page.getByText('Your time ran out. Log in again.', { exact: true }).count() === 0;

    console.log(JSON.stringify({
      expiry,
      warningText,
      finalPath: new URL(page.url()).pathname,
      noticeShown,
      loginHeading,
      noticeCleared,
      dialogs,
      errors,
      violations,
    }));
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error.stack || error);
  process.exit(1);
});
