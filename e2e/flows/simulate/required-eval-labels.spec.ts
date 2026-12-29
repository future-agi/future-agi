import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { seedRequiredAndOptionalEvals } from './required-eval-labels.seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box);
// workspace/workspaceTabs.constants.ts (the Scenarios and Runs tabs, each its label and a count badge);
// workspace/runs/summary/SummaryTable.jsx (a run's row opens the run; its box is "Select <run label>").
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const SCENARIOS_TAB = /^Scenarios/;
const RUNS_TAB = /^Runs\b/;
const RUN_BOX_PREFIX = 'Select ';
const RUN_ROW_BOX = new RegExp(`^${RUN_BOX_PREFIX}`);
// frontend/src/api/simulate-environments/harnessEnvironments.js environmentPath; frontend/src/utils/axios.js
// endpoints.runResultsV3.calls.
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
const callsRoute = (run: string) => `/simulate/v3/test-executions/${run}/calls/`;
// flows/simulate/run-plan-suggested-evals.spec.ts: the selection bar's button opens the run plan; its evaluations row.
const RUN_SELECTED = /^\d+ scenarios? × \d+ repeats?/;
const RUN_PLAN = 'Run plan';
const PLAN_EVALUATIONS = 'run-evaluations';
const CANCEL = 'Cancel';
// workspace/runs/detail/trace/TraceViewControls.tsx.
const EXPAND_ALL = 'Expand all';
// workspace/runs/detail/ChatCallDrawer.jsx and frontend/src/components/VoiceDetailDrawerV2/VoiceRightPanel.jsx: the
// evals tab of a text and of a voice conversation; each header names the call's id and holds the Close button.
const TEXT_EVALS_TAB = 'Evals (2)';
const VOICE_EVALS_TAB = 'Evals';
const CLOSE = 'Close';
// frontend/src/components/traceDetail/EvalsTabView.jsx: a row's name cell and score cell.
const EVAL_NAME_CELL = /^evals-col-name-/;
const EVAL_SCORE_CELL = 'eval-score-cell';
// workspace/evals/evals.constants.js EVALS_COPY.required, optional and passAt.
const REQUIRED = 'Required';
const OPTIONAL = 'Optional';
const passAt = (percent: number) => `pass ≥ ${percent}%`;

const REQUIRED_PERCENT = 80;
const OPTIONAL_PERCENT = 60;

interface EnvironmentDetail { overview: { name: string } }
interface CallRow {
  id: string;
  evaluations: { id: string; name: string; required: boolean; optional: boolean; pass_threshold: number | null }[];
}

