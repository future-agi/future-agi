import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Browser-side waits: one navigation's first paint, not a stage.
const UI_READY = 60_000;
// Path from futureagi/simulate/views/harness_environment.py (environment detail).
const ENVIRONMENTS = '/simulate/api/harness-environments';

test('SIM-E2E-071: the environment rail groups its views, and the gear opens Settings in a drawer', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-071', area: 'simulate',
    userGoal: 'A developer moves around an environment: opens a group of views from the rail, switches views in its '
      + 'second row, and opens Settings without leaving the view they are on, including from an old Settings link',
    steps: ['seed a built Environment (e2e/lib/harness_environment_seed.py)',
            'read the environment (GET harness-environments/<id>/)', 'open the environment on its Overview',
            'click World in the rail', 'pick Contract in the second row', 'click the Settings gear',
            'close the drawer', 'open the old ?tab=settings link', 'close the drawer, then go Back'],
    backendChecks: ['the environment\'s contract names lookup_order, the tool Tools & data shows'],
    browserChecks: ['World opens its first view, Tools & data, listing lookup_order, with the second row '
                      + 'listing Tools & data, Contract, then Actors (the seed has a world actor)',
                    'Contract in the second row opens Contract and keeps World lit',
                    'the gear opens a dialog named Settings with Contract still selected behind it, and the URL '
                      + 'stays on Contract',
                    'an old ?tab=settings link opens the drawer with the Overview selected behind it',
                    'closing it replaces ?tab=settings with ?tab=overview, and Back lands on Contract, the entry '
                      + 'before the old link, with the drawer closed'],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const seed = seedHarnessEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    refunds: 1, lookups: 1, toolDetail: true });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify(seed) });
  const detailUrl = `/dashboard/simulate/environments/${seed.environmentId}`;

  await test.step('api: the contract names the tool Tools & data shows', async () => {
    const detail = await actor.api.get<{ contract: { tools: { name: string }[] } }>(
      `${ENVIRONMENTS}/${seed.environmentId}/`);
    expect(detail.contract.tools.map((tool) => tool.name)).toContain('lookup_order');
  });

  // includeHidden: an open drawer is modal, so the page behind it is aria-hidden while it shows.
  const rail = (name: string) => page.getByRole('tab', { name, exact: true, includeHidden: true });
  const views = page.getByRole('tablist', { name: 'World views', includeHidden: true });
  const view = (name: string) => views.getByRole('tab', { name, exact: true, includeHidden: true });
  const gear = page.getByRole('button', { name: 'Settings', exact: true });
  const drawer = page.getByRole('dialog', { name: 'Settings' });

  await test.step('browser: a group opens its first view, and the second row switches views', async () => {
    await page.goto(`${detailUrl}?tab=overview`, { waitUntil: 'domcontentloaded' });
    await rail('World').click({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=world\b/, { timeout: UI_READY });
    await expect(views.getByRole('tab')).toHaveText(['Tools & data', 'Contract', 'Actors'], { timeout: UI_READY });
    await expect(view('Tools & data')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(page.getByRole('button', { name: 'Show the contract of lookup_order' })).toBeVisible({ timeout: UI_READY });

    await view('Contract').click({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=contract\b/, { timeout: UI_READY });
    await expect(rail('World')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(view('Contract')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
  });

  await test.step('browser: the gear opens Settings in a drawer over the open view', async () => {
    await expect(gear).toBeVisible({ timeout: UI_READY });
    await gear.click({ timeout: UI_READY });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=contract\b/, { timeout: UI_READY });
    await expect(view('Contract')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=contract\b/, { timeout: UI_READY });
  });

  await test.step('browser: an old ?tab=settings link opens the drawer and clears on close', async () => {
    await page.goto(`${detailUrl}?tab=settings`, { waitUntil: 'domcontentloaded' });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(rail('Overview')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]tab=overview\b/, { timeout: UI_READY });

    // Closing replaced the history entry, so Back leaves rather than reopening Settings.
    await page.goBack();
    await expect(page).toHaveURL(/[?&]tab=contract\b/, { timeout: UI_READY });
    await expect(view('Contract')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(drawer).toBeHidden({ timeout: UI_READY });
  });
});
