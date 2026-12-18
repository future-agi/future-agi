import { expect, test } from '../../lib/backend-request';
import type { APIRequestContext, BrowserContext, Page, Response, TestInfo } from '@playwright/test';
import { mkdir, writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

import { authInitScript } from '../../lib/auth';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor, type TestActor } from '../../lib/provisioning';
import { startLocalSamlIdp, type LocalSamlIdp } from '../../lib/saml-idp';
import { StateProbe } from '../../lib/state-probe';
import { redactReceipts, withSamlRecorders, type RequestReceipt } from '../../lib/saml-request-recorder';

const RESULTS = path.join(
  path.dirname(path.dirname(path.dirname(fileURLToPath(import.meta.url)))),
  'test-results',
  'saml-requests.json',
);
// Browser waits: the IdP round trip plus the SPA's first render.
const UI_READY = 30_000;
// Only fully settled, redacted per-test snapshots cross the test boundary.
const redactedReceipts: RequestReceipt[] = [];

interface SamlTokenRow {
  auth_origin: string;
  scoped_organization_id: string;
  state: string;
}

function recordingOptions(testInfo: TestInfo, actors: TestActor[], idp: LocalSamlIdp, probe: StateProbe) {
  return {
    report: async (evidence: { receipts: RequestReceipt[]; errors: string[] }) => {
      redactedReceipts.push(...evidence.receipts);
      await testInfo.attach('saml-requests.json', {
        contentType: 'application/json',
        body: Buffer.from(JSON.stringify({
          actors: actors.map(({ email, organizationId, workspaceId }) => ({ email, organizationId, workspaceId })),
          ...evidence,
        }, null, 2)),
      });
    },
    release: [
      { name: 'IdP', run: () => idp.stop() },
      { name: 'probe', run: () => probe.dispose() },
    ],
  };
}

async function uploadIdp(
  request: APIRequestContext,
  actor: TestActor,
  metadata: string,
): Promise<void> {
  const response = await request.post(`${E2E.apiUrl}/saml2_auth/idp-uploads/`, {
    headers: {
      Authorization: `Bearer ${actor.tokens.access}`,
      'X-Organization-Id': actor.organizationId,
      'X-Workspace-Id': actor.workspaceId,
    },
    multipart: {
      file: { name: 'e2e-idp.xml', mimeType: 'application/xml', buffer: Buffer.from(metadata) },
      // sso_name_validator: a letter first, then letters, digits or hyphens.
      name: 'e2e-local-idp',
      identity_type: '2',
      is_enabled: 'true',
    },
  });
  expect(response.status(), await response.text()).toBe(200);
}

async function setupSamlActor(
  request: APIRequestContext,
  label: string,
): Promise<{ actor: TestActor; idp: LocalSamlIdp; probe: StateProbe }> {
  const idp = await startLocalSamlIdp();
  const actor = await provisionActor(request, label);
  await uploadIdp(request, actor, idp.metadata);
  const probe = new StateProbe({
    api: actor.api,
    chUrl: E2E.chUrl,
    chDatabase: E2E.chDatabase,
    chPassword: E2E.chPassword,
    pgUrl: E2E.pgUrl,
  });
  return { actor, idp, probe };
}

async function initiate(page: Page, email: string, next = '/dashboard/develop'): Promise<string> {
  return page.evaluate(async ({ apiUrl, userEmail, nextPath }) => {
    const url = new URL('/saml2_auth/idp-login/', apiUrl);
    url.searchParams.set('email', userEmail);
    url.searchParams.set('next', nextPath);
    const response = await fetch(url, { credentials: 'include' });
    const body = await response.json();
    if (!response.ok) throw new Error(`SAML initiation failed: ${response.status}`);
    return body.result.url as string;
  }, { apiUrl: E2E.apiUrl, userEmail: email, nextPath: next });
}

// The IdP page auto-posts to the ACS, which redirects to /complete/. Register
// before navigating to the IdP, or a fast round trip finishes unobserved.
// `at` is when the completion response arrived, on the receipts' clock.
async function waitForCompletion(page: Page): Promise<{ response: Response; at: number }> {
  let at = 0;
  const response = await page.waitForResponse(response => {
    const matched = new URL(response.url()).pathname === '/saml2_auth/complete/'
      && response.status() === 302;
    if (matched) at = Date.now();
    return matched;
  }, { timeout: UI_READY });
  return { response, at };
}

