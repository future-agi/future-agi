import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor, ScopeActors } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { importApiRows } from '../datasets/row-api-import';

// Complements DATA-E2E-083 without changing its deep-link/contract coverage.
// This walk must reach the copy controls from the datasets landing screen.
const UI_READY = 60_000;
const API = E2E.apiUrl.replace(/\/+$/, '');
const rowPath = (dataset: string, row: string) =>
  `/model-hub/datasets/${dataset}/rows/${row}/`;

type Cell = { cell_id: string; cell_value: string | null };
type RowValues = {
  row_id: string; order: number; row_meta: Record<string, unknown>;
  cells: Record<string, Cell>;
};
type RowRead = { status: boolean; result: RowValues };
type Current = {
  row_id: string; order: number; row_meta?: Record<string, unknown>;
} & Record<string, unknown>;

const copied = (page: Page) => page.evaluate(() =>
  [...(window as unknown as { __copied: string[] }).__copied]);

async function copyFromMenu(page: Page, row: string, item: string): Promise<string> {
  const before = (await copied(page)).length;
  await page.getByRole('button', { name: `Copy ID ${row}`, exact: true }).click({ button: 'right' });
  await page.getByRole('menuitem', { name: item, exact: true }).click();
  await expect.poll(async () => (await copied(page)).length, { timeout: UI_READY }).toBe(before + 1);
  return (await copied(page))[before];
}

async function refused(scopes: ScopeActors, actor: ScopeActor, path: string,
  privateValues: string[], expectedStatus: 403 | 404) {
  const response = await scopes.send<unknown>(actor, 'GET', path);
  expect(response.status).toBe(expectedStatus);
  if (expectedStatus === 403)
    expect(response.body).toMatchObject({ status: false, code: 'organization_unavailable' });
  for (const value of privateValues) expect(JSON.stringify(response.body)).not.toContain(value);
  return response.body;
}

