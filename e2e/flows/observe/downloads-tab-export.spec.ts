import { readFileSync } from 'node:fs';
import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { provisionActor } from '../../lib/provisioning';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.project.createBulkExport and bulkExportStatus. A GET with
// project_id and no row_type lists the project's exports (tracer/views/bulk_export.py).
const EXPORTS_PATH = '/tracer/bulk-exports/';
const UI_READY = 60_000;
// The worker reads the rows and uploads the file; the same budget as OBS-E2E-078.
const EXPORT_READY = 180_000;

// The fields of tracer/serializers/bulk_export.py BulkExportStatusSerializer read here.
type ExportJob = {
  id: string; project_id: string; row_type: string; format: string; status: string;
  row_count: number | null; download_url: string | null;
};

test.use({ viewport: { width: 1440, height: 900 } });

test('OBS-E2E-084: the project Downloads tab lists a background export until it is ready and downloads its file', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-084', area: 'observe',
    userGoal: 'A developer who started a background export of traces finds it in the project\'s Downloads tab, sees when it is ready and downloads the file there',
    steps: [
      'ingest one trace, sign in through the page and open its project from Tracing',
      'open the Downloads tab while the project has no exports',
      'go back to the Trace tab and start a CSV export of all rows',
      'open the Downloads tab again and wait for the export to be ready',
      'press Download and read the exported file',
    ],
    backendChecks: [
      'the trace is in TrajectDB spans and curated_traces ahead of the export',
      'POST /tracer/bulk-exports/ answers 202 for a CSV export of this project\'s traces',
      'GET /tracer/bulk-exports/ with project_id and no row_type returns exactly that job, completed with one row and no download link',
      'GET /tracer/bulk-exports/{id}/ answers 200 with a download link',
      'a second tenant receives 403/404 on the project\'s export list and on the job',
    ],
    browserChecks: [
      'the Downloads tab opens /dashboard/observe/{id}/downloads and shows "No exports yet" for a project without exports',
      'the export\'s row reaches Ready without a reload and shows Traces, CSV and 1 row',
      'Download asks for a new link to a CSV file that holds the trace, with no alert on the page',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two SPAN_VISIBLE 30 + sign-in 2 UI_READY 120 + open the project 2 UI_READY 120 + empty tab
  // 2 UI_READY 120 + start the export 2 UI_READY 120 + ready EXPORT_READY + 2 UI_READY 300 +
  // download 2 UI_READY 120 + second tenant and seeding headroom 90.
  test.setTimeout(1_020_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-obs84-${suffix}`;
  const rootName = `obs84-root-${suffix}`;
  const req = await request.newContext();
  try {
    const { projectId, traceId } = await test.step('seed one trace', async () => {
      const seeded = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
        rootName, childName: `obs84-child-${suffix}`, resourceAttributes: { project_type: 'observe' },
      });
      const projects = await probe.pg<{ id: string }>(
        'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
        [projectName, actor.organizationId]);
      expect(projects).toHaveLength(1);
      await expect.poll(async () => {
        const rows = await probe.tdb<{ n: string }>(
          'SELECT count() AS n FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id = {t:String}',
          { p: projects[0].id, t: seeded.traceId });
        return Number(rows[0].n);
      }, POLL.SPAN_VISIBLE).toBe(seeded.spanIds.length);
      // The collector writes the curated trace row in an insert of its own.
      await expect.poll(async () => {
        const rows = await probe.tdb<{ id: string }>(
          'SELECT trace_id AS id FROM curated_traces FINAL WHERE trace_id = {t:UUID}', { t: seeded.traceId });
        return rows.length;
      }, POLL.SPAN_VISIBLE).toBe(1);
      return { projectId: projects[0].id, traceId: seeded.traceId };
    });
    await testInfo.attach('seeded-trace', {
      body: JSON.stringify({ projectId, projectName, traceId, rootName }), contentType: 'application/json',
    });

    // ObserveTabBar.jsx FIXED_TABS; ObservePage.jsx adds ?tab=downloads to the route.
    const downloadsTab = page.getByRole('tab', { name: 'Downloads', exact: true });
    const downloadsUrl = new RegExp(`/dashboard/observe/${projectId}/downloads(\\?|$)`);
    const openDownloads = async () => {
      const listed = page.waitForResponse(res => {
        const url = new URL(res.url());
        return url.pathname === EXPORTS_PATH && res.request().method() === 'GET'
          && url.searchParams.get('project_id') === projectId && !url.searchParams.has('row_type');
      }, { timeout: UI_READY });
      await downloadsTab.click();
      expect((await listed).status()).toBe(200);
      await expect(page).toHaveURL(downloadsUrl, { timeout: UI_READY });
      await expect(downloadsTab).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    };

    await test.step('UI: sign in', () => signInThroughPage(page, actor), { timeout: 2 * UI_READY });

    await test.step('UI: open the project from Tracing', async () => {
      await page.getByRole('link', { name: 'Tracing', exact: true }).click();
      await page.getByPlaceholder('Search').fill(projectName);
      await page.getByText(projectName, { exact: true }).first().click();
      await expect(page.locator('.clean-data-table:visible .ag-row[row-id] [col-id="trace_name"]'))
        .toHaveText([rootName], { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('UI: the Downloads tab is empty for a project without exports', async () => {
      await openDownloads();
      await expect(page.getByText('No exports yet', { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const jobId = await test.step('UI: start a CSV export of all traces', async () => {
      await page.getByRole('tab', { name: 'Trace', exact: true }).click();
      await page.getByRole('button', { name: 'Export', exact: true }).click();
      const created = page.waitForResponse(res => new URL(res.url()).pathname === EXPORTS_PATH
        && res.request().method() === 'POST', { timeout: UI_READY });
      const exportAll = page.getByRole('button', { name: 'Export all rows', exact: true });
      await exportAll.click();
      const answer = await created;
      expect(answer.status()).toBe(202);
      expect(answer.request().postDataJSON()).toMatchObject({
        project_id: projectId, row_type: 'traces', format: 'csv',
      });
      const job = await answer.json() as ExportJob;
      // The pressed button is disabled while the export runs, so the first Escape can miss the popover.
      await expect(async () => {
        await page.keyboard.press('Escape');
        await expect(exportAll).toBeHidden({ timeout: 2_000 });
      }).toPass({ timeout: UI_READY });
      return job.id;
    }, { timeout: 2 * UI_READY });
    await testInfo.attach('export-job', { body: JSON.stringify({ jobId }), contentType: 'application/json' });

    // DownloadsView.jsx: one table row per export, under the header row.
    const rows = page.getByRole('table', { name: 'Project exports' }).locator('tbody tr');
    await test.step('UI: the export reaches Ready in the Downloads tab', async () => {
      await openDownloads();
      await expect(rows).toHaveCount(1, { timeout: UI_READY });
      // Type, Format, Status, Rows, Started, Action. The tab reads the list again while a job runs.
      await expect(rows.getByRole('cell')).toHaveText(
        ['Traces', 'CSV', 'Ready', '1', /\d/, 'Download'], { timeout: EXPORT_READY });
      await testInfo.attach('ready', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: EXPORT_READY + 2 * UI_READY });

    await test.step('API: the list without row_type returns the completed job', async () => {
      const { jobs } = await actor.api.get<{ jobs: ExportJob[] }>(EXPORTS_PATH, { project_id: projectId });
      expect(jobs).toHaveLength(1);
      expect(jobs[0]).toMatchObject({
        id: jobId, project_id: projectId, row_type: 'traces', format: 'csv', status: 'completed',
        row_count: 1, download_url: null,
      });
    });

    await test.step('UI: Download fetches a link to the file', async () => {
      const linked = page.waitForResponse(res => new URL(res.url()).pathname === `${EXPORTS_PATH}${jobId}/`
        && res.request().method() === 'GET', { timeout: UI_READY });
      const downloading = page.waitForEvent('download', { timeout: 30_000 }).catch(() => null);
      await rows.getByRole('button', { name: 'Download', exact: true }).click();
      const answer = await linked;
      expect(answer.status()).toBe(200);
      const link = (await answer.json() as ExportJob).download_url ?? '';
      expect(link).not.toBe('');
      // As in OBS-E2E-078: read the file the browser saved, or the link itself when the browser
      // reports no download.
      const download = await downloading;
      let file: string;
      if (download) {
        expect(await download.failure()).toBeNull();
        const savedPath = await download.path();
        if (!savedPath) throw new Error('download saved no local file path');
        file = readFileSync(savedPath, 'utf8');
      } else {
        const stored = await req.get(link);
        expect(stored.status()).toBe(200);
        file = await stored.text();
      }
      expect(file).toContain(traceId);
      await testInfo.attach('download', {
        body: JSON.stringify({ savedByBrowser: download !== null }), contentType: 'application/json',
      });
      await expect(page.getByRole('alert')).toHaveCount(0);
    }, { timeout: 2 * UI_READY });

    await test.step('API: another tenant cannot read the project\'s exports', async () => {
      const other = await provisionActor(req, 'obs084-other');
      const list = await other.api.request('get', EXPORTS_PATH, { params: { project_id: projectId } });
      expect([403, 404]).toContain(list.status);
      expect(JSON.stringify(list.body)).not.toContain(jobId);
      const detail = await other.api.request('get', `${EXPORTS_PATH}${jobId}/`);
      expect([403, 404]).toContain(detail.status);
    });
  } finally {
    await req.dispose();
  }
});