// The landing page redeems the fragment's one-time code with this POST and
// only then stores the session (frontend src/auth/handoff-redeem.js). index.html
// strips the fragment before the POST, so a clean address is no signal.
// Register before navigating to the IdP, beside waitForCompletion. Kept out of
// waitForCompletion: a browser denied at /complete/ never redeems.
function waitForHandoffRedeem(page: Page): Promise<Response> {
  return page.waitForResponse(response =>
    new URL(response.url()).pathname === '/accounts/handoff/redeem/'
      && response.request().method() === 'POST',
  { timeout: UI_READY });
}

// The browser holds exactly the token the redeem returned, with no code left
// in the address. The token never enters an assertion message.
async function storedRedeemedToken(page: Page, redeemed: Response): Promise<string> {
  expect(redeemed.status(), 'handoff redeem status').toBe(200);
  const body: { access?: unknown } = await redeemed.json();
  const access = typeof body.access === 'string' ? body.access : '';
  expect(access.length, 'redeemed access token length').toBeGreaterThan(0);
  await page.waitForFunction(expected =>
    localStorage.getItem('accessToken') === expected
      && !new URLSearchParams(window.location.hash.slice(1)).has('handoff'),
  access, { timeout: UI_READY });
  return page.evaluate(() => localStorage.getItem('accessToken') ?? '');
}

