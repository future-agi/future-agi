import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Source contract: b6411f0929993f3c235c0a21c9af719397be78ef.
// Run with dataset.filtersSystem.expressions claimed in the candidate build.
// No launch overrides, model calls, mocked API responses or database writes.
const CREATE = '/model-hub/develops/create-dataset-manually/';
const RUNS = '/model-hub/experiment-runs/';
const UI_READY = 60_000;
const QUESTIONS = ['seed', 'other', 'longer'];
const LENGTHS = ['4', '5', '6'];
const expressionPath = (id: string) => `/model-hub/develops/${id}/add_expression_column/`;
const columnsPath = (id: string) => `/model-hub/datasets/${id}/result-columns/`;
const tablePath = (id: string) => `/model-hub/develops/${id}/get-dataset-table/`;
type Envelope<T> = { status: boolean; result: T };
type Table = { metadata: { total_rows: number }; column_config: { id: string; name: string }[];
  table: ({ row_id: string } & Record<string, unknown>)[] };
type Definition = { id: string; name: string; kind: string; path?: string; expr?: string;
  applies_to: string; type: string; created_by: string; created_at: string };
type Values = { columns: Definition[]; example_ids: string[]; row_orders: Record<string, number>;
  values: Record<string, Record<string, Record<string, unknown>>>;
  errors: Record<string, string>; cell_errors: Record<string, unknown> };
type Cell = { id: string; row_id: string; column_id: string; value: string | null; status: string };

