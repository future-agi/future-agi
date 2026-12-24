import { expect, test } from '@playwright/test';
import { flowAnnotation } from '../../lib/flow-meta';

const CONFIG = '/accounts/config/';
const LOGIN = '/auth/jwt/login';
const REGISTER = '/auth/jwt/register';
// One navigation's first paint on the CI stack (e2e/README.md "UI_READY").
const UI_READY = 60_000;

// Public GET /accounts/config/ response captured from hosted US on 28 Nov.
const HOSTED_US_CONFIG = {
  status: true,
  result: {
    cloud: true,
    region: 'us',
    available_regions: [
      { code: 'us', label: 'US (Ohio)', app_url: 'https://app.futureagi.com' },
      { code: 'eu', label: 'EU (Frankfurt)', app_url: 'https://eu.futureagi.com' },
    ],
  },
};

test('AUTH-E2E-020: choose a hosted data region before signing in or signing up', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-020', area: 'auth',
    userGoal: 'A signed-out user can choose where their data is hosted before signing in or creating an account',
    steps: [
      'open the OSS login form and verify that no Data Region selector is shown',
      'open hosted registration and login with the captured US config and see both region options',
      'choose EU on login and reach the same login path on the intercepted EU origin',
    ],
    backendChecks: ['the real public config GET on the OSS stack succeeds and reports cloud=false'],
  }),
}, async ({ page }) => {
  // Three page loads, each with up to UI_READY for its first paint, plus 60 s for the checks.
  test.setTimeout(4 * UI_READY);
  // Model a returning OSS browser so the first-run setup guard allows access to the auth forms.
  await page.addInitScript(() => localStorage.setItem('oss_validation_done', 'true'));
  const label = page.locator('label').filter({ hasText: /^Data region$/i });
  const selector = page.getByRole('combobox').filter({ hasText: 'US (Ohio)' });

  await test.step('check the real OSS login', async () => {
    const config = page.waitForResponse(r => new URL(r.url()).pathname === CONFIG && r.request().method() === 'GET');
    await page.goto(LOGIN);
    const response = await config;
    expect(response.status()).toBe(200);
    expect(await response.json()).toMatchObject({ status: true, result: { cloud: false } });
    await expect(page.getByLabel(/Email address/i)).toBeVisible({ timeout: UI_READY });
    await expect(label).toHaveCount(0);
    await expect(selector).toHaveCount(0);
  });

  await page.route(url => url.pathname === CONFIG, route => route.request().method() === 'GET'
    ? route.fulfill({ json: HOSTED_US_CONFIG })
    : route.fallback());
  await page.route('https://eu.futureagi.com/**', route => route.fulfill({
    contentType: 'text/html', body: '<title>Intercepted EU navigation</title>',
  }));

  for (const path of [REGISTER, LOGIN]) {
    await test.step(`show hosted region options on ${path}`, async () => {
      await page.goto(path);
      await expect(page).toHaveURL(path);
      await expect(label).toBeVisible({ timeout: UI_READY });
      await expect(selector).toBeVisible();
      await selector.click();
      await expect(page.getByRole('option')).toHaveText(['US (Ohio)', 'EU (Frankfurt)']);
    });
  }
  await page.getByRole('option', { name: 'EU (Frankfurt)', exact: true }).click();
  await expect(page).toHaveURL('https://eu.futureagi.com/auth/jwt/login');
  await expect(page).toHaveTitle('Intercepted EU navigation');
});
