import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccAPIKeyViewSet (create, retrieve, revoke).
const KEYS = '/agentcc/api-keys/';
// routes/paths.js gateway.keys (KeyManagementSection).
const KEYS_ROUTE = '/dashboard/gateway/keys';
const UI_READY = 60_000;
const DAY_MS = 24 * 3600 * 1000;

type Key = {
  id: string;
  gateway_key_id: string;
  name: string;
  allowed_models: string[];
  previous_secret_active: boolean;
  previous_key_expires_at: string | null;
  secret_rotated_at: string | null;
};
type Created = Key & { key: string };

test('GW-E2E-036: Rotating a gateway key secret keeps the key and lets the old secret work for a grace period', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-036',
    area: 'gateway',
    userGoal: 'A gateway admin renews a key secret with no downtime and no settings to set again',
    steps: [
      'create a gateway key with a model list through the API key API',
      'open Gateway keys, choose Rotate secret in the key row menu and keep the 24 hour grace period',
      'copy the new secret from the dialog, which shows it once',
      'on the key page, end the grace period now and confirm',
      'revoke the key through the API',
    ],
    backendChecks: [
      'the rotated key keeps its ID, gateway key ID and model list, and its previous secret works for 24 hours',
      'the gateway accepts both secrets on GET /v1/key during the grace period',
      'after End grace period now the gateway answers 401 to the old secret and still accepts the new one',
      'after the revoke the gateway answers 401 to the new secret too',
    ],
    browserChecks: [
      'the key row menu offers Rotate secret and no longer offers the removed Rotate action',
      'the Rotate secret dialog offers None, 1 hour, 24 hours, 7 days and 30 days with 24 hours chosen',
      'the dialog shows the new secret once and says until when the previous secret works',
      'the key page shows Previous secret valid until and an End grace period now action',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(300_000);
  const name = `e2e-rotate-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = (await actor.api.post<{ result: Created }>(KEYS, {
    name,
    allowed_models: ['gpt-4o-mini'],
  })).result;
  await testInfo.attach('key-id', { body: created.id, contentType: 'text/plain' });
  const oldSecret = created.key;
  expect(oldSecret).toBeTruthy();

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  const keyStatus = async (secret: string) =>
    (await gateway.get('/v1/key', { headers: { Authorization: `Bearer ${secret}` } })).status();
  try {
    await expect.poll(() => keyStatus(oldSecret), POLL.ASYNC_JOB).toBe(200);

    await page.goto(KEYS_ROUTE);
    await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click({ timeout: UI_READY });
    await expect(page.getByRole('menuitem', { name: 'Rotate secret', exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('menuitem', { name: 'Rotate', exact: true })).toHaveCount(0);
    await page.getByRole('menuitem', { name: 'Rotate secret', exact: true }).click();
    const dialog = page.getByTestId('rotate-secret-dialog');
    for (const label of ['None', '1 hour', '7 days', '30 days']) {
      await expect(dialog.getByLabel(label, { exact: true })).not.toBeChecked();
    }
    await expect(dialog.getByLabel('24 hours (default)')).toBeChecked();

    const rotated = page.waitForResponse(res =>
      res.url().endsWith(`${KEYS}${created.id}/rotate-secret/`) && res.request().method() === 'POST', { timeout: UI_READY });
    await dialog.getByRole('button', { name: 'Rotate secret', exact: true }).click();
    expect((await rotated).status()).toBe(200);
    const newSecret = (await dialog.getByTestId('rotated-secret').textContent())?.trim() ?? '';
    expect(newSecret).toMatch(/^sk-agentcc-[0-9a-f]{48}$/);
    expect(newSecret).not.toBe(oldSecret);
    await expect(dialog.getByText('It will not be shown again', { exact: false })).toBeVisible();
    await expect(dialog.getByTestId('rotated-previous-until')).toContainText('previous secret keeps working until');

    const detail = (await actor.api.get<{ result: Key }>(`${KEYS}${created.id}/`)).result;
    expect(detail.id).toBe(created.id);
    expect(detail.gateway_key_id).toBe(created.gateway_key_id);
    expect(detail.allowed_models).toEqual(['gpt-4o-mini']);
    expect(detail.previous_secret_active).toBe(true);
    const graceMs = Date.parse(detail.previous_key_expires_at!) - Date.parse(detail.secret_rotated_at!);
    expect(graceMs).toBe(DAY_MS);
    expect(JSON.stringify(detail)).not.toContain(newSecret);

    await expect.poll(() => keyStatus(newSecret), POLL.ASYNC_JOB).toBe(200);
    expect(await keyStatus(oldSecret)).toBe(200);

    await dialog.getByRole('button', { name: 'Done', exact: true }).click();
    const section = page.getByTestId('key-secret-rotation');
    await expect(section.getByText('Previous secret valid until')).toBeVisible({ timeout: UI_READY });
    await page.getByRole('button', { name: 'End grace period now', exact: true }).click();
    const ended = page.waitForResponse(res =>
      res.url().endsWith(`${KEYS}${created.id}/end-grace-period/`) && res.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('button', { name: 'End grace period', exact: true }).click();
    expect((await ended).status()).toBe(200);
    await expect(section.getByText('Previous secret stopped')).toBeVisible({ timeout: UI_READY });

    await expect.poll(() => keyStatus(oldSecret), POLL.ASYNC_JOB).toBe(401);
    expect(await keyStatus(newSecret)).toBe(200);

    await actor.api.post(`${KEYS}${created.id}/revoke/`, {});
    await expect.poll(() => keyStatus(newSecret), POLL.ASYNC_JOB).toBe(401);
    expect(await keyStatus(oldSecret)).toBe(401);
  } finally {
    await gateway.dispose();
  }
});
