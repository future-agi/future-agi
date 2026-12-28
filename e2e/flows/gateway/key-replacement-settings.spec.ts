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

test('GW-E2E-081: A replaced gateway key works like the old one, and a key that a policy names is not replaced', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-081',
    area: 'gateway',
    userGoal: 'A gateway admin replaces a key, does not have to set it up again and loses no limit',
    steps: [
      'create a gateway key with a model list, an owner label, a request rate and allowed IP addresses, then change the addresses',
      'open Gateway keys, choose Rotate in the key row menu and confirm',
      'do the same with a key that a guardrail policy names',
      'revoke the new key through the API',
    ],
    backendChecks: [
      'the new key has the model list, the owner label, the request rate and the current allowed IP addresses of the old one',
      'the gateway applies the allowed IP addresses to the new key',
      'the old key is revoked',
      'the key that the policy names stays active, and no new key is made',
    ],
    browserChecks: [
      'the Rotate dialog says that a new key replaces the old one',
      'the page shows the new key once and no warning about its expiry',
      'for the key with a policy the dialog says why it is not replaced and offers Rotate secret',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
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
    const replaced = page.waitForResponse(res =>
      res.url().endsWith(KEYS) && res.request().method() === 'POST', { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Rotate key', exact: true }).click();
    return replaced;
  };

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  try {
    await page.goto(KEYS_ROUTE);
    const refused = await rotate(guarded.name);
    expect(refused.status()).toBe(409);
    // Once, in the dialog, and not in a message that goes away as well.
    await expect(page.getByText(/^This key cannot be replaced: .*a guardrail policy.* Use Rotate secret instead/))
      .toBeVisible();
    await expect(page.getByRole('button', { name: 'Rotate secret', exact: true })).toBeVisible();
    expect((await actor.api.get<{ result: Key }>(`${KEYS}${guarded.id}/`)).result.status).toBe('active');
    const named = (await actor.api.get<{ result: Key[] }>(KEYS)).result.filter(key => key.name === guarded.name);
    expect(named.map(key => key.id)).toEqual([guarded.id]);

    await page.reload();
    const response = await rotate(name);
    expect(response.status()).toBe(201);
    const fresh = ((await response.json()) as { result: Created }).result;
    expect(fresh.id).not.toBe(old.id);
    await expect(page.getByText('Copy your new key')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText("The old key's expiry could not be confirmed")).toHaveCount(0);

    const detail = (await actor.api.get<{ result: Key }>(`${KEYS}${fresh.id}/`)).result;
    expect(detail.allowed_models).toEqual(['gpt-4o-mini']);
    expect(detail.allowed_ips).toEqual(['198.51.100.9']);
    expect(detail.owner).toBe('e2e-owner');
    expect(detail.metadata.rate_limit_rpm).toBe('7');
    // The runner's address is not on the list, so the gateway refuses the key.
    await expect.poll(async () =>
      (await gateway.get('/v1/key', { headers: { Authorization: `Bearer ${fresh.key}` } })).status(), POLL.ASYNC_JOB).toBe(403);
    expect((await actor.api.get<{ result: Key }>(`${KEYS}${old.id}/`)).result.status).toBe('revoked');

    await actor.api.post(`${KEYS}${fresh.id}/revoke/`, {});
  } finally {
    await actor.api.delete(`${POLICIES}${policy.id}/`);
    await actor.api.post(`${KEYS}${guarded.id}/revoke/`, {});
    await gateway.dispose();
  }
});
