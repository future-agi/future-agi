import { request, type Locator, type Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// agentcc/urls.py and AgentccAPIKeyViewSet (create, retrieve, update); the
// row menu's Rotate posts to the same create route.
const KEYS = '/agentcc/api-keys/';
const KEYS_ROUTE = '/dashboard/gateway/keys';
const UI_READY = 60_000;
const MINUTE_MS = 60_000;
const DAY_MS = 24 * 60 * MINUTE_MS;

interface Key { id: string; name: string; status: string; allowed_models: string[]; expires_at: string | null }
type Created = Key & { key: string };

/**
 * Types an instant into the gateway's date and time field, section by section
 * (MMDDYYYYhhmm and AM or PM), in the browser's own time zone.
 */
async function typeExpiry(page: Page, dialog: Locator, at: number) {
  const keys = await page.evaluate((ms) => {
    const date = new Date(ms);
    const two = (value: number) => String(value).padStart(2, '0');
    const hour = date.getHours();
    return `${two(date.getMonth() + 1)}${two(date.getDate())}${date.getFullYear()}`
      + `${two(hour % 12 || 12)}${two(date.getMinutes())}${hour < 12 ? 'AM' : 'PM'}`;
  }, at);
  // The left edge is the month, the first section.
  await dialog.getByLabel('Expiry', { exact: true }).click({ position: { x: 14, y: 16 } });
  await page.keyboard.type(keys);
}

test('GW-E2E-061: Rotate ends the old secret of a gateway key at once, and a key stops working at its expiry', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-061',
    area: 'gateway',
    userGoal: 'Replace a leaked gateway key secret at once, and give a key an end date that the gateway keeps to',
    steps: [
      'create a gateway key with an expiry of tomorrow',
      'open the key row menu, choose Rotate and confirm',
      'edit the key and set the expiry to two minutes from now',
      'wait until the expiry has passed',
    ],
    backendChecks: [
      'the created key stores the expiry that was typed',
      'after Rotate there is still one active key of this name, with the same models and expiry',
      'the gateway answers 401 to the old secret and 200 to the new one',
      'the edited expiry is stored, and the gateway accepts the key before it',
      'after the expiry the gateway answers 401 to the key',
    ],
    browserChecks: [
      'the window after Rotate opens on the new secret and closes with Done',
      'after the expiry the key list shows the key as Expired',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // 7 UI_READY steps (420 s) + 3 ASYNC_JOB (180 s) + the expiry (120 s) and its delivery (180 s) + headroom.
  test.setTimeout(960_000);
  page.setDefaultTimeout(UI_READY);
  const name = `e2e-rotate-expiry-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const gateway = await request.newContext({ baseURL: E2E.gatewayUrl, timeout: 30_000 });
  const keyStatus = async (secret: string) =>
    (await gateway.get('/v1/key', { headers: { Authorization: `Bearer ${secret}` } })).status();
  const detail = async (id: string) => (await actor.api.get<{ result: Key }>(`${KEYS}${id}/`)).result;
  const answered = (method: 'POST' | 'PATCH' | 'PUT', path: string) => page.waitForResponse(
    (r) => new URL(r.url()).pathname === path && r.request().method() === method, { timeout: UI_READY });
  try {
    const tomorrow = Math.ceil((Date.now() + DAY_MS) / MINUTE_MS) * MINUTE_MS;
    const created = await test.step('UI: create a key that expires tomorrow', async () => {
      await page.goto(`${KEYS_ROUTE}?create=1`, { waitUntil: 'domcontentloaded' });
      const dialog = page.getByRole('dialog', { name: 'Create API key', exact: true });
      await dialog.getByRole('textbox', { name: /^Name/ }).fill(name);
      await typeExpiry(page, dialog, tomorrow);
      const response = answered('POST', KEYS);
      await dialog.getByRole('button', { name: 'Create key', exact: true }).click();
      const body = await (await response).json() as { result: Created };
      expect(body.result.key).toBeTruthy();
      await page.getByRole('dialog').getByRole('button', { name: 'Done', exact: true }).click();
      expect(Date.parse((await detail(body.result.id)).expires_at ?? '')).toBe(tomorrow);
      await expect.poll(() => keyStatus(body.result.key), POLL.ASYNC_JOB).toBe(200);
      return body.result;
    });
    const before = await detail(created.id);

    const rotated = await test.step('UI: rotate the key', async () => {
      await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click();
      await page.getByRole('menuitem', { name: 'Rotate', exact: true }).click();
      const response = answered('POST', KEYS);
      await page.getByRole('dialog', { name: new RegExp(`^Rotate .*${name}`) })
        .getByRole('button', { name: 'Rotate key', exact: true }).click();
      const answer = await response;
      const body = await answer.json() as { result: Created };
      expect(answer.ok(), JSON.stringify({ ...body, result: { ...body.result, key: '(hidden)' } })).toBe(true);
      expect(body.result.key).toBeTruthy();
      expect(body.result.key).not.toBe(created.key);
      // The window with the new secret is the only one left open.
      await page.getByRole('dialog').getByRole('button', { name: 'Done', exact: true }).click();
      await expect(page.getByRole('dialog').getByRole('button', { name: 'Done', exact: true })).toHaveCount(0);
      return body.result;
    });

    await test.step('API + gateway: one key, one secret, the same settings', async () => {
      const active = (await actor.api.get<{ result: Key[] }>(KEYS)).result
        .filter((key) => key.name === name && key.status === 'active');
      expect(active.map(({ id, allowed_models, expires_at }) => ({ id, allowed_models, expires_at })))
        .toEqual([{ id: rotated.id, allowed_models: before.allowed_models, expires_at: before.expires_at }]);
      await expect.poll(() => keyStatus(rotated.key), POLL.ASYNC_JOB).toBe(200);
      await expect.poll(() => keyStatus(created.key), POLL.ASYNC_JOB).toBe(401);
    });

    const soon = Math.ceil((Date.now() + 2 * MINUTE_MS) / MINUTE_MS) * MINUTE_MS;
    await test.step('UI: change the expiry to two minutes from now', async () => {
      await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click();
      await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
      const dialog = page.getByRole('dialog').filter({ has: page.getByRole('button', { name: 'Save changes', exact: true }) });
      await typeExpiry(page, dialog, soon);
      const response = answered('PATCH', `${KEYS}${rotated.id}/`);
      await dialog.getByRole('button', { name: 'Save changes', exact: true }).click();
      expect((await response).ok()).toBe(true);
      // Not `dialog`: its button reads "Saving…" during the save, so that locator is empty at once.
      await expect(page.getByRole('dialog')).toHaveCount(0, { timeout: UI_READY });
      expect(Date.parse((await detail(rotated.id)).expires_at ?? '')).toBe(soon);
      expect(await keyStatus(rotated.key)).toBe(200);
      expect(Date.now(), 'the key was still valid when the gateway accepted it').toBeLessThan(soon);
    });

    await test.step('gateway + UI: the key ends at its expiry', async () => {
      // A changed expiry reaches the gateway with its next key list, at most a minute later.
      await expect.poll(() => keyStatus(rotated.key),
        { timeout: soon - Date.now() + 3 * MINUTE_MS, intervals: [2000, 5000] }).toBe(401);
      expect(Date.now()).toBeGreaterThanOrEqual(soon);
      await page.goto(KEYS_ROUTE, { waitUntil: 'domcontentloaded' });
      // The pinned name and the status are two row elements of the grid with the same row-id, the key's id.
      await expect(page.locator(`.ag-row[row-id="${rotated.id}"]`).getByText('Expired', { exact: true }))
        .toBeVisible({ timeout: UI_READY });
    });
  } finally {
    await gateway.dispose();
  }
});
