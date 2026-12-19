import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// The run page's Insights tab, reached as a customer reaches it: sign in on the sign-in page, then Environments in the
// sidebar, the seeded environment, its Runs tab and the run. On the finished run, open Insights, start a new report
// from the "Where is the agent failing?" template after reading how many trials it reads, and find the report kept
// under the run. The licensed customer's org may use Insights (lib/licensed-page-sign-in.ts,
// e2e/stack/backend/settings_e2e.py); any other org sees the upgrade gate, as on Observe.
//
// A report's prepare stage needs a managed model token the stack doesn't have, so a report cannot finish here (as
// SIM-E2E-063 and OBS-E2E-063 say): this flow proves the report is started and kept under the run, not what it says,
// and asserts no report status on the page (the reading line can be gone before it is read). The findings,
// categories, citations and the ask are covered by the unit tests. That a report is kept apart from other runs and
// from Observe is SIM-E2E-063's, at the API.
//
// Deliberate failures, one run per check, each perturbing the input side only (never a value the assertion also
// reads); each must fail on that check and no earlier one:
// 1. seed one chat call more: the estimate counts 3, not 2.
// 2. click "What are callers asking for?" instead of the failures template: the launch sends lens usage.
// 3. read the stored rows under another seeded run's id (a one-sided change in the probe's query): no rows.
// 4. start a report on the run through the API before the page's Run report: the rail holds 2.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// Routes, pinned from futureagi/simulate/urls.py (the insights routes, tracer/views/run_insights.py, served under
// /simulate/), as frontend/src/utils/axios.js (endpoints.runResultsV3.insightConfigs / insightEstimate /
// insightRuns) calls them.
const insights = (run: string) => `/simulate/v3/test-executions/${run}/insights/`;
const configsRoute = (run: string) => `${insights(run)}configs/`;
const estimateRoute = (run: string) => `${insights(run)}estimate/`;
const runsRoute = (run: string) => `${insights(run)}runs/`;

// The environment's detail, pinned from frontend/src/api/simulate-environments/harnessEnvironments.js; its
// overview.name is the name the environments list shows (e2e/lib/harness_environment_seed.py sets it).
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
// The way in, as SIM-E2E-096 pins it. frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's
// "Environments" link; environments/components/EnvironmentFilters.jsx: the list's search box (the worker's org is
// shared with other specs, so the list is searched by the seeded name rather than paged).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// workspace/workspace.constants.js: the Runs tab ("Runs" and a count badge); workspace/runs/summary/SummaryTable.jsx:
// a run's row opens the run, its box is "Select <run label>", and the label's text is clicked.
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// The run page's tab "Insights", pinned from
// frontend/src/sections/simulate/environments/workspace/runs/detail/RunDetail.jsx.
const INSIGHTS_TAB = 'Insights';
// The rest are pinned from frontend/src/sections/simulate/environments/workspace/runs/detail/insights/, written
// insights/ below.
// src/sections/projects/Insights/InsightsEmpty.jsx: the empty state's action; insights/RunReportRail.jsx: the rail
// (a nav named "Run reports") with its own New report button, each saved report a button (its name and a line
// under it), and under "Start from a template" one button per template whose text is the template's title alone
// (insights/runInsightsModel.js RUN_TEMPLATES). A saved report is a rail button that is neither of those.
const NEW_REPORT = 'New report';
const RAIL = 'Run reports';
const TEMPLATE_TITLES = [
  'Where is the agent failing?', 'What are callers asking for?', 'How do conversations end?', 'Ask your own question',
];
const NOT_A_REPORT = new RegExp(
  `^(${[NEW_REPORT, ...TEMPLATE_TITLES].map(text => text.replace(/[?]/g, '\\?')).join('|')})$`,
);
// insights/RunInsightsTab.jsx: the empty state's description on a run.
const EMPTY_DESCRIPTION =
  "A report reads this run's trials, groups them into categories and cites the trials behind every number.";
// insights/NewRunReport.jsx: the heading, the template radios (insights/runInsightsModel.js RUN_TEMPLATES titles),
// the count line ("Every finished trial of <run label>: <n>.") and the action.
const FAILURES = 'Where is the agent failing?';
const COUNT_LINE_2 = /^Every finished trial of .+: 2\.$/;
const RUN_REPORT = 'Run report';
// insights/runInsightsModel.js reportDraft and runInsightsApi.js runConfigBody: what a new report from the failures
// template sends (the template's title as its name and its question, lens failures, no unit, sample or calls: the
// server reads every finished call).
const FAILURES_CONFIG = {
  name: FAILURES, lens: 'failures', question: FAILURES, agent_description: '', instructions: '', attributes: [],
};
// tracer/services/run_insights.py MAX_CALLS: the most calls a report reads, served in the estimate.
const MAX_CALLS = 500;