test('@DSX-WALK-GRID-13: Filter dataset rows and retain expression columns without crossing organizations.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-GRID-13', area: 'dsx-walks',
    userGoal: 'dataset.filtersSystem.expressions: filter dataset rows, compute cells and retain a results expression column',
    steps: [
      'seed named datasets in two organizations, an immutable version, a recorded external run and an existing result column through served APIs',
      'open the dataset from the landing list, filter distinguishable rows by expression, verify the served count, apply, reload and clear',
      'choose More actions > Add column > Expression and test three rows without writing',
      'create the expression column and verify exact grid cells after reload',
      'open results, choose Filter > Expression and Save as a column, preserving the existing definition',
      'reload and use the retained column in an expression filter with an exact match count',
      'refuse organization B reads, previews, creates, edits and full-list replacements against organization A',
    ],
    backendChecks: [
      'the grid count and applied/reloaded table return exactly the middle seeded row, and clearing restores all three rows',
      'preview returns integer values 4, 5 and 6 and leaves Postgres columns and cells unchanged',
      'created expression metadata and three pass cells persist under the owning organization and workspace',
      'the result definition list in Postgres equals the saved API response and retains the existing column',
      'result values are true, false, false for the recorded latencies 12, 4, 6',
      'foreign grid counts, filtered reads, expression and retained-column requests return exactly 404 and both tenants remain unchanged',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  expect(a.organizationId).not.toBe(b.organizationId);
  const suffix = `${testInfo.workerIndex}_${Date.now().toString(36)}_${randomUUID().slice(0, 8)}`;
  const attach = async (name: string, body: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(body),
  });
  const seed = async (actor: typeof a, label: string) => {
    const name = `dsx_expr_${label}_${suffix}`;
    const created = await scopes.send<Envelope<{ dataset_id: string }>>(actor, 'POST', CREATE, {
      dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: 3, number_of_columns: 1,
      columns: [{ name: 'question', type: 'text', role: 'input' }],
    });
    expect(created.status).toBe(200);
    const id = created.body.result.dataset_id;
    await attach(`seeded-dataset-${label}`, { datasetId: id, name,
      organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    const table = await actor.api.get<Envelope<Table>>(tablePath(id), { current_page_index: 0, page_size: 25 });
    expect(table.result.table).toHaveLength(3);
    expect(table.result.column_config.map(c => c.name)).toEqual(['question']);
    for (const [i, row] of table.result.table.entries()) {
      const changed = await scopes.send(actor, 'POST', `/model-hub/develops/${id}/update_cell_value/`, {
        row_id: row.row_id, column_id: table.result.column_config[0].id, new_value: QUESTIONS[i],
      });
      expect(changed.status).toBe(200);
    }
    const cells = await probe.pg<Cell>(
      'SELECT id, row_id, column_id, value, status FROM model_hub_cell WHERE dataset_id = $1 AND NOT deleted ORDER BY id', [id]);
    expect(table.result.table.map(row => cells.find(cell => cell.row_id === row.row_id)?.value))
      .toEqual(QUESTIONS);
    await attach(`seeded-grid-identities-${label}`, { datasetId: id,
      columns: table.result.column_config, rows: table.result.table.map(row => row.row_id), cells });
    return { id, name, table: table.result, cells };
  };
  const own = await seed(a, 'a'), other = await seed(b, 'b');
  const examples = own.table.table.map(() => randomUUID());
  await attach('minted-example-ids', { datasetId: own.id, examples });
  const version = await scopes.send<Envelope<{ id: string }>>(a, 'POST', `/model-hub/datasets/${own.id}/versions/`, {
    description: own.name,
    items: examples.map((example_id, i) => ({ example_id, legacy_row_id: own.table.table[i].row_id,
      input: { question: `synthetic-${i}` }, expected: { answer: 'synthetic' } })),
  });
  expect(version.status).toBe(201);
  await attach('seeded-version', { datasetId: own.id, versionId: version.body.result.id });
  const runId = randomUUID();
  const run = await scopes.send<Envelope<{ id: string; label: string }>>(a, 'POST', RUNS, {
    run_id: runId, dataset_version_id: version.body.result.id,
    expected_items: examples.map(example_id => ({ example_id, trial_number: 1 })),
    evaluator_metric_ids: [], metadata: { name: `dsx_expr_run_${suffix}` },
  });
  expect(run.status).toBe(200);
  expect(run.body.result.id).toBe(runId);
  await attach('seeded-run', { datasetId: own.id, versionId: version.body.result.id, ...run.body.result });
  const recorded = await scopes.send<Envelope<{ items: { id: string; example_id: string }[] }>>(
    a, 'POST', `${RUNS}${runId}/results/`, {
      items: examples.map((example_id, i) => ({ example_id, trial_number: 1,
        receipt_key: `${suffix}_${i}`, status: 'completed', output: { text: `synthetic-output-${i}` },
        latency_ms: [12, 4, 6][i], cost: 0, score_refs: [] })),
    });
  expect(recorded.status).toBe(200);
  await attach('seeded-result-items', { runId, items: recorded.body.result.items });

  const readDefinitions = async (actor: typeof a, datasetId: string) =>
    (await actor.api.get<Envelope<{ columns: Definition[] }>>(columnsPath(datasetId))).result.columns;
  expect(await readDefinitions(a, own.id)).toEqual([]);
  expect(await readDefinitions(b, other.id)).toEqual([]);
  const keptName = `kept_${suffix}`;
  const kept = await scopes.send<Envelope<{ columns: Definition[] }>>(a, 'PUT', columnsPath(own.id), {
    columns: [{ name: keptName, kind: 'path', path: 'output.text', applies_to: 'run' }],
  });
  expect(kept.status).toBe(200);
  expect(kept.body.result.columns).toHaveLength(1);
  await attach('seeded-retained-column', { datasetId: own.id, columns: kept.body.result.columns });
  const gridState = (datasetId: string) => probe.pg<{ id: string; name: string; data_type: string; metadata: unknown }>(
    'SELECT id, name, data_type, metadata FROM model_hub_column WHERE dataset_id = $1 AND NOT deleted ORDER BY id', [datasetId]);
  const storedCells = (datasetId: string) => probe.pg<Cell>(
    'SELECT id, row_id, column_id, value, status FROM model_hub_cell WHERE dataset_id = $1 AND NOT deleted ORDER BY id', [datasetId]);
  const beforeColumns = await gridState(own.id);
  const otherColumns = await gridState(other.id);
  const storedDefinitions = () => probe.pg<{ columns: Definition[]; organization_id: string; workspace_id: string }>(
    `SELECT rc.columns, d.organization_id, d.workspace_id
     FROM model_hub_datasetresultcolumns rc JOIN model_hub_dataset d ON d.id = rc.dataset_id
     WHERE rc.dataset_id = $1 AND NOT d.deleted`, [own.id]);
  const name = `length_${suffix}`;
  const expr = 'len(coalesce(question, "seed"))';
  const gridExpr = 'question = "other"';
  const gridFilter = { column_id: 'system:expression', filter_config: {
    filter_type: 'text', filter_op: 'equals', filter_value: gridExpr,
  } };
  const gridParams = { current_page_index: 0, page_size: 1,
    filters: JSON.stringify([gridFilter]), sort: JSON.stringify([]) };
  const resultName = `slow_${suffix}`;
  const resultExpr = 'latency_ms > 10';
  let columnId = '';
  let savedDefinitions: Definition[] = [];
  const context = await scopes.openContext(browser, a);
  try {
    const origins = new Set([new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin]);
    await context.route('**/*', route => origins.has(new URL(route.request().url()).origin)
      ? route.continue() : route.abort('blockedbyclient'));
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    await page.setViewportSize({ width: 1600, height: 1000 });
    await page.goto(`/dashboard/develop?q=${encodeURIComponent(own.name)}`, { waitUntil: 'domcontentloaded' });
    await page.getByRole('grid', { name: 'Datasets', exact: true })
      .getByRole('link', { name: own.name, exact: true }).click();
    await page.getByRole('tab', { name: 'Data', exact: true }).click();
    await expect(page.locator(`.ag-row [col-id="${own.table.column_config[0].id}"]`)).toHaveCount(3);
    // The dataset filter is a separate door from both expression-column dialogs.
    const gridButton = page.getByTestId('grid-expression-button');
    await gridButton.click();
    const gridDialog = page.getByTestId('expression-dialog').filter({ visible: true });
    const countResponse = page.waitForResponse(r => {
      const url = new URL(r.url());
      return url.pathname === tablePath(own.id) && r.request().method() === 'GET'
        && url.searchParams.get('page_size') === '1'
        && url.searchParams.get('filters') === JSON.stringify([gridFilter]);
    });
    await gridDialog.getByTestId('expression-input').fill(gridExpr);
    const counted = await countResponse;
    expect(counted.status()).toBe(200);
    expect(Object.fromEntries(new URL(counted.url()).searchParams)).toEqual({
      current_page_index: '0', page_size: '1', filters: JSON.stringify([gridFilter]), sort: '[]',
    });
    const countBody = await counted.json() as Envelope<Table>;
    expect(countBody.status).toBe(true);
    expect(countBody.result.metadata.total_rows).toBe(1);
    expect(countBody.result.table.map(row => row.row_id)).toEqual([own.table.table[1].row_id]);
    await expect(gridDialog.getByTestId('expression-count')).toHaveText('Matches 1 of 3 rows');
    // Counting alone must not change the grid or the persisted cells.
    await expect(page.locator(`.ag-row [col-id="${own.table.column_config[0].id}"]`)).toHaveText(QUESTIONS);
    expect(await storedCells(own.id)).toEqual(own.cells);
    const filteredResponse = () => page.waitForResponse(r => {
      const url = new URL(r.url());
      return url.pathname === tablePath(own.id) && r.request().method() === 'GET'
        && Number(url.searchParams.get('page_size')) > 1
        && url.searchParams.get('filters') === JSON.stringify([gridFilter]);
    });
    const appliedResponse = filteredResponse();
    await gridDialog.getByRole('button', { name: 'Apply filter', exact: true }).click();
    await expect(gridDialog).not.toBeVisible();
    await expect(page).toHaveURL(url => url.searchParams.get('expr') === gridExpr);
    const assertFiltered = async (response: Awaited<ReturnType<typeof filteredResponse>>) => {
      expect(response.status()).toBe(200);
      const filtered = await response.json() as Envelope<Table>;
      expect(filtered.status).toBe(true);
      expect(filtered.result.metadata.total_rows).toBe(1);
      expect(filtered.result.table.map(row => row.row_id)).toEqual([own.table.table[1].row_id]);
      const rows = page.locator('.ag-center-cols-container .ag-row');
      await expect(rows).toHaveCount(1);
      await expect(rows).toHaveAttribute('row-id', own.table.table[1].row_id);
      await expect(page.locator(`.ag-row [col-id="${own.table.column_config[0].id}"]`)).toHaveText('other');
    };
    await assertFiltered(await appliedResponse);
    await expect(gridButton).toHaveAttribute('aria-pressed', 'true');
    const reloadedResponse = filteredResponse();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await assertFiltered(await reloadedResponse);
    await expect(page).toHaveURL(url => url.searchParams.get('expr') === gridExpr);
    await gridButton.click();
    await expect(gridDialog.getByTestId('expression-input')).toHaveValue(gridExpr);
    await expect(gridDialog.getByTestId('expression-count')).toHaveText('Matches 1 of 3 rows');
    await gridDialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    await page.locator('.MuiChip-root').filter({ hasText: `Expression: ${gridExpr}` })
      .locator('.MuiChip-deleteIcon').click();
    await expect(page).toHaveURL(url => !url.searchParams.has('expr'));
    await expect(gridButton).toHaveAttribute('aria-pressed', 'false');
    const gridRows = page.locator('.ag-center-cols-container .ag-row');
    await expect(gridRows).toHaveCount(3);
    for (const [i, row] of own.table.table.entries())
      await expect(gridRows.nth(i)).toHaveAttribute('row-id', row.row_id);
    await expect(page.locator(`.ag-row [col-id="${own.table.column_config[0].id}"]`)).toHaveText(QUESTIONS);
    await attach('dataset-expression-filter', { datasetId: own.id, expression: gridExpr,
      matchingRowIds: [own.table.table[1].row_id], restoredRowIds: own.table.table.map(row => row.row_id) });

    await page.locator('[data-action-bar="grid"]').getByRole('button', { name: 'More actions', exact: true }).click();
    await page.getByRole('menuitem', { name: 'Add column', exact: true }).click();
    await page.getByRole('button', { name: 'Expression', exact: true }).click();
    const dialog = page.getByTestId('expression-column-dialog');
    await expect(dialog).toBeVisible();
    await dialog.getByTestId('expression-column-name').fill(name);
    await dialog.getByTestId('expression-input').fill(expr);
    const previewResponse = page.waitForResponse(r => new URL(r.url()).pathname === expressionPath(own.id)
      && r.request().method() === 'POST' && r.request().postDataJSON().dry_run === true);
    await dialog.getByRole('button', { name: 'Test on 3 rows', exact: true }).click();
    const preview = await previewResponse;
    expect(preview.status()).toBe(200);
    expect(preview.request().postDataJSON()).toEqual({ new_column_name: 'preview', expr,
      reads: [own.table.column_config[0].id], dry_run: true });
    expect(await preview.json()).toEqual({ status: true, result: { data_type: 'integer',
      preview_results: own.table.table.map((row, i) => ({ row_id: row.row_id,
        row_number: i + 1, output: LENGTHS[i], status: 'pass', error: null })) } });
    const previewUI = dialog.getByTestId('expression-column-results');
    for (const i of [1, 2, 3]) await expect(previewUI.getByText(`Row ${i}`, { exact: true })).toBeVisible();
    for (const value of LENGTHS) await expect(previewUI.getByText(value, { exact: true })).toHaveCount(1);
    expect(await gridState(own.id)).toEqual(beforeColumns);
    expect(await storedCells(own.id)).toEqual(own.cells);
    const createResponse = page.waitForResponse(r => new URL(r.url()).pathname === expressionPath(own.id)
      && r.request().method() === 'POST' && r.request().postDataJSON().dry_run !== true);
    await dialog.getByRole('button', { name: 'Create column', exact: true }).click();
    const created = await createResponse;
    expect(created.status()).toBe(200);
    const body = await created.json() as Envelope<{ column_id: string; cells: number; data_type: string }>;
    expect(body).toMatchObject({ status: true, result: { cells: 3, data_type: 'integer' } });
    columnId = body.result.column_id;
    await attach('ui-created-expression-column', { datasetId: own.id, columnId });
    await expect(dialog).not.toBeVisible();
    await expect(page.getByText(`Column “${name}” added · 3 cells`, { exact: true })).toBeVisible();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.locator(`.ag-row [col-id="${columnId}"]`)).toHaveText(LENGTHS);
    expect((await gridState(own.id)).find(c => c.id === columnId)).toEqual({ id: columnId, name,
      data_type: 'integer', metadata: { kind: 'expression', new_column_name: name, expr,
        reads: [own.table.column_config[0].id] } });
    const expressionCells = (await storedCells(own.id)).filter(cell => cell.column_id === columnId);
    expect(expressionCells).toHaveLength(3);
    expect(expressionCells.map(cell => cell.row_id).sort()).toEqual(own.table.table.map(row => row.row_id).sort());
    for (const [i, row] of own.table.table.entries())
      expect(expressionCells.find(cell => cell.row_id === row.row_id))
        .toMatchObject({ value: LENGTHS[i], status: 'pass' });
    await attach('ui-created-expression-cells', expressionCells);

    const params = new URLSearchParams({ runs: runId, baseline: 'none' });
    await page.goto(`/dashboard/develop/${own.id}/compare/data?${params}`, { waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'Filter', exact: true }).click();
    const definitionsResponse = page.waitForResponse(r => new URL(r.url()).pathname === columnsPath(own.id)
      && r.request().method() === 'GET');
    await page.getByTestId('filter-expression').click();
    expect((await definitionsResponse).status()).toBe(200);
    const filter = page.getByTestId('expression-dialog').filter({ visible: true });
    await filter.getByTestId('expression-input').fill(resultExpr);
    await expect(filter.getByTestId('expression-count')).toHaveText('Matches 1 of 3 rows');
    await filter.getByRole('button', { name: 'Save as a column…', exact: true }).click();
    const custom = page.getByTestId('custom-column-dialog').filter({ visible: true });
    await expect(custom.getByTestId('custom-column-expr')).toHaveValue(resultExpr);
    const valuesResponse = page.waitForResponse(r => {
      const url = new URL(r.url());
      const draft = url.searchParams.get('draft');
      return url.pathname === `${columnsPath(own.id)}values/` && r.request().method() === 'GET'
        && !!draft && JSON.parse(draft).name === resultName;
    });
    await custom.getByTestId('custom-column-name').fill(resultName);
    const values = await valuesResponse;
    expect(values.status()).toBe(200);
    const draft = await values.json() as Envelope<Values>;
    expect(draft.result.errors).toEqual({});
    expect(draft.result.cell_errors).toEqual({});
    expect(examples.map(id => draft.result.values[id][runId].draft)).toEqual([true, false, false]);
    await expect(custom.getByTestId('custom-column-preview').getByText('true', { exact: true })).toHaveCount(1);
    await expect(custom.getByTestId('custom-column-preview').getByText('false', { exact: true })).toHaveCount(2);
    const saveResponse = page.waitForResponse(r => new URL(r.url()).pathname === columnsPath(own.id)
      && r.request().method() === 'PUT');
    await custom.getByRole('button', { name: 'Save column', exact: true }).click();
    const saved = await saveResponse;
    expect(saved.status()).toBe(200);
    expect(saved.request().postDataJSON().columns.map((c: Definition) => c.name)).toEqual([keptName, resultName]);
    savedDefinitions = (await saved.json() as Envelope<{ columns: Definition[] }>).result.columns;
    expect(savedDefinitions).toHaveLength(2);
    expect(savedDefinitions[0]).toEqual(kept.body.result.columns[0]);
    expect(savedDefinitions[1]).toMatchObject({ name: resultName, kind: 'expression', expr: resultExpr,
      applies_to: 'run', type: 'boolean', created_by: a.userId });
    await attach('ui-created-result-column', { datasetId: own.id, columns: savedDefinitions });
    await expect(custom).not.toBeVisible();
    await expect(page.getByText(`Column “${resultName}” saved for everyone on this dataset`, { exact: true })).toBeVisible();
    expect(await readDefinitions(a, own.id)).toEqual(savedDefinitions);
    expect(await storedDefinitions()).toEqual([{ columns: savedDefinitions,
      organization_id: a.organizationId, workspace_id: a.workspaceId }]);
    await filter.getByRole('button', { name: 'Cancel', exact: true }).click();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'Filter', exact: true }).click();
    await page.getByTestId('filter-expression').click();
    const reopened = page.getByTestId('expression-dialog').filter({ visible: true });
    await reopened.getByTestId('expression-input').fill(`col.${resultName} = true`);
    await expect(reopened.getByTestId('expression-count')).toHaveText('Matches 1 of 3 rows');
    await expect(reopened.getByRole('button', { name: 'Apply filter', exact: true })).toBeEnabled();
    await reopened.getByRole('button', { name: 'Apply filter', exact: true }).click();
    await expect(reopened).not.toBeVisible();
    expect(JSON.parse(new URL(page.url()).searchParams.get('filters')!)).toEqual([
      { type: 'expression', expr: `col.${resultName} = true` },
    ]);
    await expect(page.locator(`.ag-center-cols-container .ag-row[row-id="${examples[0]}"]`)).toBeVisible();
    for (const id of examples.slice(1))
      await expect(page.locator(`.ag-row[row-id="${id}"]`)).toHaveCount(0);
  } finally {
    await context.close();
  }

  const params = { runs: runId, baseline: 'none' };
  const retainedValues = await a.api.get<Envelope<Values>>(`${columnsPath(own.id)}values/`, params);
  const customId = savedDefinitions[1].id;
  expect(examples.map(id => retainedValues.result.values[id][runId][customId])).toEqual([true, false, false]);
  const cellsBeforeRefusals = await storedCells(own.id);
  const columnsBeforeRefusals = await gridState(own.id);
  for (const [actor, datasetId] of [[b, own.id], [a, other.id]] as const) {
    for (const page_size of [1, 25]) {
      const denied = await scopes.send(actor, 'GET', tablePath(datasetId), undefined,
        { ...gridParams, page_size });
      expect(denied.status).toBe(404);
      const message = 'The specified dataset does not exist or has been deleted.';
      expect(denied.body).toEqual({ status: false, type: 'not_found', code: 'not_found',
        detail: message, message, error: message, result: message });
    }
  }
  for (const dry_run of [true, false]) {
    for (const edit of [false, true]) {
      const denied = await scopes.send(b, 'POST', expressionPath(own.id), {
        new_column_name: name, expr, dry_run, ...(edit ? { column_id: columnId, scope: 'all' } : {}),
      });
      expect(denied.status).toBe(404);
      expect(denied.body).toEqual({ status: false, result: 'Dataset not found' });
    }
  }
  expect((await scopes.send(b, 'GET', columnsPath(own.id))).status).toBe(404);
  expect((await scopes.send(b, 'GET', `${columnsPath(own.id)}values/`, undefined, params)).status).toBe(404);
  expect((await scopes.send(b, 'PUT', columnsPath(own.id), { columns: [] })).status).toBe(404);
  expect((await scopes.send(b, 'POST', expressionPath(other.id), {
    new_column_name: name, expr, column_id: columnId, scope: 'all',
  })).status).toBe(404);
  expect(await storedCells(own.id)).toEqual(cellsBeforeRefusals);
  expect(await gridState(own.id)).toEqual(columnsBeforeRefusals);
  expect(await storedDefinitions()).toEqual([{ columns: savedDefinitions,
    organization_id: a.organizationId, workspace_id: a.workspaceId }]);
  expect(await readDefinitions(a, own.id)).toEqual(savedDefinitions);
  expect(await a.api.get<Envelope<Values>>(`${columnsPath(own.id)}values/`, params)).toEqual(retainedValues);
  expect(await gridState(other.id)).toEqual(otherColumns);
  expect(await storedCells(other.id)).toEqual(other.cells);
  expect(await readDefinitions(b, other.id)).toEqual([]);
});
