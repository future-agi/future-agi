import { test, expect, newBackendRequest } from '../../lib/backend-request';
import { authInitScript } from '../../lib/auth';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';

const INVITE_ACCEPT_PATH = '/accounts/organization/invite/accept/';
const INVITE_PAGE_PATH = '/auth/jwt/invitation/accept-existing/synthetic-invalid-token';
const UI_READY = 60_000;

test('AUTH-E2E-028: Existing-user invite accept endpoint fails closed for unauthenticated callers', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-028',
    area: 'auth',
    userGoal: 'Ensure GET and POST /accounts/organization/invite/accept/ require authentication and fail closed on unauthenticated or malformed invite acceptance requests.',
    steps: [
      'GET /accounts/organization/invite/accept/?token=synthetic-invalid-token without credentials',
      'POST /accounts/organization/invite/accept/ with an invalid token without credentials',
      'POST /accounts/organization/invite/accept/ with an unknown extra field without credentials',
    ],
    backendChecks: [
      'Unauthenticated GET returns HTTP 401 or 403 and never exposes invite details',
      'Unauthenticated POST returns HTTP 401 or 403 and never mutates membership',
    ],
  }),
}, async () => {
  const api = await newBackendRequest({ baseURL: E2E.apiUrl });
  try {
    const unauthGet = await api.get(`${INVITE_ACCEPT_PATH}?token=synthetic-invalid-token`);
    expect([401, 403]).toContain(unauthGet.status());

    const unauthPost = await api.post(INVITE_ACCEPT_PATH, {
      headers: { 'Content-Type': 'application/json' },
      data: { token: 'synthetic-invalid-token' },
    });
    expect([401, 403]).toContain(unauthPost.status());

    const extraFieldPost = await api.post(INVITE_ACCEPT_PATH, {
      headers: { 'Content-Type': 'application/json' },
      data: { token: 'synthetic-invalid-token', unexpected: true },
    });
    expect([400, 401, 403]).toContain(extraFieldPost.status());
  } finally {
    await api.dispose();
  }
});

test('AUTH-E2E-029: Existing-user invite accept page redirects signed-out users and fails closed when signed in with an invalid token', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-029',
    area: 'auth',
    userGoal: 'Open /auth/jwt/invitation/accept-existing/:token signed out and signed in, confirming returnTo preservation and fail-closed invalid-link handling.',
    steps: [
      'Open /auth/jwt/invitation/accept-existing/synthetic-invalid-token while signed out',
      'Confirm redirect to /auth/jwt/login with returnTo pointing back to the invite page',
      'Open /auth/jwt/invitation/accept-existing/synthetic-invalid-token while signed in as an active user',
      'Confirm the backend GET /accounts/organization/invite/accept/ returns 400 and the UI shows Invite link unavailable without logging the user out',
    ],
    backendChecks: [
      'Authenticated GET /accounts/organization/invite/accept/?token=synthetic-invalid-token returns HTTP 400',
    ],
  }),
}, async ({ browser, request }) => {
  test.setTimeout(180_000);

  // 1. Signed-out visit redirects to login with returnTo preserved.
  const anonContext = await browser.newContext({ baseURL: E2E.appUrl });
  try {
    const anonPage = await anonContext.newPage();
    await anonPage.goto(INVITE_PAGE_PATH);
    await expect(anonPage).toHaveURL(
      new RegExp(`/auth/jwt/login\\?returnTo=${encodeURIComponent(INVITE_PAGE_PATH).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`),
      { timeout: UI_READY },
    );
  } finally {
    await anonContext.close();
  }

  // 2. Signed-in visit with an invalid token hits the real preview API, shows unavailable state, and keeps the session.
  const actor = await provisionActor(request, 'invite-existing-fe');
  const authContext = await browser.newContext({ baseURL: E2E.appUrl });
  try {
    await authContext.addInitScript(authInitScript, {
      access: actor.tokens.access,
      refresh: actor.tokens.refresh,
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    const authPage = await authContext.newPage();
    const previewResponsePromise = authPage.waitForResponse(
      (resp) =>
        new URL(resp.url()).pathname === INVITE_ACCEPT_PATH &&
        resp.request().method() === 'GET',
      { timeout: UI_READY },
    );
    await authPage.goto(INVITE_PAGE_PATH);
    const previewResponse = await previewResponsePromise;
    expect(previewResponse.status()).toBe(400);
    await expect(authPage.getByText('Invite link unavailable')).toBeVisible({ timeout: UI_READY });
    await expect(authPage.getByRole('link', { name: 'Back to dashboard' })).toBeVisible();
    await expect(authPage).toHaveURL(/\/auth\/jwt\/invitation\/accept-existing\//);
  } finally {
    await authContext.close();
  }
});
