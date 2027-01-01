import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccAPIKeyViewSet (create, update, retrieve, revoke).
const KEYS = '/agentcc/api-keys/';
const POLICIES = '/agentcc/guardrail-policies/';
// routes/paths.js gateway.keys (KeyManagementSection).
const KEYS_ROUTE = '/dashboard/gateway/keys';
const UI_READY = 60_000;

type Key = {
  id: string; name: string; status: string; owner: string; metadata: Record<string, string>;
  allowed_models: string[]; allowed_ips: string[];
};
type Created = Key & { key: string };

test('GW-E2E-081: A rotated gateway key keeps its settings, and a key that a policy names keeps its policy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-081',
    area: 'gateway',
    userGoal: 'A gateway admin rotates a key, does not have to set it up again and loses no limit',
    steps: [
      'create a gateway key with a model list, an owner label, a request rate and allowed IP addresses, then change the addresses',
      'open Gateway keys, choose Rotate in the row menu of a key that a guardrail policy names and confirm',
      'do the same with the key that has the settings',
      'revoke the rotated key through the API',
    ],
    backendChecks: [
      'Rotate answers 201 with the same key ID and a new secret, the key stays active and no second key is made',
      'the guardrail policy still names the rotated key, and the gateway holds the new secret to it',
      'the gateway knows the new secret and answers 401 to the old one',
      'the rotated key has the model list, the owner label, the request rate and the current allowed IP addresses',
      'the gateway applies the allowed IP addresses to the new secret',
    ],
    browserChecks: [
      'the Rotate dialog says that the new key is shown once and the old one stops working',
      'the page shows the new key once and no warning about its expiry',
      'for the key with a policy the page shows the new key too and no refusal',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // 6 ASYNC_JOB polls (360 s) + 6 UI_READY steps (360 s) + headroom.
  test.setTimeout(780_000);
  const name = `e2e-replace-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const old = (await actor.api.post<{ result: Created }>(KEYS, {
    name,
    owner: 'e2e-owner',
    allowed_models: ['gpt-4o-mini'],
    allowed_ips: ['203.0.113.7'],
    rate_limit_rpm: 7,
  })).result;
  await testInfo.attach('key-id', { body: old.id, contentType: 'text/plain' });
  await actor.api.patch(`${KEYS}${old.id}/`, { allowed_ips: ['198.51.100.9'] });

  const guarded = (await actor.api.post<{ result: Created }>(KEYS, { name: `${name}-guarded` })).result;
  const policy = (await actor.api.post<{ result: { id: string } }>(POLICIES, {
    name: `${name}-policy`,
    scope: 'key',
    applied_keys: [guarded.id],
    checks: [{ name: 'pii-detection', enabled: true, action: 'block', config: {}, threshold: 0.8 }],
  })).result;

  /** Opens Rotate in the row menu of a key, confirms, and gives the server's answer. */
  const rotate = async (keyName: string) => {
    await page.getByRole('button', { name: `Actions for ${keyName}`, exact: true }).click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: 'Rotate', exact: true }).click();
    const confirm = page.getByRole('dialog').filter({ hasText: `Rotate ${keyName}?` });
    await expect(confirm).toContainText('Rotation creates a new key');
    const rotated = page.waitForResponse(res =>
      res.url().endsWith(KEYS) && res.request().method() === 'POST', { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Rotate key', exact: true }).click();
    return rotated;
  };

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  /** The status and the error code that the gateway answers to a secret. */
  const keyAnswer = async (secret: string) => {
    const res = await gateway.get('/v1/key', { headers: { Authorization: `Bearer ${secret}` } });
    const body = (await res.json().catch(() => null)) as { error?: { code?: string } } | null;
    return { status: res.status(), code: body?.error?.code };
  };
  // An enforced key policy refuses every operation whose content it cannot check, and /v1/key is
  // one (key_policy_completeness.go). So the gateway knows this secret and holds it to the policy.
  const HELD_TO_POLICY = { status: 403, code: 'input_guardrail_unsupported' };
  // The runner's address is not on the key's list (ipacl.go CheckKeyIP).
  const HELD_TO_ADDRESSES = { status: 403, code: 'permission_denied' };
  /** The key as the API has it, and the IDs of every key of its name. */
  const stored = async (key: Created) => {
    const detail = (await actor.api.get<{ result: Key }>(`${KEYS}${key.id}/`)).result;
    const named = (await actor.api.get<{ result: Key[] }>(KEYS)).result.filter(one => one.name === key.name);
    return { detail, ids: named.map(one => one.id) };
  };
  /** The rotation of `before` (AgentccAPIKeyViewSet._rotate_named_key): the same key with a new secret. */
  const expectRotatedInPlace = async (response: Awaited<ReturnType<typeof rotate>>, before: Created) => {
    expect(response.status()).toBe(201);
    const { result } = (await response.json()) as { result: Created };
    expect(result.id).toBe(before.id);
    expect(result.status).toBe('active');
    // Compared here, not by the matcher: a failure would print the secrets.
    expect(/^sk-agentcc-[0-9a-f]{48}$/.test(result.key), 'the answer holds a gateway key secret').toBe(true);
    expect(result.key !== before.key, 'the rotated key has a new secret').toBe(true);
    await expect(page.getByText('Copy your new key')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText("The old key's expiry could not be confirmed")).toHaveCount(0);
    await expect(page.getByText(/^This key cannot be replaced/)).toHaveCount(0);
    return result;
  };
  try {
    // Both secrets reach the gateway first, so a 401 below means that the rotation ended them.
    await expect.poll(() => keyAnswer(guarded.key), POLL.ASYNC_JOB).toEqual(HELD_TO_POLICY);
    await expect.poll(() => keyAnswer(old.key), POLL.ASYNC_JOB).toEqual(HELD_TO_ADDRESSES);

    await page.goto(KEYS_ROUTE);
    const renewed = await expectRotatedInPlace(await rotate(guarded.name), guarded);
    const kept = await stored(guarded);
    expect(kept.detail.status).toBe('active');
    expect(kept.ids).toEqual([guarded.id]);
    expect((await actor.api.get<{ result: { applied_keys: string[] } }>(`${POLICIES}${policy.id}/`)).result.applied_keys)
      .toEqual([guarded.id]);
    // The new secret is known and still held to the policy; the old one is not known any more.
    await expect.poll(() => keyAnswer(renewed.key), POLL.ASYNC_JOB).toEqual(HELD_TO_POLICY);
    await expect.poll(async () => (await keyAnswer(guarded.key)).status, POLL.ASYNC_JOB).toBe(401);

    await page.reload();
    const fresh = await expectRotatedInPlace(await rotate(name), old);

    const { detail, ids } = await stored(old);
    expect(detail.status).toBe('active');
    expect(ids).toEqual([old.id]);
    expect(detail.allowed_models).toEqual(['gpt-4o-mini']);
    expect(detail.allowed_ips).toEqual(['198.51.100.9']);
    expect(detail.owner).toBe('e2e-owner');
    expect(detail.metadata.rate_limit_rpm).toBe('7');
    // The new secret is known and still held to the address list; the old one is not known any more.
    await expect.poll(() => keyAnswer(fresh.key), POLL.ASYNC_JOB).toEqual(HELD_TO_ADDRESSES);
    await expect.poll(async () => (await keyAnswer(old.key)).status, POLL.ASYNC_JOB).toBe(401);

    await actor.api.post(`${KEYS}${fresh.id}/revoke/`, {});
  } finally {
    await actor.api.delete(`${POLICIES}${policy.id}/`);
    await actor.api.post(`${KEYS}${guarded.id}/revoke/`, {});
    await gateway.dispose();
  }
});
