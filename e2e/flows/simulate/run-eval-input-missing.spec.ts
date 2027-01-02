import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// The run page's eval table counts a call whose eval had no input apart, as "Input missing", not as an eval that
// could not run. The run holds three chat calls graded by one minted eval: a passed it, b failed it, and c's input
// was empty, so its result is stored as skipped with reason code input_missing (the shape the eval writer stores,
// simulate/utils/processing_outcomes.py record_missing_eval_input, which the seed builds with the same builder).
//
// Not claimed here: the graders' own write of that row. The stack starts no simulation runner to grade a call, so
// the row is seeded; futureagi/simulate/tests/test_missing_input_counted.py covers both graders' write.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// The way to the run, by clicks after sign-in, pinned as flows/simulate/run-ask-ticked-calls.spec.ts pins it:
// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx:170 (the list's search box; the worker's org is
// shared with other specs, so the list is searched by the seeded name); workspace/workspace.constants.js:31-35 (the
// Runs tab, "Runs" and a count badge); workspace/runs/summary/SummaryTable.jsx:222,254,295 (a run's row opens the run;
// its box is "Select <run label>", and the label's text is clicked). The run page's route, only read to confirm where
// the clicks landed: frontend/src/routes/sections/dashboard.jsx (environments/:envId, runs/:testId/:executionId).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// The environment's detail (frontend/src/api/simulate-environments/harnessEnvironments.js:22): overview.name is the
// name the environments list shows (e2e/lib/harness_environment_seed.py sets it).
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
// The run page's tab "Analytics", from
// frontend/src/sections/simulate/environments/workspace/runs/detail/RunDetail.jsx (<Tab value="analytics">).
const ANALYTICS_TAB = 'Analytics';
// frontend/src/utils/axios.js endpoints.runResultsV3.analytics, as useRunAnalytics
// (frontend/src/api/simulate-environments/runAnalytics.js) calls it; the view returns build_run_analytics as is
// (futureagi/simulate/views/run_results_v3.py).
const analyticsRoute = (run: string) => `/simulate/v3/test-executions/${run}/analytics/`;
// detail/RunAnalytics.jsx WIDGETS "evaluations", rendered by analytics/DashboardCharts.jsx Widget as
// <section aria-label={title}>; its table's header cells, in order, from RunAnalytics.jsx renderWidget("evaluations").
const EVALUATIONS = 'Evaluations';
const HEADERS = ['Eval', 'Pass rate', '%', 'Passed / evaluated', 'Could not run', 'Input missing', 'Not applicable'];
// futureagi/simulate/utils/processing_outcomes.py: REASON_INPUT_MISSING, and the skipped row's status.
const INPUT_MISSING = 'input_missing';
const SKIPPED = 'skipped';

// One eval row of the analytics response (futureagi/simulate/services/run_results_v3_queries.py build_run_analytics).
interface EvalRow {
  id: string; name: string; passed: number; failed: number; measured: number; errored: number;
  input_missing: number; missing: number; pass_rate: number | null;
}
interface EnvironmentDetail { overview: { name: string } }
interface StoredRow { status?: string; reason_code?: string; missing_fields?: string[]; reason?: string; output?: unknown }

