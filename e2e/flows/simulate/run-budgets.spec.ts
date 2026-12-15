import type { Request } from '@playwright/test';
import { test, expect } from '../../lib/cloud-billing-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment, seedRunBudgetsData } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - Mid-run gate stopping on pending eval hold (Option A), org-allowance vs run-limit
//   refusal, and late-usage webhook finalization: simulate/tests/test_run_budgets.py.
// - Member read-only Settings view, pricing_unavailable / no_price / billing_off states,
//   and org-allowance StoppedAtLimitBanner variant: Vitest suites under
//   frontend/src/sections/settings/UsageSummaryV2/__tests__/SimulationRunLimitCard.test.tsx
//   and frontend/src/sections/simulate/environments/workspace/{run,runs/detail}/__tests__/.
// - What a newly started run does after 202: the E2E stack starts no live simulation runner
//   (see run-a-split.spec.ts), so the flow asserts up to the persisted `max_credits` on
//   `simulate_hosted_harness_job` and uses seeded finalized/stopped runs for the run page.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one.
// 1. drop `PUT /simulate/api/run-policy/` persistence in SimulationRunLimitCard.tsx:
//    `simulate_run_policy.max_run_credits` stays null instead of 130.
// 2. re-add run-cost-estimate or run-cost-unavailable-reason in RunCostSection.tsx:
//    the Run dialog renders an estimate or unavailable-reason element instead of omitting it.
// 3. drop `max_credits` from `runHarnessEnvironment` in harnessEnvironments.js:
//    the POST /run/ body omits `max_credits` and `simulate_hosted_harness_job.max_credits` is null.
// 4. drop the Q5 late-usage row or by_action breakdown in RunCostDrawer.tsx:
//    the Cost drawer misses "Adjusted · late usage" or the Simulation/Evaluating rows.
// 5. drop the `usage_exhausted` branch in traceTable.constants.js / traceRowCells.jsx:
//    the results table renders raw "usage_exhausted" or "Failed" instead of "Not started".

const UI_READY = 60_000;
const ENVIRONMENTS = '/simulate/api/harness-environments';
const RUN_POLICY = '/simulate/api/run-policy/';
const RUN = (env: string) => `${ENVIRONMENTS}/${env}/run/`;

const RUN_BUTTON = 'Run simulation';
const RUN_HERE = /^Run here/;
const DIALOG_TITLE = 'Run plan';
const RUN_ACTION = /^Run( anyway| \d+ scenarios?)?$/;

interface RunCreated {
  environment_id: string;
  job_id: string;
  run_test_id: string;
  test_execution_id: string;
  scenario_count: number;
  trials: number;
}

