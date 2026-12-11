import { test, expect, signInThroughPage } from '../lib/page-sign-in';
import type { UserInfo } from '../lib/provisioning';

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;

test('a page from the page-sign-in fixture starts signed out: the sign-in page shows its form', async ({ page }) => {
  // A browser that already held tokens would be sent past the sign-in page (GuestGuard), so the form
  // being there proves the fixture injected no session.
  await page.goto('/auth/jwt/login');
  await expect(page.getByRole('button', { name: 'Log in', exact: true })).toBeVisible({ timeout: UI_READY });
  await expect(page).toHaveURL(/\/auth\/jwt\/login/);
});

test('signInThroughPage signs the actor in through the form, and the app runs as the actor\'s organization', async ({ page, actor }) => {
  // The request the app makes once signed in, with the page's own organization.
  const userInfo = page.waitForResponse(r => r.url().includes('/accounts/user-info/')
    && r.request().method() === 'GET' && r.status() === 200, { timeout: UI_READY });
  await signInThroughPage(page, actor);
  await expect(page).not.toHaveURL(/\/auth\//);
  const info = await (await userInfo).json() as UserInfo;
  expect(info.organization.id).toBe(actor.organizationId);
});

// Lockout risk: this test is one failed sign-in from this machine's address per run. The backend
// counts failed sign-ins per IP (accounts/authentication.py, MAX_LOGIN_ATTEMPTS_PER_HOUR = 10); after
// ten within an hour the next sign-in sets the cache key `blocked_ip_<ip>`, and for an hour every
// sign-in from that address is refused, the API logins in provisionActor included, so the whole
// suite fails. CI starts a fresh stack each run; on a long-lived stack, don't run this file ten times
// in an hour. See the README's Troubleshooting, "Every sign-in fails with LOGIN_IP_BLOCKED".
test('signInThroughPage fails, naming the page, when the password is wrong', async ({ page, actor }) => {
  await expect(signInThroughPage(page, { email: actor.email, password: `${actor.password}-wrong` }, { timeout: 15_000 }))
    .rejects.toThrow(/signInThroughPage: still on \/auth\/jwt\/login/);
});
