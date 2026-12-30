import { test as base, expect, request as pwRequest } from '@playwright/test';
import { E2E } from '../../lib/env';
import { provisionActor } from '../../lib/provisioning';
import { ApiClient, type Tokens } from '../../lib/api-client';
import { StateProbe } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/routes/paths.js: ossSetup, auth.jwt.login and auth.jwt.setup_org.
const SETUP = '/setup';
const LOGIN = /\/auth\/jwt\/login$/;
const SETUP_ORG = /\/auth\/jwt\/setup-org/;
// futureagi/tfc/urls.py deployment-info; frontend/src/hooks/useDeploymentMode.js reads
// result.account_exists, and OssSetupView.jsx:42-46 redirects /setup to login when true.
const DEPLOYMENT_INFO = '/api/deployment-info/';
// frontend/src/utils/axios.js endpoints.auth.login; jwt-login-view.jsx posts { email, password, … }.
const TOKEN = '/accounts/token/';
// Small poll budget for deployment-info to observe the seeded owner in PG.
const DEPLOYMENT_FRESH = 15_000;
const UI_READY = 60_000; // README Writing a flow: browser action/first-paint budget.

// tfc/utils/api_serializers.py DeploymentInfoResponseSerializer, in success_response's envelope.
interface DeploymentInfo { result: { mode: string; account_exists: boolean | null } }

// Deliberately NOT using lib/fixtures: the first-run screen and sign-in are
// signed-out pages, so this starts from a clean, unauthenticated context.
base('AUTH-E2E-003: first-run setup sends an existing owner to sign in', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-003', area: 'auth',
    userGoal: 'An operator whose install already created the owner account visits /setup and is sent to sign in with that account instead of running first-run signup again',
    steps: ['an owner account exists before the first visit (signed up over the API; ./bin/install runs create_user)',
            'open /setup in a fresh, signed-out browser',
            'land directly on /auth/jwt/login without showing the first-run wizard',
            'sign in with the existing account'],
    backendChecks: ['the owner is an active accounts_user row in PG, which is what account_exists reads',
                    'the GET /api/deployment-info/ response the screen used reports mode: oss and account_exists: true',
                    'visiting /setup routes directly to /auth/jwt/login, not /auth/jwt/register or the first-run wizard',
                    'signing in as the owner returns a token pair from POST /accounts/token/ and moves on to organization setup'],
  }),
}, async ({ page }, testInfo) => {
  // 15 s deployment-info poll + UI_READY waits, plus provisioning and navigation.
  base.setTimeout(360_000);
  const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
  const owner = await provisionActor(req, 'first-run');
  const probe = new StateProbe({ api: owner.api, tdbUrl: E2E.tdbUrl, tdbDatabase: E2E.tdbDatabase,
    tdbApiKey: E2E.tdbApiKey, pgUrl: E2E.pgUrl });
  try {
    await testInfo.attach('seeded-owner', { contentType: 'application/json', body: JSON.stringify({
      email: owner.email, organizationId: owner.organizationId, workspaceId: owner.workspaceId }) });

    expect(await probe.pg<{ is_active: boolean }>('SELECT is_active FROM accounts_user WHERE email = $1',
      [owner.email])).toEqual([{ is_active: true }]);
    // Readiness, not an assertion: the screen reads the same public endpoint below.
    const anon = new ApiClient(req, E2E.apiUrl);
    await expect.poll(async () => (await anon.get<DeploymentInfo>(DEPLOYMENT_INFO)).result.account_exists,
      { timeout: DEPLOYMENT_FRESH }).toBe(true);

    const deploymentResponse = page.waitForResponse(r =>
      new URL(r.url()).pathname === DEPLOYMENT_INFO && r.request().method() === 'GET',
    { timeout: UI_READY });
    await page.goto(SETUP);
    const infoResp = await deploymentResponse;
    expect(infoResp.status()).toBe(200);
    const info: DeploymentInfo = await infoResp.json();
    await testInfo.attach('deployment-info', { contentType: 'application/json', body: JSON.stringify(info.result) });
    expect(info.result.mode).toBe('oss');
    expect(info.result.account_exists).toBe(true);

    // OssSetupView.jsx closes /setup once isOSS && accountExists and redirects to login.
    await expect(page).toHaveURL(LOGIN, { timeout: UI_READY });
    await expect(page.getByRole('heading', { name: 'Plan your launch' })).toHaveCount(0);

    await page.getByLabel(/email/i).fill(owner.email);
    await page.getByLabel('Password', { exact: true }).fill(owner.password);
    const tokenResponse = page.waitForResponse(r => new URL(r.url()).pathname === TOKEN &&
      r.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('button', { name: 'Log in', exact: true }).click();
    const signIn = await tokenResponse;
    expect(signIn.status()).toBe(200);
    expect(signIn.request().postDataJSON().email).toBe(owner.email);
    const pair: Tokens = await signIn.json();
    expect(pair.access).toMatch(/.+/);
    // The refresh token is only in the HttpOnly fi_refresh cookie.
    expect(pair.refresh).toBeUndefined();
    // A freshly signed-up org has is_new = true, so sign-in moves on to organization setup.
    await expect(page).toHaveURL(SETUP_ORG, { timeout: UI_READY });
  } finally {
    await probe.dispose();
    await req.dispose();
  }
});
