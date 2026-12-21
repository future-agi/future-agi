import type { Page } from '@playwright/test';
import { backdateToExistingCustomer } from '../../lib/existing-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { test as signInTest, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import type { UserInfo } from '../../lib/provisioning';
import { seedAgentTypeLists, type SimulateListRow } from '../../lib/simulate-seed';
import { exactPath } from '../../lib/url';

// A dedicated pre-cutoff actor with the sign-in fixture's ordinary browser context.
const test = signInTest.extend({
  actor: [async ({ actor }, use) => {
    await backdateToExistingCustomer(actor.organizationId);
    await use(actor);
  }, { scope: 'worker' }],
});

// One navigation's first paint, not a stage (as environments-only-routing.spec.ts).
const UI_READY = 60_000;
const SIMULATE = '/dashboard/simulate';

// The Simulate menu of an org created before the cutoff, in order
// (frontend/src/layouts/dashboard/config-navigation.jsx, Simulate section).
const SIMULATE_MENU = ['Environments', 'Epochs', 'RL training', 'Scenarios', 'Run Simulation'];

// Menu destinations and titles from Scenarios.jsx and RunTests.jsx; list paths from utils/axios.js.
const LEGACY_PAGES = [
  { item: 'Scenarios', path: `${SIMULATE}/scenarios`, title: 'Scenarios', list: '/simulate/scenarios/', key: 'scenario' },
  { item: 'Run Simulation', path: `${SIMULATE}/test`, title: 'Run Simulation | Future AGI', list: '/simulate/run-tests/', key: 'run' },
] as const;

async function checkAgentTypeFilters(
  page: Page, legacy: (typeof LEGACY_PAGES)[number], seed: ReturnType<typeof seedAgentTypeLists>,
) {
  const { voice, chat } = seed[legacy.key];
  // Both list views order by newest first; the seeder creates Chat after Voice.
  const both = [chat, voice];
  const searchBox = page.getByPlaceholder('Search', { exact: true });
  const select = page.getByRole('combobox', { name: 'Agent type', exact: true });
  // Both pages use DataTable with a name column. Read every row, not only rows matching the seed names.
  const names = page.getByRole('grid').locator('[data-id] [data-field="name"]');

  async function checkUpdate(
    step: string, agentType: 'voice' | 'text' | null, expected: SimulateListRow[],
    act: () => Promise<void>, search?: string,
  ) {
    await test.step(`${legacy.item}: ${step}`, async () => {
      const [response] = await Promise.all([
        page.waitForResponse(
          (r) => r.request().method() === 'GET' && new URL(r.url()).pathname.endsWith(legacy.list),
          { timeout: UI_READY },
        ),
        act(),
      ]);
      const query = new URL(response.url()).searchParams;
      expect(query.getAll('agent_type')).toEqual(agentType ? [agentType] : []);
      if (search !== undefined) expect(query.get('search')).toBe(search);
      expect(response.status()).toBe(200);
      const body: { count: number; results: SimulateListRow[] } = await response.json();
      expect(body.count).toBe(expected.length);
      expect(body.results.map(({ id, name }) => ({ id, name }))).toEqual(expected);
      await expect(names).toHaveText(expected.map(({ name }) => name), { timeout: UI_READY });
    }, { timeout: UI_READY });
  }

  async function choose(label: string) {
    await select.click({ timeout: UI_READY });
    await page.getByRole('option', { name: label, exact: true }).click({ timeout: UI_READY });
  }

  await test.step(`${legacy.item}: both seeded rows are listed`, async () => {
    await expect(names).toHaveText([chat.name, voice.name], { timeout: UI_READY });
  }, { timeout: UI_READY });
  await checkUpdate('choose Voice', 'voice', [voice], () => choose('Voice'));
  await checkUpdate('choose Chat', 'text', [chat], () => choose('Chat'));
  // Both names match this search. Enter it while Chat is active so All has a fresh query key
  // (app.jsx caches reads for five seconds) and its next GET is observable even on a fast stack.
  await checkUpdate('search the named rows within Chat', 'text', [chat],
    () => searchBox.fill(seed.search, { timeout: UI_READY }), seed.search);
  await checkUpdate('choose All agent types', null, both, () => choose('All agent types'), seed.search);
}

