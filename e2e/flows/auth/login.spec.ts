import { test as base, expect, request as pwRequest } from '@playwright/test';
import { E2E } from '../../lib/env';
import { provisionActor } from '../../lib/provisioning';
import { Tokens } from '../../lib/api-client';
import { StateProbe } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// Deliberately NOT using lib/fixtures: this flow tests the login UI itself,
// so it starts from a clean, unauthenticated context.
base('AUTH-E2E-001: user signs in with email and password', {
  tag: ['@flow', '@smoke'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-001', area: 'auth',
    userGoal: 'A new user signs in with email and password and is routed to organization setup',
    steps: ['open login page', 'fill email + password', 'submit',
            'land on the organization setup step'],
    backendChecks: ['POST /accounts/token/ returns 200 with the access token; the refresh token comes back only in the HttpOnly fi_refresh cookie',
                    'the UI login persists a new active AuthToken row in PG for the user',
                    'the login page carries a Content-Security-Policy-Report-Only header',
                    'localStorage holds no refresh token after sign-in, nor after a reload'],
  }),
}, async ({ page }) => {
  const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(req, 'login');
  const probe = new StateProbe({ api: actor.api, chUrl: E2E.chUrl, chDatabase: E2E.chDatabase,
    chPassword: E2E.chPassword, pgUrl: E2E.pgUrl });
  const activeTokens = () => probe.pg<{ id: string }>(
    `SELECT t.id FROM accounts_auth_token t JOIN accounts_user u ON t.user_id = u.id
     WHERE u.email = $1 AND t.is_active`, [actor.email]);

  const loginPage = await page.goto('/auth/jwt/login');
  // frontend/security-headers.conf, as Standalone and Helm serve it.
  expect(loginPage?.headers()['content-security-policy-report-only']).toContain("script-src 'self'");
  await page.getByLabel(/email/i).fill(actor.email);
  await page.getByLabel('Password', { exact: true }).fill(actor.password);
  // provisionActor already logged in over the API, so active rows exist before the UI submit;
  // only their growth proves the browser login persisted its own.
  const before = (await activeTokens()).length;
  const tokenResp = page.waitForResponse(r => r.url().includes('/accounts/token/') && r.status() === 200);
  await page.getByRole('button', { name: 'Log in', exact: true }).click();
  const pair: Tokens = await (await tokenResp).json();
  expect(pair.access).toMatch(/.+/);
  // The UI asks for the cookie transport: the refresh token is only in the HttpOnly cookie.
  expect(pair.refresh).toBeUndefined();
  const refreshCookie = (await page.context().cookies()).find(c => c.name === 'fi_refresh');
  expect(refreshCookie?.httpOnly).toBe(true);
  // A freshly signed-up org has is_new = true, so login routes to organization setup.
  await expect(page).toHaveURL(/\/auth\/jwt\/setup-org/, { timeout: 15_000 });
  const storedRefresh = () => page.evaluate(() => localStorage.getItem('refreshToken'));
  expect(await storedRefresh()).toBeNull();
  // After a reload the app reads the signed-in user again; still no refresh token in storage.
  const userInfo = page.waitForResponse(r => r.url().includes('/accounts/user-info/'), { timeout: 15_000 });
  await page.reload();
  await userInfo;
  expect(await storedRefresh()).toBeNull();

  expect((await activeTokens()).length).toBeGreaterThan(before);
  await probe.dispose();
  await req.dispose();
});
