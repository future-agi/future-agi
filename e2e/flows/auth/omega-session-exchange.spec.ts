import type { APIResponse } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: Omega's CLI and the browser exchange a Future AGI credential for a one-request Omega
// assertion; there is no page for it.
//
// accounts/urls.py (omega_session_urls) and accounts/views/omega_session.py OmegaSessionExchangeView.
const EXCHANGE = '/accounts/omega/session-exchange/';
// accounts/omega_session.py: AUDIENCE, ASSERTION_PREFIX, LIFETIME_SECONDS, AUTH_METHODS, and the
// purposes (agentcc.agent_keys.mint is in HUMAN_ONLY_PURPOSES).
const AUDIENCE = 'omega-squad';
const ASSERTION_PREFIX = 'omega_delegate_';
const LIFETIME_SECONDS = 45;
const PURPOSE = 'agentcc.managed_tools.write';
const HUMAN_ONLY_PURPOSE = 'agentcc.agent_keys.mint';
// e2e/stack/backend/urls_e2e.py (_e2e_omega_delegation_key): the test image's signing identity.
const ISSUER = 'https://omega-delegation.e2e.invalid';
const KEY_ID = 'e2e-delegation-1';
// accounts/views/keys.py SecretKeyAPIViewSet.generate_secret_key / disable_key, as SET-E2E-003 pins them.
const CREATE_KEY = '/accounts/key/generate_secret_key/';
const DISABLE_KEY = '/accounts/key/disable_key/';

interface Exchanged { accessToken: string; tokenType: string; expiresIn: number; accessTokens?: string[] }
interface CreatedKey { status: boolean; result: { key_id: string; api_key: string; secret_key: string } }
type Claims = Record<string, unknown>;

// The assertion is "omega_delegate_" + a compact RS256 JWS; its header and claims are base64url JSON.
function decode(assertion: string): { header: Claims; claims: Claims } {
  expect(assertion.startsWith(ASSERTION_PREFIX)).toBe(true);
  const [header, claims, signature] = assertion.slice(ASSERTION_PREFIX.length).split('.');
  expect(signature?.length ?? 0).toBeGreaterThan(0);
  const json = (segment: string) => JSON.parse(Buffer.from(segment, 'base64url').toString('utf8')) as Claims;
  return { header: json(header), claims: json(claims) };
}

async function body(response: APIResponse) {
  return { status: response.status(), json: await response.json().catch(() => null) };
}

