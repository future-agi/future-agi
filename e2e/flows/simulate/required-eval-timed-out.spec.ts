import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { seedTimedOutRequiredEval } from './required-eval-timed-out.seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box);
// workspace/workspaceTabs.constants.ts (the Runs tab, its label and a count badge);
// workspace/runs/summary/SummaryTable.jsx (a run's row opens the run; its box is "Select <run label>").
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// frontend/src/api/simulate-environments/harnessEnvironments.js environmentPath; frontend/src/utils/axios.js
// endpoints.runResultsV3.calls.
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
const callsRoute = (run: string) => `/simulate/v3/test-executions/${run}/calls/`;
// workspace/runs/detail/trace/TraceViewControls.tsx; workspace/runs/detail/trace/StatusFilterChips.jsx.
const EXPAND_ALL = 'Expand all';
const STATUS_FILTER = 'Filter by status';
// workspace/runs/runs.constants.js SCENARIO_RESULT_META: a scenario row's result, and its chip.
const PASSED = 'Passed';
const NOT_SCORED = 'Not scored';
// workspace/runs/detail/trace/traceTable.constants.js REQUIRED_EVAL_COPY.flag and label.
const DID_NOT_PASS = "Required eval didn't pass";
// workspace/runs/detail/ChatCallDrawer.jsx: the header names the call's id and holds the Close button; chatDrawerCells.jsx
// Meta reads "<label> :" and its value. traceTable.constants.js STATUS_CHIPS names the outcome.
const CLOSE = 'Close';
const metaLabel = (label: string) => `${label} :`;
const INCONCLUSIVE = 'Inconclusive';

interface EnvironmentDetail { overview: { name: string } }
interface CallRow {
  id: string; outcome: string; required_evals_failed: string[];
  evaluations: { id: string; status: string; passed: boolean | null; required: boolean }[];
}

