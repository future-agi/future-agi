import { test, expect, request as pwRequest } from '@playwright/test';
import type { Request, Response } from '@playwright/test';
import { E2E } from '../../lib/env';
import { provisionActor } from '../../lib/provisioning';
import { ApiClient } from '../../lib/api-client';
import { StateProbe } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// Deliberately NOT using lib/fixtures or lib/page-sign-in: the browser here is
// the support operator's, who signs in to the Django admin through its own login
// page (harness/key-administrator.spec.ts), never to the app.
// harness/key-administrator.spec.ts: the admin's login page and its form fields.
const ADMIN_LOGIN = '/admin/login/';
// accounts/admin.py SOSLoginProxy.Meta.verbose_name_plural, the admin index link.
const SOS_ADMIN_LINK = 'SOS Login (impersonate user)';
// accounts/templates/admin/sos_login.html: the search box and the row button.
const SOS_SEARCH_PLACEHOLDER = 'Search by email, name or organization…';
// accounts/admin.py SOSLoginAdmin.get_urls "login/": the row's SOS Login form posts here.
const SOS_START = '/admin/accounts/sosloginproxy/login/';
// accounts/urls.py "sos/redeem/" under /accounts/; frontend/src/pages/SOSLoginPage.jsx SOS_REDEEM_PATH.
const SOS_REDEEM = '/accounts/sos/redeem/';
// frontend/src/pages/SOSLoginPage.jsx REFUSAL_MESSAGES[410].
const USED_MESSAGE = 'This link has expired or was already used. Create a new one in the admin.';
// frontend/src/layouts/dashboard/sos-mode-banner.jsx.
const SOS_BANNER = /You are in SOS Mode/;
// accounts/views/workspace_management.py ManageTeamView.post, the organization setup step
// (as flows/auth/logout-clears-previous-account.spec.ts uses it): clears Organization.is_new,
// so the support session lands in the dashboard instead of /auth/jwt/setup-org.
const ORG_SETUP = '/accounts/team/users/';
const ME = '/accounts/user-info/';
// accounts/models/auth_token.py SOS_ORIGIN.
const SOS_ORIGIN = 'sos';
// accounts/services/sos_service.py SOS_CODE_TTL_SECONDS.
const SOS_CODE_TTL_MS = 60_000;
const UI_READY = 60_000; // README Writing a flow: browser action/first-paint budget.