test('AUTH-E2E-022: an owner exchanges a personal API key and a browser session for Omega assertions bound to the current organization and workspace', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-022', area: 'auth',
    userGoal: 'An organization owner gets one-request Omega assertions from their own API key and from their browser session, each naming exactly their user, organization, workspace and role, and Future AGI refuses the credentials and requests it must not exchange.',
    steps: [
      'mint a personal API key through the key API',
      'exchange the API key for an assertion bound to the managed-tools write purpose',
      'exchange the browser access token for a batch of two assertions',
      'ask the API key for a batch, and for a browser-only purpose',
      'send no credential, then both credentials at once',
      'disable the key and exchange it again',
    ],
    backendChecks: [
      'The API-key assertion is an RS256 JWS from the configured issuer and key id whose claims name the owner, the actor organization and workspace, role owner, auth_method api_key, the minted key id, the requested purpose and a 45-second lifetime; the reply is not cacheable.',
      'The browser assertions are two distinct single-use assertions with auth_method session, whose sid is an active access token row of that user in Postgres accounts_auth_token.',
      'A batch or a browser-only purpose on an API key, no credential, both credentials, and a disabled key are each refused, and the refused key is disabled in Postgres.',
    ],
  }),
}, async ({ actor, probe, request }, testInfo) => {
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const keyName = `e2e-omega-exchange-${suffix}`;
  const created = (await actor.api.post<CreatedKey>(CREATE_KEY, { key_name: keyName })).result;
  const [user] = await probe.pg<{ id: string }>('SELECT id::text AS id FROM accounts_user WHERE email = $1', [actor.email]);
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    organizationId: actor.organizationId, workspaceId: actor.workspaceId, userId: user.id, keyId: created.key_id, keyName }) });

  const scope = { 'X-Organization-Id': actor.organizationId, 'X-Workspace-Id': actor.workspaceId };
  const apiKey = { 'X-Api-Key': created.api_key, 'X-Secret-Key': created.secret_key };
  const browser = { Authorization: `Bearer ${actor.tokens.access}` };
  const exchange = (headers: Record<string, string>, data: Record<string, unknown>) =>
    request.post(`${E2E.apiUrl}${EXCHANGE}`, { headers: { ...scope, ...headers }, data, failOnStatusCode: false });

  await test.step('exchange the API key for a purpose-bound assertion', async () => {
    const response = await exchange(apiKey, { audience: AUDIENCE, purpose: PURPOSE });
    expect(await body(response)).toMatchObject({ status: 200, json: { tokenType: 'Bearer', expiresIn: LIFETIME_SECONDS } });
    expect(response.headers()['cache-control']).toBe('no-store');
    const reply = (await response.json()) as Exchanged;
    expect(reply.accessTokens).toBeUndefined();
    const { header, claims } = decode(reply.accessToken);
    expect(header).toEqual({ alg: 'RS256', typ: 'JWT', kid: KEY_ID });
    expect(claims).toMatchObject({
      iss: ISSUER, aud: AUDIENCE, sub: user.id,
      org_id: actor.organizationId, workspace_id: actor.workspaceId,
      role: 'owner', auth_method: 'api_key', key_id: created.key_id, purpose: PURPOSE,
    });
    expect(Number(claims.exp) - Number(claims.iat)).toBe(LIFETIME_SECONDS);
    expect(claims).not.toHaveProperty('sid');
  });

  await test.step('exchange the browser session for a batch of two', async () => {
    const response = await exchange(browser, { audience: AUDIENCE, count: 2 });
    expect((await body(response)).status).toBe(200);
    const reply = (await response.json()) as Exchanged;
    expect(reply.accessTokens).toHaveLength(2);
    expect(reply.accessTokens![0]).toBe(reply.accessToken);
    const decoded = reply.accessTokens!.map(token => decode(token).claims);
    for (const claims of decoded) {
      expect(claims).toMatchObject({
        iss: ISSUER, aud: AUDIENCE, sub: user.id,
        org_id: actor.organizationId, workspace_id: actor.workspaceId,
        role: 'owner', auth_method: 'session',
      });
      expect(claims).not.toHaveProperty('key_id');
      expect(claims).not.toHaveProperty('purpose');
    }
    expect(decoded[0].jti).not.toBe(decoded[1].jti);
    expect(decoded[0].sid).toBe(decoded[1].sid);
    const sessions = await probe.pg<{ n: string }>(
      `SELECT count(*)::text AS n FROM accounts_auth_token
        WHERE id::text = $1 AND user_id::text = $2 AND is_active AND auth_type = 'access'`,
      [String(decoded[0].sid), user.id]);
    expect(sessions).toEqual([{ n: '1' }]);
  });

  await test.step('refuse a batch and a browser-only purpose on an API key', async () => {
    const batch = await body(await exchange(apiKey, { audience: AUDIENCE, count: 2 }));
    expect(batch.status).toBe(400);
    expect(JSON.stringify(batch.json)).toContain('An API key exchanges for one assertion per request.');
    const humanOnly = await body(await exchange(apiKey, { audience: AUDIENCE, purpose: HUMAN_ONLY_PURPOSE }));
    expect(humanOnly.status).toBe(403);
    expect(JSON.stringify(humanOnly.json)).toContain('This assertion purpose is only for a signed-in person.');
  });

  await test.step('refuse no credential and both credentials', async () => {
    const none = await body(await exchange({}, { audience: AUDIENCE }));
    expect(none.status).toBe(401);
    const both = await body(await exchange({ ...apiKey, ...browser }, { audience: AUDIENCE }));
    expect(both.status).toBe(401);
    expect(JSON.stringify(both.json)).toContain('Send a browser access token or an API key, not both');
  });

  await test.step('refuse the key once it is disabled', async () => {
    await actor.api.post(DISABLE_KEY, { key_id: created.key_id });
    const keys = await probe.pg<{ enabled: boolean }>(
      'SELECT enabled FROM accounts_orgapikey WHERE id::text = $1', [created.key_id]);
    expect(keys).toEqual([{ enabled: false }]);
    const disabled = await body(await exchange(apiKey, { audience: AUDIENCE }));
    expect(disabled.status).toBe(401);
  });
});