test(
  'SIM-E2E-137: a person reads a run where a required evaluation timed out on one call and sees that call as not scored, not as passed',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-137',
      area: 'simulate',
      userGoal:
        'A person opens a finished run whose two calls both met their task, where the required evaluation timed out on the first and passed on the second. The first reads Not scored and names the evaluation that did not pass; the second reads Passed. The Passed and Not scored filters and the call\'s drawer agree. Not claimed: the grader\'s own timeout (the stored result is seeded).',
      steps: [
        'seed a finished run of two passed chat calls graded by one minted evaluation (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls and chatEval), then make the evaluation required and store its result on the first call as timed out (required-eval-timed-out.seed.ts)',
        'sign in through the sign-in page',
        'reach the run by clicks: Environments in the sidebar, a search for the seeded name, its row, its Runs tab and the run',
        'turn on Expand all and read both scenarios\' rows',
        'filter by Passed, then by Not scored',
        'open the timed-out call, read its drawer and close it',
      ],
      backendChecks: [
        'simulate_call_execution.eval_outputs holds status timed_out with no output on the first call and output Passed on the second',
        'GET …/test-executions/{run}/calls/ returns exactly the two calls: the first with outcome inconclusive, required_evals_failed naming the evaluation and its evaluation timed_out with no verdict; the second with outcome passed and no required evaluation failed',
        'the same route filtered by status passed returns only the second call, and by status inconclusive only the first',
      ],
      browserChecks: [
        'the first scenario\'s row reads Not scored and "Required eval didn\'t pass: <name>"; the second reads Passed without that line',
        'the Passed chip leaves only the second row, the Not scored chip only the first',
        'the first call\'s drawer reads status Inconclusive and names the required evaluation that did not pass',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(12 * UI_READY);
    const evalName = `e2e-timed-out-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 0,
      chatCalls: [
        { reply: 'I have issued your refund.', outcome: 'passed', eval: 'passed' },
        { reply: 'Your refund is on its way.', outcome: 'passed', eval: 'passed' },
      ],
      chatEval: { name: evalName },
    });
    const [timedOutKey, passedKey] = seed.scenarioKeys;
    const timedOut = seed.callIds![timedOutKey];
    const passed = seed.callIds![passedKey];
    const executionId = seed.testExecutionId!;
    const configId = seed.evalConfigId!;
    seedTimedOutRequiredEval({ organizationId: actor.organizationId, evalConfigId: configId, callId: timedOut });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      evalName, organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId: seed.runTestId,
      executionId, evalConfigId: configId,
      calls: { timedOut: [timedOutKey, timedOut], passed: [passedKey, passed] },
    }) });

    const stored = await probe.pg<{ id: string; status: string; output: string | null }>(
      `SELECT id::text, eval_outputs -> $2::text ->> 'status' AS status, eval_outputs -> $2::text ->> 'output' AS output
         FROM simulate_call_execution WHERE test_execution_id = $1`, [executionId, configId]);
    expect(stored).toHaveLength(2);
    expect(Object.fromEntries(stored.map(({ id, ...row }) => [id, row]))).toEqual({
      [timedOut]: { status: 'timed_out', output: null },
      [passed]: { status: 'completed', output: 'Passed' },
    });

    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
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
      await expect(page).toHaveURL(new RegExp(`/runs/${seed.runTestId}/${executionId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('show the run\'s calls', async () => {
      const expandAll = page.getByLabel(EXPAND_ALL, { exact: true });
      await expect(expandAll).toBeEnabled({ timeout: UI_READY });
      await expect(async () => {
        if (!(await expandAll.isChecked())) await expandAll.click();
        await expect(expandAll).toBeChecked();
      }).toPass({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const reading = (key: string, result: string) => page.getByRole('cell')
      .filter({ has: page.getByText(key, { exact: true }) })
      .filter({ has: page.getByText(result, { exact: true }) });
    const flagged = page.getByText(`${DID_NOT_PASS}: ${evalName}`, { exact: true });
    await test.step('read both scenarios\' rows', async () => {
      await expect(reading(timedOutKey, NOT_SCORED)).toHaveCount(1, { timeout: UI_READY });
      await expect(reading(timedOutKey, NOT_SCORED).filter({ has: flagged })).toHaveCount(1, { timeout: UI_READY });
      await expect(reading(passedKey, PASSED)).toHaveCount(1, { timeout: UI_READY });
      await expect(flagged).toHaveCount(1);
    }, { timeout: UI_READY });

    const chips = page.getByRole('group', { name: STATUS_FILTER, exact: true });
    await test.step('filter by Passed', async () => {
      await chips.getByRole('button', { name: PASSED, exact: true }).click({ timeout: UI_READY });
      await expect(reading(timedOutKey, NOT_SCORED)).toHaveCount(0, { timeout: UI_READY });
      await expect(reading(passedKey, PASSED)).toHaveCount(1, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('filter by Not scored', async () => {
      await chips.getByRole('button', { name: NOT_SCORED, exact: true }).click({ timeout: UI_READY });
      await expect(reading(passedKey, PASSED)).toHaveCount(0, { timeout: UI_READY });
      await expect(reading(timedOutKey, NOT_SCORED)).toHaveCount(1, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open the timed-out call and read its drawer', async () => {
      await reading(timedOutKey, NOT_SCORED).getByText(timedOutKey, { exact: true }).click({ timeout: UI_READY });
      const drawer = page.locator('.MuiDrawer-paper').filter({ has: page.getByText(timedOut, { exact: true }) });
      const meta = (label: string) => drawer.getByText(metaLabel(label), { exact: true }).locator('..');
      await expect(meta('Status')).toHaveText(`${metaLabel('Status')}${INCONCLUSIVE}`, { timeout: UI_READY });
      await expect(meta(DID_NOT_PASS)).toHaveText(`${metaLabel(DID_NOT_PASS)}${evalName}`, { timeout: UI_READY });
      await drawer.getByRole('button', { name: CLOSE, exact: true }).click({ timeout: UI_READY });
      await expect(drawer).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const served = await actor.api.get<{ results: CallRow[] }>(callsRoute(executionId));
    await testInfo.attach('calls', { contentType: 'application/json', body: JSON.stringify(served.results) });
    expect(served.results).toHaveLength(2);
    expect(Object.fromEntries(served.results.map(row => [row.id, row]))).toEqual({
      [timedOut]: expect.objectContaining({
        outcome: 'inconclusive', required_evals_failed: [evalName],
        evaluations: [expect.objectContaining({ id: configId, status: 'timed_out', passed: null, required: true })],
      }),
      [passed]: expect.objectContaining({
        outcome: 'passed', required_evals_failed: [],
        evaluations: [expect.objectContaining({ id: configId, status: 'succeeded', passed: true, required: true })],
      }),
    });
    for (const [status, id] of [['passed', passed], ['inconclusive', timedOut]]) {
      const filtered = await actor.api.get<{ results: CallRow[] }>(
        callsRoute(executionId), { filters: JSON.stringify({ status: [status] }) });
      expect(filtered.results.map(row => row.id)).toEqual([id]);
    }
  },
);
