import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { seedCompletedInsightsReport } from '../../lib/insights-report-seed';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { topicsLive } from '../../lib/topics-live';
import { HUB, openLicensedTopics, hubTab, insightsTabs, topicsPath, topicPath } from './hub-seed';

const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });
const ORDER_TOPIC = 'Order lookups stall';
const REPORT = 'Where does the agent fall short?';
const REPORT_TOPICS = 'Where AI falls short · 2 topics';

// A saved report whose aggregates outlive the individual sessions. This is
// intentionally different from the full-session map in the support demo.
const result = {
  totals: { count: 5, sessions: 5, outcomes: { unresolved: 4, escalated: 1 } },
  excluded: 0, failed: 0, skipped: 0,
  categories: [
    { id: 'e2e-orders', name: ORDER_TOPIC, description: '', level: 1, parent_id: null,
      status: 'active', stats: { count: 3, share: 0.6, sessions: 3, outcomes: { unresolved: 3 } }, notable: [] },
    { id: 'e2e-shipping', name: 'Shipping questions go unanswered', description: '', level: 1,
      parent_id: null, status: 'active', stats: { count: 2, share: 0.4, sessions: 2,
        outcomes: { unresolved: 1, escalated: 1 } }, notable: [] },
  ],
  summary: { title: REPORT, findings: [], highlights: [], examples: [] },
  engine: { kind: 'omega', contract: 'insights-agent/v2' },
};

test.use({ viewport: { width: 1600, height: 1100 } });

