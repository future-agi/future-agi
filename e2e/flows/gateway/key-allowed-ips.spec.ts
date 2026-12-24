import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py AgentccAPIKeyViewSet (create, update, retrieve, revoke).
const KEYS = '/agentcc/api-keys/';
// routes/paths.js gateway.keys (KeyManagementSection).
const KEYS_ROUTE = '/dashboard/gateway/keys';
const UI_READY = 60_000;

type Key = { id: string; allowed_ips: string[] };

test('GW-E2E-085: A gateway admin sees the addresses a key may be used from and adds one', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-085',
    area: 'gateway',
    userGoal: 'A gateway admin finds out which addresses a key may be used from, and adds one',
    steps: [
      'create a gateway key with one allowed IP address through the API',
      'open Gateway keys, choose Edit in the key row menu and save an address range that does not exist',
      'replace it with a real range and save',
    ],
    backendChecks: [
      'the refused save leaves the allowed IP addresses as they are',
      'the second save stores both addresses',
    ],
    browserChecks: [
      'the Edit dialog lists the allowed address of the key',
      'the refusal names the wrong address at the field',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const name = `e2e-addresses-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const key = (await actor.api.post<{ result: Key }>(KEYS, { name, allowed_ips: ['203.0.113.7'] })).result;
  await testInfo.attach('key-id', { body: key.id, contentType: 'text/plain' });
  const stored = async () => (await actor.api.get<{ result: Key }>(`${KEYS}${key.id}/`)).result.allowed_ips;

  try {
    await page.goto(KEYS_ROUTE);
    await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
    const dialog = page.getByRole('dialog').filter({ hasText: `Edit ${name}` });
    const addresses = dialog.getByLabel('Allowed IP addresses');
    await expect(dialog.getByRole('button', { name: '203.0.113.7', exact: true })).toBeVisible({ timeout: UI_READY });

    const save = dialog.getByRole('button', { name: 'Save changes', exact: true });
    await addresses.fill('198.51.100.0/33');
    await addresses.press('Enter');
    await save.click();
    await expect(dialog.getByText("Invalid IP address or CIDR range: '198.51.100.0/33'")).toBeVisible({ timeout: UI_READY });
    expect(await stored()).toEqual(['203.0.113.7']);

    await addresses.press('Backspace');
    await addresses.fill('198.51.100.0/24');
    await addresses.press('Enter');
    await save.click();
    await expect(dialog).toHaveCount(0, { timeout: UI_READY });
    expect(await stored()).toEqual(['203.0.113.7', '198.51.100.0/24']);
  } finally {
    await actor.api.post(`${KEYS}${key.id}/revoke/`, {});
  }
});
