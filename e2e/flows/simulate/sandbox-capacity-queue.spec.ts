import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedSandboxCapacityQueueJourney } from '../../lib/simulate-seed';

const UI_READY = 60_000;
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const RUNS_TAB = /^Runs\b/;
const BACK_BUTTON = 'Back';
const STOP_BUTTON = 'Stop simulation';
const STOP_CONFIRM = 'Stop run';

interface CapacityQueue {
  state: string;
  position: number | null;
  reason: string | null;
  max_wait_seconds: number;
  wait_exceeded: boolean;
}

interface CallsPage {
  execution: {
    id: string;
    status: string;
    capacity_queue: CapacityQueue | null;
  };
}

interface ExecutionsPage {
  results: {
    id: string;
    status: string;
    capacity_queue: CapacityQueue | null;
  }[];
}

interface JobRow {
  state: string;
}

interface SlotRow {
  state: string;
  release_reason: string;
}

interface CountRow {
  count: string;
}

test(
  'SIM-E2E-102: waiting hosted runs show Waiting for capacity with queue position, and stopping while waiting releases the slot without creating a sandbox',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-102',
      area: 'simulate',
      userGoal:
        'A developer signs in, navigates to an environment with queued runs, sees Waiting for capacity with ordinal queue position, and stops a waiting run before any sandbox starts',
      steps: [
        'seed an environment with two hosted runs waiting in the org capacity queue',
        'verify the calls and executions APIs serve capacity_queue positions 1 and 2',
        'sign in on the sign-in page and navigate via sidebar Environments -> search -> environment -> Runs tab',
        'verify both waiting runs display Waiting for capacity · 1st/2nd in line in the Runs tab',
        'open Run 2 from the Runs tab and verify the status chip, org capacity notice, and Stop button',
        'return to the Runs tab, open Run 1, and click Stop simulation then Stop run',
        'verify Run 1 cancels inline with zero attempts created, its slot is released, and Run 2 advances to 1st in line in API and UI',
      ],
      backendChecks: [
        'the calls API and runs list serve capacity_queue with state waiting_for_capacity and ordinal positions 1 and 2',
        'stopping Run 1 settles its hosted job to canceled with zero attempts and marks its SandboxSlot released',
        'Run 2 advances from position 2 to position 1',
      ],
      browserChecks: [
        'the Runs tab shows Waiting for capacity · 1st in line for Run 1 and Waiting for capacity · 2nd in line for Run 2',
        'Run 2 detail page shows Waiting for capacity · 2nd in line and the capacity notice before cancellation',
        'after stopping Run 1, Run 2 updates to Waiting for capacity · 1st in line in the Runs tab and detail header',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(540_000);
    const seed = seedSandboxCapacityQueueJourney({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    await testInfo.attach('sandbox-capacity-queue-seed', {
      contentType: 'application/json',
      body: JSON.stringify(seed),
    });

    await test.step('api: calls and runs endpoints expose capacity_queue positions 1 and 2', async () => {
      const first = await actor.api.get<CallsPage>(
        `/simulate/v3/test-executions/${seed.firstExecutionId}/calls/`,
      );
      const second = await actor.api.get<CallsPage>(
        `/simulate/v3/test-executions/${seed.secondExecutionId}/calls/`,
      );
      expect(first.execution.capacity_queue?.state).toBe('waiting_for_capacity');
      expect(first.execution.capacity_queue?.position).toBe(1);
      expect(first.execution.capacity_queue?.max_wait_seconds).toBeGreaterThan(0);
      expect(first.execution.capacity_queue?.wait_exceeded).toBe(false);
      expect(second.execution.capacity_queue?.state).toBe('waiting_for_capacity');
      expect(second.execution.capacity_queue?.position).toBe(2);
      expect(second.execution.capacity_queue?.max_wait_seconds).toBeGreaterThan(0);
      expect(second.execution.capacity_queue?.wait_exceeded).toBe(false);

      const listing = await actor.api.get<ExecutionsPage>(
        `/simulate/run-tests/${seed.runTestId}/executions/`,
      );
      const byId = Object.fromEntries(
        listing.results.map((row) => [row.id, row.capacity_queue?.position ?? null]),
      );
      expect([byId[seed.firstExecutionId], byId[seed.secondExecutionId]]).toEqual([1, 2]);
    });

    await test.step('ui: sign in and open the seeded environment Runs tab', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(seed.envName, { timeout: UI_READY });
      await page
        .getByRole('row')
        .filter({ hasText: seed.envName })
        .getByText(seed.envName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
      await page.getByRole('tab', { name: RUNS_TAB }).click({ timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    await test.step('ui: Runs tab shows both waiting runs with queue positions', async () => {
      const firstRow = page.getByRole('row').filter({ has: page.getByText(/^Run 1\b/) });
      const secondRow = page.getByRole('row').filter({ has: page.getByText(/^Run 2\b/) });
      await expect(
        firstRow.getByText('Waiting for capacity · 1st in line', { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(
        secondRow.getByText('Waiting for capacity · 2nd in line', { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    });

    await test.step('ui: open Run 2 detail page and verify status chip, notice, and Stop button', async () => {
      const secondRow = page.getByRole('row').filter({ has: page.getByText(/^Run 2\b/) });
      await secondRow.getByText(/^Run 2\b/).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        new RegExp(`/runs/${seed.runTestId}/${seed.secondExecutionId}\\b`),
        { timeout: UI_READY },
      );
      await expect(
        page.getByText('Waiting for capacity · 2nd in line', { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId('run-capacity-queue-notice')).toContainText(
        'Waiting for capacity — 2nd in line for your organization.',
      );
      await expect(
        page.getByRole('button', { name: STOP_BUTTON }),
      ).toBeVisible({ timeout: UI_READY });
    });

    await test.step('ui: return to Runs tab, open Run 1, and stop it while waiting', async () => {
      await page.getByRole('button', { name: BACK_BUTTON, exact: true }).click({ timeout: UI_READY });
      const firstRow = page.getByRole('row').filter({ has: page.getByText(/^Run 1\b/) });
      await firstRow.getByText(/^Run 1\b/).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        new RegExp(`/runs/${seed.runTestId}/${seed.firstExecutionId}\\b`),
        { timeout: UI_READY },
      );
      await page.getByRole('button', { name: STOP_BUTTON }).click({ timeout: UI_READY });
      await page.getByRole('button', { name: STOP_CONFIRM, exact: true }).click({ timeout: UI_READY });
    });

    await test.step('storage + api: Run 1 is canceled with zero attempts, its slot released, and Run 2 is now 1st in line', async () => {
      await expect
        .poll(async () => {
          const rows = await probe.pg<JobRow>(
            'SELECT state FROM simulate_hosted_harness_job WHERE id = $1 AND organization_id = $2',
            [seed.firstJobId, actor.organizationId],
          );
          return rows[0]?.state ?? null;
        }, { timeout: UI_READY })
        .toBe('canceled');

      const attempts = await probe.pg<CountRow>(
        'SELECT COUNT(*)::text AS count FROM simulate_hosted_harness_attempt WHERE job_id = $1',
        [seed.firstJobId],
      );
      expect(Number(attempts[0]?.count ?? -1)).toBe(0);

      const slots = await probe.pg<SlotRow>(
        'SELECT state, release_reason FROM simulate_sandbox_slot WHERE id = $1 AND organization_id = $2',
        [seed.firstSlotId, actor.organizationId],
      );
      expect(slots[0]?.state).toBe('released');

      const second = await actor.api.get<CallsPage>(
        `/simulate/v3/test-executions/${seed.secondExecutionId}/calls/`,
      );
      expect(second.execution.capacity_queue?.position).toBe(1);
    });

    await test.step('ui: return to Runs tab and open Run 2 to confirm it moved up to 1st in line', async () => {
      await page.getByRole('button', { name: BACK_BUTTON, exact: true }).click({ timeout: UI_READY });
      const secondRow = page.getByRole('row').filter({ has: page.getByText(/^Run 2\b/) });
      await expect(
        secondRow.getByText('Waiting for capacity · 1st in line', { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await secondRow.getByText(/^Run 2\b/).click({ timeout: UI_READY });
      await expect(
        page.getByText('Waiting for capacity · 1st in line', { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    });
  },
);
