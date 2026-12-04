import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Browser-side waits: one navigation's first paint, not a stage.
const UI_READY = 60_000;
// Path from futureagi/simulate/views/harness_environment.py (environment detail).
const ENVIRONMENTS = '/simulate/api/harness-environments';

test('SIM-E2E-059: the environment rail groups its views, and the gear opens Settings in a drawer', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-059', area: 'simulate',
    userGoal: 'A developer moves around an environment: opens a group of views from the rail, switches views in its '
      + 'second row, and opens Settings without leaving the view they are on, including from an old Settings link',
    steps: ['seed a built Environment (e2e/lib/harness_environment_seed.py)',
            'read the environment (GET harness-environments/<id>/)', 'open the environment on its Overview',
            'click World in the rail', 'pick Contract in the second row', 'click the Settings gear',
            'close the drawer', 'open the old ?tab=settings link', 'close the drawer, then go Back'],
    backendChecks: ['the seeded environment reads back by id'],
    browserChecks: ['World opens its first view, Tools & data, with the second row listing Tools & data and Contract',
                    'Contract in the second row opens Contract and keeps World lit',
                    'the gear opens a dialog named Settings over Contract, and the URL stays on Contract',
                    'an old ?tab=settings link opens the drawer over the Overview',
                    'closing it replaces ?tab=settings with ?tab=overview, so Back does not reopen it'],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const seed = seedHarnessEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    refunds: 1, lookups: 1 });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify(seed) });
  const detailUrl = `/dashboard/simulate/environments/${seed.environmentId}`;

  await test.step('api: the seeded environment reads back', async () => {
    const detail = await actor.api.get<{ id: string }>(`${ENVIRONMENTS}/${seed.environmentId}/`);
    expect(detail.id).toBe(seed.environmentId);
  });

  const rail = (name: string) => page.getByRole('tab', { name, exact: true });
  const views = page.getByRole('tablist', { name: 'World views' });
  const gear = page.getByRole('button', { name: 'Settings', exact: true });
  const drawer = page.getByRole('dialog', { name: 'Settings' });

  await test.step('browser: a group opens its first view, and the second row switches views', async () => {
    await page.goto(`${detailUrl}?tab=overview`);
    await rail('World').click({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=world\b/);
    await expect(views.getByRole('tab', { name: 'Tools & data' })).toHaveAttribute('aria-selected', 'true');

    await views.getByRole('tab', { name: 'Contract' }).click();
    await expect(page).toHaveURL(/[?&]tab=contract\b/);
    await expect(rail('World')).toHaveAttribute('aria-selected', 'true');
  });

  await test.step('browser: the gear opens Settings in a drawer over the open view', async () => {
    await gear.click();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=contract\b/);
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden();
    await expect(page).toHaveURL(/[?&]tab=contract\b/);
  });

  await test.step('browser: an old ?tab=settings link opens the drawer and clears on close', async () => {
    await page.goto(`${detailUrl}?tab=settings`);
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden();
    await expect(page).toHaveURL(/[?&]tab=overview\b/);

    // Closing replaced the history entry, so Back leaves rather than reopening Settings.
    await page.goBack();
    await expect(page).not.toHaveURL(/[?&]tab=settings\b/);
    await expect(drawer).toBeHidden();
  });
});
