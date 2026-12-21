import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// futureagi/omega_rollout/urls.py, mounted at omega-rollout/ by futureagi/tfc/urls.py.
// frontend/src/sections/omega/shell/useEarlyAccess.js reads and posts the same path.
const EARLY_ACCESS = '/omega-rollout/early-access/';
const ADMIN_PRODUCTS = '/omega-rollout/admin/products/';
const adminKill = (product: string) => `/omega-rollout/admin/products/${product}/kill/`;
// futureagi/omega_rollout/authority.py: SESSION_REQUIRED, the code of the key refusal.
const SESSION_REQUIRED = 'session_required';
// futureagi/omega_rollout/products.py: CONSOLE and its label.
const PRODUCT = 'console';
const PRODUCT_LABEL = 'Omega Console';

// futureagi/omega_rollout/serializers.py: EarlyAccessSerializer.
interface Listed { product: string; label: string; admitted: boolean; state: string;
                   request_status: string | null; requested_at: string | null }
interface EarlyAccess { can_request: boolean; products: Listed[] }

test('SET-E2E-012: an organization owner asks for early access to an Omega product, and an API key cannot ask for the org', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-012', area: 'settings',
    userGoal: 'An organization owner reads which Omega products the org may ask for in Settings → Early access and asks '
      + 'for one, while an org API key pair cannot read or ask on the org\'s behalf and a person who is not a rollout '
      + 'operator cannot use the rollout admin API',
    steps: [
      'read Early access with the owner\'s session (GET /omega-rollout/early-access/)',
      'ask for early access to Omega Console with a minted note (POST /omega-rollout/early-access/)',
      'read and ask with the org API key pair instead of the session',
      'with the owner\'s session, read the rollout admin products and try to kill Omega Console',
    ],
    backendChecks: [
      'GET answers 200 with can_request true for the owner and lists Omega Console',
      'POST answers 200 and lists Omega Console as requested; PG omega_rollout_waitlist holds one requested row for '
        + 'the org and product, with the minted note and the owner as requester',
      'the key pair gets 403 session_required on GET and POST, and PG omega_rollout_waitlist holds no row with the '
        + 'key\'s minted note',
      'the admin read and the kill answer 403; PG omega_rollout_product for Omega Console is not paused and '
        + 'omega_rollout_audit holds no row with the kill\'s minted reason',
    ],
  }),
}, async ({ actor, probe, request }, testInfo) => {
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const note = `e2e-set012-note-${suffix}`;
  const keyNote = `e2e-set012-key-${suffix}`;
  const killReason = `e2e-set012-kill-${suffix}`;
  await testInfo.attach('seeded', {
    contentType: 'application/json',
    body: JSON.stringify({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
                           note, keyNote, killReason }),
  });

  await test.step('api: the owner reads Early access', async () => {
    const res = await actor.api.request<EarlyAccess>('get', EARLY_ACCESS);
    expect(res.status).toBe(200);
    expect(res.body.can_request).toBe(true);
    const listed = res.body.products.find((row) => row.product === PRODUCT);
    expect(listed).toMatchObject({ label: PRODUCT_LABEL, request_status: null, requested_at: null });
  });

  await test.step('api: the owner asks for early access', async () => {
    const res = await actor.api.request<EarlyAccess>('post', EARLY_ACCESS, { data: { product: PRODUCT, note } });
    expect(res.status).toBe(200);
    const listed = res.body.products.find((row) => row.product === PRODUCT);
    expect(listed?.request_status).toBe('requested');
    expect(listed?.requested_at).toEqual(expect.any(String));
  });

  await test.step('storage: one requested row for this org, with the minted note', async () => {
    const rows = await probe.pg<{ status: string; note: string; requester: string }>(
      `SELECT w.status, w.note, u.email AS requester
         FROM omega_rollout_waitlist w JOIN accounts_user u ON u.id = w.requested_by_id
        WHERE w.organization_id = $1 AND w.product = $2`,
      [actor.organizationId, PRODUCT]);
    expect(rows).toEqual([{ status: 'requested', note, requester: actor.email }]);
  });

  await test.step('api: the org key pair cannot read or ask', async () => {
    const headers = { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey };
    const read = await request.get(`${E2E.apiUrl}${EARLY_ACCESS}`, { headers });
    expect(read.status()).toBe(403);
    expect((await read.json()).code).toBe(SESSION_REQUIRED);
    const ask = await request.post(`${E2E.apiUrl}${EARLY_ACCESS}`, {
      headers, data: { product: PRODUCT, note: keyNote } });
    expect(ask.status()).toBe(403);
    expect((await ask.json()).code).toBe(SESSION_REQUIRED);
    const rows = await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM omega_rollout_waitlist WHERE note = $1', [keyNote]);
    expect(Number(rows[0].n)).toBe(0);
  });

  await test.step('api: a person who is not a rollout operator cannot use the admin API', async () => {
    const read = await actor.api.request('get', ADMIN_PRODUCTS);
    expect(read.status).toBe(403);
    const kill = await actor.api.request('post', adminKill(PRODUCT), { data: { reason: killReason } });
    expect(kill.status).toBe(403);
    const paused = await probe.pg<{ paused: boolean }>(
      'SELECT paused FROM omega_rollout_product WHERE product = $1', [PRODUCT]);
    expect(paused.map((row) => row.paused)).not.toContain(true);
    const audit = await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM omega_rollout_audit WHERE reason = $1', [killReason]);
    expect(Number(audit[0].n)).toBe(0);
  });
});
