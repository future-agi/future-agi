import type { Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - The tag's look, the tip and the refused add's snackbar: run/__tests__/PlanFactRows.test.tsx.
// - Which evals a build suggests and the server's checks on an add: simulate/tests (harness_eval_suggestions).

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Routes, pinned from frontend/src/api/simulate-environments/harnessEnvironments.js (environmentPath,
// environmentEvaluationsPath, environmentRunPath).
const ENVIRONMENT = (env: string) => `/simulate/api/harness-environments/${env}/`;
const EVALUATIONS = (env: string) => `${ENVIRONMENT(env)}evaluations/`;
const RUN = (env: string) => `${ENVIRONMENT(env)}run/`;
// The run plan's readiness read, pinned from frontend/src/api/simulate-environments/readiness.js (capabilitiesPath).
// A named selection reads it with a POST body; the plan reads it again when the add's job update is pushed.
const READINESS = (env: string) => `${ENVIRONMENT(env)}capabilities/`;
// Catalog evals offered for the seed's voice environment: tagged Conversation or Voice and asking only for the
// conversation (futureagi/model_hub/system_evals/agent/*.yaml; simulate/services/harness_evals.py offered_templates).
const PICKED = 'conversation_coherence';
const LEFT = 'customer_agent_loop_detection';
// Copy, pinned from run/readiness/readiness.constants.js (RUN_PLAN_COPY.addSuggested) and the selection bar
// (see run-all-but-unticked.spec.ts): "Run simulation (N)" is named "<n> scenarios × <k> repeat · ~<t>".
const addSuggested = (name: string) => `Add ${name}`;
const RUN_SELECTED = /^\d+ scenarios? × \d+ repeats?/;
const DIALOG_TITLE = 'Run plan';

interface Suggested { name: string; required: boolean; pass_threshold: number }
interface Detail { evaluations: { selected: { name: string }[]; suggested: Suggested[] } }

test(
  'SIM-E2E-098: a person about to run an environment adds one of its suggested evaluations from the run plan',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-098',
      area: 'simulate',
      userGoal:
        'A person about to run an environment sees the evaluations its build suggests in the run plan and adds one with a click, without leaving the plan',
      steps: [
        'seed a built environment whose build suggests two catalog evaluations (e2e/lib/harness_environment_seed.py)',
        'open the environment\'s Scenarios tab, select every scenario and choose Run simulation in the selection bar, which opens the run plan',
        'in the Evaluations row, read both suggestions as Add tags',
        'click one suggestion',
        'close the plan and open the Evaluations tab',
      ],
      backendChecks: [
        'the click sends one POST to evaluations/ with the suggestion\'s name, required and pass_threshold as the detail suggests them, answered 201, and starts no run',
        'simulate_eval_config holds exactly the clicked evaluation for the environment\'s run test',
        'the environment detail lists the clicked evaluation under selected and only the other one under suggested',
      ],
      browserChecks: [
        'the plan shows the clicked evaluation as added with no Add on it and still offers the other one; the Evaluations tab counts one added evaluation, the clicked one',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Seeding (one container exec), a page load, the table's selection, the plan, the add and the tab.
    test.setTimeout(300_000);
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      suggestedEvals: [PICKED, LEFT],
    });
    const env = seed.environmentId;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify(seed) });

    const before = await actor.api.get<Detail>(ENVIRONMENT(env));
    expect(before.evaluations.selected).toEqual([]);
    expect(before.evaluations.suggested.map((one) => one.name).sort()).toEqual([PICKED, LEFT].sort());
    const picked = before.evaluations.suggested.find((one) => one.name === PICKED)!;

    await test.step('open the run plan from the table', async () => {
      await page.goto(`/dashboard/simulate/environments/${env}?tab=scenarios`);
      await expect(page.getByRole('row', { name: `Open ${seed.scenarioKeys[0]}`, exact: true }))
        .toBeVisible({ timeout: UI_READY });
      // The header checkbox has no name of its own: it is the select column's header cell.
      await page.locator('table thead').getByRole('checkbox').first().check({ timeout: UI_READY });
      await page.getByRole('button', { name: RUN_SELECTED }).click({ timeout: UI_READY });
    });
    const dialog = page.getByRole('complementary', { name: DIALOG_TITLE });
    const row = dialog.getByTestId('run-evaluations');
    await expect(row.getByRole('button', { name: addSuggested(PICKED) })).toBeVisible({ timeout: UI_READY });
    await expect(row.getByRole('button', { name: addSuggested(LEFT) })).toBeVisible({ timeout: UI_READY });
    await expect(row.getByText('None added')).toHaveCount(0);

    // Check 1 records every mutating simulate request from the click to its answer. The readiness POST is a read.
    const sent: { method: string; path: string; body: unknown }[] = [];
    const record = (request: Request) => {
      if (request.method() !== 'GET' && request.url().includes('/simulate/')
        && new URL(request.url()).pathname !== READINESS(env)) {
        sent.push({ method: request.method(), path: new URL(request.url()).pathname, body: request.postDataJSON() });
      }
    };
    await test.step('add the suggestion from the plan', async () => {
      page.on('request', record);
      const answered = page.waitForResponse((r) => new URL(r.url()).pathname === EVALUATIONS(env)
        && r.request().method() === 'POST', { timeout: UI_READY });
      await row.getByRole('button', { name: addSuggested(PICKED) }).click({ timeout: UI_READY });
      expect((await answered).status()).toBe(201);
      await expect(row.getByRole('button', { name: addSuggested(PICKED) })).toHaveCount(0, { timeout: UI_READY });
      page.off('request', record);
    });

    // Check 1.
    expect(sent.map((one) => `${one.method} ${one.path}`)).toEqual([`POST ${EVALUATIONS(env)}`]);
    expect(sent[0].body).toEqual({ name: PICKED, required: picked.required, pass_threshold: picked.pass_threshold });
    expect(sent.some((one) => one.path === RUN(env))).toBe(false);

    // Check 2: the bound row, read through the environment's own run test.
    const bound = await probe.pg<{ name: string }>(
      `SELECT t.name FROM simulate_eval_config c
         JOIN model_hub_evaltemplate t ON t.id = c.eval_template_id
         JOIN simulate_hosted_harness_job j ON j.run_test_id = c.run_test_id
        WHERE j.id = $1 AND j.organization_id = $2 AND c.deleted = false`,
      [env, actor.organizationId]);
    expect(bound.map((one) => one.name)).toEqual([PICKED]);

    // Check 3.
    const after = await actor.api.get<Detail>(ENVIRONMENT(env));
    expect(after.evaluations.selected.map((one) => one.name)).toEqual([PICKED]);
    expect(after.evaluations.suggested.map((one) => one.name)).toEqual([LEFT]);

    // Browser check: the plan (scoped to the added chip), then the Evaluations tab.
    await expect(row.locator('.MuiChip-label').getByText(PICKED, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(row.getByRole('button', { name: addSuggested(LEFT) })).toBeVisible({ timeout: UI_READY });
    await dialog.getByRole('button', { name: 'Cancel' }).click({ timeout: UI_READY });
    await page.getByRole('tab', { name: /^Evaluations/ }).click({ timeout: UI_READY });
    await expect(page.getByText(/^Added evaluations \(1\)$/)).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(PICKED, { exact: true })).toBeVisible({ timeout: UI_READY });
  },
);
