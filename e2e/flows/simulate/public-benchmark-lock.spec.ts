import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

const STANDALONE = process.env.E2E_STACK === 'standalone';
const UI_READY = 60_000;
const IMPORTS = '/simulate/api/harness-benchmarks/imports/';
const TASKS = ['bfcl-simple-1', 'bfcl-simple-kf'];
const DIGEST = /^sha256:[0-9a-f]{64}$/;

// Tables, pinned from futureagi/simulate/models/harness_benchmark.py and harness_release.py.
const IMPORT_TABLE = 'simulate_harness_benchmark_import';
const ENV_RELEASE_TABLE = 'simulate_harness_environment_release';
const SUITE_RELEASE_TABLE = 'simulate_harness_suite_release';

// Copy, pinned from frontend/src/sections/simulate/environments/workspace/overview/BenchmarkReleaseCard.jsx
// and the workspace error states in workspace/workspace.constants.js.
const RELEASE_CARD_SUBTITLE = 'Public benchmark release · scored by its own grader';
const WORKSPACE_ERROR_TITLES = [
  'Environment not found',
  'Couldn’t load this environment',
  'Couldn’t load this environment’s details',
  'This environment couldn’t be displayed',
];

interface LockedRelease {
  release_id: string;
  environment_release_id: string;
  environment_release_digest: string;
  suite_release_id: string;
  suite_release_digest: string;
  environment_id: string | null;
}

interface ImportDetail {
  id: string;
  name: string;
  release_id: string;
  parity_job_id: string | null;
  parity_job_status?: string | null;
  lock_job_id: string | null;
  job_failure?: { code: string; message?: string } | null;
  environment_id: string | null;
  locked_release: LockedRelease | null;
}
// HostedHarnessJob.State: the states a parity job ends in without a report.
const PARITY_ENDED = ['failed', 'canceled'];

// Only the sandbox command and its output files are simulated. Both worker jobs,
// report and archive validation, release registration, and UI polling are live.
test.skip(STANDALONE, 'Benchmark jobs require the simulation runner and mock sandbox');