// The finished-run guard in sections/test-detail/common.js counts connected calls, not completions.
const MIN_CONNECTED_CALLS = 15;
const BLOCKED_REASON = `You need at least ${MIN_CONNECTED_CALLS} connected calls to debug failures.`;

// The Debug failures drawer's header subtitle (FixMyAgentHeader.jsx).
const DRAWER_SUBTITLE = 'The top issues in this run, and how to fix them.';

async function openFinishedRun(
  page: Page,
  executionId: string,
  connected: number,
  hasAnalysis: boolean,
  open: () => Promise<void>,
) {
  const path = `/simulate/test-executions/${executionId}/`;
  const read = (suffix: string) => page.waitForResponse(
    (r) => r.request().method() === 'GET' && new URL(r.url()).pathname.endsWith(suffix), { timeout: UI_READY },
  );
  const [execution, kpis] = await Promise.all([read(path), read(`${path}kpis/`), open()]);
  expect(execution.ok()).toBe(true);
  expect((await execution.json()).status).toBe('completed');
  expect(kpis.ok()).toBe(true);
  expect(await kpis.json()).toMatchObject({
    debug_failures_connected_calls: connected,
    completed_calls: MIN_CONNECTED_CALLS - 1,
    failing_calls: 1,
    has_debug_failures_analysis: hasAnalysis,
  });
}