const getOf = (path: string) => (response: Response) =>
  response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-099: a person reads a finished run\'s eval table and sees a call whose eval input was empty counted as input missing, not as could not run',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-099',
      area: 'simulate',
      userGoal:
        'A person signs in, opens a finished run\'s Analytics tab and reads its eval table: a call whose eval had no input to grade is counted under "Input missing", outside "Passed / evaluated" and "Could not run". Not claimed: the graders\' write of that result (the stack runs no simulation runner; the backend tests cover it).',
      steps: [
        'seed a finished run of three chat calls graded by one minted eval (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls and chatEval): a passed it, b failed it, c\'s input was missing',
        'read each call\'s stored result for the eval from Postgres',
        'sign in through the sign-in page',
        'reach the run by clicks: Environments in the sidebar, a search for the seeded environment, its Runs tab and the run',
        'click the run\'s Analytics tab',
        'read the Evaluations table',
      ],
      backendChecks: [
        'simulate_call_execution.eval_outputs under the seeded eval config: a passed and b failed, each with no reason_code; c skipped with reason_code input_missing, missing_fields ["summary"], no output and a non-empty reason',
        'the page\'s GET …/test-executions/{run}/analytics/ answers 200 with evaluations exactly one row: the seeded config, passed 1, failed 1, measured 2, errored 0, input_missing 1, missing 0, pass_rate 50',
        'the Evaluations table has exactly the headers Eval, Pass rate, %, Passed / evaluated, Could not run, Input missing, Not applicable, and exactly one row reading <eval name> · (bar) · 50% · 1 / 2 · 0 · 1 · 0',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Each browser step carries its own timeout, so this ceiling bounds every wait: sign-in 2 × UI_READY 120 s, the
    // environments list, the search, the run and the Analytics tab at UI_READY 240 s, the analytics wait 2 × UI_READY
    // 120 s, the header 60 s and the row 2 × UI_READY 120 s = 660 s at most, plus 40 s for the seed, the Postgres
    // read and the environment's name, which carry no budget of their own.
    test.setTimeout(700_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const evalName = `e2e-input-missing-${suffix}`;

    // Step 1: three chat calls on three scenarios, refunds first (harness_environment_seed.py _finished_chat_calls).
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 1,
      chatCalls: [
        { reply: 'I have issued your refund.', outcome: 'passed', eval: 'passed' },
        { reply: 'I cannot help with that.', outcome: 'failed', eval: 'failed' },
        { reply: 'Your order is on its way.', outcome: 'passed', eval: 'input_missing' },
      ],
      chatEval: { name: evalName },
    });
    const [aKey, bKey, cKey] = seed.scenarioKeys;
    const callIds = seed.callIds!;
    const [a, b, c] = [aKey, bKey, cKey].map(key => callIds[key]);
    const runId = seed.testExecutionId!;
    const configId = seed.evalConfigId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, evalName, organizationId: actor.organizationId, environmentId: seed.environmentId,
      runTestId: seed.runTestId, runId, evalConfigId: configId,
      calls: { a: [aKey, a], b: [bKey, b], c: [cKey, c] },
    }) });

    // Check 1 (step 2): what the table counts, as stored. The reason is the evaluator's own message, read here
    // rather than written out.
    const stored = await probe.pg<{ id: string; row: StoredRow | null }>(
      `SELECT id::text, eval_outputs -> $2::text AS row
         FROM simulate_call_execution WHERE test_execution_id = $1`, [runId, configId]);
    await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify(stored) });
    const rowOf = (id: string) => stored.find(one => one.id === id)?.row;
    expect(stored.map(one => one.id).sort()).toEqual([a, b, c].sort());
    expect(rowOf(a)).toMatchObject({ output: 'Passed' });
    expect(rowOf(b)).toMatchObject({ output: 'Failed' });
    expect([rowOf(a)?.reason_code, rowOf(b)?.reason_code]).toEqual([undefined, undefined]);
    expect(rowOf(c)).toMatchObject({
      status: SKIPPED, reason_code: INPUT_MISSING, missing_fields: ['summary'], output: null,
    });
    expect(rowOf(c)?.reason).toEqual(expect.stringMatching(/\S/));

    // The name the environments list shows, read before the browser opens.
    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);

    // Step 3.
    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      // Wait out the redirect after sign-in before the first sidebar click.
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    // Step 4: by clicks, as a person reaches a run.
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

    // Step 5: the page asks for the analytics once its tab opens, so the listener is set just before the click.
    const analyticsSeen = page.waitForResponse(getOf(analyticsRoute(runId)), { timeout: 2 * UI_READY });
    await test.step('click the Analytics tab', async () => {
      await page.getByRole('tab', { name: ANALYTICS_TAB, exact: true }).click({ timeout: UI_READY });
    }, { timeout: UI_READY });
    const analytics = await analyticsSeen;
    // Attached as text before anything is parsed, so a failed answer still shows its status and body in the report.
    const raw = await analytics.text();
    await testInfo.attach('analytics', { contentType: 'application/json', body: JSON.stringify({
      status: analytics.status(), body: raw,
    }) });

    // Check 2: the analytics answer the page reads.
    expect(analytics.status()).toBe(200);
    const body = JSON.parse(raw) as { evaluations: EvalRow[] };
    expect(body.evaluations).toEqual([expect.objectContaining({
      id: configId, name: evalName, passed: 1, failed: 1, measured: 2, errored: 0, input_missing: 1, missing: 0,
      pass_rate: 50,
    })]);

    // Check 3 (step 6): the table, header and its one row, cell by cell. The Pass rate cell holds a bar, no text.
    const table = page.getByRole('region', { name: EVALUATIONS, exact: true }).getByRole('table');
    await test.step('read the Evaluations table header', async () => {
      await expect(table.locator('thead th')).toHaveText(HEADERS, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('read the Evaluations table row', async () => {
      const rows = table.locator('tbody tr');
      await expect(rows).toHaveCount(1, { timeout: UI_READY });
      await expect(rows.first().locator('td')).toHaveText(
        [evalName, '', '50%', '1 / 2', '0', '1', '0'], { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });
  },
);
