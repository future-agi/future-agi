import type { Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// Coverage this flow does not claim, and what covers it instead:
// - Live sandbox execution of reference parity trajectories, mismatch fix
//   resets, and the lock refusal while a parity job is
//   running (parity_check_in_progress; on Distributed the job never stays
//   queued long enough for this flow to see it, and Standalone covers queued):
//   futureagi/simulate/tests/test_public_benchmarks.py
//   and frontend/src/sections/simulate/environments/benchmarks/__tests__/ImportBenchmarkFlow.test.jsx.
// - Sealing a matched release on Distributed: SIM-E2E-097 in public-benchmark-lock.spec.ts.
// - Locked benchmark workspace chrome, official score card, and upstream update
//   banner: frontend/src/sections/simulate/environments/benchmarks/__tests__/BenchmarkWorkspaceAndRun.test.jsx.
//
// What the parity job does depends on the stack, and each branch asserts its own
// deterministic outcome:
// - Distributed (default): worker-reading serves the simulation_runner queue
//   against mock-daytona (e2e/stack/docker-compose.e2e.yml:186-215). The
//   parity workflow starts on that queue (futureagi/simulate/temporal/client.py:653,
//   futureagi/simulate/temporal/constants.py:36). mock-daytona serves process/session only for
//   uploaded-bundle jobs and for bfcl-v3-simple@bfcl-v3.0 with
//   [bfcl-simple-1, bfcl-simple-kf] (e2e/stack/mock-daytona/server.mjs:94-122,
//   235-240). For this Retail import, the
//   launch calls process.create_session (futureagi/simulate/services/
//   hosted_harness_gateway.py:3802), which 404s, so the job fails with
//   sandbox_launch_failed / "sandbox failed before the guest entrypoint
//   started" / stage queued / domain infrastructure (hosted_harness_gateway.py:4034-4041).
//   The import then settles as parity_failed with that failure
//   (futureagi/simulate/services/public_benchmark_runtime/e2b_jobs.py:960-978,
//   268-273) and lock answers parity_not_matched (public_benchmarks.py:1640-1657).
// - Standalone (E2E_STACK=standalone): the one `app` container excludes the
//   simulation_runner queue (docker-compose.yml:69; bin/e2e:37 starts no other
//   worker), so the parity job stays queued for this whole flow and lock answers
//   parity_check_in_progress (public_benchmarks.py:1621-1629; a queued job counts
//   as in flight for 5 minutes, public_benchmarks.py:1229-1243).
const STANDALONE = process.env.E2E_STACK === 'standalone';

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;

// Routes, pinned from futureagi/simulate/views/harness_benchmark.py.
const BENCHMARKS = '/simulate/api/harness-benchmarks/';
const IMPORTS = '/simulate/api/harness-benchmarks/imports/';
const importDetail = (id: string) => `${IMPORTS}${id}/`;
const parityCheck = (id: string) => `${IMPORTS}${id}/parity-check/`;
const lockImport = (id: string) => `${IMPORTS}${id}/lock/`;

// Catalog entry, pinned from futureagi/simulate/services/public_benchmarks.py (_PUBLIC_BENCHMARK_SPECS).
const RETAIL_ID = 'tau-bench-retail';
const RETAIL_NAME = 'τ-bench · Retail';
const RETAIL_REVISION = '59a200c';
const RETAIL_REPEATS = 4;
const RETAIL_TOTAL_TASKS = 115;
const RETAIL_PRESET_SIZE = 40;
const RETAIL_PRESET_LABEL = '40-task quick subset';
const AIRLINE_NAME = 'τ-bench · Airline';
const TAU2_NAME = 'τ²-bench';

// Copy, pinned from frontend/src/sections/simulate/environments/benchmarks/benchmarkCopy.js
// (BENCHMARK_COPY, parityProgressCopyOf('queued'), BENCHMARK_JOB_STATUS_LABELS.queued)
// and ParityCheckStep.jsx (ParityProgress).
const IMPORT_BUTTON = 'Import benchmark';
const DIALOG_TITLE = 'Import public benchmark';
const SUBSET_WARNING =
  `${RETAIL_PRESET_LABEL} — scores are for this subset, not the full benchmark`;
const PARITY_QUEUED_E2B = 'Step 1 of 4 · Adapting tasks…';
const PARITY_QUEUED_BADGE = 'Queued';

// Distributed parity outcome, pinned from
// futureagi/simulate/services/hosted_harness_gateway.py:4035-4041 (see header).
const LAUNCH_FAILURE = {
  code: 'sandbox_launch_failed',
  message: 'sandbox failed before the guest entrypoint started',
  stage: 'queued',
};
const LAUNCH_FAILURE_DOMAIN = 'infrastructure';

// Tables, pinned from futureagi/simulate/models/harness_benchmark.py and hosted_harness.py.
const IMPORT_TABLE = 'simulate_harness_benchmark_import';
const JOB_TABLE = 'simulate_hosted_harness_job';

interface BenchmarkCatalogEntry {
  id: string;
  name: string;
  default_revision: string;
  upstream_total_tasks: number;
  test_only: boolean;
}

interface BenchmarkImportResponse {
  id: string;
  benchmark_id: string;
  benchmark_name: string;
  upstream_revision: string;
  status: string;
  task_selection_mode: string;
  is_subset: boolean;
  selected_task_count: number;
  upstream_total_tasks: number;
  repeats: number;
  parity: unknown;
  parity_matched: boolean;
  parity_job_id: string | null;
  parity_job_status: string | null;
  lock_job_id: string | null;
  lock_job_status: string | null;
  job_failure: { code: string; message: string; stage: string } | null;
}

interface LockRefusal {
  error?: string;
  message?: string;
}

test(
  'SIM-E2E-067: an author imports a public benchmark subset, dispatches the async parity check, sees its outcome for the stack (sandbox launch failure on Distributed, still queued on Standalone) with the dialog closable, and lock is refused without matched parity',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-067',
      area: 'simulate',
      userGoal:
        'An author opens the Public Benchmark import flow from Environments, picks a benchmark from the live catalog, selects a task subset with its explicit scope warning, dispatches an async parity check, sees the outcome Step 3 reports for it while the modal stays closable, and cannot lock the release without a matched parity',
      steps: [
        'open Environments and click Import benchmark',
        'read the live public benchmark catalog (GET /simulate/api/harness-benchmarks/) and select τ-bench · Retail',
        'continue to Version and tasks, choose Subset of tasks, and read the subset warning',
        'click Continue to check to create the import and dispatch the parity job',
        'Distributed: poll GET /simulate/api/harness-benchmarks/imports/<id>/ until the parity check leaves checking_parity; Standalone: observe Step 3 polling with the queued status',
        'Distributed: read the sandbox launch failure and Retry check in Step 3; Standalone: read the queued status indicator; then close the modal',
        'verify the import and parity job rows in Postgres and confirm POST /lock/ is refused with 409',
      ],
      browserChecks: [
        'the catalog lists τ-bench · Retail, τ-bench · Airline, and τ²-bench, and Continue stays disabled until a benchmark is selected',
        'switching to Subset of tasks displays the explicit warning that scores are for this subset, not the full benchmark',
        'Distributed: Step 3 shows "sandbox failed before the guest entrypoint started" with an enabled Retry check button and Lock release disabled, and Close dismisses the dialog',
        'Standalone: Step 3 renders the queued E2B status indicator with Checking… disabled while Close remains enabled and dismisses the dialog',
      ],
      backendChecks: [
        'POST /simulate/api/harness-benchmarks/imports/ answers 201 with task_selection_mode subset, is_subset true, selected_task_count 40, and status configured',
        'POST /simulate/api/harness-benchmarks/imports/<id>/parity-check/ answers 202 with status checking_parity, a parity_job_id, and parity_job_status queued',
        'Distributed: the import settles as parity_failed with parity_matched false, parity null, parity_job_status failed, and job_failure sandbox_launch_failed at stage queued',
        'Distributed: simulate_harness_benchmark_import holds parity_failed with no parity report and the launch failure, linked to a failed simulate_hosted_harness_job row whose failure is sandbox_launch_failed (domain infrastructure, stage queued)',
        'Distributed: POST /simulate/api/harness-benchmarks/imports/<id>/lock/ answers 409 parity_not_matched',
        'Standalone: simulate_harness_benchmark_import holds the import in checking_parity linked to a queued row in simulate_hosted_harness_job',
        'Standalone: POST /simulate/api/harness-benchmarks/imports/<id>/lock/ answers 409 parity_check_in_progress while parity is still queued',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(240_000);

    const dialog = page.getByRole('dialog');

    await test.step('ui: open Import benchmark and inspect the live catalog', async () => {
      const catalogLoaded = page.waitForResponse(
        (res) =>
          new URL(res.url()).pathname === BENCHMARKS &&
          res.request().method() === 'GET',
        { timeout: UI_READY },
      );
      await page.goto('/dashboard/simulate/environments');
      await page
        .getByRole('button', { name: IMPORT_BUTTON, exact: true })
        .click({ timeout: UI_READY });

      await expect(dialog).toBeVisible({ timeout: UI_READY });
      await expect(
        dialog.getByRole('heading', { name: DIALOG_TITLE }),
      ).toBeVisible({ timeout: UI_READY });

      const catalogRes = await catalogLoaded;
      expect(catalogRes.status()).toBe(200);
      const catalogBody = (await catalogRes.json()) as {
        results: BenchmarkCatalogEntry[];
      };
      expect(catalogBody.results.map((entry) => entry.id)).toContain(RETAIL_ID);

      const retailRadio = dialog.getByRole('radio', {
        name: `Select ${RETAIL_NAME}`,
        exact: true,
      });
      await expect(retailRadio).toBeVisible({ timeout: UI_READY });
      await expect(
        dialog.getByRole('radio', {
          name: `Select ${AIRLINE_NAME}`,
          exact: true,
        }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(
        dialog.getByRole('radio', {
          name: `Select ${TAU2_NAME}`,
          exact: true,
        }),
      ).toBeVisible({ timeout: UI_READY });

      const continueBtn = dialog.getByRole('button', {
        name: 'Continue',
        exact: true,
      });
      await expect(continueBtn).toBeDisabled({ timeout: UI_READY });
      await retailRadio.check();
      await expect(continueBtn).toBeEnabled({ timeout: UI_READY });
      await continueBtn.click();
    });

    const sentMutations: { method: string; path: string; body: unknown }[] = [];
    const recordMutation = (request: Request) => {
      const pathname = new URL(request.url()).pathname;
      if (
        request.method() !== 'GET' &&
        pathname.startsWith('/simulate/api/harness-benchmarks/')
      ) {
        sentMutations.push({
          method: request.method(),
          path: pathname,
          body: request.postDataJSON(),
        });
      }
    };

    const { created, parityChecked } = await test.step(
      'ui: select a subset, verify scope warning, and dispatch async E2B parity check',
      async () => {
        await expect(
          dialog.getByRole('radio', {
            name: `All tasks (${RETAIL_TOTAL_TASKS} tasks)`,
            exact: true,
          }),
        ).toBeChecked({ timeout: UI_READY });

        await dialog
          .getByRole('radio', { name: 'Subset of tasks', exact: true })
          .check({ timeout: UI_READY });

        const warning = dialog.getByRole('alert');
        await expect(warning).toBeVisible({ timeout: UI_READY });
        await expect(warning).toContainText(SUBSET_WARNING);

        page.on('request', recordMutation);
        const importCreatedRes = page.waitForResponse(
          (res) =>
            new URL(res.url()).pathname === IMPORTS &&
            res.request().method() === 'POST',
          { timeout: UI_READY },
        );
        const parityDispatchedRes = page.waitForResponse(
          (res) =>
            new URL(res.url()).pathname.endsWith('/parity-check/') &&
            res.request().method() === 'POST',
          { timeout: UI_READY },
        );

        await dialog
          .getByRole('button', { name: 'Continue to check', exact: true })
          .click();

        const createdResp = await importCreatedRes;
        const parityResp = await parityDispatchedRes;
        page.off('request', recordMutation);

        expect(createdResp.status()).toBe(201);
        expect(parityResp.status()).toBe(202);

        const createdJson =
          (await createdResp.json()) as BenchmarkImportResponse;
        const parityJson = (await parityResp.json()) as BenchmarkImportResponse;
        return { created: createdJson, parityChecked: parityJson };
      },
    );

    await testInfo.attach('benchmark-import', {
      contentType: 'application/json',
      body: JSON.stringify({ created, parityChecked }),
    });

    expect(sentMutations.map((req) => `${req.method} ${req.path}`)).toEqual([
      `POST ${IMPORTS}`,
      `POST ${parityCheck(created.id)}`,
    ]);
    expect(sentMutations[0].body).toMatchObject({
      benchmark_id: RETAIL_ID,
      upstream_revision: RETAIL_REVISION,
      task_selection_mode: 'subset',
      subset_size: RETAIL_PRESET_SIZE,
      repeats: RETAIL_REPEATS,
    });
    expect(created).toMatchObject({
      benchmark_id: RETAIL_ID,
      upstream_revision: RETAIL_REVISION,
      task_selection_mode: 'subset',
      is_subset: true,
      selected_task_count: RETAIL_PRESET_SIZE,
      upstream_total_tasks: RETAIL_TOTAL_TASKS,
      repeats: RETAIL_REPEATS,
      status: 'configured',
      parity_matched: false,
    });
    expect(parityChecked).toMatchObject({
      id: created.id,
      status: 'checking_parity',
      parity_job_status: 'queued',
    });
    expect(parityChecked.parity_job_id).toBeTruthy();

    if (STANDALONE) {
      // No worker polls simulation_runner here (see header), so the job stays queued.
      await test.step('ui: Step 3 polls queued E2B parity status and dialog stays closable', async () => {
        const pollRes = await page.waitForResponse(
          (res) =>
            new URL(res.url()).pathname === importDetail(created.id) &&
            res.request().method() === 'GET',
          { timeout: UI_READY },
        );
        expect(pollRes.status()).toBe(200);
        const polled = (await pollRes.json()) as BenchmarkImportResponse;
        expect(polled).toMatchObject({
          id: created.id,
          status: 'checking_parity',
          parity_job_id: parityChecked.parity_job_id,
          parity_job_status: 'queued',
        });

        const statusIndicator = dialog.getByRole('status');
        await expect(statusIndicator).toBeVisible({ timeout: UI_READY });
        await expect(statusIndicator).toContainText(PARITY_QUEUED_E2B);
        await expect(statusIndicator).toContainText(PARITY_QUEUED_BADGE);
        await expect(
          dialog.getByRole('button', { name: 'Checking…', exact: true }),
        ).toBeDisabled({ timeout: UI_READY });

        const closeBtn = dialog.getByRole('button', {
          name: 'Close',
          exact: true,
        });
        await expect(closeBtn).toBeEnabled({ timeout: UI_READY });
        await closeBtn.click();
        await expect(dialog).toHaveCount(0, { timeout: UI_READY });
      });

      await test.step('storage: import and queued E2B parity job persist in Postgres', async () => {
        const importRows = await probe.pg<{
          benchmark_id: string;
          upstream_revision: string;
          status: string;
          task_selection_mode: string;
          is_subset: boolean;
          repeats: number;
          parity_matched: boolean;
          parity_job_id: string | null;
        }>(
          `SELECT benchmark_id, upstream_revision, status, task_selection_mode, is_subset, repeats, parity_matched, parity_job_id::text
             FROM ${IMPORT_TABLE}
            WHERE id = $1 AND organization_id = $2 AND deleted = false`,
          [created.id, actor.organizationId],
        );
        expect(importRows).toEqual([
          {
            benchmark_id: RETAIL_ID,
            upstream_revision: RETAIL_REVISION,
            status: 'checking_parity',
            task_selection_mode: 'subset',
            is_subset: true,
            repeats: RETAIL_REPEATS,
            parity_matched: false,
            parity_job_id: parityChecked.parity_job_id,
          },
        ]);

        const jobRows = await probe.pg<{ id: string; state: string }>(
          `SELECT id::text, state FROM ${JOB_TABLE} WHERE id = $1 AND organization_id = $2`,
          [parityChecked.parity_job_id, actor.organizationId],
        );
        expect(jobRows).toEqual([
          { id: parityChecked.parity_job_id, state: 'queued' },
        ]);
      });

      await test.step('api: import GET reflects checking_parity and POST /lock/ is refused while parity is queued', async () => {
        const readBack = await actor.api.get<BenchmarkImportResponse>(
          importDetail(created.id),
        );
        expect(readBack).toMatchObject({
          id: created.id,
          benchmark_id: RETAIL_ID,
          status: 'checking_parity',
          is_subset: true,
          parity_job_id: parityChecked.parity_job_id,
          parity_job_status: 'queued',
        });

        const refusedLock = await actor.api.request<LockRefusal>(
          'post',
          lockImport(created.id),
          { data: {} },
        );
        expect(refusedLock.status).toBe(409);
        expect(refusedLock.body.error).toBe('parity_check_in_progress');
      });
      return;
    }

    // Distributed: the Retail job does not match the BFCL fixture, so process/session
    // returns 404 (server.mjs:255) and the launch fails as sandbox_launch_failed.
    const settled = await test.step('api: parity check settles as a sandbox launch failure', async () => {
      const seen: { body?: BenchmarkImportResponse } = {};
      await expect
        .poll(async () => {
          seen.body = await actor.api.get<BenchmarkImportResponse>(
            importDetail(created.id),
          );
          return seen.body.status;
        }, POLL.ASYNC_JOB)
        .not.toBe('checking_parity');
      const latest = seen.body as BenchmarkImportResponse;
      expect(latest).toMatchObject({
        id: created.id,
        benchmark_id: RETAIL_ID,
        is_subset: true,
        parity_job_id: parityChecked.parity_job_id,
        status: 'parity_failed',
        parity_matched: false,
        parity: null,
        parity_job_status: 'failed',
        job_failure: LAUNCH_FAILURE,
      });
      return latest;
    });

    await testInfo.attach('benchmark-import-settled', {
      contentType: 'application/json',
      body: JSON.stringify(settled),
    });

    await test.step('ui: Step 3 shows the launch failure with Retry check and dialog stays closable', async () => {
      const failureAlert = dialog
        .getByRole('alert')
        .filter({ hasText: LAUNCH_FAILURE.message });
      await expect(failureAlert).toBeVisible({ timeout: UI_READY });
      await expect(
        failureAlert.getByRole('button', { name: 'Retry check', exact: true }),
      ).toBeEnabled({ timeout: UI_READY });
      await expect(
        dialog.getByRole('button', { name: 'Lock release', exact: true }),
      ).toBeDisabled({ timeout: UI_READY });

      const closeBtn = dialog.getByRole('button', {
        name: 'Close',
        exact: true,
      });
      await expect(closeBtn).toBeEnabled({ timeout: UI_READY });
      await closeBtn.click();
      await expect(dialog).toHaveCount(0, { timeout: UI_READY });
    });

    await test.step('storage: import and failed parity job persist the launch failure in Postgres', async () => {
      const importRows = await probe.pg<{
        benchmark_id: string;
        upstream_revision: string;
        status: string;
        task_selection_mode: string;
        is_subset: boolean;
        repeats: number;
        parity_matched: boolean;
        parity_report: unknown;
        parity_job_id: string | null;
        failure_code: string | null;
        failure_message: string | null;
        failure_stage: string | null;
      }>(
        `SELECT benchmark_id, upstream_revision, status, task_selection_mode, is_subset, repeats, parity_matched,
                parity_report, parity_job_id::text,
                job_failure->>'code' AS failure_code,
                job_failure->>'message' AS failure_message,
                job_failure->>'stage' AS failure_stage
           FROM ${IMPORT_TABLE}
          WHERE id = $1 AND organization_id = $2 AND deleted = false`,
        [created.id, actor.organizationId],
      );
      expect(importRows).toEqual([
        {
          benchmark_id: RETAIL_ID,
          upstream_revision: RETAIL_REVISION,
          status: 'parity_failed',
          task_selection_mode: 'subset',
          is_subset: true,
          repeats: RETAIL_REPEATS,
          parity_matched: false,
          parity_report: null,
          parity_job_id: parityChecked.parity_job_id,
          failure_code: LAUNCH_FAILURE.code,
          failure_message: LAUNCH_FAILURE.message,
          failure_stage: LAUNCH_FAILURE.stage,
        },
      ]);

      const jobRows = await probe.pg<{
        id: string;
        state: string;
        failure_code: string | null;
        failure_domain: string | null;
        failure_stage: string | null;
      }>(
        `SELECT id::text, state,
                failure->>'code' AS failure_code,
                failure->>'domain' AS failure_domain,
                failure->>'stage' AS failure_stage
           FROM ${JOB_TABLE}
          WHERE id = $1 AND organization_id = $2`,
        [parityChecked.parity_job_id, actor.organizationId],
      );
      expect(jobRows).toEqual([
        {
          id: parityChecked.parity_job_id,
          state: 'failed',
          failure_code: LAUNCH_FAILURE.code,
          failure_domain: LAUNCH_FAILURE_DOMAIN,
          failure_stage: LAUNCH_FAILURE.stage,
        },
      ]);
    });

    await test.step('api: POST /lock/ is refused because parity did not match', async () => {
      const refusedLock = await actor.api.request<LockRefusal>(
        'post',
        lockImport(created.id),
        { data: {} },
      );
      expect(refusedLock.status).toBe(409);
      expect(refusedLock.body.error).toBe('parity_not_matched');
    });
  },
);
