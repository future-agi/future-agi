import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { seedScoredRequiredEval } from './eval-change-refreshes-verdicts.seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box);
// workspace/workspaceTabs.constants.ts (the Runs and Evaluations tabs, each its label and a count badge);
// workspace/runs/summary/SummaryTable.jsx (a run's row opens the run; its box is "Select <run label>").
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const RUNS_TAB = /^Runs\b/;
const EVALUATIONS_TAB = /^Evaluations/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// frontend/src/api/simulate-environments/harnessEnvironments.js environmentPath; frontend/src/utils/axios.js
// endpoints.runResultsV3.calls.
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
const callsRoute = (run: string) => `/simulate/v3/test-executions/${run}/calls/`;
// workspace/runs/detail/trace/TraceViewControls.tsx; workspace/runs/detail/page/RunHeader.tsx.
const EXPAND_ALL = 'Expand all';
const RUN_HEADER = 'run-detail-header';
const BACK = 'Back';
// workspace/runs/runs.constants.js SCENARIO_RESULT_META: a scenario row's result.
const PASSED = 'Passed';
const FAILED = 'Failed';
// workspace/evals/evals.constants.js EVALS_COPY: thresholdLabel, passAt, removeNamed, removeTitle and remove.
const thresholdLabel = (name: string) => `Pass threshold for ${name}`;
const passAt = (percent: number) => `pass ≥ ${percent}%`;
const removeLabel = (name: string) => `Remove ${name}`;
const removeTitle = (name: string) => `Remove ${name}?`;
const REMOVE = 'Remove evaluation';

const SCORE = 0.62;
const LOW_PERCENT = 50;
const HIGH_PERCENT = 80;

interface EnvironmentDetail { overview: { name: string } }
interface CallRow { id: string; outcome: string }

