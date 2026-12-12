import { request } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// model_hub/urls.py (manual create, dataset table read, imports route and jobs);
// AddDataSheet.jsx, SourcePane.jsx, PreviewPane.jsx and mappingModel.js REAL_IMPORT_FIELDS.
const CREATE = '/model-hub/develops/create-dataset-manually/';
const IMPORTS = '/model-hub/datasets/imports/';
const UI_READY = 60_000;
// The fields a served session row carries (mappingModel.js REAL_IMPORT_FIELDS.sessions).
const SESSION_FIELDS = ['session_id', 'user_id', 'metrics', 'turns'];
// json columns take objects on the import path and `turns` is a list, so it is an array column.
const COLUMN_TYPES: Record<string, string> = { metrics: 'json', turns: 'array' };
type Table = { result: { column_config: { id: string; name: string }[]; table: { row_id: string; [key: string]: unknown }[] } };
type Job = { state: string; total: number; result: { added: number; rows_created: number; dataset_id: string } | null; error: string | null };

test('DATA-E2E-033: Add data imports an Observe session as a dataset row with the session columns', {
  tag: ['@flow'], annotation: flowAnnotation({
    id: 'DATA-E2E-033', area: 'datasets',
    userGoal: 'Create a dataset, then add an Observe session to it from Add data and find it as a row with the session columns',
    steps: ['ingest a two-span session trace into an Observe project',
      'create a dataset through the API with the session columns',
      'open the dataset, choose Add rows then From production traces, keep Sessions as the source and pick the project',
      'drop the default failing-only filter, keep the session row included and add it',
      'reload and read the row in the grid'],
    backendChecks: ['the imports route accepts a preview and a commit and the import job ends done with one row added',
      'the dataset table read and the stored cells carry one row with the session_id, user_id, metrics and turns columns',
      'the session_id cell is the seeded session and the dataset keeps the actor organization and workspace'],
  }),
}, async ({ browser, scopeActors, scopeProbe }, testInfo) => {
  test.setTimeout(600_000);
  const actor = scopeActors.ownerA;
  const owner = scopeActors.owners.find(item => item.organizationId === actor.organizationId)!;
  const label = `e2e-production-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const req = await request.newContext();
  try {
    const seeded = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: owner.apiKey, secretKey: owner.secretKey, projectName: label,
      resourceAttributes: { project_type: 'observe' }, rootName: `${label}-root`, childName: `${label}-child`,
      rootAttributes: { 'session.id': label }, childAttributes: { 'session.id': label } });
    await expect.poll(async () => Number((await scopeProbe.ch<{ n: string }>('SELECT count() n FROM spans FINAL WHERE trace_id={t:String}', { t: seeded.traceId }))[0].n), POLL.SPAN_VISIBLE).toBe(2);
    const [{ id: project }] = await scopeProbe.pg<{ id: string }>('SELECT id FROM tracer_project WHERE name=$1 AND organization_id=$2', [label, actor.organizationId]);
    await testInfo.attach('source', { contentType: 'application/json', body: JSON.stringify({ project, session: label, traceId: seeded.traceId, organizationId: actor.organizationId }) });

    // 1. The dataset first, through the same create the other dataset flows use.
    const dataset = (await actor.api.post<{ result: { dataset_id: string } }>(CREATE, {
      dataset_name: label, number_of_rows: 0,
      columns: SESSION_FIELDS.map(name => ({ name, type: COLUMN_TYPES[name] ?? 'text', role: 'metadata' })),
    })).result.dataset_id;
    const read = () => actor.api.get<Table>(`/model-hub/develops/${dataset}/get-dataset-table/`, { current_page_index: 0, page_size: 25 });
    expect((await read()).result.table).toEqual([]);

    // 2. Open it, then Add rows -> From production traces (Sessions), keep the row included, add it.
    const context = await scopeActors.openContext(browser, actor);
    await context.route('**/*', route => { const url = new URL(route.request().url()); return url.hostname === 'localhost' || ['data:', 'blob:'].includes(url.protocol) ? route.continue() : route.abort('blockedbyclient'); });
    const page = await context.newPage(); page.setDefaultTimeout(UI_READY);
    try {
      await page.goto(`/dashboard/develop/${dataset}?tab=data`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: 'Add rows', exact: true }).click();
      await page.getByText('From production traces', { exact: true }).click();
      const sheet = page.getByTestId('add-data-sheet');
      await expect(sheet).toBeVisible({ timeout: UI_READY });
      await expect(sheet.getByRole('radiogroup', { name: 'Source' }).getByRole('radio', { name: /^Sessions/ })).toHaveAttribute('aria-checked', 'true');
      // The project, then every session instead of only failing ones.
      await sheet.getByTestId('add-data-filter-chips').getByRole('button', { name: /^(?!Last |\+ Filter)/ }).first().click();
      await page.getByRole('menuitem', { name: label, exact: true }).click();
      const resolution = sheet.getByTestId('add-data-filter-resolution');
      if (await resolution.count()) await resolution.locator('.MuiChip-deleteIcon').click();
      const previewing = page.waitForResponse(r => new URL(r.url()).pathname === IMPORTS && r.request().method() === 'POST' && r.request().postDataJSON()?.op === 'preview' && r.request().postDataJSON()?.source?.project_id === project);
      const included = sheet.getByRole('checkbox', { name: 'Include item 1', exact: true });
      await expect(included).toBeChecked({ timeout: UI_READY });
      const preview = await previewing; expect(preview.status(), await preview.text()).toBe(200);
      const items = (await preview.json()).result.items as { cells: Record<string, unknown> }[];
      expect(items.map(item => item.cells.session_id)).toEqual([label]);
      await expect(sheet.getByRole('checkbox', { name: /^Include item / })).toHaveCount(1);

      const committing = page.waitForResponse(r => new URL(r.url()).pathname === IMPORTS && r.request().method() === 'POST' && r.request().postDataJSON()?.op === 'commit');
      await sheet.getByTestId('add-data-commit').click();
      // commit_preview queues the job: 202, deliberately (views/dataset_imports.py).
      const commit = await committing; expect(commit.status(), await commit.text()).toBe(202);
      expect(commit.request().postDataJSON()).toMatchObject({ source: { kind: 'sessions', project_id: project }, target: { dataset_id: dataset } });
      const jobId = (await commit.json()).result.job_id as string;

      // 3. The backend: the imports job and the dataset table read.
      await expect.poll(async () => (await actor.api.get<{ result: Job }>(`/model-hub/datasets/imports/jobs/${jobId}/`)).result.state, POLL.ASYNC_JOB).toBe('done');
      const [job] = await scopeProbe.pg<{ state: string; total: number; done: number; result: Job['result']; dataset_id: string }>(
        'SELECT state, total, done, result, dataset_id FROM model_hub_datasetimportjob WHERE id=$1', [jobId]);
      expect(job).toMatchObject({ state: 'done', total: 1, done: 1, dataset_id: dataset });
      expect(job.result).toMatchObject({ dataset_id: dataset, rows_created: 1, added: 1 });

      const table = (await read()).result;
      expect(table.column_config.map(column => column.name).sort()).toEqual([...SESSION_FIELDS].sort());
      expect(table.table).toHaveLength(1);
      const cells = await scopeProbe.pg<{ name: string; value: string | null; status: string }>(
        `SELECT col.name, c.value, c.status FROM model_hub_cell c JOIN model_hub_column col ON col.id=c.column_id JOIN model_hub_row r ON r.id=c.row_id
         WHERE c.dataset_id=$1 AND NOT c.deleted AND NOT r.deleted AND NOT col.deleted`, [dataset]);
      const byName = Object.fromEntries(cells.map(cell => [cell.name, cell]));
      expect(Object.keys(byName).sort()).toEqual([...SESSION_FIELDS].sort());
      expect(byName.session_id.value).toBe(label);
      expect(typeof JSON.parse(byName.metrics.value ?? 'null')).toBe('object');
      expect(Array.isArray(JSON.parse(byName.turns.value ?? 'null'))).toBe(true);
      for (const cell of cells) expect(cell.status).toBe('pass');
      const column = Object.fromEntries(table.column_config.map(item => [item.name, item.id]));
      expect((table.table[0][column.session_id] as { cell_value: string }).cell_value).toBe(label);
      expect(await scopeProbe.pg('SELECT organization_id, workspace_id FROM model_hub_dataset WHERE id=$1', [dataset]))
        .toEqual([{ organization_id: actor.organizationId, workspace_id: actor.workspaceId }]);

      // The grid shows the session row, also after a reload.
      await expect(page).toHaveURL(new RegExp(`/dashboard/develop/${dataset}(?:[/?]|$)`), { timeout: UI_READY });
      await expect(page.locator(`.ag-row [col-id="${column.session_id}"]`)).toHaveText([label], { timeout: UI_READY });
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.locator(`.ag-row [col-id="${column.session_id}"]`)).toHaveText([label], { timeout: UI_READY });
      await testInfo.attach('rows', { contentType: 'image/png', body: await page.screenshot() });
    } finally { await context.close(); }
  } finally { await req.dispose(); }
});
