import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { seedPassedReceiptWithFailedRequiredEval } from './required-eval-run-outcome.seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box);
// workspace/workspaceTabs.constants.ts (the Scenarios tab, its label and a count badge).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const SCENARIOS_TAB = /^Scenarios/;
// frontend/src/api/simulate-environments/harnessEnvironments.js environmentPath; futureagi/simulate/urls.py.
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
const executionsRoute = (runTest: string) => `/simulate/run-tests/${runTest}/executions/`;
// workspace/scenarios/scenarios.constants.js SCENARIOS_COPY.addLabel; workspace/scenarios/AddScenariosDrawer.jsx
// SOURCES (a tile is named by its title, then its one line).
const ADD_SCENARIOS = 'Add scenarios';
const FAILING_SOURCE = /^From failing cases/;
// evidence/FailingCasesPanel.tsx: the panel, its run picker, and runOptionLabel ("Run #1 · v1 · 0% passed · 1 failing").
const FAILING_PANEL = 'failing-cases-panel';
const RUN_PICKER = 'Select simulation run';
const NONE_PASSED = /^Run #1\b.* · 0% passed · /;

interface EnvironmentDetail { overview: { name: string } }
interface ExecutionsPage {
  results: { id: string; outcome_status: string; outcome_passed: number; outcome_failed: number; pass_rate: number }[];
}

test(
  'SIM-E2E-136: a person looks for failing cases and sees a run whose only call failed its required evaluation as 0% passed',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-136',
      area: 'simulate',
      userGoal:
        'A person adds scenarios from failing cases and reads, in the run picker, that the run whose only call met its task but failed its required evaluation has 0% passed. Not claimed: the grading itself (the receipt and the evaluation\'s result are seeded).',
      steps: [
        'seed a finished run of one trial (lib/simulate-seed.ts, seedHarnessEnvironment with completedRuns), then store the passed receipt its call sealed and a required evaluation the call failed (required-eval-run-outcome.seed.ts)',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar, a search for the seeded name, its row, then its Scenarios tab',
        'choose Add scenarios, then the From failing cases tile, and read the run picker',
      ],
      backendChecks: [
        'simulate_hosted_harness_receipt holds one receipt of the run, passed, while the call\'s eval_outputs hold output Failed for the required evaluation',
        'GET …/run-tests/{runTest}/executions/ returns exactly the seeded run with outcome_status failed, outcome_passed 0, outcome_failed 1 and pass_rate 0',
      ],
      browserChecks: [
        'the run picker reads "Run #1 … · 0% passed · …"',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(8 * UI_READY);
    const evalName = `e2e-run-outcome-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
      completedRuns: [{ outcomes: { '@0': ['passed'] } }],
    });
    const [scenarioKey] = seed.scenarioKeys;
    const { runId, testExecutionId } = seed.completedRuns![0];
    const { evalConfigId, callId } = seedPassedReceiptWithFailedRequiredEval({
      organizationId: actor.organizationId, runId, evalName });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      evalName, organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId: seed.runTestId,
      runId, testExecutionId, scenarioKey, evalConfigId, callId,
    }) });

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
    await test.step('open its Scenarios tab', async () => {
      await page.getByRole('tab', { name: SCENARIOS_TAB }).click({ timeout: UI_READY });
      await expect(page.getByRole('row', { name: `Open ${scenarioKey}`, exact: true }))
        .toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('add scenarios from failing cases and read the run picker', async () => {
      await page.getByRole('button', { name: ADD_SCENARIOS, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('button', { name: FAILING_SOURCE }).click({ timeout: UI_READY });
      await expect(page.getByTestId(FAILING_PANEL).getByRole('combobox', { name: RUN_PICKER, exact: true }))
        .toHaveText(NONE_PASSED, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const stored = await probe.pg<{ status: string; output: string }>(
      `SELECT r.status, c.eval_outputs -> $2::text ->> 'output' AS output
         FROM simulate_hosted_harness_receipt r
         JOIN simulate_hosted_harness_execution e ON e.id = r.execution_id
         JOIN simulate_call_execution c ON c.id = e.call_execution_id
        WHERE r.job_id = $1`, [runId, evalConfigId]);
    expect(stored).toEqual([{ status: 'passed', output: 'Failed' }]);
    const served = await actor.api.get<ExecutionsPage>(executionsRoute(seed.runTestId!));
    await testInfo.attach('executions', { contentType: 'application/json', body: JSON.stringify(served.results) });
    expect(served.results).toEqual([
      expect.objectContaining({
        id: testExecutionId, outcome_status: 'failed', outcome_passed: 0, outcome_failed: 1, pass_rate: 0,
      }),
    ]);
  },
);