// Wire bodies, wrapped in {status, result} by success_response (tracer/views/run_insights.py).
interface Envelope<T> { status: boolean; result: T }
interface EnvironmentDetail { overview: { name: string } }
interface Estimate { calls: number; max_calls: number; credit_limited: boolean }
interface Started { run_id: string; config_id: string }
interface ConfigItem { id: string; name: string; unit: string; lens: string; latest_run: { id: string } | null }

/** A POST whose path ends with `path`. */
const postTo = (path: string) => (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-074: a person starts an Insights report on a finished run from its Insights tab and finds it kept under the run',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-074',
      area: 'simulate',
      userGoal:
        'A person on a licensed organisation opens a finished run\'s Insights tab, starts a new report from the "Where is the agent failing?" template after seeing how many trials it reads, and finds the report kept under that run. The report\'s contents are not claimed: a report cannot finish on the E2E stack.',
      steps: [
        'seed a finished run of two chat calls (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls) for the licensed customer',
        'read the environment\'s name through the API',
        'sign in on the sign-in page with the actor\'s email and password',
        'open Environments in the sidebar, search the list for the environment\'s name and open it',
        'open its Runs tab and the one run there',
        'click the run\'s Insights tab: the empty state with New report',
        'click New report: the failures template is chosen, and the estimate goes out',
        'read the count line ("Every finished trial of <run>: 2.") and click Run report',
        'read the stored setup and report, and the run\'s list of reports',
      ],
      backendChecks: [
        'the page\'s estimate POST …/insights/estimate/ is sent with an empty body and answers 200 with calls 2 and max_calls 500; the page reads "Every finished trial of <run>: 2." and Run report is enabled',
        'the page\'s launch POST …/insights/runs/ sends exactly {config: {name, lens failures, question, agent_description, instructions, attributes}} (the failures template, no calls or sample fields) and answers 200 with a run_id and a config_id',
        'Postgres: one tracer_insight_config row for the run (test_execution_id), unit calls, lens failures, the launch\'s config_id, the actor\'s organisation; one tracer_insight_run row for the run, of that config, unit calls, the launch\'s run_id',
        'the run\'s list GET …/insights/configs/ holds that setup alone with the report as its latest run, and the page\'s rail holds exactly one report, titled with the template\'s name',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // seedHarnessEnvironment 60 s + the environment's name 5 s + sign in 120 s + three navigation steps at UI_READY
    // (environments list, the environment, the run: 180 s) + six UI waits at UI_READY (tab, empty state, estimate,
    // Run report enabled, launch, rail: 360 s) + API and Postgres reads 15 s = 740 s, plus 30 s headroom.
    test.setTimeout(770_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;

    // Step 1: two chat calls on two scenarios (harness_environment_seed.py _finished_chat_calls), both finished.
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 1,
      chatCalls: [
        { reply: 'I have issued your refund.', outcome: 'failed' },
        { reply: 'Your order is on its way.', outcome: 'passed' },
      ],
    });
    const runId = seed.testExecutionId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId: seed.runTestId,
      runId, callIds: seed.callIds,
    }) });

    // The run's stored setups and reports, keyed on the run (tracer_insight_config / tracer_insight_run
    // test_execution_id, as SIM-E2E-063 reads them).
    const storedOf = async (run: string) => ({
      configs: await probe.pg<{ id: string; unit: string; lens: string; name: string; organization_id: string }>(
        `SELECT id::text, unit, lens, name, organization_id::text FROM tracer_insight_config
          WHERE test_execution_id = $1 AND deleted = false`, [run]),
      reports: await probe.pg<{ id: string; unit: string; config_id: string }>(
        `SELECT id::text, unit, config_id::text FROM tracer_insight_run
          WHERE test_execution_id = $1 AND deleted = false`, [run]),
    });
    expect(await storedOf(runId)).toEqual({ configs: [], reports: [] });

    // Step 2. The seed returns no name; the list is searched by the name the environment's detail gives.
    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);

    // Steps 3-5: the sign-in page once, then only clicks and typing, as SIM-E2E-096 reaches the run.
    await test.step('sign in', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      // Wait out the redirect after sign-in before the first sidebar click.
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });
    await test.step('open the environments list', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('search for the environment and open it', async () => {
      await page.getByPlaceholder(ENV_SEARCH).fill(envName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: envName }).getByText(envName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open its run', async () => {
      await page.getByRole('tab', { name: RUNS_TAB }).click({ timeout: UI_READY });
      const runBox = page.getByRole('checkbox', { name: RUN_ROW_BOX });
      await expect(runBox).toHaveCount(1, { timeout: UI_READY });
      const runLabel = (await runBox.getAttribute('aria-label', { timeout: UI_READY }))!.slice(RUN_BOX_PREFIX.length);
      await page.getByRole('row').filter({ has: runBox }).getByText(runLabel).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/runs/${seed.runTestId}/${runId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    // Step 6.
    const rail = page.getByRole('navigation', { name: RAIL });
    const reportsInRail = rail.getByRole('button').filter({ hasNotText: NOT_A_REPORT });
    await test.step('open the run\'s Insights tab', async () => {
      await page.getByRole('tab', { name: INSIGHTS_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(rail).toBeVisible({ timeout: UI_READY });
      await expect(reportsInRail).toHaveCount(0, { timeout: UI_READY });
    });

    // Step 7: the builder asks for the estimate when it opens, so the wait is set before New report is clicked.
    // The empty state and the rail each hold a New report that opens the same builder on the failures template
    // (insights/RunInsightsTab.jsx build("failures"), RunReportRail.jsx onNew("failures")); the rail's is clicked.
    await expect(page.getByText(EMPTY_DESCRIPTION, { exact: true })).toBeVisible({ timeout: UI_READY });
    const estimateSeen = page.waitForResponse(postTo(estimateRoute(runId)), { timeout: UI_READY });
    await rail.getByRole('button', { name: NEW_REPORT, exact: true }).click({ timeout: UI_READY });
    await expect(page.getByRole('heading', { name: NEW_REPORT, exact: true })).toBeVisible({ timeout: UI_READY });
    const failures = page.getByRole('radio', { name: FAILURES });
    await failures.click({ timeout: UI_READY });
    await expect(failures).toHaveAttribute('aria-checked', 'true', { timeout: UI_READY });
    const estimated = await estimateSeen;
    const estimate = (await estimated.json()) as Envelope<Estimate>;
    await testInfo.attach('estimate', { contentType: 'application/json', body: JSON.stringify({
      request: estimated.request().postDataJSON(), status: estimated.status(), response: estimate,
    }) });

    // Check 1 (step 8): the estimate counts the run's finished calls, and the page shows that count.
    const run = page.getByRole('button', { name: RUN_REPORT, exact: true });
    await test.step('read the estimate', async () => {
      expect(estimated.request().postDataJSON()).toEqual({});
      expect(estimated.status()).toBe(200);
      expect(estimate.result).toMatchObject({ calls: 2, max_calls: MAX_CALLS });
      await expect(page.getByText(COUNT_LINE_2)).toBeVisible({ timeout: UI_READY });
      await expect(run).toBeEnabled({ timeout: UI_READY });
    });

    // Step 8: Run report.
    const launchSeen = page.waitForResponse(postTo(runsRoute(runId)), { timeout: UI_READY });
    await run.click({ timeout: UI_READY });
    const launched = await launchSeen;
    const started = (await launched.json()) as Envelope<Started>;
    await testInfo.attach('launch', { contentType: 'application/json', body: JSON.stringify({
      request: launched.request().postDataJSON(), status: launched.status(), response: started,
    }) });

    // Check 2: the launch sends the failures template's setup and nothing that would choose calls.
    expect(launched.request().postDataJSON()).toEqual({ config: FAILURES_CONFIG });
    expect(launched.status()).toBe(200);
    const { run_id: reportId, config_id: configId } = started.result;
    expect(reportId).toMatch(/^[0-9a-f-]{36}$/);
    expect(configId).toMatch(/^[0-9a-f-]{36}$/);

    // Check 3 (step 9): storage, keyed on the run.
    const stored = await storedOf(runId);
    await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify(stored) });
    expect(stored).toEqual({
      configs: [{ id: configId, unit: 'calls', lens: 'failures', name: FAILURES, organization_id: actor.organizationId }],
      reports: [{ id: reportId, unit: 'calls', config_id: configId }],
    });

    // Check 4: the run's list holds the setup with the report as its latest run, and the rail shows it by name.
    const listed = await actor.api.get<Envelope<{ configs: ConfigItem[] }>>(configsRoute(runId));
    await testInfo.attach('listed', { contentType: 'application/json', body: JSON.stringify(listed) });
    expect(listed.result.configs.map(one => [one.id, one.latest_run?.id])).toEqual([[configId, reportId]]);
    await expect(reportsInRail).toHaveCount(1, { timeout: UI_READY });
    await expect(reportsInRail.getByText(FAILURES, { exact: true })).toHaveCount(1, { timeout: UI_READY });
  },
);