test('INSIGHTSHUB-E2E-024: follow a topic to its saved report across all three Insights tabs', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-024', area: 'insights-hub',
    userGoal: 'Read the saved topic totals, check whether sessions are still available, and open the original report.',
    steps: [
      'Create a project with a completed five-session report and no retained session rows.',
      'Sign in, open Insights in the sidebar and select the project, which opens on its report\'s topics, or on Topics setup where live Topics is on.',
      'Open the report grouping\'s link to its failures overview.',
      'Inspect Map, switch back to Outcome bars and open Order lookups stall.',
      'Follow the sample link to the Insights tab, switch to Ask, then return to Topics and open the original project Insights link.',
    ],
    backendChecks: [
      'Postgres holds the completed run for this organization and project with five analyzed sessions.',
      'The browser reads that run and both categories through the Insights API.',
    ],
    browserChecks: [
      'With live Topics off on the server, the project opens on its report\'s topics and offers no setup; with it on, a project not set up opens on the setup page. The failures overview lists two topics. Map reports that no sessions are available.',
      'The detail page opens the right project, lens and topic.',
      'The sample link opens its exact report and run. All three tabs retain the project, and the original Observe Insights link opens the same report and run in the hub\'s Insights tab.',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in and project selection each allow two browser actions. The
  // remaining budget covers the seed and four view transitions.
  test.setTimeout(9 * UI_READY);
  page.setDefaultTimeout(UI_READY);
  const seed = await test.step('Seed a completed report in this workspace', async () => {
    const saved = seedCompletedInsightsReport({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      projectName: `e2e-topics-overview-${testInfo.workerIndex}-${Date.now().toString(36)}`,
      question: REPORT, result,
    });
    const rows = await probe.pg<{ id: string; status: string; n: number }>(
      `SELECT id::text AS id, status, analysed_count::int AS n
       FROM tracer_insight_run
       WHERE config_id = $1 AND project_id = $2 AND organization_id = $3 AND deleted = false`,
      [saved.configId, saved.projectId, actor.organizationId]);
    expect(rows).toEqual([{ id: saved.runId, status: 'completed', n: 5 }]);
    return saved;
  });
  const live = await topicsLive(actor, seed.projectId);

  await test.step('Sign in through the page', async () => {
    await signInThroughPage(page, actor);
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('Open the failures overview and check the source run', async () => {
    // LiveBoundary.jsx: with live Topics off on the server, as in the ordinary
    // E2E jobs, a project opens on its report's topics and nothing offers a
    // setup. With it on, a project not set up opens on the setup page, report
    // or not, and only a link naming the report's grouping opens its topics.
    await openLicensedTopics(page, seed.projectId, seed.projectName);
    const setup = page.getByRole('button', { name: /^Set up (live )?Topics$/ });
    const topics = page.getByRole('heading', { name: REPORT_TOPICS, exact: true });
    if (live) {
      await ui(setup.first()).toBeVisible();
      await expect(topics).toHaveCount(0);
    } else {
      await ui(topics).toBeVisible();
      await expect(setup).toHaveCount(0);
    }
    const [read] = await Promise.all([
      page.waitForResponse(r => {
        const url = new URL(r.url());
        return url.origin === new URL(E2E.apiUrl).origin && r.request().method() === 'GET'
          && url.pathname === `/tracer/insights/runs/${seed.runId}/`;
      }, { timeout: 2 * UI_READY }),
      // journey: the report's grouping link (the topic page's breadcrumb and saved links); with live Topics on, setup offers no click to it
      page.goto(`${topicsPath(seed.projectId)}?lens=short`, { waitUntil: 'domcontentloaded' }),
    ]);
    expect(read.status()).toBe(200);
    expect((await read.json()).result).toMatchObject({
      id: seed.runId, status: 'completed',
      result: { categories: result.categories.map(({ id, name }) => ({ id, name })) },
    });
    await ui(page.getByRole('heading', { name: REPORT_TOPICS, exact: true })).toBeVisible();
  }, { timeout: 2 * UI_READY });

  await test.step('Inspect Map without inferring points from the aggregate totals', async () => {
    await page.getByRole('button', { name: 'View: Outcome bars', exact: true }).click();
    // exploreModel.js VIEWS: the Map entry is named "Map" and described by its
    // one-line detail (TopicsScope.jsx Choice).
    const map = page.getByRole('menuitem', { name: 'Map', exact: true });
    await ui(map).toHaveAccessibleDescription(/^Every session as a dot/);
    await map.click();
    await ui(page).toHaveURL(url => url.pathname === topicsPath(seed.projectId) && url.searchParams.get('view') === 'map');
    await ui(hubTab(page, 'Topics')).toHaveAttribute('aria-pressed', 'true');
    await ui(page.getByText('No sessions to map', { exact: true })).toBeVisible();
    await expect(page.getByRole('group', { name: 'Session clusters' })).toHaveCount(0);
  }, { timeout: UI_READY });

  await test.step('Return to Outcome bars and open the named topic', async () => {
    await page.getByRole('button', { name: 'View: Map', exact: true }).click();
    await page.getByRole('menuitem', { name: 'Outcome bars', exact: true }).click();
    const path = topicPath(seed.projectId, 'short', 'e2e-orders');
    const row = page.getByRole('link', { name: /^Order lookups stall/ }).first();
    // topicHandoffs.js reportTopicPath: where live Topics is on, a topic opened
    // from a report's topics names its source, so the topic page reads the same
    // report rather than the live topics. With it off, the page only has reports.
    const source = live ? 'report' : null;
    await ui(row).toHaveAttribute('href', live ? `${path}?source=report` : path);
    await row.click();
    await ui(page).toHaveURL(url => url.pathname === path && url.searchParams.get('source') === source);
    await ui(page.getByRole('heading', { name: ORDER_TOPIC, level: 2, exact: true })).toBeVisible();
  }, { timeout: 2 * UI_READY });

  await test.step('Open the exact report in the Insights tab', async () => {
    await page.getByRole('link', { name: /^From report · sample of 5 ·/ }).click();
    await ui(page).toHaveURL(url => url.pathname === `${HUB}/${seed.projectId}/reports`
      && url.searchParams.get('report') === seed.configId && url.searchParams.get('run') === seed.runId);
    await ui(page.getByRole('link', { name: `Open report ${REPORT}`, exact: true }))
      .toHaveAttribute('aria-current', 'page');
    await ui(hubTab(page, 'Insights')).toHaveAttribute('aria-pressed', 'true');
  }, { timeout: UI_READY });

  await test.step('Move between all three tabs within this project', async () => {
    const picker = page.getByRole('combobox', { name: 'Project', exact: true });
    const buttons = insightsTabs(page).getByRole('button', { name: /^(Topics|Ask|Insights)$/ });
    await ui(buttons).toHaveCount(3);
    for (const [index, label] of ['Topics', 'Ask', 'Insights'].entries()) {
      await ui(buttons.nth(index)).toHaveAccessibleName(label);
    }
    await hubTab(page, 'Ask').click();
    await ui(page).toHaveURL(url => url.pathname === `${HUB}/${seed.projectId}/ask`);
    await ui(hubTab(page, 'Ask')).toHaveAttribute('aria-pressed', 'true');
    await ui(page.getByRole('button', { name: 'Ask about recent traces' })).toBeVisible();
    await ui(picker).toHaveValue(seed.projectName);
    await hubTab(page, 'Topics').click();
    await ui(page).toHaveURL(url => url.pathname === topicsPath(seed.projectId));
    await ui(picker).toHaveValue(seed.projectName);
    await ui(page.getByRole('heading', { name: REPORT_TOPICS, exact: true })).toBeVisible();
  }, { timeout: 2 * UI_READY });

  await test.step('The original project Insights URL opens the same run in the hub\'s Insights tab', async () => {
    // A bookmark from before the hub: the hub is now Insights' only home
    // (ObserveToHub.jsx), so it opens that tab with the report and run it named.
    const query = new URLSearchParams({ tab: 'insights', report: seed.configId, run: seed.runId });
    // journey: a bookmark from before the hub is opened as the user would paste it
    await page.goto(`/dashboard/observe/${seed.projectId}/insights?${query}`, { waitUntil: 'domcontentloaded' });
    await ui(page).toHaveURL(url => url.pathname === `${HUB}/${seed.projectId}/reports`
      && url.searchParams.get('report') === seed.configId && url.searchParams.get('run') === seed.runId
      && !url.searchParams.has('tab'));
    await ui(page.getByRole('link', { name: `Open report ${REPORT}`, exact: true })).toHaveAttribute('aria-current', 'page');
    await ui(hubTab(page, 'Insights')).toHaveAttribute('aria-pressed', 'true');
    await ui(page.getByRole('combobox', { name: 'Project', exact: true })).toHaveValue(seed.projectName);
  }, { timeout: UI_READY });
});