async function completeBrowserLogin(
  page: Page,
  idp: LocalSamlIdp,
  email: string,
  next = '/dashboard/develop',
): Promise<string> {
  await page.goto('/auth/jwt/login', { waitUntil: 'domcontentloaded' });
  await idp.setIdentity(email);
  const idpUrl = await initiate(page, email, next);
  expect(new URL(idpUrl).hostname).toBe('127.0.0.1');
  // Both waits register before the IdP navigation; Promise.all observes every
  // rejection, so a timed-out wait never dangles.
  const [, redeemed] = await Promise.all([
    waitForCompletion(page),
    waitForHandoffRedeem(page),
    page.goto(idpUrl, { waitUntil: 'domcontentloaded' }),
  ]);
  await expect.poll(() => page.url(), { timeout: UI_READY }).toMatch(/\/dashboard\//);
  await expect.poll(() => new URL(page.url()).search, { timeout: UI_READY }).toBe('');
  return storedRedeemedToken(page, redeemed);
}

async function dispose(idp: LocalSamlIdp, probe: StateProbe): Promise<void> {
  await Promise.all([idp.stop(), probe.dispose()]);
}

test.describe('SAML tenant isolation', () => {
  test.describe.configure({ mode: 'serial' });

  test.afterAll(async () => {
    await mkdir(path.dirname(RESULTS), { recursive: true });
    await writeFile(RESULTS, `${JSON.stringify(redactedReceipts, null, 2)}\n`);
  });

  test('SAML-E2E-001: signed login issues one organization-scoped session', {
    tag: ['@flow', '@saml'],
    annotation: flowAnnotation({
      id: 'SAML-E2E-001', area: 'auth',
      userGoal: 'A member signs in through the tenant IdP and receives one scoped session',
      steps: ['provision an organization member and its local IdP metadata', 'initiate from the browser', 'complete the cross-site signed response', 'render the authenticated dashboard'],
      backendChecks: ['the AuthToken row has auth_origin=saml and the actor organization scope', 'the shared login attempt reaches consumed', 'redacted callback request receipts contain no secret values'],
    }),
  }, async ({ page, request }, testInfo) => {
    const { actor, idp, probe } = await setupSamlActor(request, 'saml-happy');
    await withSamlRecorders(recordingOptions(testInfo, [actor], idp, probe), async record => {
      const recorder = record(page, 'SAML-E2E-001');
      const token = await completeBrowserLogin(page, idp, actor.email);
      expect(token).not.toBe('');
      expect(new URL(page.url()).search).toBe('');
      const rows = await probe.pg<SamlTokenRow>(
        `SELECT t.auth_origin, t.scoped_organization_id, a.state
         FROM accounts_auth_token t
         JOIN accounts_user u ON u.id = t.user_id
         JOIN saml_login_attempt a ON a.user_hint_id = u.id
         WHERE u.email = $1 AND t.auth_origin = 'saml'
         ORDER BY t.created_at DESC LIMIT 1`,
        [actor.email],
      );
      expect(rows).toEqual([{
        auth_origin: 'saml', scoped_organization_id: actor.organizationId, state: 'consumed',
      }]);
      // The dashboard asks for user-info after the barrier has stripped the URL.
      await expect.poll(async () => (await recorder.drain())
        .map(receipt => receipt.path), { timeout: UI_READY }).toEqual(
        expect.arrayContaining(['/saml2_auth/acs/', '/saml2_auth/complete/', '/accounts/user-info/']),
      );
      const flowReceipts = await recorder.drain();
      const secretValues = flowReceipts.flatMap(receipt =>
        [receipt.cookieHeader, receipt.authorizationValue].filter(
          (value): value is string => Boolean(value),
        )
      );
      const redacted = JSON.stringify(redactReceipts(flowReceipts));
      for (const secret of secretValues) {
        expect(redacted).not.toContain(secret);
      }
      expect(redacted).not.toContain(token);
    });
  });

  test('SAML-E2E-002: another browser cannot consume the initiating browser candidate', {
    tag: ['@flow', '@saml'],
    annotation: flowAnnotation({
      id: 'SAML-E2E-002', area: 'auth',
      userGoal: 'The browser that initiated SSO can complete after another browser posts first',
      steps: ['start SSO in browser X', 'let browser Y post the signed response', 'observe Y fail without the binder', 'complete the same candidate in X'],
      backendChecks: ['no SAML token exists after Y fails', 'X consumes the pending attempt and receives exactly one token'],
    }),
  }, async ({ browser, request }, testInfo) => {
    const { actor, idp, probe } = await setupSamlActor(request, 'saml-binding');
    let x: BrowserContext | undefined;
    let y: BrowserContext | undefined;
    const options = recordingOptions(testInfo, [actor], idp, probe);
    options.release.push(
      { name: 'browser X', run: async () => { await x?.close(); } },
      { name: 'browser Y', run: async () => { await y?.close(); } },
    );
    await withSamlRecorders(options, async record => {
      x = await browser.newContext({ baseURL: E2E.appUrl });
      y = await browser.newContext({ baseURL: E2E.appUrl });
      const pageX = await x.newPage();
      const pageY = await y.newPage();
      record(pageX, 'SAML-E2E-002-X');
      record(pageY, 'SAML-E2E-002-Y');
      await pageX.goto('/auth/jwt/login', { waitUntil: 'domcontentloaded' });
      await pageY.goto('/auth/jwt/login', { waitUntil: 'domcontentloaded' });
      await idp.setIdentity(actor.email);
      const idpUrl = await initiate(pageX, actor.email);
      const acsResponse = pageY.waitForResponse(response =>
        new URL(response.url()).pathname === '/saml2_auth/acs/' && response.request().method() === 'POST',
        { timeout: UI_READY },
      );
      // Y follows the ACS redirect to /complete/ itself and, holding no binder
      // cookie, is denied there. Listen before Y reaches the IdP.
      const yCompletion = waitForCompletion(pageY);
      await pageY.goto(idpUrl, { waitUntil: 'domcontentloaded' });
      const candidate = new URL((await acsResponse).headers().location, E2E.apiUrl).searchParams.get('c');
      expect(candidate).toBeTruthy();
      const yLanding = new URL((await yCompletion).response.headers().location);
      expect(`${yLanding.origin}${yLanding.pathname}`).toBe(`${E2E.appUrl}/auth/jwt/login`);
      expect(yLanding.searchParams.get('denied')).toBe('true');
      const [attempt] = await probe.pg<{ id: string; state: string }>(
        `SELECT a.id, a.state FROM saml_response_candidate c
         JOIN saml_login_attempt a ON a.id = c.attempt_id WHERE c.candidate_key = $1`,
        [candidate],
      );
      expect(attempt?.state).toBe('pending');
      expect(await probe.pg<{ id: string }>(
        `SELECT t.id FROM accounts_auth_token t JOIN accounts_user u ON u.id = t.user_id
         WHERE u.email = $1 AND t.auth_origin = 'saml'`, [actor.email],
      )).toEqual([]);

      await pageX.goto(`${E2E.apiUrl}/saml2_auth/complete/?c=${candidate}`, { waitUntil: 'domcontentloaded' });
      await expect(pageX).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
      expect(await probe.pg<{ id: string; state: string }>(
        'SELECT id, state FROM saml_login_attempt WHERE id = $1', [attempt.id],
      )).toEqual([{ id: attempt.id, state: 'consumed' }]);
      expect(await probe.pg<{ id: string }>(
        `SELECT t.id FROM accounts_auth_token t JOIN accounts_user u ON u.id = t.user_id
         WHERE u.email = $1 AND t.auth_origin = 'saml'`, [actor.email],
      )).toHaveLength(1);
    });
  });

  test('SAML-E2E-003: the cross-site ACS post omits the binder and completion carries it', {
    tag: ['@flow', '@saml'],
    annotation: flowAnnotation({
      id: 'SAML-E2E-003', area: 'auth',
      userGoal: 'A real cross-site IdP POST does not leak the browser binding cookie',
      steps: ['initiate SSO from localhost', 'navigate to the 127.0.0.1 IdP', 'inspect ACS and completion requests'],
      backendChecks: ['ACS has no fai_saml_b cookie', 'completion has exactly one fai_saml_b cookie'],
    }),
  }, async ({ page, request }, testInfo) => {
    const { actor, idp, probe } = await setupSamlActor(request, 'saml-lax');
    await withSamlRecorders(recordingOptions(testInfo, [actor], idp, probe), async record => {
      const recorder = record(page, 'SAML-E2E-003');
      await completeBrowserLogin(page, idp, actor.email);
      const flowReceipts = await recorder.drain();
      const acs = flowReceipts.find(receipt => receipt.path === '/saml2_auth/acs/');
      const completion = flowReceipts.find(receipt => receipt.path === '/saml2_auth/complete/');
      expect(acs?.cookieNames.filter(name => name.startsWith('fai_saml_b_'))).toEqual([]);
      expect(completion?.cookieNames.filter(name => name.startsWith('fai_saml_b_'))).toHaveLength(1);
    });
  });

  test('SAML-E2E-004: safe next survives the binding while external next values do not', {
    tag: ['@flow', '@saml'],
    annotation: flowAnnotation({
      id: 'SAML-E2E-004', area: 'auth',
      userGoal: 'A SAML user returns to the approved deep page and cannot be redirected off-site',
      steps: ['complete a login with a deep relative next', 'repeat with protocol-relative next', 'repeat with an absolute external next'],
      backendChecks: ['the deep relative path is rendered after the barrier', 'unsafe next values land on the default dashboard route'],
    }),
  }, async ({ page, request }) => {
    // Three SSO round trips: 3 * UI_READY plus two response waits and setup headroom.
    test.setTimeout(240_000);
    const { actor, idp, probe } = await setupSamlActor(request, 'saml-next');
    try {
      await completeBrowserLogin(page, idp, actor.email, '/dashboard/develop/runs');
      await expect(page).toHaveURL(/\/dashboard\/develop\/runs$/, { timeout: UI_READY });
      for (const unsafe of ['//evil.example', 'https://evil.example']) {
        // The app passes through the default route before applying any next,
        // so the URL alone cannot tell; the completion redirect carries the decision.
        const completion = page.waitForResponse(
          response => new URL(response.url()).pathname === '/saml2_auth/complete/',
          { timeout: UI_READY },
        );
        await completeBrowserLogin(page, idp, actor.email, unsafe);
        const landing = new URL((await completion).headers().location);
        // next rides beside the one-time code: in the query today
        // (saml2_auth/views.py _issue_sso_handoff_redirect), in the fragment once
        // the handoff moves there. The landing reads both, the fragment first
        // (frontend src/auth/saml-bootstrap.js bootstrapSamlSession).
        const handoff = new URLSearchParams(landing.hash.slice(1));
        expect(handoff.get('next') ?? landing.searchParams.get('next')).toBe('/dashboard/develop');
        await expect(page).toHaveURL(`${E2E.appUrl}/dashboard/develop`, { timeout: UI_READY });
      }
    } finally {
      await dispose(idp, probe);
    }
  });

  test('SAML-E2E-005: a SAML landing resolves the authenticated organization without configuration writes', {
    tag: ['@flow', '@saml'],
    annotation: flowAnnotation({
      id: 'SAML-E2E-005', area: 'auth',
      userGoal: 'A SAML session lands in the organization that signed the assertion',
      steps: ['complete a signed login', 'read the current organization', 'inspect the account configuration row'],
      backendChecks: ['the current organization is the bound SAML organization', 'the callback did not write User.config'],
    }),
  }, async ({ page, request }) => {
    const { actor, idp, probe } = await setupSamlActor(request, 'saml-org');
    try {
      const before = await probe.pg<{ config: unknown }>(
        'SELECT config FROM accounts_user WHERE email = $1', [actor.email],
      );
      const token = await completeBrowserLogin(page, idp, actor.email);
      const current = await page.evaluate(async ({ apiUrl, accessToken }) => {
        const response = await fetch(new URL('/accounts/organizations/current/', apiUrl), {
          headers: { Authorization: `Bearer ${accessToken}` },
        });
        return { status: response.status, body: await response.json() };
      }, { apiUrl: E2E.apiUrl, accessToken: token });
      expect(current.status).toBe(200);
      expect(current.body.result.organization.id).toBe(actor.organizationId);
      expect(await probe.pg<{ config: unknown }>(
        'SELECT config FROM accounts_user WHERE email = $1', [actor.email],
      )).toEqual(before);
    } finally {
      await dispose(idp, probe);
    }
  });

  test('SAML-E2E-006: SAML replaces a live password session before any stale scope is sent', {
    tag: ['@flow', '@saml'],
    annotation: flowAnnotation({
      id: 'SAML-E2E-006', area: 'auth',
      userGoal: 'A SAML callback replaces a live session without using its stale organization scope',
      steps: ['render a live password session for another organization', 'open the SAML callback in the same tab', 'inspect the first protected request and browser storage', 'try an explicit old organization selector'],
      backendChecks: ['the first user-info request uses the SAML bearer and no organization or workspace header', 'refresh and stale selector state are absent after the barrier', 'a forced old organization selector is denied'],
    }),
  }, async ({ page, request }, testInfo) => {
    const { actor: samlActor, idp, probe } = await setupSamlActor(request, 'saml-replace');
    const actors = [samlActor];
    await withSamlRecorders(recordingOptions(testInfo, actors, idp, probe), async record => {
      const passwordActor = await provisionActor(request, 'password-replace');
      actors.push(passwordActor);
      await page.goto('/auth/jwt/login', { waitUntil: 'domcontentloaded' });
      await page.evaluate(authInitScript, {
        access: passwordActor.tokens.access,
        refresh: passwordActor.tokens.refresh,
        organizationId: passwordActor.organizationId,
        workspaceId: passwordActor.workspaceId,
      });
      await page.evaluate(orgId => sessionStorage.setItem('workspaceOrgId', orgId), passwordActor.organizationId);
      await page.goto('/dashboard/develop', { waitUntil: 'domcontentloaded' });
      const recorder = record(page, 'SAML-E2E-006');
      await idp.setIdentity(samlActor.email);
      const idpUrl = await initiate(page, samlActor.email);
      // The tab already shows /dashboard/develop under the password session,
      // so a dashboard URL wait would resolve at once; anchor on completion.
      // The password session's token also stays stored until the redeem.
      // completedAt: requests before it belong to the password session's own boot.
      const [{ at: completedAt }, redeemed] = await Promise.all([
        waitForCompletion(page),
        waitForHandoffRedeem(page),
        page.goto(idpUrl, { waitUntil: 'domcontentloaded' }),
      ]);
      await expect.poll(() => {
        const { origin, pathname, search } = new URL(page.url());
        return { origin, pathname, search };
      }, { timeout: UI_READY }).toMatchObject({
        origin: E2E.appUrl, pathname: expect.stringMatching(/^\/dashboard\//), search: '',
      });
      const samlToken = await storedRedeemedToken(page, redeemed);
      expect(samlToken).not.toBe('');
      expect(samlToken).not.toBe(passwordActor.tokens.access);
      const isSamlUserInfo = (receipt: RequestReceipt) => receipt.flow === 'SAML-E2E-006'
        && receipt.path === '/accounts/user-info/' && receipt.at >= completedAt;
      await expect.poll(async () => (await recorder.drain()).filter(isSamlUserInfo).length,
        { timeout: UI_READY }).toBeGreaterThan(0);
      const firstUserInfo = (await recorder.drain())
        .filter(isSamlUserInfo)
        .sort((a, b) => a.at - b.at)[0];
      expect(firstUserInfo).toMatchObject({
        authorizationPrefix: 'Bearer', hasOrganizationHeader: false, hasWorkspaceHeader: false,
        authorizationValue: samlToken,
      });
      const storage = await page.evaluate(() => ({
        refresh: localStorage.getItem('refreshToken'),
        organization: sessionStorage.getItem('organizationId'),
        workspace: sessionStorage.getItem('workspaceId'),
      }));
      // The SAML bootstrap clears all of this. The app then re-pins the
      // organization (and remember_me) from the SAML user-info response, so
      // what must hold is no refresh token and none of the password session's
      // selectors.
      expect(storage.refresh).toBeNull();
      expect([null, samlActor.organizationId]).toContain(storage.organization);
      expect(storage.workspace).not.toBe(passwordActor.workspaceId);
      const forced = await page.evaluate(async ({ apiUrl, accessToken, organizationId }) => {
        const response = await fetch(new URL('/accounts/user-info/', apiUrl), {
          headers: {
            Authorization: `Bearer ${accessToken}`,
            'X-Organization-Id': organizationId,
          },
        });
        return { status: response.status, body: await response.json() };
      }, {
        apiUrl: E2E.apiUrl, accessToken: samlToken, organizationId: passwordActor.organizationId,
      });
      expect(forced.status).toBe(403);
      expect(JSON.stringify(forced.body)).toContain('saml_scope_conflict');
    });
  });
});