test('copy a row API path from dataset discovery and refuse foreign readers', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-GRID-15', area: 'datasets',
    userGoal: 'Find a dataset, open its row from the grid, and copy a working tenant-scoped API path',
    steps: [
      'import two collector traces into a dataset using the existing row API fixture',
      'start at the datasets landing screen, search for the imported dataset, and click its name',
      'right-click the seeded grid cell and choose Open row, without navigating to a row deep link',
      'copy the API path and curl text from the row id menu, then execute the copied GET with the session',
      'refuse foreign organization, foreign workspace, and forged organization contexts',
    ],
    backendChecks: [
      'the copied GET equals get-row-data and the exact imported cells, row identity and persisted provenance',
      'foreign organization and workspace reads return 404 without values; forged contexts return 403 for existing and missing targets',
      'the owner still reads the same exact row after the refusals',
    ],
    browserChecks: [
      'dataset discovery and the visible grid Open row control reach the row id copy menu',
      'both API copy entries are visible in the candidate build without launch-state overrides',
      'copied curl uses the configured API base and personal-key placeholders, never session credentials',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const a = scopes.ownerA;
  const b = scopes.ownerB;
  expect(a.organizationId).not.toBe(b.organizationId);
  const name = `e2e-row-api-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `${name}-imported`;
  const { dataset, column, rowIds, values, expectedRows } = await importApiRows(scopes, probe, testInfo, name);
  const row = rowIds[1];
  const expected = expectedRows[1];
  const privateValues = expectedRows.flatMap(r => [
    ...Object.values(r.cells), r.source.project_id, r.source.trace_id, r.source.span_id,
  ]);
  await testInfo.attach('row-api-walk-identities', { contentType: 'application/json', body: JSON.stringify({
    dataset, datasetName, row, column, organizationId: a.organizationId, workspaceId: a.workspaceId,
    foreignOrganizationId: b.organizationId,
  }) });

  const context = await scopes.openContext(browser, a);
  try {
    // Only the fixture services are reachable. No API responses or launch state are mocked.
    await context.route('**/*', route => ['localhost', '127.0.0.1'].includes(new URL(route.request().url()).hostname)
      ? route.continue() : route.abort('blockedbyclient'));
    // Like DATA-E2E-083, record clipboard text rather than exercising the OS clipboard.
    await context.addInitScript(() => {
      const writes: string[] = [];
      Object.defineProperty(window, '__copied', { value: writes });
      Object.defineProperty(navigator, 'clipboard', { configurable: true,
        value: { writeText: async (text: string) => { writes.push(String(text)); } } });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);

    await test.step('discover the dataset and open its row through the grid', async () => {
      await page.goto('/dashboard/develop', { waitUntil: 'domcontentloaded' });
      // DevelopView.jsx:872 names search; :1107-1109 opens a clicked dataset.
      await page.getByRole('textbox', { name: 'Search datasets', exact: true }).fill(datasetName);
      const datasetEntry = page.getByText(datasetName, { exact: true });
      await expect(datasetEntry).toBeVisible({ timeout: UI_READY });
      await datasetEntry.click();
      await expect(page).toHaveURL(url => url.pathname === `/dashboard/develop/${dataset}`
        && url.searchParams.get('tab') === 'data' && !url.searchParams.has('row'), { timeout: UI_READY });
      await expect(page.getByRole('heading', { level: 1 })).toHaveText(datasetName, { timeout: UI_READY });
      const cell = page.locator(`.ag-row[row-id="${row}"] [col-id="${column.id}"]`);
      await expect(cell).toHaveText(values[1], { timeout: UI_READY });
      await cell.click({ button: 'right' });
      // gridContextMenu.js:97-100 -> DevelopDataV2.jsx:1804 -> useRowViewUrl.
      const openRow = page.getByRole('menuitem').filter({
        has: page.getByText('Open row', { exact: true }),
      });
      await expect(openRow).toBeVisible({ timeout: UI_READY });
      const opened = page.waitForResponse(response =>
        new URL(response.url()).pathname === `/model-hub/develops/${dataset}/get-row-data/`
        && response.request().method() === 'POST'
        && response.request().postDataJSON().row_id === row, { timeout: UI_READY });
      await openRow.click();
      expect((await opened).status()).toBe(200);
      await expect(page).toHaveURL(url => url.pathname === `/dashboard/develop/${dataset}`
        && url.searchParams.get('row') === row, { timeout: UI_READY });
      await expect(page.getByRole('button', { name: `Copy ID ${row}`, exact: true }))
        .toBeVisible({ timeout: UI_READY });
    });

    await page.getByRole('button', { name: `Copy ID ${row}`, exact: true }).click({ button: 'right' });
    for (const item of ['Copy id', 'Copy API path', 'Copy as API call', 'Copy link'])
      await expect(page.getByRole('menuitem', { name: item, exact: true })).toBeVisible();
    await page.keyboard.press('Escape');

    const copiedPath = await copyFromMenu(page, row, 'Copy API path');
    expect(copiedPath).toBe(`GET ${rowPath(dataset, row)}`);
    const [method, path] = copiedPath.split(' ');
    const call = await copyFromMenu(page, row, 'Copy as API call');
    expect(call).toBe('# Create a personal API key pair at /dashboard/keys\n' + [
      `curl -X GET "${API}${path}"`,
      '-H "X-Api-Key: $FI_API_KEY"',
      '-H "X-Secret-Key: $FI_SECRET_KEY"',
    ].join(' \\\n  '));
    expect(call).not.toMatch(/Bearer|Authorization|JWT|Cookie/i);
    expect(await copyFromMenu(page, row, 'Copy id')).toBe(row);

    // This executes the copied GET with the session, not the literal personal-key curl command.
    const inPage = await page.evaluate(async ({ api, method, path }) => {
      const response = await fetch(`${api}${path}`, { method, headers: {
        Authorization: `Bearer ${localStorage.getItem('accessToken')}`,
        'X-Organization-Id': sessionStorage.getItem('organizationId') ?? '',
        'X-Workspace-Id': sessionStorage.getItem('workspaceId') ?? '',
      } });
      return { status: response.status, body: await response.json() as RowRead };
    }, { api: API, method, path });
    expect(inPage.status).toBe(200);
    expect(inPage.body.status).toBe(true);
    const result = inPage.body.result;
    expect(result.row_id).toBe(row);
    expect(result.row_meta.source).toEqual(expected.source);
    expect(Object.fromEntries(Object.entries(result.cells).map(([id, cell]) => [id, cell.cell_value])))
      .toEqual(expected.cells);
    expect(JSON.stringify(result)).not.toContain(values[0]);
    const current = (await a.api.post<{ result: { current: Current } }>(
      `/model-hub/develops/${dataset}/get-row-data/`, { row_id: row })).result.current;
    const { row_id, order, row_meta, ...cells } = current;
    expect(result).toEqual({ row_id, order, row_meta: row_meta ?? {}, cells });

    for (const [id, value] of Object.entries(expected.cells)) {
      expect(await probe.pg<{ id: string; value: string }>(
        `SELECT id::text AS id, value FROM model_hub_cell
         WHERE dataset_id=$1::uuid AND row_id=$2::uuid AND column_id=$3::uuid AND NOT deleted`,
        [dataset, row, id])).toEqual([{ id: result.cells[id].cell_id, value }]);
    }
    expect(await probe.pg(
      `SELECT r.id::text AS row_id, r."order", d.organization_id::text, d.workspace_id::text
       FROM model_hub_row r JOIN model_hub_dataset d ON d.id=r.dataset_id
       WHERE r.id=$1::uuid AND r.dataset_id=$2::uuid AND NOT r.deleted AND NOT d.deleted`,
      [row, dataset])).toEqual([{ row_id: row, order: result.order,
      organization_id: a.organizationId, workspace_id: a.workspaceId }]);
    expect(await probe.pg(
      `SELECT dataset_id::text, row_id::text, kind, project_id::text, trace_id, span_id, session_id,
         organization_id::text, workspace_id::text FROM model_hub_row_source WHERE row_id=$1::uuid`, [row]))
      .toEqual([{ dataset_id: dataset, row_id: row, kind: 'trace', project_id: expected.source.project_id,
        trace_id: expected.source.trace_id, span_id: expected.source.span_id, session_id: null,
        organization_id: a.organizationId, workspace_id: a.workspaceId }]);

    await test.step('refuse foreign readers while preserving the owner read', async () => {
      await refused(scopes, b, path, privateValues, 404);
      await refused(scopes, scopes.withWorkspace(a, scopes.emptyWorkspace.id), path, privateValues, 404);
      const forged = { ...b, organizationId: a.organizationId, workspaceId: a.workspaceId };
      const forbiddenBody = await refused(scopes, forged, path, privateValues, 403);
      for (const missing of [rowPath(dataset, randomUUID()), rowPath(randomUUID(), randomUUID())])
        expect(await refused(scopes, forged, missing, privateValues, 403)).toEqual(forbiddenBody);
      const own = await scopes.send<RowRead>(a, 'GET', path);
      expect(own.status).toBe(200);
      expect(own.body).toEqual(inPage.body);
    });
    await testInfo.attach('row-api-walk-copied', { contentType: 'application/json',
      body: JSON.stringify({ copiedPath, call, reachedFrom: '/dashboard/develop' }) });
  } finally {
    await context.close();
  }
});