test(
  'SIM-E2E-097: an author checks parity for a public benchmark subset and locks the matched release',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-097', area: 'simulate',
      userGoal: 'Import two tasks from a public benchmark, verify the reference outcomes, and open their locked environment',
      steps: [
        'Select BFCL v3 · Simple and choose two named tasks, including the known failure',
        'Run the parity check and continue when the reference outcomes match',
        'Lock the release and open the resulting environment',
      ],
      browserChecks: [
        'Step 3 shows Matched with Lock release enabled; sealing opens the workspace for the locked import’s environment ID',
        'The workspace shows the locked environment’s name, the Locked badge, and the benchmark release card with the import’s release ID, and no not-found or load-error state',
      ],
      backendChecks: [
        'The parity job completes with a matched report for the selected revision, including the known failure',
        'The seal job completes; the locked import references digested environment and suite releases',
        'Each reported release ID and digest equals the stored environment or suite release row it names, the suite release belongs to that environment release, and the two digests differ',
      ],
    }),
  },
  async ({ page, actor, probe }) => {
    test.setTimeout(300_000);
    const dialog = page.getByRole('dialog');
    const button = (name: string) => dialog.getByRole('button', { name, exact: true });

    await test.step('ui: choose the benchmark and its two tasks', async () => {
      await page.goto('/dashboard/simulate/environments');
      await page.getByRole('button', { name: 'Import benchmark', exact: true }).click({ timeout: UI_READY });
      await dialog.getByRole('radio', { name: 'Select BFCL v3 · Simple', exact: true }).check({ timeout: UI_READY });
      await button('Continue').click();
      await dialog.getByRole('radio', { name: 'Subset of tasks', exact: true }).check();
      for (const task of TASKS) await dialog.getByRole('checkbox', { name: task, exact: true }).check();
    });

    const parity = await test.step('ui: run the check and read the matched verdict', async () => {
      const [response] = await Promise.all([
        page.waitForResponse(res => new URL(res.url()).pathname.endsWith('/parity-check/') &&
          res.request().method() === 'POST', { timeout: UI_READY }),
        button('Continue to check').click(),
      ]);
      expect(response.status()).toBe(202);
      const dispatched = await response.json() as ImportDetail;
      expect(dispatched.parity_job_id).toBeTruthy();
      // The parity job, read through the import: a job that ended without a report, or an import
      // holding a job failure, never shows Matched, so stop at once and name its failure code.
      await expect.poll(async () => {
        const read = await actor.api.get<ImportDetail>(`${IMPORTS}${dispatched.id}/`);
        if (PARITY_ENDED.includes(read.parity_job_status ?? '') || read.job_failure) {
          throw new Error(`parity job ${read.parity_job_id} ${read.parity_job_status}: ${read.job_failure?.code ?? 'no failure code'}`);
        }
        return read.parity_job_status;
      }, POLL.ASYNC_JOB).toBe('completed');
      await expect(dialog.getByText('Matched', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(button('Lock release')).toBeEnabled({ timeout: UI_READY });
      return dispatched;
    });
    const detail = `${IMPORTS}${parity.id}/`;
    await test.step('api: parity passed for this import and its known failure', async () => {
      expect(await actor.api.get<ImportDetail>(detail)).toMatchObject({
        id: parity.id, benchmark_id: 'bfcl-v3-simple', upstream_revision: 'bfcl-v3.0',
        selected_task_ids: TASKS, status: 'parity_passed', parity_matched: true,
        parity_job_id: parity.parity_job_id, parity_job_status: 'completed', job_failure: null,
        parity: { is_matched: true, total: 2, matched: 2, known_failure_task: TASKS[1], known_failure_matched: true },
      });
    });

    const lock = await test.step('ui: lock the matched release', async () => {
      const [response] = await Promise.all([
        page.waitForResponse(res => new URL(res.url()).pathname === `${detail}lock/` &&
          res.request().method() === 'POST', { timeout: UI_READY }),
        button('Lock release').click(),
      ]);
      expect(response.status()).toBe(202);
      const dispatched = await response.json() as ImportDetail;
      expect(dispatched.id).toBe(parity.id);
      expect(dispatched.lock_job_id).toBeTruthy();
      expect(dispatched.lock_job_id).not.toBe(parity.parity_job_id);
      return dispatched;
    });

    const locked = await test.step('api: sealing completes with distinct environment and suite releases', async () => {
      await expect.poll(() => actor.api.get<ImportDetail>(detail), POLL.ASYNC_JOB).toMatchObject({
        id: parity.id, status: 'locked', parity_matched: true, selected_task_ids: TASKS,
        parity_job_id: parity.parity_job_id, parity_job_status: 'completed',
        lock_job_id: lock.lock_job_id, lock_job_status: 'completed', job_failure: null,
        locked_release: {
          environment_release_id: expect.any(String), environment_release_digest: expect.stringMatching(DIGEST),
          suite_release_id: expect.any(String), suite_release_digest: expect.stringMatching(DIGEST),
        },
      });
      const settled = await actor.api.get<ImportDetail>(detail);
      expect(settled.environment_id).toBeTruthy();
      expect(settled.name).toBeTruthy();
      const release = settled.locked_release as LockedRelease;
      expect(release).toMatchObject({ release_id: settled.release_id, environment_id: settled.environment_id });
      expect(release.environment_release_id).not.toBe(release.suite_release_id);
      expect(release.environment_release_digest).not.toBe(release.suite_release_digest);
      return settled;
    });

    await test.step('storage: each digest is the one its own release row stores', async () => {
      const release = locked.locked_release as LockedRelease;
      const rows = await probe.pg<{
        environment_release_id: string;
        environment_release_digest: string;
        suite_release_id: string;
        suite_release_digest: string;
        suite_environment_release_id: string;
        environment_id: string | null;
      }>(
        `SELECT env.id::text AS environment_release_id, env.digest AS environment_release_digest,
                suite.id::text AS suite_release_id, suite.digest AS suite_release_digest,
                suite.environment_id::text AS suite_environment_release_id,
                imp.environment_job_id::text AS environment_id
           FROM ${IMPORT_TABLE} imp
           JOIN ${ENV_RELEASE_TABLE} env ON env.id = imp.locked_environment_release_id
           JOIN ${SUITE_RELEASE_TABLE} suite ON suite.id = imp.locked_suite_release_id
          WHERE imp.id = $1 AND imp.organization_id = $2 AND imp.deleted = false`,
        [parity.id, actor.organizationId],
      );
      expect(rows).toEqual([
        {
          environment_release_id: release.environment_release_id,
          environment_release_digest: release.environment_release_digest,
          suite_release_id: release.suite_release_id,
          suite_release_digest: release.suite_release_digest,
          suite_environment_release_id: release.environment_release_id,
          environment_id: locked.environment_id,
        },
      ]);
    });

    await test.step('ui: the workspace opens on the locked release', async () => {
      await expect(page).toHaveURL(url => url.pathname === `/dashboard/simulate/environments/${locked.environment_id}`,
        { timeout: UI_READY });
      // The lock step shows the same name and release ID, so read the page only once the dialog is gone.
      await expect(dialog).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByText(locked.name, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText('Locked', { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(RELEASE_CARD_SUBTITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(locked.release_id, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      for (const title of WORKSPACE_ERROR_TITLES) {
        await expect(page.getByText(title, { exact: true })).toHaveCount(0);
      }
    });
  },
);
