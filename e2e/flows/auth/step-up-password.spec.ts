import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: step-up re-authentication endpoints are exercised directly by
// clients before sensitive operations; passkey ceremonies and external SSO IdP
// callbacks are covered by backend API tests and frontend embed unit tests.
//
// accounts/urls.py (step_up_urls) and accounts/views/step_up.py.
const TOKEN_REFRESH = '/accounts/token/refresh/';
const USER_INFO = '/accounts/user-info/';
const STEP_UP_STATUS = '/accounts/step-up/status/';
const STEP_UP_PASSWORD = '/accounts/step-up/password/';

interface StepUpStatus {
  stepped_up: boolean;
  stepped_up_until: string | null;
  window_seconds: number;
  methods: { password: boolean; passkey: boolean; sso: boolean };
}

interface StepUpSuccess {
  stepped_up_until: string;
}

interface StepUpError {
  error: string;
  error_code: string;
}

test('AUTH-E2E-025: a signed-in user checks step-up status, gets 400 on a wrong password without losing their session, and steps up with their right password', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-025', area: 'auth',
    userGoal: 'A signed-in user with a refreshed (non-stepped-up) browser session verifies step-up status, gets a typed 400 refusal on a wrong password while keeping their session active, and completes password step-up to mark the session stepped up.',
    steps: [
      'refresh the signed-in session to obtain an access token without a recent interactive auth stamp',
      'check GET /accounts/step-up/status/ and confirm stepped_up is false',
      'post a wrong password to POST /accounts/step-up/password/ and confirm HTTP 400 step_up_invalid while the session stays signed in',
      'post the account password to POST /accounts/step-up/password/ and confirm stepped_up_until is returned',
      're-check GET /accounts/step-up/status/ and confirm stepped_up is true with the matching deadline',
    ],
    backendChecks: [
      'GET /accounts/step-up/status/ on a refreshed access token reports stepped_up: false, stepped_up_until: null, and methods.password: true.',
      'A wrong password returns HTTP 400 with error_code step_up_invalid (not 401), leaving the access token active and /accounts/user-info/ readable.',
      'The right password returns HTTP 200 with a future stepped_up_until timestamp, stamps accounts_auth_token.interactive_auth_at in Postgres, and records an accounts_audit_log entry with action step_up.verified.',
    ],
  }),
}, async ({ actor, probe }, testInfo) => {
  // Refresh the token to obtain a valid browser access token without an
  // interactive_auth_at stamp (token/refresh issues non-interactive access rows).
  const refreshed = await actor.api.post<{ access: string }>(TOKEN_REFRESH, {
    refresh: actor.tokens.refresh,
  });
  expect(refreshed.access).toMatch(/.+/);
  const sessionApi = actor.api.withAuth(
    { access: refreshed.access, refresh: actor.tokens.refresh },
    actor.organizationId,
    actor.workspaceId,
  );

  const [user] = await probe.pg<{ id: string }>(
    'SELECT id::text AS id FROM accounts_user WHERE email = $1',
    [actor.email],
  );
  await testInfo.attach('seeded', {
    contentType: 'application/json',
    body: JSON.stringify({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      userId: user.id,
    }),
  });

  await test.step('status starts stepped_up: false on a refreshed session', async () => {
    const res = await sessionApi.request<StepUpStatus>('get', STEP_UP_STATUS);
    expect(res.status).toBe(200);
    expect(res.body.stepped_up).toBe(false);
    expect(res.body.stepped_up_until).toBeNull();
    expect(res.body.window_seconds).toBeGreaterThan(0);
    expect(res.body.methods.password).toBe(true);
  });

  await test.step('wrong password returns 400 step_up_invalid and keeps the session signed in', async () => {
    const bad = await sessionApi.request<StepUpError>('post', STEP_UP_PASSWORD, {
      data: { password: `${actor.password}-wrong` },
    });
    expect(bad.status).toBe(400);
    expect(bad.body.error_code).toBe('step_up_invalid');
    expect(bad.body.error).toMatch(/.+/);

    // Session remains valid and un-stepped-up after the 400 refusal.
    const me = await sessionApi.request<{ email?: string }>('get', USER_INFO);
    expect(me.status).toBe(200);
    const statusAfterBad = await sessionApi.request<StepUpStatus>('get', STEP_UP_STATUS);
    expect(statusAfterBad.status).toBe(200);
    expect(statusAfterBad.body.stepped_up).toBe(false);
    expect(statusAfterBad.body.stepped_up_until).toBeNull();
  });

  let steppedUpUntil = '';
  await test.step('right password returns stepped_up_until and flips status to stepped_up: true', async () => {
    const ok = await sessionApi.request<StepUpSuccess>('post', STEP_UP_PASSWORD, {
      data: { password: actor.password },
    });
    expect(ok.status).toBe(200);
    steppedUpUntil = ok.body.stepped_up_until;
    expect(Number.isNaN(Date.parse(steppedUpUntil))).toBe(false);
    expect(Date.parse(steppedUpUntil)).toBeGreaterThan(Date.now());

    const statusAfterOk = await sessionApi.request<StepUpStatus>('get', STEP_UP_STATUS);
    expect(statusAfterOk.status).toBe(200);
    expect(statusAfterOk.body.stepped_up).toBe(true);
    expect(statusAfterOk.body.stepped_up_until).toBe(steppedUpUntil);
  });

  await test.step('Postgres records the interactive_auth_at stamp and step_up.verified audit event', async () => {
    const tokens = await probe.pg<{ id: string; interactive_auth_at: string | null }>(
      `SELECT id::text AS id, interactive_auth_at::text AS interactive_auth_at
       FROM accounts_auth_token
       WHERE user_id = $1 AND auth_type = 'access' AND is_active = true
       ORDER BY created_at DESC
       LIMIT 1`,
      [user.id],
    );
    expect(tokens).toHaveLength(1);
    expect(tokens[0].interactive_auth_at).not.toBeNull();

    const audits = await probe.pg<{ action: string; method: string | null }>(
      `SELECT action, metadata->>'method' AS method
       FROM accounts_audit_log
       WHERE organization_id = $1 AND actor_id = $2 AND action = 'step_up.verified'
       ORDER BY created_at DESC
       LIMIT 1`,
      [actor.organizationId, user.id],
    );
    expect(audits).toEqual([{ action: 'step_up.verified', method: 'password' }]);
  });
});
