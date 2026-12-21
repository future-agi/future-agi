import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedUnfinishedRunsJourney } from '../../lib/simulate-seed';

const UI_READY = 60_000;

interface UnfinishedReasonItem {
  reason: string;
  count: number;
}

interface UnfinishedSummary {
  count: number;
  total: number;
  reasons: UnfinishedReasonItem[];
  resumable: boolean;
}

interface ExecutionsPage {
  results: {
    id: string;
    status: string;
    unfinished: UnfinishedSummary | null;
  }[];
}

const STOPPED_ARIA =
  '1 of 2 calls did not finish. · 1 stopped when the run was stopped. Resume them or run again. Click to open the run.';
const COMPLETED_ARIA =
  '1 of 2 calls did not finish. · 1 ended by a platform error. Resume them or run again. Click to open the run.';

test('SIM-E2E-065: the Runs table flags runs with unfinished calls by reason, explains them on hover, and opens the run on click', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-065',
    area: 'simulate',
    userGoal:
      'A developer opens the Runs tab, sees warning flags with per-reason icons on every settled run with unfinished calls (stopped or completed with a lost result), reads the reason and next step on hover, and clicks the flag to open the run',
    steps: [
      'seed an environment with two settled runs: one CANCELED (user_canceled) run with one passed and one skipped call, and one COMPLETED run with one passed call and one result_not_received errored call',
      'read GET /simulate/run-tests/{id}/executions/ and verify unfinished counts, reasons, and resumable flags',
      'open the Runs tab and locate both unfinished-calls flags by their aria-labels',
      'hover the stopped run flag and read its tooltip text',
      'click the stopped run flag to open the run page and verify the Resume action is shown',
    ],
    backendChecks: [
      'GET /simulate/run-tests/{id}/executions/ returns unfinished={count:1, total:2, reasons:[{reason:"stopped", count:1}], resumable:true} for the stopped run',
      'GET /simulate/run-tests/{id}/executions/ returns unfinished={count:1, total:2, reasons:[{reason:"platform_error", count:1}], resumable:true} for the completed run with result_not_received',
    ],
    browserChecks: [
      'both run rows display their unfinished-calls flag button with the full accessible label',
      'hovering the stopped run flag opens the tooltip naming "1 of 2 calls did not finish", "stopped when the run was stopped", and "Resume them or run again."',
      'clicking the stopped run flag opens the run detail page showing the Resume button',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(300_000);
  const seed = seedUnfinishedRunsJourney({
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  await testInfo.attach('unfinished-runs-seed', {
    contentType: 'application/json',
    body: JSON.stringify(seed),
  });

  await test.step('api: executions list reports unfinished counts, reasons, and resumable flags', async () => {
    const listing = await actor.api.get<ExecutionsPage>(
      `/simulate/run-tests/${seed.runTestId}/executions/`,
    );
    const byId = Object.fromEntries(listing.results.map((row) => [row.id, row]));
    expect(byId[seed.stoppedExecutionId]?.unfinished).toEqual({
      count: 1,
      total: 2,
      reasons: [{ reason: 'stopped', count: 1 }],
      resumable: true,
    });
    expect(byId[seed.completedExecutionId]?.unfinished).toEqual({
      count: 1,
      total: 2,
      reasons: [{ reason: 'platform_error', count: 1 }],
      resumable: true,
    });
  });

  await test.step('ui: Runs tab shows both unfinished-calls flags', async () => {
    await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=runs`);
    await expect(page.getByRole('button', { name: STOPPED_ARIA })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: COMPLETED_ARIA })).toBeVisible({ timeout: UI_READY });
  });

  await test.step('ui: hovering the stopped flag explains what did not finish and how to resume', async () => {
    const stoppedFlag = page.getByRole('button', { name: STOPPED_ARIA });
    await stoppedFlag.hover();
    const tooltip = page.getByRole('tooltip');
    await expect(tooltip).toContainText('1 of 2 calls did not finish', { timeout: UI_READY });
    await expect(tooltip).toContainText('stopped when the run was stopped');
    await expect(tooltip).toContainText('Resume them or run again.');
  });

  await test.step('ui: clicking the stopped flag opens the run page showing Resume', async () => {
    const stoppedFlag = page.getByRole('button', { name: STOPPED_ARIA });
    await stoppedFlag.click();
    await expect(page).toHaveURL(
      new RegExp(`/dashboard/simulate/environments/${seed.environmentId}/runs/${seed.runTestId}/${seed.stoppedExecutionId}`),
      { timeout: UI_READY },
    );
    await expect(page.getByRole('button', { name: 'Resume', exact: true })).toBeVisible({
      timeout: UI_READY,
    });
  });
});
