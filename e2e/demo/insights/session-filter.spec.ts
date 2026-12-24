import { openProjectTopics } from './topics-navigation';
import { fileURLToPath } from 'node:url';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';
import { seedSourceSessions } from './support-traces';

test('One Observe session narrows the report, its map and its export', async ({
  page, actor, probe,
}, info) => {
  const seed = runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./support_seed.py', import.meta.url)),
    `insights-filter-${seedSuffix()}.py`,
    { SEED_ORG_ID: actor.organizationId, SEED_WORKSPACE_ID: actor.workspaceId },
  ) as { runId: string; sessions: number; projectId: string; projectName: string };
  await seedSourceSessions(actor, probe, seed);
  const [target] = await probe.pg<{ id: string; name: string }>(
    `SELECT u.unit_id AS id, u.metrics->>'external_session_id' AS name
       FROM tracer_insight_unit u JOIN tracer_insight_run r ON r.id=u.run_id
      WHERE u.run_id=$1 AND r.workspace_id=$2 AND r.organization_id=$3 AND u.category_id='refunds'
      ORDER BY u.time DESC LIMIT 1`, [seed.runId, actor.workspaceId, actor.organizationId]);
  expect(target.id).toBeTruthy();
  await signInThroughPage(page, actor);
  await openProjectTopics(page, seed.projectId, seed.projectName);
  // The shared header displays inactive scope controls until the complete
  // sample is ready. Target only the mounted, enabled filter.
  const filter = page.getByRole('button', { name: 'Filter', exact: true, disabled: false });
  await expect(filter).toBeVisible();
  await filter.click();
  await page.getByRole('button', { name: 'Property', exact: true }).click();
  await page.getByPlaceholder('Search properties...').fill('Session ID');
  await page.locator('[data-filter-property-option="session_id"]').click();
  await page.locator('[data-filter-value-trigger="session_id"]').click();
  await page.getByPlaceholder('Search values...').fill(target.name);
  const slice = page.waitForResponse((r) => r.request().method() === 'POST'
    && new URL(r.url()).pathname === `/tracer/insights/runs/${seed.runId}/slice/`);
  await page.locator(`[data-filter-value-option="${target.id}"][role="checkbox"]`).click();
  await page.keyboard.press('Escape');
  await expect(page.getByPlaceholder('Search values...')).toBeHidden();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden();
  const response = await slice;
  expect(response.status()).toBe(200);
  expect((await response.json()).result.unit_ids).toEqual([target.id]);
  await expect(page.getByText('1 matched', { exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: /What users want · 1 topic$/ })).toBeVisible();
  await expect(page.getByRole('link', { name: /^Refund status/ })).toHaveCount(1);
  await page.getByRole('button', { name: 'More topic actions' }).click();
  const download = page.waitForEvent('download');
  await page.getByRole('menuitem', { name: 'Export CSV' }).click();
  const csv = await (await download).createReadStream();
  let text = '';
  for await (const chunk of csv) text += chunk.toString();
  expect(text.trim().split(/\r?\n/)).toHaveLength(3);
  expect(text).toContain('"Refund status",1,100,');
  await page.getByRole('button', { name: 'View: Outcome bars' }).click();
  await page.getByRole('menuitem', { name: 'Map', exact: true }).click();
  const map = page.getByRole('region', { name: 'Conversation map' });
  await expect(map.getByRole('status')).toContainText('1 mapped');
  await page.screenshot({ path: info.outputPath('filtered-map.png') });
  // The applied filters show as chips under the toolbar; their Clear
  // removes every one.
  await page.getByTestId('topics-filter-chips')
    .getByRole('button', { name: 'Clear', exact: true }).click();
  await expect(map.getByRole('status')).toContainText(`${seed.sessions} mapped`);
});
