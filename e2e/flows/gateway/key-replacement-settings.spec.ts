import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccAPIKeyViewSet (create, update, retrieve, revoke).
const KEYS = '/agentcc/api-keys/';
// routes/paths.js gateway.keys (KeyManagementSection).
const KEYS_ROUTE = '/dashboard/gateway/keys';
const UI_READY = 60_000;

type Key = { id: string; name: string; status: string; allowed_models: string[]; allowed_ips: string[] };
type Created = Key & { key: string };

test('GW-E2E-081: Replacing a gateway key keeps every setting of the old key', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-081',
    area: 'gateway',
    userGoal: 'A gateway admin replaces a key and does not have to set it up again',
    steps: [
      'create a gateway key with a model list and allowed IP addresses, then change the addresses',
      'open Gateway keys, choose Rotate in the key row menu and confirm',
      'revoke the new key through the API',
    ],
    backendChecks: [
      'the new key has the model list and the current allowed IP addresses of the old one',
      'the gateway applies the allowed IP addresses to the new key',
      'the old key is revoked',
    ],
    browserChecks: [
      'the Rotate dialog says that a new key replaces the old one',
      'the page shows the new key once and no warning about its expiry',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const name = `e2e-replace-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const old = (await actor.api.post<{ result: Created }>(KEYS, {
    name,
    allowed_models: ['gpt-4o-mini'],
    allowed_ips: ['203.0.113.7'],
  })).result;
  await testInfo.attach('key-id', { body: old.id, contentType: 'text/plain' });
  await actor.api.patch(`${KEYS}${old.id}/`, { allowed_ips: ['198.51.100.9'] });

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  try {
    await page.goto(KEYS_ROUTE);
    await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: 'Rotate', exact: true }).click();
    const confirm = page.getByRole('dialog').filter({ hasText: `Rotate ${name}?` });
    await expect(confirm).toContainText('Rotation creates a new key');

    const replaced = page.waitForResponse(res =>
      res.url().endsWith(KEYS) && res.request().method() === 'POST', { timeout: UI_READY });
    await confirm.getByRole('button', { name: 'Rotate key', exact: true }).click();
    const response = await replaced;
    expect(response.status()).toBe(201);
    const fresh = ((await response.json()) as { result: Created }).result;
    expect(fresh.id).not.toBe(old.id);
    await expect(page.getByText('Copy your new key')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText("The old key's expiry could not be confirmed")).toHaveCount(0);

    const detail = (await actor.api.get<{ result: Key }>(`${KEYS}${fresh.id}/`)).result;
    expect(detail.allowed_models).toEqual(['gpt-4o-mini']);
    expect(detail.allowed_ips).toEqual(['198.51.100.9']);
    // The runner's address is not on the list, so the gateway refuses the key.
    await expect.poll(async () =>
      (await gateway.get('/v1/key', { headers: { Authorization: `Bearer ${fresh.key}` } })).status(), POLL.ASYNC_JOB).toBe(403);
    expect((await actor.api.get<{ result: Key }>(`${KEYS}${old.id}/`)).result.status).toBe('revoked');

    await actor.api.post(`${KEYS}${fresh.id}/revoke/`, {});
  } finally {
    await gateway.dispose();
  }
});