test(
  'SIM-E2E-138: a person sees which evaluations are required, which are optional and the score each must reach, in the run plan and in a text and a voice conversation',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-138',
      area: 'simulate',
      userGoal:
        'A person about to run an environment with one required and one optional evaluation sees which is which, and the score each must reach, in the run plan. They open a finished run and read the same on the evaluations of a text conversation and of a voice conversation. Not claimed: a recording or transcript on the voice conversation, and the environment\'s Evaluations tab.',
      steps: [
        'seed a finished run of two passed chat calls graded by one minted evaluation (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls and chatEval), then make that evaluation required with threshold 0.8, add a second minted one that is optional with threshold 0.6, store a passing score of both on both calls, and make the second call a voice one (required-eval-labels.seed.ts)',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar, a search for the seeded name and its row',
        'open the Scenarios tab, select every scenario, open the run plan and read its evaluations, then cancel it',
        'open the run from the Runs tab and turn on Expand all',
        'open the text conversation, read its Evals tab and close it, then do the same with the voice one',
      ],
      backendChecks: [
        'GET …/test-executions/{run}/calls/ returns exactly the two calls, each with exactly the two evaluations: the first required, not optional, pass_threshold 0.8; the second optional, not required, pass_threshold 0.6',
      ],
      browserChecks: [
        'the run plan shows "<name> · Required · pass ≥ 80%" and "<name> · Optional · pass ≥ 60%"',
        'both conversations\' Evals tabs mark the first evaluation Required with "pass ≥ 80%" and the second Optional with "pass ≥ 60%"',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(13 * UI_READY);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const requiredName = `e2e-must-${suffix}`;
    const optionalName = `e2e-may-${suffix}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 0,
      chatCalls: [
        { reply: 'I have issued your refund.', outcome: 'passed', eval: 'passed' },
        { reply: 'Your refund is on its way.', outcome: 'passed', eval: 'passed' },
      ],
      chatEval: { name: requiredName },
    });
    const [textKey, voiceKey] = seed.scenarioKeys;
    const callIds = { text: seed.callIds![textKey], voice: seed.callIds![voiceKey] };
    const executionId = seed.testExecutionId!;
    const requiredId = seed.evalConfigId!;
    const { optionalConfigId } = seedRequiredAndOptionalEvals({
      organizationId: actor.organizationId, evalConfigId: requiredId, callIds,
      required: { passThreshold: REQUIRED_PERCENT / 100, score: 0.91 },
      optional: { name: optionalName, passThreshold: OPTIONAL_PERCENT / 100, score: 0.72 },
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, environmentId: seed.environmentId, runTestId: seed.runTestId, executionId,
      evaluations: { required: [requiredName, requiredId], optional: [optionalName, optionalConfigId] },
      calls: { text: [textKey, callIds.text], voice: [voiceKey, callIds.voice] },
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

    await test.step('read the evaluations in the run plan', async () => {
      await page.getByRole('tab', { name: SCENARIOS_TAB }).click({ timeout: UI_READY });
      await expect(page.getByRole('row', { name: `Open ${textKey}`, exact: true })).toBeVisible({ timeout: UI_READY });
      await page.locator('table thead').getByRole('checkbox').first().check({ timeout: UI_READY });
      await page.getByRole('button', { name: RUN_SELECTED }).click({ timeout: UI_READY });
      const plan = page.getByRole('complementary', { name: RUN_PLAN });
      const tag = (name: string) => plan.getByTestId(PLAN_EVALUATIONS).locator('.MuiChip-label')
        .filter({ hasText: name });
      await expect(tag(requiredName)).toHaveText(
        `${requiredName}·${REQUIRED}·${passAt(REQUIRED_PERCENT)}`, { timeout: UI_READY });
      await expect(tag(optionalName)).toHaveText(
        `${optionalName}·${OPTIONAL}·${passAt(OPTIONAL_PERCENT)}`, { timeout: UI_READY });
      await plan.getByRole('button', { name: CANCEL, exact: true }).click({ timeout: UI_READY });
      await expect(plan).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the run and show its calls', async () => {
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
    }, { timeout: 2 * UI_READY });

    for (const { channel, key, id, tab } of [
      { channel: 'text', key: textKey, id: callIds.text, tab: TEXT_EVALS_TAB },
      { channel: 'voice', key: voiceKey, id: callIds.voice, tab: VOICE_EVALS_TAB },
    ]) {
      await test.step(`read the evaluations of the ${channel} conversation`, async () => {
        await page.getByRole('cell').filter({ has: page.getByText(key, { exact: true }) })
          .filter({ has: page.getByText('Passed', { exact: true }) })
          .getByText(key, { exact: true }).click({ timeout: UI_READY });
        const drawer = page.locator('.MuiDrawer-paper').filter({ has: page.getByText(id, { exact: true }) });
        await drawer.getByRole('tab', { name: tab, exact: true }).click({ timeout: UI_READY });
        for (const [name, marker, percent] of [
          [requiredName, REQUIRED, REQUIRED_PERCENT],
          [optionalName, OPTIONAL, OPTIONAL_PERCENT],
        ] as const) {
          const nameCell = drawer.getByTestId(EVAL_NAME_CELL).filter({ hasText: name });
          await expect(nameCell).toHaveText(`${name}${marker}`, { timeout: UI_READY });
          await expect(nameCell.locator('..').getByTestId(EVAL_SCORE_CELL))
            .toContainText(passAt(percent), { timeout: UI_READY });
        }
        await drawer.getByRole('button', { name: CLOSE, exact: true }).click({ timeout: UI_READY });
        await expect(drawer).toHaveCount(0, { timeout: UI_READY });
      }, { timeout: 2 * UI_READY });
    }

    const served = await actor.api.get<{ results: CallRow[] }>(callsRoute(executionId));
    await testInfo.attach('calls', { contentType: 'application/json', body: JSON.stringify(served.results) });
    expect(served.results.map(row => row.id).sort()).toEqual([callIds.text, callIds.voice].sort());
    for (const row of served.results) {
      expect(row.evaluations).toHaveLength(2);
      expect(Object.fromEntries(row.evaluations.map(one => [one.id, one]))).toEqual({
        [requiredId]: expect.objectContaining({
          name: requiredName, required: true, optional: false, pass_threshold: REQUIRED_PERCENT / 100,
        }),
        [optionalConfigId]: expect.objectContaining({
          name: optionalName, required: false, optional: true, pass_threshold: OPTIONAL_PERCENT / 100,
        }),
      });
    }
  },
);