test('SIM-E2E-002: an org from before the Simulate cutoff keeps Scenarios and Run Simulation', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-002', area: 'simulate',
    userGoal: 'An existing customer, whose org predates the cutoff, still reaches every Simulate page from the menu, '
      + 'and can debug the failures of a finished Run Simulation run once it has 15 connected calls and a failing call',
    steps: ['sign in and read the Simulate menu', 'open Scenarios and Run Simulation from the menu',
            'on each page choose Voice, then Chat; search the shared name prefix and choose All agent types',
            'open a finished Run Simulation run with 14 connected calls and point at Debug failures',
            'open a finished Run Simulation run with 15 connected calls, 14 completed calls, a failing call and no prior analysis',
            'open a third finished Run Simulation run that has a completed analysis and click Debug failures'],
    backendChecks: ["user-info for the actor's org reports restrict_simulate_to_environments: false",
                    'the scenarios and run-tests list GETs return only the voice row for agent_type=voice, '
                      + 'only the chat row for agent_type=text, and both when agent_type is absent',
                    'the 14-call and 15-call runs without prior analysis report has_debug_failures_analysis: false',
                    'the analysis read for the analysed execution returns the run-specific completed analysis'],
    browserChecks: ['the Simulate menu is exactly Environment, Epochs, RL training, Scenarios, Run Simulation',
                    'each of those two items opens its page by URL and title, never /404',
                    'on both lists Voice shows only the voice name, Chat only the chat name, and All agent types both names',
                    'at 14 connected calls Debug failures is disabled, and its tooltip reads exactly '
                      + '"You need at least 15 connected calls to debug failures."',
                    'at 15 connected calls with no prior analysis Debug failures is enabled',
                    'clicking Debug failures on the analysed run opens the drawer with its subtitle, summary, suggestion heading and recommendation text'],
  }),
}, async ({ page, actor }, testInfo) => {
  // Sign-in, eight menu/detail steps, five list updates per page, opening the voice simulation, and setup.
  test.setTimeout((1 + 8 + 2 * 5 + 1 + 1) * UI_READY);
  await testInfo.attach('existing-customer', { contentType: 'application/json', body: JSON.stringify({ email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });

  await test.step('api: the actor org is not restricted to Environments', async () => {
    const info = await actor.api.get<UserInfo>('/accounts/user-info/');
    expect(info.organization.id).toBe(actor.organizationId);
    expect(info.restrict_simulate_to_environments).toBe(false);
  });

  const lists = seedAgentTypeLists({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
  await testInfo.attach('agent-type-list-rows', { contentType: 'application/json', body: JSON.stringify(lists) });

  await test.step('ui: sign in to the existing organization', async () => {
    await signInThroughPage(page, actor);
  }, { timeout: UI_READY });

  const menu = page.locator('nav a[href^="/dashboard/simulate/"]');
  await test.step('ui: the Simulate menu lists every Simulate page', async () => {
    await menu.filter({ hasText: 'Environments' }).click({ timeout: UI_READY });
    await expect(menu).toHaveText(SIMULATE_MENU, { timeout: UI_READY });
  }, { timeout: UI_READY });

  for (const legacy of LEGACY_PAGES) {
    await test.step(`ui: ${legacy.item} opens ${legacy.path}`, async () => {
      await menu.filter({ hasText: legacy.item }).click();
      await expect(page).toHaveURL(exactPath(legacy.path), { timeout: UI_READY });
      await expect(page).toHaveTitle(legacy.title, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await checkAgentTypeFilters(page, legacy, lists);
  }

  const { belowMinimum, atMinimum, analysed } = lists.executions;
  const runsUrl = exactPath(`${SIMULATE}/test/${lists.run.voice.id}/runs`);
  await test.step('ui: open the voice simulation from the list', async () => {
    await page.getByRole('grid').getByText(lists.run.voice.name, { exact: true }).click({ timeout: UI_READY });
    await expect(page).toHaveURL(runsUrl, { timeout: UI_READY });
  }, { timeout: UI_READY });

  const debugFailures = page.getByRole('button', { name: 'Debug failures', exact: true });
  await test.step('ui: a finished run with 14 connected calls blocks Debug failures', async () => {
    const row = page.getByRole('grid').locator(`[data-id="${belowMinimum}"] [data-field="status"]`);
    await openFinishedRun(page, belowMinimum, MIN_CONNECTED_CALLS - 1, false, () => row.click({ timeout: UI_READY }));
    await expect(debugFailures).toBeDisabled({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: the blocked Debug failures says why', async () => {
    // MUI labels the wrapper when the final KPI read gives the disabled button a reason.
    const anchor = debugFailures.locator('..');
    await expect(anchor).toHaveAttribute('aria-label', BLOCKED_REASON, { timeout: UI_READY });
    await anchor.hover({ timeout: UI_READY });
    await expect(page.getByRole('tooltip')).toHaveText(BLOCKED_REASON, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: a finished run with 15 connected calls and no prior analysis enables Debug failures', async () => {
    await page.getByRole('link', { name: 'Simulated runs', exact: true }).click({ timeout: UI_READY });
    await expect(page).toHaveURL(runsUrl, { timeout: UI_READY });
    const row = page.getByRole('grid').locator(`[data-id="${atMinimum}"] [data-field="status"]`);
    await openFinishedRun(page, atMinimum, MIN_CONNECTED_CALLS, false, () => row.click({ timeout: UI_READY }));
    await expect(debugFailures).toBeEnabled({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: clicking Debug failures on an analysed run opens its drawer with the run-specific analysis', async () => {
    const rerun = page.getByRole('button', { name: 'Open rerun', exact: true });
    await openFinishedRun(page, analysed, MIN_CONNECTED_CALLS, true, () => rerun.click({ timeout: UI_READY }));
    await expect(debugFailures).toBeEnabled({ timeout: UI_READY });
    const analysisRead = page.waitForResponse(
      (r) => new URL(r.url()).pathname.endsWith(`/simulate/test-executions/${analysed}/optimiser-analysis/`),
      { timeout: UI_READY },
    );
    await debugFailures.click();
    const analysis = await analysisRead;
    expect(analysis.ok()).toBe(true);
    expect(await analysis.json()).toMatchObject({
      status: true,
      result: {
        status: 'completed',
        response: {
          insights: lists.analysis.summary,
          agent_level: {
            actionable_recommendations: [
              expect.objectContaining({
                heading: lists.analysis.heading,
                recommendation: lists.analysis.recommendation,
              }),
            ],
          },
        },
      },
    });
    await expect(page.getByText(DRAWER_SUBTITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(lists.analysis.summary, { exact: true })).toBeVisible({ timeout: UI_READY });
    const suggestionHeading = page.getByText(lists.analysis.heading, { exact: true });
    await expect(suggestionHeading).toBeVisible({ timeout: UI_READY });
    await expect(suggestionHeading.locator('../..')).toContainText(
      lists.analysis.recommendation,
      { timeout: UI_READY },
    );
  }, { timeout: UI_READY });
});