// journey: a support operator signs in through the Django admin's own login page (the step below), never the app's.
test('AUTH-E2E-023: an SOS link from the admin signs its operator in as the customer once, and is refused when opened again', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-023', area: 'auth',
    userGoal: 'A support operator starts an SOS session for a customer from the admin; the link signs them in as that customer once and is refused when opened again',
    steps: [
      'sign in to the admin through its login page as a staff operator',
      'open SOS Login from the admin index and search for the customer by email',
      'press SOS Login on the customer\'s row and confirm',
      'open the same link again in another browser window',
      'land in the app, in SOS mode, in the customer\'s workspace',
    ],
    backendChecks: [
      'the redeem answers 200 with only an access token, and PG holds exactly one active SOS-origin access row (no refresh row) for the customer',
      'opening the link again within its 60 s life is answered 410 and PG still holds exactly that one SOS row',
      'the redeemed access token resolves to the customer\'s user and organization',
    ],
  }),
}, async ({ page, browser }, testInfo) => {
  test.setTimeout(420_000); // provisioning 60 + 5*UI_READY 300 + checks 60.
  page.setDefaultTimeout(UI_READY);
  page.setDefaultNavigationTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const attach = (name: string, value: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(value, null, 2),
  });

  // ---- seed: a staff operator and a customer in their own organization -------
  const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
  const operator = await provisionActor(req, `sos-op-${testInfo.workerIndex}`, { keyAdministrator: true });
  const customer = await provisionActor(req, `sos-cust-${testInfo.workerIndex}`);
  const orgName = `e2e-sos-org-${suffix}`;
  await customer.api.post(ORG_SETUP, { org_name: orgName });
  const probe = new StateProbe({ api: customer.api, tdbUrl: E2E.tdbUrl, tdbDatabase: E2E.tdbDatabase,
    tdbApiKey: E2E.tdbApiKey, pgUrl: E2E.pgUrl });
  const [ws] = await probe.pg<{ label: string }>(`SELECT coalesce(nullif(display_name, ''), name) AS label
    FROM accounts_workspace WHERE id = $1 AND organization_id = $2`, [customer.workspaceId, customer.organizationId]);
  const [{ id: customerId }] = await probe.pg<{ id: string }>(
    'SELECT id::text FROM accounts_user WHERE email = $1', [customer.email]);
  const sosRows = () => probe.pg<{ auth_type: string; is_active: boolean }>(
    `SELECT auth_type, is_active FROM accounts_auth_token
     WHERE user_id = $1 AND auth_origin = $2 ORDER BY created_at`, [customerId, SOS_ORIGIN]);
  await attach('seeded', { operator: operator.email, customer: customer.email, customerId,
    organizationId: customer.organizationId, workspaceId: customer.workspaceId, orgName, workspaceLabel: ws.label });
  expect(await sosRows()).toEqual([]);

  const apiOrigin = new URL(E2E.apiUrl).origin;
  const isRedeem = (r: Request | Response) => {
    const url = new URL(r.url());
    const method = 'method' in r ? r.method() : r.request().method();
    return url.origin === apiOrigin && url.pathname === SOS_REDEEM && method === 'POST';
  };

  await test.step('the operator signs in to the admin and starts an SOS session for the customer', async () => {
    // journey: the operator's door is the admin's own login page, not the app's sign-in.
    await page.goto(`${E2E.apiUrl}${ADMIN_LOGIN}`);
    await page.locator('#id_username').fill(operator.email);
    await page.locator('#id_password').fill(operator.password);
    await page.getByRole('button', { name: 'Log in', exact: true }).click();
    await expect(page).toHaveURL(`${E2E.apiUrl}/admin/`);
    await page.getByRole('link', { name: SOS_ADMIN_LINK, exact: true }).click();
    await page.getByPlaceholder(SOS_SEARCH_PLACEHOLDER).fill(customer.email);
    await page.getByRole('button', { name: 'Search', exact: true }).click();
    await expect(page.getByRole('row').filter({ hasText: customer.email })).toHaveCount(1);
  });

  const context = page.context();
  context.setDefaultTimeout(UI_READY);
  const popupPromise = context.waitForEvent('page');
  const linkPromise = context.waitForEvent('request', r =>
    r.isNavigationRequest() && new URL(r.url()).pathname === '/sos');
  // The row's form opens its own tab, so its requests are read on the context.
  const startPromise = context.waitForEvent('response', r =>
    new URL(r.url()).pathname === SOS_START && r.request().method() === 'POST');
  const redeemPromise = context.waitForEvent('response', isRedeem);
  let confirmText = '';
  page.once('dialog', dialog => { confirmText = dialog.message(); void dialog.accept(); });
  const issuedAt = Date.now(); // no later than the admin issues the link
  await page.getByRole('row').filter({ hasText: customer.email })
    .getByRole('button', { name: 'SOS Login', exact: true }).click();
  const popup = await popupPromise;
  expect(confirmText).toBe(`Start an SOS session as ${customer.email}?`);
  popup.setDefaultTimeout(UI_READY);
  popup.setDefaultNavigationTimeout(UI_READY);
  expect((await startPromise).status()).toBe(302);
  const link = (await linkPromise).url();
  expect(new URL(link).origin).toBe(new URL(E2E.appUrl).origin);
  expect(new URL(link).searchParams.get('code')).toBeTruthy();

  let access = '';
  await test.step('the link is redeemed once, for a session with no refresh token', async () => {
    const redeem = await redeemPromise;
    expect(redeem.status()).toBe(200);
    const body = await redeem.json() as { access?: string; refresh?: string };
    expect(Object.keys(body)).toEqual(['access']);
    access = body.access ?? '';
    expect(access).not.toBe('');
    expect(await sosRows()).toEqual([{ auth_type: 'access', is_active: true }]);
  });

  await test.step('the same link is refused when opened again, while it is still fresh', async () => {
    // Another browser window with no session of any kind: a used code is refused before the
    // caller is even looked at (accounts/views/sos.py: peek_sos_link before the operator check),
    // where an unused one would be answered 403 for a caller who is not its operator.
    const elsewhere = await browser.newContext();
    const second = await elsewhere.newPage();
    second.setDefaultTimeout(UI_READY);
    second.setDefaultNavigationTimeout(UI_READY);
    const again = second.waitForResponse(isRedeem);
    // journey: the link the admin handed out, opened a second time in another browser window.
    await second.goto(link);
    expect((await again).status()).toBe(410);
    // Within accounts/services/sos_service.py SOS_CODE_TTL_SECONDS (60 s), so the refusal is
    // the link being used, not the link expiring.
    expect(Date.now() - issuedAt).toBeLessThan(SOS_CODE_TTL_MS);
    await expect(second.getByText(USED_MESSAGE, { exact: true })).toBeVisible();
    expect(await sosRows()).toEqual([{ auth_type: 'access', is_active: true }]);
    await elsewhere.close();
  });

  await test.step('the first tab is signed in as the customer, in SOS mode', async () => {
    await expect(popup).toHaveURL(/\/dashboard\/develop/);
    await expect(popup.getByText(SOS_BANNER)).toBeVisible();
    await expect(popup.getByText(ws.label, { exact: true }).filter({ visible: true }).first()).toBeVisible();
    const session = new ApiClient(req, E2E.apiUrl).withAuth({ access, refresh: '' });
    const me = await session.get<{ email: string; organization: { id: string } }>(ME);
    expect({ email: me.email, organization: me.organization.id })
      .toEqual({ email: customer.email, organization: customer.organizationId });
  });

  await probe.dispose();
  await req.dispose();
});