test(
  'SIM-E2E-070: an admin sets a workspace per-run credit limit, runs with a cap, and inspects a stopped run\'s cost breakdown',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-070',
      area: 'simulate',
      userGoal:
        'A workspace admin caps simulation runs at 130 credits in Billing › Advanced limits, sees the Stop at default and cap enforcement in the Run dialog without a cost estimate, starts a capped run at 100 credits, and inspects a stopped run\'s header cost, Cost drawer (including late usage), Stopped at limit banner, and Not started calls',
      steps: [
        'seed a new environment with 2 scenarios (no prior runs) and a second environment with 6 scenarios, 2 finalized basis runs (90 and 150 credits), and 1 stopped-at-limit run (124 credits final with +4 late-usage adjustment and 2 usage_exhausted calls)',
        'open Settings -> Billing › Advanced limits, set Max credits per run to 130, and save',
        'open the new environment, open Run simulation -> Run here, and verify Stop at prefills 130 (max 130) with no cost estimate shown',
        'open the history environment, open Run simulation -> Run here, test entering 200 credits (above the 130 workspace cap), then lower to 100 credits and start the run',
        'open the seeded stopped-at-limit run, read the header cost, open the Cost drawer, inspect By action, Adjustments (late usage), Not in the total, and Not counted toward the limit, close the drawer, inspect the Stopped at limit banner and its raise-limit validation, and inspect the results table for Not started calls',
      ],
      backendChecks: [
        'PUT /simulate/api/run-policy/ answers 200 with max_run_credits: 130 and persists 130 in simulate_run_policy for the workspace',
        'POST /simulate/api/harness-environments/<id>/run/ sends max_credits: 100, answers 202, and persists max_credits = 100 on simulate_hosted_harness_job',
      ],
      browserChecks: [
        'Billing › Advanced limits renders the Simulation limits card and saves Max credits per run = 130',
        'the new environment\'s Run dialog omits any cost estimate/unavailable reason and prefills Stop at with 130 (max 130)',
        'the history environment\'s Run dialog omits any cost estimate, reads "Covers ~5 of 6 calls" at 130, refuses 200 with "Cannot exceed the workspace maximum of 130 credits per run." while disabling Run, and reads "Covers ~4 of 6 calls" at 100',
        'the stopped run header reads "124 credits · final", the Cost drawer shows Simulation (96), Evaluating (28), Finalized (120), Adjusted · late usage (+4), Not started (2 calls · limit reached · not charged), and Not counted toward the limit',
        'the Stopped at limit banner reads "Stopped at limit · 2 calls not started, not charged" with "Raise limit and continue", and the results table renders "Not started" with zero raw "usage_exhausted" codes',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(300_000);

    const envNoHistory = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 1,
    });
    const envWithHistory = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 3,
      lookups: 3,
    });
    const seededRuns = seedRunBudgetsData({ environmentId: envWithHistory.environmentId });
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({ envNoHistory, envWithHistory, seededRuns }),
    });

    await test.step('set Max credits per run = 130 in Settings -> Billing › Advanced limits', async () => {
      await page.goto('/dashboard/settings/billing', { waitUntil: 'domcontentloaded' });
      const advancedToggle = page.getByTestId('advanced-limits-toggle');
      await expect(advancedToggle).toBeVisible({ timeout: UI_READY });
      if ((await advancedToggle.getAttribute('aria-expanded')) !== 'true') {
        await advancedToggle.click();
      }
      const card = page.getByTestId('simulation-run-limit-card');
      await expect(card).toBeVisible({ timeout: UI_READY });
      await expect(card.getByText('Simulation limits', { exact: true })).toBeVisible();
      await expect(card.getByText("Members can lower a run's limit, never raise it.")).toBeVisible();

      const input = card.getByRole('textbox', { name: 'Max credits per run' });
      await input.fill('130');
      const saved = page.waitForResponse(
        (r) => r.url().endsWith(RUN_POLICY) && r.request().method() === 'PUT',
        { timeout: UI_READY },
      );
      await card.getByRole('button', { name: 'Save' }).click();
      const response = await saved;
      expect(response.status()).toBe(200);
      expect(await response.json()).toMatchObject({
        max_run_credits: 130,
        can_edit: true,
        billing_active: true,
      });

      const policyRows = await probe.pg<{ max_run_credits: number | null }>(
        `SELECT max_run_credits FROM simulate_run_policy WHERE workspace_id = $1`,
        [actor.workspaceId],
      );
      expect(policyRows).toEqual([{ max_run_credits: 130 }]);
    });

    const dialog = page.getByRole('complementary', { name: DIALOG_TITLE });

    await test.step('verify no cost estimate and workspace default cap on a new environment', async () => {
      await page.goto(`/dashboard/simulate/environments/${envNoHistory.environmentId}`);
      await page.getByRole('button', { name: RUN_BUTTON }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: RUN_HERE }).click({ timeout: UI_READY });
      await expect(dialog).toBeVisible({ timeout: UI_READY });

      const stopAt = dialog.getByRole('textbox', { name: 'Stop at credits' });
      await expect(stopAt).toHaveValue('130', { timeout: UI_READY });
      await expect(dialog.getByTestId('run-cost-max-allowed')).toHaveText('max 130 ($1.30)');
      await expect(dialog.getByTestId('run-cost-unavailable-reason')).toHaveCount(0);
      await expect(dialog.getByTestId('run-cost-estimate')).toHaveCount(0);
    });

    const created = await test.step('verify cap refusal and starting a run at 100 credits', async () => {
      await page.goto(`/dashboard/simulate/environments/${envWithHistory.environmentId}`);
      await page.getByRole('button', { name: RUN_BUTTON }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: RUN_HERE }).click({ timeout: UI_READY });
      await expect(dialog).toBeVisible({ timeout: UI_READY });

      const stopAt = dialog.getByRole('textbox', { name: 'Stop at credits' });
      await expect(stopAt).toHaveValue('130', { timeout: UI_READY });
      await expect(dialog.getByTestId('run-cost-covers')).toHaveText('Covers ~5 of 6 calls');
      await expect(dialog.getByTestId('run-cost-estimate')).toHaveCount(0);

      const runButton = dialog.getByRole('button', { name: RUN_ACTION });

      // Exceeding workspace policy disables Run and shows plain-English refusal.
      await stopAt.fill('200');
      await expect(dialog.getByTestId('run-cost-error')).toContainText(
        'Cannot exceed the workspace maximum of 130 credits per run.',
      );
      await expect(runButton).toBeDisabled();

      // Lowering below the workspace max re-enables Run and sends max_credits: 100.
      await stopAt.fill('100');
      await expect(dialog.getByTestId('run-cost-error')).toBeHidden();
      await expect(dialog.getByTestId('run-cost-covers')).toHaveText('Covers ~4 of 6 calls');
      await expect(runButton).toBeEnabled({ timeout: UI_READY });

      const sent: { method: string; path: string; body: unknown }[] = [];
      const record = (request: Request) => {
        if (request.method() !== 'GET' && request.url().includes('/simulate/')) {
          sent.push({
            method: request.method(),
            path: new URL(request.url()).pathname,
            body: request.postDataJSON(),
          });
        }
      };
      page.on('request', record);
      const answered = page.waitForResponse(
        (r) => r.url().endsWith(RUN(envWithHistory.environmentId)) && r.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await runButton.click();
      const response = await answered;
      page.off('request', record);
      expect(response.status()).toBe(202);
      const body = (await response.json()) as RunCreated;

      expect(sent.map((s) => `${s.method} ${s.path}`)).toEqual([
        `POST ${RUN(envWithHistory.environmentId)}`,
      ]);
      expect(sent[0].body).toMatchObject({ trials: 1, max_credits: 100 });

      const jobs = await probe.pg<{ max_credits: number | null }>(
        `SELECT max_credits FROM simulate_hosted_harness_job WHERE id = $1 AND organization_id = $2`,
        [body.job_id, actor.organizationId],
      );
      expect(jobs).toEqual([{ max_credits: 100 }]);
      return body;
    });
    await testInfo.attach('created-run', {
      contentType: 'application/json',
      body: JSON.stringify(created),
    });

    await test.step('inspect stopped run header, Cost drawer (with late usage), banner, and Not started calls', async () => {
      await page.goto(
        `/dashboard/simulate/environments/${envWithHistory.environmentId}/runs/${seededRuns.stoppedRunTestId}/${seededRuns.stoppedTestExecutionId}`,
      );

      const costTrigger = page.getByTestId('run-header-cost');
      await expect(costTrigger).toContainText('124 credits · final', { timeout: UI_READY });

      const banner = page.getByTestId('stopped-at-limit-banner');
      await expect(banner).toBeVisible({ timeout: UI_READY });
      await expect(banner).toContainText('Stopped at limit · 2 calls not started, not charged');
      await expect(banner.getByRole('button', { name: 'Raise limit and continue' })).toBeVisible();

      // Open Cost drawer and inspect full breakdown + Q5 late usage adjustment.
      await costTrigger.click();
      const drawer = page.getByTestId('run-cost-drawer');
      await expect(drawer).toBeVisible({ timeout: UI_READY });
      await expect(drawer.getByTestId('run-cost-drawer-total')).toHaveText('124 credits');
      await expect(drawer.getByTestId('run-cost-action-simulation')).toContainText('96');
      await expect(drawer.getByTestId('run-cost-action-evaluations')).toContainText('28');
      await expect(drawer.getByTestId('run-cost-late-usage-row')).toContainText(
        'Adjusted · late usage',
      );
      await expect(drawer.getByTestId('run-cost-late-usage-row')).toContainText('+4');
      await expect(drawer.getByTestId('run-cost-not-in-total')).toContainText(
        '2 calls · limit reached · not charged',
      );
      await expect(drawer.getByTestId('run-cost-uncounted')).toBeVisible();

      // Close drawer via Escape and verify raise-limit inline validation.
      await page.keyboard.press('Escape');
      await expect(drawer).toBeHidden();

      await banner.getByRole('button', { name: 'Raise limit and continue' }).click();
      const raiseInput = banner.getByRole('textbox', { name: 'New credit limit' });
      await raiseInput.fill('120');
      await expect(banner).toContainText('Must be above 124 credits already used.');
      await raiseInput.fill('200');
      await expect(banner).toContainText(
        'Cannot exceed the workspace maximum of 130 credits per run.',
      );
      await banner.getByRole('button', { name: 'Cancel' }).click();

      // Expand grouped rows and verify results table shows Not started (never raw usage_exhausted).
      await page.getByRole('checkbox', { name: /Expand all/ }).click({ timeout: UI_READY });
      await expect(page.getByText('Not started', { exact: true }).first()).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByText('Not charged', { exact: true }).first()).toBeVisible({
        timeout: UI_READY,
      });
      await expect(page.getByText('usage_exhausted')).toHaveCount(0);
    });
  },
);
