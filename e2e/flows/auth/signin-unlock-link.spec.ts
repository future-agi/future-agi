import { test, expect, request as pwRequest } from '@playwright/test';
import type { Request, Response } from '@playwright/test';
import { E2E } from '../../lib/env';
import { provisionActor } from '../../lib/provisioning';
import { blockSigninWithUnlockLink, isSigninBlocked } from '../../lib/signin-unlock-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// Deliberately NOT using lib/fixtures or lib/page-sign-in: whoever opens the
// unlock email is signed out, and signing in lands a new organization on
// /auth/jwt/setup-org, which signInThroughPage does not wait for.
// frontend/src/routes/sections/auth.jsx "unlock-account": the page the email links to.
const UNLOCK_PAGE = '/auth/jwt/unlock-account';
// futureagi/accounts/urls.py "signin-unlock/redeem/" under /accounts/.
const REDEEM = '/accounts/signin-unlock/redeem/';
// The login page's sign-in request (flows/auth/login.spec.ts).
const SIGN_IN = '/accounts/token/';
const UI_READY = 60_000; // README Writing a flow: browser action/first-paint budget.

const isPost = (path: string) => (r: Request | Response) => {
  const method = 'method' in r ? r.method() : r.request().method();
  return method === 'POST' && new URL(r.url()).pathname === path;
};

test('AUTH-E2E-031: the emailed unlock link lets a user whose sign-in is blocked log in again, and works once', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-031', area: 'auth',
    userGoal: 'A user whose sign-in is blocked after too many failed attempts opens the unlock link from their email, unlocks sign-in for that browser and logs in',
    steps: [
      'try to log in and be told the account is temporarily blocked',
      'open the emailed unlock link and reload the page',
      'open the link from the email again and press Unlock sign-in',
      'press Continue to log in and log in with the password',
      'open the same link in another browser and press Unlock sign-in',
    ],
    backendChecks: [
      'opening and reloading the link sends no redeem request; pressing Unlock sign-in posts the token once, in the body and with no Authorization header, and is answered 200',
      'the log-in from the same browser is answered 200, and the account-wide block is still held after the unlock and after that log-in',
      'the used link is answered 400',
    ],
    browserChecks: [
      'the token leaves the address once the link is open, and a reload shows the link as unavailable',
      'after that reload, and on the used link, the page offers Go to log in and Reset password',
    ],
  }),
}, async ({ page, browser }, testInfo) => {
  test.setTimeout(420_000); // provisioning 60 + 5 steps * UI_READY 300 + seed and reads 60.
  page.setDefaultTimeout(UI_READY);
  page.setDefaultNavigationTimeout(UI_READY);

  // An account of its own: blocking the shared worker actor would break other specs.
  const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(req, `unlock-${testInfo.workerIndex}`);
  const emailed = new URL(blockSigninWithUnlockLink(actor.email), E2E.appUrl);
  expect(emailed.pathname).toBe(UNLOCK_PAGE);
  const token = emailed.searchParams.get('token');
  expect(token).toBeTruthy();
  // Opened on this stack's app origin, whichever origin the backend puts in its emails.
  const link = new URL(`${emailed.pathname}${emailed.search}`, E2E.appUrl).toString();
  const unlockPage = new URL(UNLOCK_PAGE, E2E.appUrl).toString();
  await testInfo.attach('seeded', {
    contentType: 'application/json', body: JSON.stringify({ email: actor.email }, null, 2),
  });

  const redeems: Request[] = [];
  page.on('request', (r) => { if (isPost(REDEEM)(r)) redeems.push(r); });

  const logIn = async () => {
    await page.getByLabel(/email/i).fill(actor.email);
    await page.getByLabel('Password', { exact: true }).fill(actor.password);
    const answered = page.waitForResponse(isPost(SIGN_IN), { timeout: UI_READY });
    await page.getByRole('button', { name: 'Log in', exact: true }).click();
    return answered;
  };

  await test.step('the login page refuses the right password while sign-in is blocked', async () => {
    await page.goto('/auth/jwt/login');
    // The one refused sign-in of this flow (failures are counted per address).
    expect((await logIn()).status()).toBe(400);
    await expect(page.getByRole('alert').filter({ hasText: 'Account temporarily blocked.' }))
      .toBeVisible({ timeout: UI_READY });
  });

  await test.step('the emailed link opens the unlock page, which keeps no token for a reload', async () => {
    // journey: the link the unlock email hands the user (the stack has no inbox).
    await page.goto(link);
    await expect(page.getByRole('heading', { name: 'Unlock sign-in', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(page).toHaveURL(unlockPage, { timeout: UI_READY });
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Unlock link unavailable', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: 'Unlock sign-in', exact: true }))
      .toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByRole('button', { name: 'Go to log in', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('link', { name: 'Reset password', exact: true }))
      .toHaveAttribute('href', '/auth/jwt/forget-password', { timeout: UI_READY });
  });

  await test.step('opened again from the email, pressing Unlock sign-in posts the token once', async () => {
    // journey: the same link, clicked again in the email.
    await page.goto(link);
    await expect(page.getByRole('heading', { name: 'Unlock sign-in', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(page).toHaveURL(unlockPage, { timeout: UI_READY });
    expect(redeems).toHaveLength(0);
    const answered = page.waitForResponse(isPost(REDEEM), { timeout: UI_READY });
    await page.getByRole('button', { name: 'Unlock sign-in', exact: true }).click();
    expect((await answered).status()).toBe(200);
    await expect(page.getByRole('heading', { name: 'Sign-in unlocked', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    expect(redeems).toHaveLength(1);
    expect(new URL(redeems[0].url()).search).toBe('');
    expect(redeems[0].postDataJSON()).toEqual({ token });
    expect((await redeems[0].allHeaders()).authorization).toBeUndefined();
    expect(isSigninBlocked(actor.email)).toBe(true);
  });

  await test.step('the same browser logs in with the password', async () => {
    await page.getByRole('button', { name: 'Continue to log in', exact: true }).click();
    await expect(page).toHaveURL(/\/auth\/jwt\/login/, { timeout: UI_READY });
    expect((await logIn()).status()).toBe(200);
    // A new organization is not set up yet, so logging in opens that step.
    await expect(page).toHaveURL(/\/auth\/jwt\/setup-org/, { timeout: UI_READY });
    expect(isSigninBlocked(actor.email)).toBe(true);
  });

  await test.step('the used link is refused', async () => {
    const elsewhere = await browser.newContext();
    const second = await elsewhere.newPage();
    second.setDefaultTimeout(UI_READY);
    second.setDefaultNavigationTimeout(UI_READY);
    // journey: the same link, clicked in the email on another browser.
    await second.goto(link);
    const answered = second.waitForResponse(isPost(REDEEM), { timeout: UI_READY });
    await second.getByRole('button', { name: 'Unlock sign-in', exact: true }).click();
    expect((await answered).status()).toBe(400);
    await expect(second.getByRole('heading', { name: 'Unlock link unavailable', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(second.getByRole('button', { name: 'Go to log in', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(second.getByRole('link', { name: 'Reset password', exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await elsewhere.close();
  });

  await req.dispose();
});
