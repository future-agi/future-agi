import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { sendTrace } from '../../lib/otlp';
import { provisionActor } from '../../lib/provisioning';
import { POLL } from '../../lib/state-probe';

const EXPORTS_PATH = '/tracer/bulk-exports/';
const UI_READY = 60_000;
// The worker reads the rows and uploads the file; the same budget as OBS-E2E-084.
const EXPORT_READY = { timeout: 180_000, intervals: [500, 1000, 2000] };
// tracer/services/bulk_export.py EXPORT_CANCELLED_MESSAGE.
const CANCELLED = 'Cancelled by user.';
// A small export can finish before the cancel arrives, so a few are started.
const CANCEL_ATTEMPTS = 5;

// The fields of tracer/serializers/bulk_export.py BulkExportStatusSerializer read here.
type ExportJob = {
  id: string; project_id: string; row_type: string; format: string; status: string;
  row_count: number; error: string; download_url: string | null;
};

test('OBS-E2E-085: a background export can be cancelled and started again', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-085', area: 'observe',
    userGoal: 'A developer stops a background export they no longer want, starts it again later and downloads its rows',
    steps: [
      'ingest one trace',
      'start a CSV export of the project\'s traces through the API and cancel it before it finishes',
      'retry the cancelled export through the API and wait until it is completed',
      'open the project\'s Downloads tab',
    ],
    backendChecks: [
      'the trace is in CH spans and traces (FINAL) ahead of the export',
      'POST /tracer/bulk-exports/{id}/cancel/ answers 200 with the job failed as cancelled, and 409 the second time',
      'a second tenant receives 403/404 on retry and cancel',
      'POST /tracer/bulk-exports/{id}/retry/ answers 202 with a new job for the same project, row type and format',
      'the new job completes with one row and a file that holds the trace, and the cancelled job stays failed',
      'retry and cancel of the completed job answer 409',
    ],
    browserChecks: [
      'the Downloads tab lists the cancelled export as Failed with its reason and the retried export as Ready with 1 row',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two SPAN_VISIBLE 30 + EXPORT_READY 180 + the tab 2 UI_READY 120 + requests and seeding 90.
  test.setTimeout(420_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-obs85-${suffix}`;
  const req = await newBackendRequest();
  const act = (jobId: string, action: 'retry' | 'cancel', api = actor.api) =>
    api.request<ExportJob>('post', `${EXPORTS_PATH}${jobId}/${action}/`, { data: {} });
  try {
    const { projectId, traceId } = await test.step('seed one trace', async () => {
      const seeded = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
        rootName: `obs85-root-${suffix}`, childName: `obs85-child-${suffix}`,
        resourceAttributes: { project_type: 'observe' },
      });
      const projects = await probe.pg<{ id: string }>(
        'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
        [projectName, actor.organizationId]);
      expect(projects).toHaveLength(1);
      await expect.poll(async () => {
        const rows = await probe.ch<{ n: string }>(
          'SELECT count() AS n FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id = {t:String}',
          { p: projects[0].id, t: seeded.traceId });
        return Number(rows[0].n);
      }, POLL.SPAN_VISIBLE).toBe(seeded.spanIds.length);
      // The collector writes the curated trace row in an insert of its own.
      await expect.poll(async () => {
        const rows = await probe.ch<{ id: string }>(
          'SELECT id FROM traces FINAL WHERE id = {t:UUID}', { t: seeded.traceId });
        return rows.length;
      }, POLL.SPAN_VISIBLE).toBe(1);
      return { projectId: projects[0].id, traceId: seeded.traceId };
    });

    const started: string[] = [];
    const cancelledId = await test.step('API: start an export and cancel it', async () => {
      for (let attempt = 0; attempt < CANCEL_ATTEMPTS; attempt++) {
        const job = await actor.api.post<ExportJob>(EXPORTS_PATH, {
          project_id: projectId, row_type: 'traces', format: 'csv',
          filters: { filters: [], attribute_keys: [] },
        });
        started.push(job.id);
        const cancel = await act(job.id, 'cancel');
        if (cancel.status === 200) {
          expect(cancel.body).toMatchObject({
            id: job.id, project_id: projectId, status: 'failed', error: CANCELLED, download_url: null,
          });
          return job.id;
        }
        // The only other answer is that this export has already finished.
        expect(cancel.status).toBe(409);
        const finished = await actor.api.get<ExportJob>(`${EXPORTS_PATH}${job.id}/`);
        expect(finished.status).toBe('completed');
      }
      throw new Error(`every one of ${CANCEL_ATTEMPTS} exports finished before it was cancelled`);
    });
    await testInfo.attach('exports', {
      body: JSON.stringify({ projectId, traceId, started, cancelledId }), contentType: 'application/json',
    });

    await test.step('API: a cancelled export cannot be cancelled again', async () => {
      expect((await act(cancelledId, 'cancel')).status).toBe(409);
    });

    await test.step('API: another tenant cannot retry or cancel the export', async () => {
      const other = await provisionActor(req, 'obs085-other');
      for (const action of ['retry', 'cancel'] as const) {
        expect([403, 404]).toContain((await act(cancelledId, action, other.api)).status);
      }
    });

    const retriedId = await test.step('API: retry starts a new export that completes', async () => {
      const retry = await act(cancelledId, 'retry');
      expect(retry.status).toBe(202);
      expect(retry.body).toMatchObject({ project_id: projectId, row_type: 'traces', format: 'csv' });
      expect(started).not.toContain(retry.body.id);
      let job = retry.body;
      await expect.poll(async () => {
        job = await actor.api.get<ExportJob>(`${EXPORTS_PATH}${retry.body.id}/`);
        return job.status;
      }, EXPORT_READY).toBe('completed');
      expect(job.row_count).toBe(1);
      expect(job.download_url).toBeTruthy();
      const file = await req.get(new URL(job.download_url ?? '', E2E.appUrl).toString());
      expect(file.status()).toBe(200);
      expect(await file.text()).toContain(traceId);
      return job.id;
    });

    await test.step('API: the cancelled job stays failed and the completed one is final', async () => {
      const cancelled = await actor.api.get<ExportJob>(`${EXPORTS_PATH}${cancelledId}/`);
      expect(cancelled).toMatchObject({ status: 'failed', error: CANCELLED, download_url: null });
      for (const action of ['retry', 'cancel'] as const) {
        expect((await act(retriedId, action)).status).toBe(409);
      }
    });

    await test.step('UI: the Downloads tab lists both exports', async () => {
      await page.goto(`/dashboard/observe/${projectId}/downloads`, { waitUntil: 'domcontentloaded' });
      // DownloadsView.jsx: one table row per export; Type, Format, Status, Rows, Started, Action.
      const rows = page.getByRole('table', { name: 'Project exports' }).locator('tbody tr');
      await expect(rows).toHaveCount(started.length + 1, { timeout: UI_READY });
      const cancelled = rows.filter({ hasText: CANCELLED });
      await expect(cancelled).toHaveCount(1);
      await expect(cancelled.getByRole('cell').nth(2)).toContainText('Failed');
      // Newest first, so the retried export is on top.
      await expect(rows.first().getByRole('cell'))
        .toHaveText(['Traces', 'CSV', 'Ready', '1', /\d/, 'Download']);
      await testInfo.attach('downloads', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 2 * UI_READY });
  } finally {
    await req.dispose();
  }
});
