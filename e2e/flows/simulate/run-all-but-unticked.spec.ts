import type { Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - The plan's own list: paging, server search, a split's locked list, picks the version lacks, the 200-call stop
//   and the switch to the picked list when more are left out: run/__tests__/RunDialog.test.jsx.
// - The table and the plan keeping keys the table doesn't list, and syncing once per tick:
//   scenarios/__tests__/usePlanSelectionSync.test.js.
// - The server's exclude form (unknown, duplicate and conflicting keys): simulate/tests/test_harness_scenario_exclude.py.
// - What the run does once it starts: the E2E stack has no simulation runner (see run-a-split.spec.ts), so the flow
//   asserts up to the persisted run job, never its calls or scores.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one.
// Not run locally: CI's E2E job is this flow's only run, and none of these has been watched failing.
// 1. send the unticked keys as scenario_keys in getRunPlan (frontend/src/api/simulate-environments/versions.js):
//    the run plan read names no exclude_scenario_keys.
// 2. drop exclude_scenario_ids from runHarnessEnvironment (frontend/src/api/simulate-environments/harnessEnvironments.js):
//    the POST body has no exclude list and the 202 counts 30.
// 3. ignore exclude in exclude_from_suite (futureagi/simulate/services/hosted_harness.py): the job selects all 30.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Routes, pinned from simulate/views/harness_environment.py (run, run-plan, capabilities).
const ENVIRONMENTS = '/simulate/api/harness-environments';
const RUN = (env: string) => `${ENVIRONMENTS}/${env}/run/`;
const RUN_PLAN = (env: string) => `${ENVIRONMENTS}/${env}/run-plan/`;
const READINESS = (env: string) => `${ENVIRONMENTS}/${env}/capabilities/`;
// Copy, pinned from frontend/src/sections/simulate/environments/workspace: SelectionBar.jsx ("Select all N
// matching", "Run simulation (N)"), scenarios.constants.js (openRow) and run/readiness/readiness.constants.js (READY_TO_RUN_COPY.summary.willRunOf). The run button reads Run, Run anyway
// or "Run <n> scenarios" (RUN_DIALOG_COPY.run, runAnyway, runCount), as readiness has it.
const SELECT_ALL_MATCHING = /^Select all \d+ matching$/;
// The selection bar's Run reads "Run simulation (N)" but is named for what it runs: "<n> scenarios × <k> repeat · ~<t>".
const RUN_SELECTED = /^\d+ scenarios? × \d+ repeats?/;
const DIALOG_TITLE = 'Run plan';
const RUN_ACTION = /^Run( anyway| \d+ scenarios?)?$/;
const openRow = (name: string) => `Open ${name}`;
// More than the table's 25-row page, so "Select all N matching" is offered and the pick is every scenario but some.
const REFUNDS = 15;
const LOOKUPS = 15;
const SUITE = REFUNDS + LOOKUPS;

// HarnessRunCreateResponseSerializer (simulate/serializers/harness_job.py).
interface RunCreated {
  environment_id: string; job_id: string; run_test_id: string; test_execution_id: string;
  scenario_count: number; trials: number;
}

test(
  'SIM-E2E-090: an author picks every scenario in the table but one and runs the rest from the run plan',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-090',
      area: 'simulate',
      userGoal:
        'An author selects every scenario in the scenarios table, unticks one, and runs all the others from the run plan',
      steps: [
        'seed a built, versioned environment with 30 proved scenarios (e2e/lib/harness_environment_seed.py)',
        'open the environment\'s Scenarios tab, tick the header, and choose "Select all 30 matching"',
        'untick one scenario\'s row',
        'choose Run simulation (29) in the selection bar, which opens the run plan',
        'in the run plan, read the unticked scenario and the count, and choose Run',
      ],
      backendChecks: [
        'while the plan is open, the run plan read names only the unticked scenario in exclude_scenario_keys, and the readiness read sends only it as exclude_scenario_ids, never a scenario list',
        'from the Run click to its answer, the only mutating request is one POST to run/ with exclude_scenario_ids holding only the unticked scenario and no scenario_ids, answered 202 counting 29 scenarios',
        'simulate_hosted_harness_job selects exactly the 29 seeded scenarios other than the unticked one',
      ],
      browserChecks: [
        'the run plan lists the unticked scenario unticked and counts "of 29 will run"',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Seeding (one container exec), a page load, the table's selection, the plan's reads and a run start.
    test.setTimeout(300_000);
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      refunds: REFUNDS, lookups: LOOKUPS,
    });
    const env = seed.environmentId;
    expect(seed.scenarioKeys).toHaveLength(SUITE);
    // A seeded scenario's name is its key (harness_environment_seed.py::_scenario).
    const leftOut = seed.refundKeys[1];
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ ...seed, leftOut }) });

    // Check 1 records the plan's reads once the table hands it the pick.
    const reads: { method: string; path: string; query: URLSearchParams; body: unknown }[] = [];
    const readOf = (request: Request) => {
      const url = new URL(request.url());
      if ([RUN_PLAN(env), READINESS(env)].includes(url.pathname)) {
        reads.push({ method: request.method(), path: url.pathname, query: url.searchParams,
          body: request.method() === 'POST' ? request.postDataJSON() : null });
      }
    };

    await test.step('select every scenario in the table, then untick one', async () => {
      await page.goto(`/dashboard/simulate/environments/${env}?tab=scenarios`);
      const row = page.getByRole('row', { name: openRow(leftOut), exact: true });
      // Ticking the header before the rows load selects nothing.
      await expect(row).toBeVisible({ timeout: UI_READY });
      // The header checkbox has no name of its own: it is the select column's header cell.
      await page.locator('table thead').getByRole('checkbox').first().check({ timeout: UI_READY });
      await page.getByRole('button', { name: SELECT_ALL_MATCHING }).click({ timeout: UI_READY });
      await expect(page.getByText(`All ${SUITE} matching scenarios selected`)).toBeVisible({ timeout: UI_READY });
      await row.getByRole('checkbox').uncheck({ timeout: UI_READY });
      await expect(page.getByText(`All ${SUITE - 1} matching scenarios selected`)).toBeVisible({ timeout: UI_READY });
    });

    const dialog = page.getByRole('complementary', { name: DIALOG_TITLE });
    const list = dialog.getByTestId('run-scenarios');
    await test.step('open the run plan from the table', async () => {
      page.on('request', readOf);
      await page.getByRole('button', { name: RUN_SELECTED }).click({ timeout: UI_READY });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      await expect(list.getByTestId('run-scenarios-count')).toHaveText(new RegExp(`^\\d+ of ${SUITE} will run`),
        { timeout: UI_READY });
      await list.getByRole('textbox', { name: /search/i }).fill(leftOut);
      await expect(list.getByRole('checkbox', { name: leftOut, exact: true })).not.toBeChecked({ timeout: UI_READY });
      await list.getByRole('textbox', { name: /search/i }).fill('');
    });

    // Check 1: the plan and readiness read the pick as the whole suite but one.
    await expect.poll(() => reads.some((one) => one.path === READINESS(env) && one.method === 'POST'),
      { timeout: UI_READY }).toBe(true);
    page.off('request', readOf);
    const planReads = reads.filter((one) => one.path === RUN_PLAN(env) && one.query.has('exclude_scenario_keys'));
    expect(planReads.length).toBeGreaterThan(0);
    for (const one of planReads) {
      expect(one.query.get('exclude_scenario_keys')).toBe(leftOut);
      expect(one.query.has('scenario_keys')).toBe(false);
    }
    const readinessReads = reads.filter((one) => one.path === READINESS(env) && one.method === 'POST');
    for (const one of readinessReads) {
      expect(one.body).toMatchObject({ exclude_scenario_ids: [leftOut] });
      expect(one.body).not.toHaveProperty('scenario_ids');
    }

    // Check 2 records from the Run click to its answer: every mutating request the run start makes. The
    // readiness POST is a read; the plan reads it again when the run's job update is pushed.
    const sent: { method: string; path: string; body: unknown }[] = [];
    const record = (request: Request) => {
      if (request.method() !== 'GET' && request.url().includes('/simulate/')
        && new URL(request.url()).pathname !== READINESS(env)) {
        sent.push({ method: request.method(), path: new URL(request.url()).pathname, body: request.postDataJSON() });
      }
    };
    const created = await test.step('start the run', async () => {
      const button = dialog.getByRole('button', { name: RUN_ACTION });
      await expect(button).toBeEnabled({ timeout: UI_READY });
      page.on('request', record);
      const answered = page.waitForResponse((r) => r.url().endsWith(RUN(env))
        && r.request().method() === 'POST', { timeout: UI_READY });
      await button.click();
      const response = await answered;
      page.off('request', record);
      expect(response.status()).toBe(202);
      return (await response.json()) as RunCreated;
    });
    await testInfo.attach('run', { contentType: 'application/json', body: JSON.stringify(created) });

    // Check 2.
    expect(sent.map((s) => `${s.method} ${s.path}`)).toEqual([`POST ${RUN(env)}`]);
    expect(sent[0].body).toMatchObject({ exclude_scenario_ids: [leftOut], trials: 1 });
    expect(sent[0].body).not.toHaveProperty('scenario_ids');
    expect(created).toMatchObject({ environment_id: env, trials: 1, scenario_count: SUITE - 1 });

    // Check 3: the run job selects every seeded scenario but the unticked one.
    const jobs = await probe.pg<{ keys: string[] | null }>(
      `SELECT payload->'metadata'->'selected_scenario_keys' AS keys
         FROM simulate_hosted_harness_job WHERE id = $1 AND organization_id = $2`,
      [created.job_id, actor.organizationId]);
    expect(jobs).toHaveLength(1);
    expect([...(jobs[0].keys ?? [])].sort()).toEqual(seed.scenarioKeys.filter((key) => key !== leftOut).sort());
  },
);
