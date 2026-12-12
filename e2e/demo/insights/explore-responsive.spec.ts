import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

interface SupportSeed {
  projectId: string;
  projectName: string;
  configId: string;
  runId: string;
  sessions: number;
  refunds: number;
}

interface DayCounts {
  sessions: number;
  refunds: number;
}

// Run in its own project so the worker-scoped licensed actor has just one
// project named "Support agent". All interactions use the signed-in app.
test('Explore report windows, measures and exports across screen sizes', async ({
  page, actor, probe,
}, testInfo) => {
  page.setDefaultTimeout(45_000);

  const { seed, daily } = await test.step('Check saved sessions independently of the UI', async () => {
    const seed = runSeedScript(
      resolveBackendContainer(),
      fileURLToPath(new URL('./support_seed.py', import.meta.url)),
      `insights-explore-${seedSuffix()}.py`,
      { SEED_ORG_ID: actor.organizationId, SEED_WORKSPACE_ID: actor.workspaceId },
    ) as SupportSeed;
    const daily = await probe.pg<DayCounts>(
      `SELECT count(*)::int AS sessions,
              (count(*) FILTER (WHERE u.category_id = 'refunds'))::int AS refunds
         FROM tracer_insight_unit u JOIN tracer_insight_run r ON u.run_id = r.id
        WHERE r.id = $1 AND r.organization_id = $2 AND r.workspace_id = $3
          AND u.status = 'done' AND u.included
        GROUP BY (u.time AT TIME ZONE 'UTC')::date
        ORDER BY (u.time AT TIME ZONE 'UTC')::date`,
      [seed.runId, actor.organizationId, actor.workspaceId],
    );
    expect(daily).toHaveLength(14);
    expect(daily.reduce((sum, d) => sum + d.sessions, 0)).toBe(seed.sessions);
    expect(daily.reduce((sum, d) => sum + d.refunds, 0)).toBe(seed.refunds);
    await testInfo.attach('saved-counts', {
      body: JSON.stringify({ seed, daily }), contentType: 'application/json',
    });
    return { seed, daily };
  });

  const button = (name: string | RegExp) => page.getByRole('button', { name, exact: true });
  const menuButton = (label: string) => button(new RegExp(`^${label}: `));
  async function choose(label: string, item: string | RegExp) {
    await menuButton(label).click();
    const menu = page.getByRole('menu', { name: label, exact: true });
    await menu.getByRole('menuitem', { name: item, exact: true }).click();
    await expect(menu).toBeHidden();
  }
  async function capture(name: string) {
    await page.mouse.move(2, 2);
    await page.evaluate(() => document.fonts.ready.then(() => undefined));
    const path = testInfo.outputPath(`${name}.png`);
    await page.screenshot({ path, animations: 'disabled', caret: 'hide' });
    await testInfo.attach(name, { path, contentType: 'image/png' });
  }
  const sample = page.getByRole('link', { name: new RegExp(`sample of ${seed.sessions}\\b`) });
  const refundRow = page.getByRole('link', { name: /^Refund status/ }).first();
  const attention = page.getByRole('region', { name: 'Worth your attention' });

  await test.step('Sign in and switch to a lens without a report', async () => {
    await signInThroughPage(page, actor);
    await expect(page).toHaveURL(/\/dashboard\//);
    await page.getByRole('navigation').getByRole('link', { name: /^Insights/ }).click();
    await page.getByRole('list', { name: 'Projects', exact: true })
      .getByRole('link', { name: seed.projectName, exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/insights/${seed.projectId}/topics`));
    await expect(sample).toBeVisible();
    await choose('Group by', /^Where it falls short/);
    await expect(page).toHaveURL(/[?&]lens=short(?:&|$)/);
    await expect(page.getByText('No report yet', { exact: true })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Run report' })).toBeVisible();
    await expect(attention).toHaveCount(0);
    await capture('11-empty-lens');
    await page.getByRole('group', { name: 'Lens' }).getByRole('button', { name: /^What users want/ }).click();
    await expect(button('Group by: What users want')).toBeVisible();
    await expect(button('Compare: Previous report')).toBeVisible();
    await expect(menuButton('Time range')).toBeVisible();
  });

  await test.step('Reconcile three time windows against the stored daily totals and reset', async () => {
    const all = await menuButton('Time range').getAttribute('aria-label');
    expect(all).toMatch(/^Time range: .+ – .+$/);
    for (const n of [7, 3, 1]) {
      const period = daily.slice(-n);
      const matched = period.reduce((sum, d) => sum + d.sessions, 0);
      const refunds = period.reduce((sum, d) => sum + d.refunds, 0);
      await choose('Time range', n === 1 ? 'Last report day' : `Last ${n} report days`);
      await expect(page.getByText(`${matched} matched`, { exact: true })).toBeVisible();
      await expect(refundRow.getByText(String(refunds), { exact: true })).toBeVisible();
      await expect(menuButton('Compare')).toHaveCount(0);
      // The source sample stays visible alongside the narrower population.
      await expect(sample).toBeVisible();
      if (n === 7) await capture('12-seven-days');
    }
    await choose('Time range', all!.replace(/^Time range: /, ''));
    await expect(page.getByText(/^\d+ matched$/)).toHaveCount(0);
    await expect(button('Compare: Previous report')).toBeVisible();
    await expect(refundRow.getByText(String(seed.refunds), { exact: true })).toBeVisible();
  });

  await test.step('Inspect the Observe filter field picker without inventing live trace data', async () => {
    // The fixture stores report units only. It has no corresponding Observe
    // traces from which the Session ID picker could return a matching UUID.
    await button('Filter').click();
    const basic = page.getByRole('tab', { name: 'Basic', exact: true });
    await expect(basic).toBeVisible();
    await button('Property').click();
    const properties = page.getByPlaceholder('Search properties...');
    await properties.fill('Session ID');
    const session = page.locator('[data-filter-property-option="session_id"]');
    await expect(session).toBeVisible();
    await capture('13-observe-filters');
    await session.click();
    await expect(page.locator('[data-filter-value-trigger="session_id"]')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(basic).toBeHidden();
    await expect(button('Filter')).toBeVisible();
    await expect(sample).toBeVisible();
  });

  await test.step('Turn comparison off and check the cost measure, table and CSV contents', async () => {
    await choose('Compare', 'Off');
    await expect(button('Compare: Off')).toBeVisible();
    await expect(attention).not.toContainText(/(?:↓|↑)\s*\d+(?:\.\d+)? pp/);
    await choose('Measure', 'Cost per session');
    await expect(button('Measure: Cost per session')).toBeVisible();
    await expect(refundRow).toContainText(/\$0\.\d+/);
    await choose('View', 'Table');
    await expect(page.getByText('Cost / session', { exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: /What users want · 10 topics/ })).toBeVisible();
    await expect(attention).toHaveCount(0);
    await capture('14-table');
    await button('More topic actions').click();
    const downloadPromise = page.waitForEvent('download');
    await page.getByRole('menuitem', { name: 'Export CSV' }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toMatch(/^topics-.+-want\.csv$/);
    const path = testInfo.outputPath('topic-costs.csv');
    await download.saveAs(path);
    const lines = (await readFile(path, 'utf8')).trim().split(/\r?\n/);
    expect(lines[0]).toContain(`From report ${seed.configId}: sample of ${seed.sessions} sessions`);
    expect(lines[1]).toContain('"Cost per session USD"');
    const rows = lines.slice(2).map((line) => line.split(','));
    expect(rows).toHaveLength(10);
    expect(rows.reduce((sum, row) => sum + Number(row[1]), 0)).toBe(seed.sessions);
    const refund = rows.find((row) => row[0] === '"Refund status"');
    expect(Number(refund?.[1])).toBe(seed.refunds);
    expect(Number(refund?.[3])).toBeGreaterThan(0);
    await testInfo.attach('topic-costs', { path, contentType: 'text/csv' });
  });

  await test.step('Search, recover from no results, then inspect the daily volumes', async () => {
    const search = 'Find a topic by name';
    await button(search).click();
    const input = page.getByRole('textbox', { name: search });
    await input.fill('refund status');
    await expect(page.getByRole('heading', { name: /What users want · 1 topic$/ })).toBeVisible();
    await expect(refundRow).toBeVisible();
    await expect(page.getByRole('link', { name: /^Track an order/ })).toHaveCount(0);
    expect(new URL(page.url()).searchParams.has('q')).toBe(false);
    await capture('15-topic-search');
    await input.fill('no-such-topic-in-support');
    await expect(page.getByText('No matching topics', { exact: true })).toBeVisible();
    await input.press('Escape');
    await expect(button(search)).toBeFocused();
    await expect(page.getByRole('heading', { name: /What users want · 10 topics/ })).toBeVisible();
    await choose('View', 'Over time');
    await expect(page.getByRole('region', { name: 'Topic trends' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Sessions per day', exact: true })).toBeVisible();
    const timeline = page.getByRole('slider', { name: 'Cost per session' });
    await expect(timeline).toHaveAttribute('aria-valuemax', '14');
    await timeline.press('Home');
    await expect(timeline).toHaveAttribute('aria-valuenow', '1');
    await timeline.press('End');
    const cells = refundRow.locator('[aria-label][title]');
    await expect(cells).toHaveCount(daily.length);
    await expect(cells).toHaveText(daily.map((day) => String(day.refunds)));
    await capture('16-over-time');
  });

  await test.step('Verify system dark mode and a narrow interactive layout', async () => {
    await choose('Measure', 'Resolution rate');
    await choose('View', 'Outcome bars');
    await choose('Compare', 'Previous report');
    await expect(attention.getByRole('heading', { name: 'Refund status' })).toBeVisible();
    await expect(page.getByText(/^Exported 10 topics to/)).toBeHidden();
    await page.emulateMedia({ colorScheme: 'dark' });
    await expect(page.locator('body')).toHaveAttribute('data-theme', 'dark');
    await capture('17-dark-topics');
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(menuButton('View')).toBeInViewport();
    await expect(menuButton('Time range')).toBeInViewport();
    await expect.poll(() => page.evaluate(() =>
      document.documentElement.scrollWidth - window.innerWidth,
    )).toBeLessThanOrEqual(1);
    await capture('18-dark-narrow');
    await page.emulateMedia({ colorScheme: 'light' });
    await expect(page.locator('body')).toHaveAttribute('data-theme', 'light');
    await choose('View', 'Map');
    const map = page.getByRole('region', { name: 'Conversation map' });
    await expect(map.getByRole('status')).toContainText(`${seed.sessions} mapped`);
    await map.getByRole('button', { name: '2D' }).click();
    await expect(map.getByRole('button', { name: '2D' })).toHaveAttribute('aria-pressed', 'true');
    await expect.poll(() => page.evaluate(() =>
      document.documentElement.scrollWidth - window.innerWidth,
    )).toBeLessThanOrEqual(1);
    await map.scrollIntoViewIfNeeded();
    await capture('19-narrow-map');
  });
});