test(
  'SIM-E2E-135: a person raises an evaluation\'s pass threshold, then removes it, and each time the run they had just read shows its new verdict',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-135',
      area: 'simulate',
      userGoal:
        'A person reads a finished run whose one scenario passed, raises the required evaluation\'s pass threshold above its score, and goes back to the run: the scenario reads Failed, without a reload. They remove the evaluation, go back again, and it reads Passed. Not claimed: the Required switch and adding a suggested evaluation.',
      steps: [
        'seed a finished run of one passed chat call graded by one minted evaluation (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls and chatEval), then make that evaluation a required percentage one with threshold 0.5 and score 0.62 on the call (eval-change-refreshes-verdicts.seed.ts)',
        'sign in through the sign-in page',
        'reach the run by clicks: Environments in the sidebar, a search for the seeded name, its row, its Runs tab, the run and Expand all, and read the scenario\'s result',
        'press Back, open the Evaluations tab, set the evaluation\'s pass threshold to 80 and leave the field with Tab',
        'open the run again from the Runs tab and read the scenario\'s result',
        'press Back, open the Evaluations tab, remove the evaluation and confirm',
        'open the run again from the Runs tab and read the scenario\'s result',
      ],
      backendChecks: [
        'GET …/test-executions/{run}/calls/ returns the seeded call alone: outcome passed before, failed after the threshold change, passed after the removal',
        'simulate_eval_config for the minted evaluation: pass_threshold 0.8 and not deleted after the threshold change, deleted after the removal',
      ],
      browserChecks: [
        'the scenario\'s row reads Passed, then Failed, then Passed, each time the run is opened by clicks within one page session',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(13 * UI_READY);
    const evalName = `e2e-verdict-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
      chatCalls: [{ reply: 'I have issued your refund.', outcome: 'passed', eval: 'passed' }],
      chatEval: { name: evalName },
    });
    const [scenarioKey] = seed.scenarioKeys;
    const callId = seed.callIds![scenarioKey];
    const executionId = seed.testExecutionId!;
    const configId = seed.evalConfigId!;
    seedScoredRequiredEval({
      organizationId: actor.organizationId, evalConfigId: configId, callId,
      passThreshold: LOW_PERCENT / 100, score: SCORE,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      evalName, organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId: seed.runTestId,
      executionId, evalConfigId: configId, scenarioKey, callId,
    }) });

    const outcomes = async () => {
      const served = await actor.api.get<{ results: CallRow[] }>(callsRoute(executionId));
      return served.results.map(({ id, outcome }) => ({ id, outcome }));
    };
    const storedConfig = () => probe.pg<{ pass_threshold: string | null; deleted: boolean }>(
      `SELECT config ->> 'pass_threshold' AS pass_threshold, deleted
         FROM simulate_eval_config WHERE id = $1`, [configId]);
    expect(await outcomes()).toEqual([{ id: callId, outcome: 'passed' }]);

    const envName = (await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId))).overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);

    const readRun = async (result: string, otherResult: string) => {
      await page.getByRole('tab', { name: RUNS_TAB }).click({ timeout: UI_READY });
      const runBox = page.getByRole('checkbox', { name: RUN_ROW_BOX });
      await expect(runBox).toHaveCount(1, { timeout: UI_READY });
      const runLabel = (await runBox.getAttribute('aria-label', { timeout: UI_READY }))!.slice(RUN_BOX_PREFIX.length);
      await page.getByRole('row').filter({ has: runBox }).getByText(runLabel).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/runs/${seed.runTestId}/${executionId}\\b`), { timeout: UI_READY });
      const expandAll = page.getByLabel(EXPAND_ALL, { exact: true });
      await expect(expandAll).toBeEnabled({ timeout: UI_READY });
      await expect(async () => {
        if (!(await expandAll.isChecked())) await expandAll.click();
        await expect(expandAll).toBeChecked();
      }).toPass({ timeout: UI_READY });
      const scenario = page.getByRole('cell').filter({ has: page.getByText(scenarioKey, { exact: true }) });
      const reading = (word: string) => scenario.filter({ has: page.getByText(word, { exact: true }) });
      await expect(reading(result)).toHaveCount(1, { timeout: UI_READY });
      await expect(reading(otherResult)).toHaveCount(0, { timeout: UI_READY });
    };
    const threshold = page.getByRole('button', { name: thresholdLabel(evalName), exact: true });
    const openEvaluations = async (percent: number) => {
      await page.getByTestId(RUN_HEADER).getByRole('button', { name: BACK, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('tab', { name: EVALUATIONS_TAB }).click({ timeout: UI_READY });
      await expect(threshold).toHaveText(passAt(percent), { timeout: UI_READY });
    };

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
    await test.step('open the run and read that the scenario passed', () => readRun(PASSED, FAILED),
      { timeout: 2 * UI_READY });

    await test.step('raise the evaluation\'s pass threshold', async () => {
      await openEvaluations(LOW_PERCENT);
      await threshold.click({ timeout: UI_READY });
      const field = page.getByRole('textbox', { name: thresholdLabel(evalName), exact: true });
      await field.fill(String(HIGH_PERCENT), { timeout: UI_READY });
      await field.press('Tab', { timeout: UI_READY });
      await expect(threshold).toHaveText(passAt(HIGH_PERCENT), { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open the run again and read that the scenario failed', () => readRun(FAILED, PASSED),
      { timeout: 2 * UI_READY });
    expect(await storedConfig()).toEqual([{ pass_threshold: String(HIGH_PERCENT / 100), deleted: false }]);
    expect(await outcomes()).toEqual([{ id: callId, outcome: 'failed' }]);

    await test.step('remove the evaluation', async () => {
      await openEvaluations(HIGH_PERCENT);
      await page.getByRole('button', { name: removeLabel(evalName), exact: true }).click({ timeout: UI_READY });
      await page.getByRole('dialog').filter({ hasText: removeTitle(evalName) })
        .getByRole('button', { name: REMOVE, exact: true }).click({ timeout: UI_READY });
      await expect(threshold).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open the run again and read that the scenario passed', () => readRun(PASSED, FAILED),
      { timeout: 2 * UI_READY });
    expect(await storedConfig()).toEqual([{ pass_threshold: String(HIGH_PERCENT / 100), deleted: true }]);
    expect(await outcomes()).toEqual([{ id: callId, outcome: 'passed' }]);
  },
);
