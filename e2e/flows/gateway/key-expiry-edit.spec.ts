import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py and AgentccAPIKeyViewSet (create, retrieve, partial_update).
const KEYS = '/agentcc/api-keys/';
const UI_READY = 60_000;
// The gateway reads a changed expiry on its next key sync, about once a minute.
const KEY_SYNC = { timeout: 180_000, intervals: [2_000, 5_000] };

type Key = { id: string; name: string; expires_at: string | null };
type Created = Key & { key: string };

test('GW-E2E-060: A gateway key gets an expiry in Edit key, keeps it after a reload, and loses it again', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-060',
    area: 'gateway',
    userGoal: 'A gateway admin limits how long an existing key works, and can remove that limit',
    steps: [
      'create a gateway key with no expiry through the API key API',
      'sign in, open AI Gateway from the product switcher, then Gateway keys',
      'open Edit in the key row menu, choose a day next month as the expiry and save',
      'reload the page and open Edit again',
      'choose Clear expiry and save',
    ],
    backendChecks: [
      'the API returns the expiry that the console sent, and no expiry after it is cleared',
      'the gateway reports the same expiry for the key on GET /v1/key, and none after it is cleared',
    ],
    browserChecks: [
      'after the reload, Edit shows the expiry that was chosen',
      'after the clear, Edit says No expiry.',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // Sign-in, about ten UI_READY waits and two key syncs.
  test.setTimeout(900_000);
  const name = `e2e-expiry-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = (await actor.api.post<{ result: Created }>(KEYS, { name })).result;
  await testInfo.attach('key-id', { body: created.id, contentType: 'text/plain' });
  const stored = async () => (await actor.api.get<{ result: Key }>(`${KEYS}${created.id}/`)).result.expires_at;
  expect(await stored()).toBeNull();

  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  // The expiry the gateway holds, in ms; null for none, or the status when it is not 200.
  const gatewayExpiry = async () => {
    const response = await gateway.get('/v1/key', { headers: { Authorization: `Bearer ${created.key}` } });
    if (response.status() !== 200) return `status ${response.status()}`;
    const { data } = (await response.json()) as { data: { id: string; expires_at?: string | null } };
    return data.expires_at ? Date.parse(data.expires_at) : null;
  };

  try {
    await signInThroughPage(page, actor, { timeout: UI_READY });
    await page.getByTestId('omega-product-switcher').click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: /AI Gateway/i }).click({ timeout: UI_READY });
    await page.getByRole('navigation', { name: 'AI Gateway' })
      .getByRole('link', { name: 'Gateway keys', exact: true }).click({ timeout: UI_READY });

    const dialog = page.getByRole('dialog', { name: `Edit ${name}` });
    const expiry = dialog.getByLabel('Expiry', { exact: true });
    const openEdit = async () => {
      await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
      await expect(dialog).toBeVisible({ timeout: UI_READY });
    };
    const save = async () => {
      const saved = page.waitForResponse(res =>
        res.url().endsWith(`${KEYS}${created.id}/`) && res.request().method() === 'PATCH', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Save changes', exact: true }).click();
      const response = await saved;
      expect(response.status()).toBe(200);
      await expect(dialog).toHaveCount(0, { timeout: UI_READY });
      return (response.request().postDataJSON() as { expires_at: string | null }).expires_at;
    };

    await openEdit();
    await expect(dialog.getByText('No expiry.', { exact: true })).toBeVisible({ timeout: UI_READY });
    await dialog.getByRole('button', { name: 'Choose expiry', exact: true }).click();
    await page.getByRole('button', { name: 'Next month', exact: true }).click({ timeout: UI_READY });
    // One day 15 only: the month that slides out is gone.
    const day = page.getByRole('gridcell', { name: '15', exact: true });
    await expect(day).toHaveCount(1, { timeout: UI_READY });
    await day.click();
    await page.getByRole('button', { name: 'OK', exact: true }).click({ timeout: UI_READY });
    await expect(expiry).toHaveValue(/^[A-Z][a-z]{2} 15, \d{4} \d{2}:\d{2} [AP]M$/, { timeout: UI_READY });
    const chosen = await expiry.inputValue();
    const sent = await save();
    expect(Date.parse(sent!)).toBeGreaterThan(Date.now());
    expect(Date.parse((await stored())!)).toBe(Date.parse(sent!));
    await expect.poll(gatewayExpiry, KEY_SYNC).toBe(Date.parse(sent!));

    await page.reload();
    await openEdit();
    await expect(expiry).toHaveValue(chosen, { timeout: UI_READY });

    await dialog.getByRole('button', { name: 'Clear expiry', exact: true }).click();
    expect(await save()).toBeNull();
    expect(await stored()).toBeNull();
    await expect.poll(gatewayExpiry, KEY_SYNC).toBeNull();

    await page.reload();
    await openEdit();
    await expect(dialog.getByText('No expiry.', { exact: true })).toBeVisible({ timeout: UI_READY });
  } finally {
    await gateway.dispose();
    await actor.api.post(`${KEYS}${created.id}/revoke/`, {});
  }
});
