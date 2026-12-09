import { mkdirSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';

// With the staging flag unset the two mock apps are absent from the console, and
// an add of either is refused as not found. Run on the stack started with
// WALK_ALLOW_TEST_CONNECTORS empty and the Django bundle holding both apps
// (README.md); the gateway reads a directory without them, so it starts.
const PAGE_PATH = '/dashboard/gateway/integrations';
const APPS = ['staging-mock-key', 'staging-mock-oauth'];
const shotsDir = process.env.WALK_SHOTS_DIR
  ?? fileURLToPath(new URL('../../../docs/ux/staging-mock-walk', import.meta.url));
mkdirSync(shotsDir, { recursive: true });
test.use({ colorScheme: 'light', viewport: { width: 1440, height: 900 } });

async function shot(page: Page, name: string) {
  for (const [label, width, height] of [['1440-light', 1440, 900], ['390', 390, 844]] as const) {
    await page.setViewportSize({ width, height });
    await page.waitForTimeout(500);
    await page.screenshot({ path: `${shotsDir}/${name}-${label}.png`, fullPage: true });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
}

test('flag unset: the mock apps are absent and refused', async ({ page, actor }) => {
  test.setTimeout(240_000);
  const list = (params: Record<string, string | number>) =>
    actor.api.get<{ results: { id: string }[] }>('/agentcc/connectors/catalog/', { limit: 200, ...params });
  const ids = (await list({})).results.map((a) => a.id);
  expect(ids.length, 'the real catalog is listed').toBeGreaterThan(50);
  expect(ids.filter((id) => APPS.includes(id))).toEqual([]);
  expect((await list({ q: 'staging-mock' })).results).toEqual([]);
  expect((await list({ q: 'Mock' })).results.filter((a) => APPS.includes(a.id))).toEqual([]);
  const refusals: Record<string, unknown> = {};
  for (const app of APPS) {
    const refused = await actor.api.post(`/agentcc/connectors/apps/${app}/add/`, { credential: { value: 'x' } }).then(
      () => undefined, (error: any) => error);
    expect(refused, `adding ${app} is refused`).toBeDefined();
    refusals[app] = { status: refused.status, code: refused.body?.code };
    expect(refused.status, JSON.stringify(refused.body)).toBe(404);
  }
  writeFileSync(`${shotsDir}/flag-unset-django.json`, JSON.stringify({ listed: ids.length, mockAppsListed: [], refusals }, null, 2));
  await page.goto(PAGE_PATH, { waitUntil: 'domcontentloaded' });
  await expect(page.getByRole('heading', { level: 1, name: 'Integrations' })).toBeVisible({ timeout: 60_000 });
  await page.getByRole('textbox', { name: 'Search apps' }).fill('Mock');
  await expect(page.getByTestId('integrations-grid').locator('.ag-row[row-id^="staging-mock"]')).toHaveCount(0);
  await shot(page, '19-flag-unset-search-mock');
  await page.goto(`${PAGE_PATH}?app=staging-mock-key`, { waitUntil: 'domcontentloaded' });
  await expect(page.getByRole('dialog', { name: 'Mock key app (staging)' })).toHaveCount(0);
  await shot(page, '20-flag-unset-deep-link');
});
