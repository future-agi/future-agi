import type { APIResponse, Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { newBackendRequest } from '../../lib/backend-request';

// accounts/urls.py token_obtain_pair; frontend/src/utils/axios.js endpoints.auth.login.
const TOKEN = '/accounts/token/';
// accounts/urls.py omega_session_urls.
const EXCHANGE = '/accounts/omega/session-exchange/';
const OBSERVE_TARGET = '/accounts/omega/observe-target/';
const ADMISSION = '/accounts/omega/trigger-admission/';
// tracer/urls.py project list/create, as flows/insights-hub/hub.spec.ts seeds an Observe project.
const PROJECTS = '/tracer/project/';
// accounts/views/keys.py: the Keys page's mint, a person's own key pinned to the request's
// workspace (as flows/observe/catalog-permission-boundaries.spec.ts mints one).
const MINT = '/accounts/key/generate_secret_key/';
// accounts/omega_session.py AUDIENCE; accounts/serializers/omega_session.py
// OmegaSessionExchangeRequestSerializer (audience is its only required field).
const AUDIENCE = 'omega-squad';
// accounts/views/omega_session.py UNCONFIGURED_CODE: the e2e stack sets no
// OMEGA_SQUAD_DELEGATION_* signer, so the exchange answers before reading a credential.
const UNCONFIGURED = 'omega_exchange_unconfigured';
// accounts/omega_api_key.py KEY_NOT_ADMITTED: a key that names no person (the actor's default
// organization key) is refused before any scope check.
const KEY_NOT_ADMITTED = 'omega_key_not_admitted';
// accounts/views/omega_trigger_admission.py: an unconfigured admission channel.
const ADMISSION_UNAVAILABLE = { error: 'admission_unavailable' };
const UI_READY = 60_000; // README "UI_READY": one browser action's first-paint budget.

interface TokenRow { id: string; interactive_auth_at: Date | null; created_at: Date }
interface CreatedProject { result: { project_id: string; name: string } }
interface MintedKey { result: { key_id: string; api_key: string; secret_key: string } }

test('AUTH-E2E-022: a password sign-in records a fresh credential check and the Omega credential routes fail closed', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-022', area: 'auth',
    userGoal: 'A person signing in with a password gets a session the server knows was checked just now; a server without an Omega signer mints no Omega credential, and the Observe target resolves only for the person\'s own workspace-pinned key',
    steps: [
      'sign in through the login form with the actor\'s email and password',
      'ask the Omega session exchange for an assertion with the browser\'s own session',
      'ask the exchange again with the actor\'s own workspace-pinned API key pair',
      'ask the Observe-target lookup for the actor\'s Observe project with the browser\'s session, the organization key and the personal key pair',
      'send the Omega EE trigger-admission check without a configured channel',
    ],
    backendChecks: [
      'PG accounts_auth_token: the access row the form sign-in minted carries interactive_auth_at inside the sign-in window, and the refresh row beside it carries none',
      'the session exchange answers 503 omega_exchange_unconfigured, no-store, with no accessToken, for the browser session and for the API key pair',
      'the Observe-target lookup refuses the browser session (401, API key pair required) and the organization key (403 omega_key_not_admitted) without naming the project, and resolves exactly the seeded Observe project for the personal key pair, no-store',
      'the trigger-admission check answers 503 admission_unavailable',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000); // provisioning 60 + sign-in UI_READY 60 + checks 60.
  page.setDefaultTimeout(UI_READY);
  const attach = (name: string, value: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(value, null, 2),
  });
  // An Observe project of the actor's own workspace, created the way the UI's API does.
  const projectName = `e2e-auth22-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await actor.api.post<CreatedProject>(PROJECTS,
    { name: projectName, trace_type: 'observe', model_type: 'GenerativeLLM' });
  const projectId = created.result.project_id;
  expect(await probe.pg<{ id: string }>(
    `SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3
       AND trace_type = 'observe'`, [projectName, actor.organizationId, actor.workspaceId]))
    .toEqual([{ id: projectId }]);
  const minted = await actor.api.post<MintedKey>(MINT, { key_name: `${projectName}-key` });
  const [keyRow] = await probe.pg<{ workspace_id: string; type: string; enabled: boolean }>(
    'SELECT workspace_id, type, enabled FROM accounts_orgapikey WHERE id = $1', [minted.result.key_id]);
  expect(keyRow, 'a person\'s own key pinned to the actor\'s workspace')
    .toEqual({ workspace_id: actor.workspaceId, type: 'user', enabled: true });
  await attach('seeded', { email: actor.email, organizationId: actor.organizationId,
    workspaceId: actor.workspaceId, projectId, projectName, keyId: minted.result.key_id });
  const [{ id: userId }] = await probe.pg<{ id: string }>(
    'SELECT id FROM accounts_user WHERE email = $1', [actor.email]);
  // The server clock, so the window does not depend on the runner's clock.
  const [{ now: before }] = await probe.pg<{ now: Date }>('SELECT now() AS now');

  // ---- UI lane: sign in through the form, keeping the session the browser got ----
  let browserAccess = '';
  await test.step('sign in through the login form', async () => {
    const login = page.waitForResponse((r: Response) =>
      new URL(r.url()).pathname === TOKEN && r.request().method() === 'POST', { timeout: UI_READY });
    await signInThroughPage(page, actor, { timeout: UI_READY });
    const response = await login;
    expect(response.status()).toBe(200);
    const body = await response.json() as { access?: string; result?: { access?: string } };
    browserAccess = body.access ?? body.result?.access ?? '';
    expect(browserAccess, 'the login response hands the browser an access token').not.toBe('');
  });
  const [{ now: after }] = await probe.pg<{ now: Date }>('SELECT now() AS now');

  // ---- storage lane: the form sign-in stamped its access row, and only that row ----
  await test.step('the form sign-in recorded a fresh credential check', async () => {
    const rows = await probe.pg<TokenRow & { auth_type: string }>(
      `SELECT id, auth_type, interactive_auth_at, created_at FROM accounts_auth_token
        WHERE user_id = $1 AND created_at >= $2 AND created_at <= $3 ORDER BY created_at`,
      [userId, before, after]);
    await attach('auth-token-rows', rows);
    const access = rows.filter(r => r.auth_type === 'access');
    const refresh = rows.filter(r => r.auth_type === 'refresh');
    expect(access, 'one access row minted by the form sign-in').toHaveLength(1);
    expect(refresh, 'one refresh row minted beside it').toHaveLength(1);
    const checkedAt = access[0].interactive_auth_at;
    expect(checkedAt, 'the access row records when the password was checked').not.toBeNull();
    expect(checkedAt!.getTime()).toBeGreaterThanOrEqual(before.getTime());
    expect(checkedAt!.getTime()).toBeLessThanOrEqual(after.getTime());
    expect(refresh[0].interactive_auth_at, 'a refresh row never claims a credential check').toBeNull();
  });

  // ---- API lane: no Omega credential without a signer; the Observe target only for a person's key ----
  const api = await newBackendRequest({ baseURL: E2E.apiUrl });
  try {
    const scope = { 'X-Organization-Id': actor.organizationId, 'X-Workspace-Id': actor.workspaceId };
    const browser = { Authorization: `Bearer ${browserAccess}`, ...scope };
    const keyPair = { 'X-Api-Key': minted.result.api_key, 'X-Secret-Key': minted.result.secret_key, ...scope };
    const json = async (r: APIResponse) => { try { return await r.json(); } catch { return await r.text(); } };

    await test.step('the session exchange mints nothing', async () => {
      for (const [who, headers] of [['browser session', browser], ['personal API key pair', keyPair]] as const) {
        const response = await api.post(EXCHANGE, { headers, data: { audience: AUDIENCE } });
        const body = await json(response);
        await attach(`exchange-${who}`, { status: response.status(), body });
        expect(response.status(), who).toBe(503);
        expect(body, who).toMatchObject({ code: UNCONFIGURED });
        expect(JSON.stringify(body), who).not.toContain('accessToken');
        expect(response.headers()['cache-control'], who).toBe('no-store');
      }
    });

    await test.step('the Observe-target lookup answers only a person\'s workspace key', async () => {
      const params = { project_id: projectId };
      const bySession = await api.get(OBSERVE_TARGET, { headers: browser, params });
      const sessionBody = await json(bySession);
      await attach('observe-target-browser-session', { status: bySession.status(), body: sessionBody });
      expect(bySession.status()).toBe(401);
      expect(JSON.stringify(sessionBody)).toContain('An API key pair is required.');
      expect(JSON.stringify(sessionBody)).not.toContain(projectName);

      const orgKey = { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey, ...scope };
      const byOrgKey = await api.get(OBSERVE_TARGET, { headers: orgKey, params });
      const orgKeyBody = await json(byOrgKey);
      await attach('observe-target-organization-key', { status: byOrgKey.status(), body: orgKeyBody });
      expect(byOrgKey.status()).toBe(403);
      expect(orgKeyBody).toMatchObject({ code: KEY_NOT_ADMITTED });
      expect(JSON.stringify(orgKeyBody)).not.toContain(projectName);

      // A self-hosted install admits its organizations to Omega by default
      // (omega_rollout/service.py), so the personal key resolves its own project.
      const byKey = await api.get(OBSERVE_TARGET, { headers: keyPair, params });
      const keyBody = await json(byKey);
      await attach('observe-target-personal-key', { status: byKey.status(), body: keyBody });
      expect(byKey.status()).toBe(200);
      expect(keyBody).toEqual({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
        projectId, projectName });
      expect(byKey.headers()['cache-control']).toBe('no-store');
    });

    await test.step('the trigger-admission check is unavailable', async () => {
      const response = await api.post(ADMISSION, { data: {} });
      const body = await json(response);
      await attach('trigger-admission', { status: response.status(), body });
      expect(response.status()).toBe(503);
      expect(body).toEqual(ADMISSION_UNAVAILABLE);
    });
  } finally {
    await api.dispose();
  }
});
