import type { Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - The cursor staying in the builder chat when the plan unfolds by itself, and Escape after the focus is lost behind
//   a closed drawer or dialog: run/__tests__/RunPlanDrawer.test.tsx.
// - What the evaluation picker adds: run-plan-suggested-evals.spec.ts (SIM-E2E-098) and run/__tests__/PlanFactRows.test.tsx.
//
// Deliberate failures, one run per check; each must fail on that check and no earlier one.
// Not run locally: CI's E2E job is this flow's only run, and none of these has been watched failing.
// 1. click Run in the plan before the second Escape: the watched requests hold one POST to run/.
// 2. read the stored runs of another environment that has one: a row, not none.
// 3. add an evaluation through the API before the last read: the detail lists it.
// The page: press Escape once instead of twice: the plan is still open.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Routes, pinned from frontend/src/api/simulate-environments/harnessEnvironments.js (environmentPath,
// environmentRunPath, environmentEvaluationsPath) and frontend/src/utils/axios.js (endpoints.runTests.addEvals), which
// the picker's add posts to.
const ENVIRONMENT = (env: string) => `/simulate/api/harness-environments/${env}/`;
const RUN = (env: string) => `${ENVIRONMENT(env)}run/`;
const EVALUATIONS = (env: string) => `${ENVIRONMENT(env)}evaluations/`;
const ADD_EVALS = (runTest: string) => `/simulate/run-tests/${runTest}/eval-configs/`;
// The way in, as SIM-E2E-074 pins it: the sidebar's link, the list's search box and the Scenarios tab, whose name
// carries its count.
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const SCENARIOS_TAB = /^Scenarios\b/;
// The selection bar's Run, named for what it runs (see run-all-but-unticked.spec.ts).
const RUN_SELECTED = /^\d+ scenarios? × \d+ repeats?/;
// run/readiness/readiness.constants.js (RUN_PLAN_COPY.title, addEvaluation) and the picker's list title,
// frontend/src/sections/common/EvalPicker/EvalPickerDrawer.jsx (STEP_TITLES.list).
const PLAN_TITLE = 'Run plan';
const ADD_EVALUATION = 'Add evaluation';
const PICKER_TITLE = 'Select Evaluation';

interface Detail {
  overview: { name: string; run: { run_test_id: string | null } };
  evaluations: { selected: { name: string }[] };
}

test(
  'SIM-E2E-133: a person backs out of a run plan with Escape, one drawer at a time, and nothing is run or added',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-133',
      area: 'simulate',
      userGoal:
        'A person checking a run plan backs out of it one step at a time with Escape, without losing the plan on the first press or starting a run',
      steps: [
        'seed a built environment (e2e/lib/harness_environment_seed.py) and read its name through the API',
        'sign in on the sign-in page, open Environments in the sidebar, search for the environment and open it',
        'open its Scenarios tab, select every scenario and choose Run simulation, which opens the run plan',
        'in the run plan, choose Add evaluation, which opens the evaluation picker over the plan',
        'press Escape: only the picker closes and the plan is back',
        'press Escape again: the plan closes',
      ],
      backendChecks: [
        'from opening the plan to closing it, the page sends no request that starts a run or adds an evaluation',
        'simulate_test_execution holds no run for the environment\'s run test',
        'the environment detail lists no added evaluation',
      ],
      browserChecks: [
        'the first Escape closes the evaluation picker and shows the run plan again; the second closes the run plan and leaves the scenarios table',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // seeding 60 s + sign in 120 s + the list, the environment and the plan 180 s + the picker and the two presses
    // 180 s = 540 s, plus 60 s headroom.
    test.setTimeout(600_000);
    const seed = seedHarnessEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    const env = seed.environmentId;
    const before = await actor.api.get<Detail>(ENVIRONMENT(env));
    const envName = before.overview.name;
    const runTestId = before.overview.run.run_test_id!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      ...seed, envName, runTestId, organizationId: actor.organizationId,
    }) });
    expect(envName).toMatch(/^e2e-harness-/);
    expect(runTestId).toMatch(/^[0-9a-f-]{36}$/);
    expect(before.evaluations.selected).toEqual([]);

    await test.step('sign in', async () => {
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
      await expect(page).toHaveURL(new RegExp(`/environments/${env}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    const scenario = page.getByRole('row', { name: `Open ${seed.scenarioKeys[0]}`, exact: true });
    const plan = page.getByRole('complementary', { name: PLAN_TITLE });
    const evaluations = plan.getByTestId('run-evaluations');

    // Check 1 watches the two requests that would start a run or add an evaluation, until the plan is closed.
    const watched = [RUN(env), EVALUATIONS(env), ADD_EVALS(runTestId)];
    const sent: string[] = [];
    const record = (request: Request) => {
      const path = new URL(request.url()).pathname;
      if (request.method() !== 'GET' && watched.includes(path)) sent.push(`${request.method()} ${path}`);
    };
    page.on('request', record);

    await test.step('open the run plan from the scenarios table', async () => {
      await page.getByRole('tab', { name: SCENARIOS_TAB }).click({ timeout: UI_READY });
      // Ticking the header before the rows load selects nothing.
      await expect(scenario).toBeVisible({ timeout: UI_READY });
      // The header checkbox has no name of its own: it is the select column's header cell.
      await page.locator('table thead').getByRole('checkbox').first().check({ timeout: UI_READY });
      await page.getByRole('button', { name: RUN_SELECTED }).click({ timeout: UI_READY });
      await expect(evaluations).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const picker = page.getByRole('dialog').filter({ hasText: PICKER_TITLE });
    await test.step('open the evaluation picker over the plan', async () => {
      await evaluations.getByRole('button', { name: ADD_EVALUATION, exact: true }).click({ timeout: UI_READY });
      await expect(picker).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId('run-evaluations')).toBeHidden({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('Escape closes the picker and shows the plan again', async () => {
      await page.keyboard.press('Escape');
      await expect(picker).toHaveCount(0, { timeout: UI_READY });
      await expect(evaluations).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('Escape again closes the plan', async () => {
      await page.keyboard.press('Escape');
      await expect(plan).toHaveCount(0, { timeout: UI_READY });
      await expect(scenario).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });
    page.off('request', record);

    // Check 1.
    await testInfo.attach('sent', { contentType: 'application/json', body: JSON.stringify(sent) });
    expect(sent).toEqual([]);

    // Check 2.
    const runs = await probe.pg<{ id: string }>(
      'SELECT id::text FROM simulate_test_execution WHERE run_test_id = $1 AND deleted = false', [runTestId]);
    expect(runs).toEqual([]);

    // Check 3.
    const after = await actor.api.get<Detail>(ENVIRONMENT(env));
    expect(after.evaluations.selected).toEqual([]);
  },
);
