import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// DRAFT: managed execution and one-sided fallibility proofs are still owed.
// Use a normally claimed launch candidate, not a visibility override.
// ManualDatasetSchemaRequestSerializer (serializers/manual_dataset.py).
const CREATE = '/model-hub/develops/create-dataset-manually/';
// SchemaDrawer.jsx TABLE_PARAMS and DatasetSchemaView (views/dataset_schema.py).
const TABLE_PARAMS = { page_size: 500, current_page_index: 0 };
const tablePath = (id: string) => `/model-hub/develops/${id}/get-dataset-table/`;
const schemaPath = (id: string) => `/model-hub/datasets/${id}/schema/`;
// e2e/README.md: browser first-paint budget, bounded separately for each phase.
const UI_READY = 60_000;
// schema:plan: synchronous API/PG commits, not CDC or Temporal waits.
const SETUP_READY = 60_000;
const READBACK_READY = 30_000;
// DatasetSchemaView.get returns this for an undeclared dataset.
const UNDECLARED = { declared: {}, enforce: 'off', preset: '' };

type Schema = { declared: Record<string, unknown>; enforce: string; preset: string };
type Row = { row_id: string; [key: string]: unknown };
type Column = { id: string; name: string };
type Table = { table: Row[]; column_config: Column[]; dataset_config: { schema?: Schema } };
type Envelope<T> = { result: T };
type Seed = { actor: ScopeActor; id: string; name: string; allowed: string; column: Column; rowIds: string[] };

test('DSX-WALK-GRID-12: declare, edit and reopen a dataset schema without exposing another organization’s data', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-GRID-12',
    area: 'dsx-walks',
    userGoal: 'Declare, edit and reopen my dataset schema with its exact preview mode, without disclosing or changing another organization’s dataset.',
    steps: [
      'seed named datasets and exact question values through the API in two organizations',
      'open the owning dataset, inspect its inferred question field and declare the schema',
      'save a declaration with a unique title and enum, then enable Preview mismatches',
      'reload the grid and reopen the exact declaration and preview mode',
      'open the second organization’s own dataset, then refuse its navigation to the first dataset',
      'read back both schemas and source rows, and refuse foreign-organization and sibling-workspace reads and writes',
    ],
    backendChecks: [
      'UI schema writes and table/schema GET readbacks retain the exact declared definition, preset and preview mode.',
      'Postgres retains the exact schema in the owning organization/workspace and leaves source rows and cells unchanged.',
      'Foreign-organization and sibling-workspace schema reads and writes return 404 without changing either owner’s schema or source rows.',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(660_000);
  // setup 60 + eight UI phases * 60 + API 30 + PG 30 + isolation 30 + disposal/headroom 30.
  const ui = expect.configure({ timeout: UI_READY });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const title = `e2e-schema-${suffix}-declaration`;
  const call = async <T,>(actor: ScopeActor, method: string, path: string, body?: unknown,
    params?: Record<string, string | number>): Promise<T> => {
    const response = await scopes.send<T>(actor, method, path, body, params);
    expect(response.status, `${method} ${path}`).toBe(200);
    return response.body;
  };
  const readTable = async (seed: Seed) =>
    (await call<Envelope<Table>>(seed.actor, 'GET', tablePath(seed.id), undefined, TABLE_PARAMS)).result;
  const readSchema = async (seed: Seed) =>
    (await call<Envelope<Schema>>(seed.actor, 'GET', schemaPath(seed.id))).result;
  // Same persisted tables as DATA-E2E-015; bind only these API-minted dataset ids.
  // Snapshot complete records so a side effect cannot hide behind a stable row count.
  const sourceRows = async (id: string) => ({
    rows: await probe.pg('SELECT * FROM model_hub_row WHERE dataset_id=$1 ORDER BY id', [id]),
    cells: await probe.pg('SELECT * FROM model_hub_cell WHERE dataset_id=$1 ORDER BY id', [id]),
    columns: await probe.pg('SELECT * FROM model_hub_column WHERE dataset_id=$1 ORDER BY id', [id]),
  });
  // model_hub/models/develop_dataset.py: organization, workspace, dataset_config.
  const storedSchema = (id: string) => probe.pg(
    "SELECT organization_id, workspace_id, dataset_config->'schema' AS schema FROM model_hub_dataset WHERE id=$1", [id]);
  const exactRows = (table: Table, seed: Seed) => {
    expect(table.column_config.map(({ id, name }) => ({ id, name }))).toEqual([seed.column]);
    expect(table.table.map(row => ({ id: row.row_id, value: (row[seed.column.id] as { cell_value: string }).cell_value }))
      .sort((left, right) => left.id.localeCompare(right.id)))
      .toEqual(seed.rowIds.map(id => ({ id, value: seed.allowed })).sort((left, right) => left.id.localeCompare(right.id)));
  };

  const { a, b, beforeA, beforeB, schemaBeforeB } = await test.step('Seed two isolated datasets and snapshot their source records', async () => {
    const seed = async (actor: ScopeActor, label: string, count: number): Promise<Seed> => {
      const name = `e2e-schema-${suffix}-${label}`;
      const allowed = `e2e-schema-${suffix}-allowed-${label}`;
      const created = await call<Envelope<{ dataset_id: string }>>(actor, 'POST', CREATE, {
        dataset_name: name, number_of_rows: count, columns: [{ name: 'question', type: 'text', role: 'input' }],
      });
      const id = created.result.dataset_id;
      await testInfo.attach(`seeded-dataset-${label}`, { contentType: 'application/json', body: JSON.stringify({
        datasetId: id, name, allowed, title, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      }) });
      const initial = (await call<Envelope<Table>>(actor, 'GET', tablePath(id), undefined, TABLE_PARAMS)).result;
      expect(initial.column_config.map(column => column.name)).toEqual(['question']);
      expect(initial.table).toHaveLength(count);
      const column = { id: initial.column_config[0].id, name: 'question' };
      const rowIds = initial.table.map(row => row.row_id);
      expect(new Set(rowIds).size).toBe(count);
      await testInfo.attach(`seeded-rows-${label}`, { contentType: 'application/json', body: JSON.stringify({
        datasetId: id, column, rowIds,
      }) });
      // DatasetUpdateCellValueRequestSerializer (serializers/contracts.py).
      for (const row_id of rowIds) await call(actor, 'POST', `/model-hub/develops/${id}/update_cell_value/`, {
        row_id, column_id: column.id, new_value: allowed,
      });
      const result = { actor, id, name, allowed, column, rowIds };
      exactRows(await readTable(result), result);
      expect(await readSchema(result)).toEqual(UNDECLARED);
      return result;
    };
    const a = await seed(scopes.ownerA, 'a', 2);
    const b = await seed(scopes.ownerB, 'b', 1);
    expect(a.actor.organizationId).not.toBe(b.actor.organizationId);
    expect(a.id).not.toBe(b.id);
    return { a, b, beforeA: await sourceRows(a.id), beforeB: await sourceRows(b.id), schemaBeforeB: await storedSchema(b.id) };
  }, { timeout: SETUP_READY });

  // presets.js schemaFromInferred + inferSchema.js inferColumns: two populated
  // string rows are required; an inferred enum needs at least three occurrences.
  const inferred = { type: 'object', required: ['question'], properties: { question: { type: 'string' } } };
  const definition = {
    type: 'object', title, required: ['question'],
    properties: { question: { type: 'string', enum: [a.allowed] } }, additionalProperties: false,
  };
  const saved = { declared: definition, enforce: 'off', preset: 'inferred' };
  const preview = { ...saved, enforce: 'check' };
  const expectedStored = [{ organization_id: a.actor.organizationId, workspace_id: a.actor.workspaceId, schema: preview }];

  // Existing scope harness owns authentication and context disposal. The guard is
  // installed before any page; no production or external browser request is sent.
  const contextA = await scopes.openContext(browser, a.actor, { guard: async context => {
    await context.route('**/*', route => new URL(route.request().url()).hostname === 'localhost'
      ? route.continue() : route.abort('blockedbyclient'));
  } });
  try {
    const page = await contextA.newPage();
    page.setDefaultTimeout(UI_READY);
    page.setDefaultNavigationTimeout(UI_READY);
    // DATA-E2E-015 and DevelopDataRightSection: existing grid/menu controls.
    // The first input column is pinned left, so read the row cells in any container.
    const cells = page.locator(`.ag-row [col-id="${a.column.id}"]`);
    const editor = page.getByRole('textbox', { name: 'Declared schema', exact: true });
    const previewButton = page.getByRole('button', { name: 'Preview mismatches', exact: true });
    await test.step('Open the owning dataset and read its exact question values', async () => {
      await page.goto(`/dashboard/develop/${a.id}`, { waitUntil: 'domcontentloaded' });
      await ui(cells).toHaveText([a.allowed, a.allowed]);
    }, { timeout: UI_READY });

    await test.step('Open Schema and inspect the inferred question path', async () => {
      await page.getByRole('button', { name: 'More actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Schema', exact: true }).click();
      // SchemaDrawer InferredRow renders a semantic table cell for each path.
      await ui(page.getByRole('button', { name: 'Inferred', exact: true })).toHaveAttribute('aria-pressed', 'true');
      await ui(page.getByRole('cell', { name: 'question', exact: true })).toHaveText('question');
      await ui(page.getByRole('cell', { name: 'all 2', exact: true })).toHaveText('all 2');
    }, { timeout: UI_READY });

    await test.step('Declare the inferred schema and read the exact editor definition', async () => {
      const writing = page.waitForResponse(response => new URL(response.url()).pathname === schemaPath(a.id)
        && response.request().method() === 'PUT', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Declare', exact: true }).click();
      const response = await writing;
      expect(response.status()).toBe(200);
      const expected = { declared: inferred, enforce: 'off', preset: 'inferred' };
      expect(response.request().postDataJSON()).toEqual(expected);
      expect(await response.json()).toEqual({ status: true, result: expected });
      await ui.poll(async () => JSON.parse(await editor.inputValue())).toEqual(inferred);
      await ui(editor).toBeEnabled();
    }, { timeout: UI_READY });

    await test.step('Edit and save a uniquely titled declaration', async () => {
      await editor.fill(JSON.stringify(definition));
      const writing = page.waitForResponse(response => new URL(response.url()).pathname === schemaPath(a.id)
        && response.request().method() === 'PUT', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Save', exact: true }).click();
      const response = await writing;
      expect(response.status()).toBe(200);
      expect(response.request().postDataJSON()).toEqual(saved);
      expect(await response.json()).toEqual({ status: true, result: saved });
      // JSONB may reorder keys; retain exact structural equality after readback.
      await ui.poll(async () => JSON.parse(await editor.inputValue())).toEqual(definition);
      await ui(editor).toBeEnabled();
    }, { timeout: UI_READY });

    await test.step('Enable preview and show that every sampled row passes', async () => {
      // SchemaDrawer.setEnforce saves immediately when no rows mismatch.
      const writing = page.waitForResponse(response => new URL(response.url()).pathname === schemaPath(a.id)
        && response.request().method() === 'PUT', { timeout: UI_READY });
      await previewButton.click();
      const response = await writing;
      expect(response.status()).toBe(200);
      expect(response.request().postDataJSON()).toEqual(preview);
      expect(await response.json()).toEqual({ status: true, result: preview });
      await ui(previewButton).toHaveAttribute('aria-pressed', 'true');
      await ui(page.getByText('Every sampled row passes the schema', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });

    await test.step('Reload the grid before reopening the saved schema and preview mode', async () => {
      await page.reload({ waitUntil: 'domcontentloaded' });
      // More actions retains row state at opening: wait for the grid first.
      await ui(cells).toHaveText([a.allowed, a.allowed]);
      await page.getByRole('button', { name: 'More actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Schema', exact: true }).click();
      // JSONB may reorder keys; retain exact structural equality after readback.
      await ui.poll(async () => JSON.parse(await editor.inputValue())).toEqual(definition);
      await ui(previewButton).toHaveAttribute('aria-pressed', 'true');
      await ui(page.getByText('Every sampled row passes the schema', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });
  } finally {
    await contextA.close();
  }

  const contextB = await scopes.openContext(browser, b.actor, { guard: async context => {
    await context.route('**/*', route => new URL(route.request().url()).hostname === 'localhost'
      ? route.continue() : route.abort('blockedbyclient'));
  } });
  try {
    const page = await contextB.newPage();
    page.setDefaultTimeout(UI_READY);
    page.setDefaultNavigationTimeout(UI_READY);
    await test.step('Read only the second organization’s own question value', async () => {
      await page.goto(`/dashboard/develop/${b.id}`, { waitUntil: 'domcontentloaded' });
      await ui(page.locator(`.ag-row [col-id="${b.column.id}"]`)).toHaveText([b.allowed]);
      await ui(page.getByText(a.allowed, { exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });

    await test.step('Refuse the foreign dataset URL without disclosing its schema or values', async () => {
      // DatasetNotFound.jsx and shell.notFound.page.spec.ts: availability GET
      // answers DATASET_NOT_FOUND with 404, like the schema endpoint's scope refusal.
      const reading = page.waitForResponse(response => new URL(response.url()).pathname === tablePath(a.id)
        && new URL(response.url()).searchParams.get('column_config_only') === 'true'
        && response.request().method() === 'GET', { timeout: UI_READY });
      await page.goto(`/dashboard/develop/${a.id}`, { waitUntil: 'domcontentloaded' });
      const response = await reading;
      expect(response.status()).toBe(404);
      expect((await response.json()).message).toBe('The specified dataset does not exist or has been deleted.');
      expect(response.request().headers()['x-organization-id']).toBe(b.actor.organizationId);
      expect(response.request().headers()['x-workspace-id']).toBe(b.actor.workspaceId);
      const missing = page.getByTestId('dataset-not-found');
      await ui(missing.getByText('Dataset not found', { exact: true })).toHaveText('Dataset not found');
      await ui(missing.locator('a, button')).toHaveText(['Back to Datasets']);
      await ui(missing.getByRole('link', { name: 'Back to Datasets', exact: true })).toHaveAttribute('href', '/dashboard/develop');
      await ui(page.getByText(a.name, { exact: true })).toHaveCount(0);
      await ui(page.getByText(a.allowed, { exact: true })).toHaveCount(0);
      await ui(page.getByText(title, { exact: true })).toHaveCount(0);
      await ui(page.getByRole('textbox', { name: 'Declared schema', exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });
  } finally {
    await contextB.close();
  }

  await test.step('Read back the exact owner schemas and table values through the API', async () => {
    expect(await readSchema(a)).toEqual(preview);
    expect((await readTable(a)).dataset_config.schema).toEqual(preview);
    exactRows(await readTable(a), a);
    expect(await readSchema(b)).toEqual(UNDECLARED);
    exactRows(await readTable(b), b);
  }, { timeout: READBACK_READY });

  await test.step('Read the scoped schema and unchanged source records from Postgres', async () => {
    expect(await storedSchema(a.id)).toEqual(expectedStored);
    expect(await storedSchema(b.id)).toEqual(schemaBeforeB);
    expect(await sourceRows(a.id)).toEqual(beforeA);
    expect(await sourceRows(b.id)).toEqual(beforeB);
  }, { timeout: READBACK_READY });

  await test.step('Refuse foreign and sibling-workspace schema reads and writes without side effects', async () => {
    for (const actor of [b.actor, scopes.withWorkspace(a.actor, scopes.emptyWorkspace.id)]) {
      const read = await scopes.send(actor, 'GET', schemaPath(a.id));
      expect(read.status).toBe(404);
      expect(JSON.stringify(read.body)).not.toContain(title);
      expect(JSON.stringify(read.body)).not.toContain(a.allowed);
      const write = await scopes.send(actor, 'PUT', schemaPath(a.id), { ...preview, enforce: 'off' });
      expect(write.status).toBe(404);
      expect(await readSchema(a)).toEqual(preview);
      expect(await readSchema(b)).toEqual(UNDECLARED);
      expect(await storedSchema(a.id)).toEqual(expectedStored);
      expect(await storedSchema(b.id)).toEqual(schemaBeforeB);
      expect(await sourceRows(a.id)).toEqual(beforeA);
      expect(await sourceRows(b.id)).toEqual(beforeB);
    }
    exactRows(await readTable(a), a);
    exactRows(await readTable(b), b);
    await testInfo.attach('schema-readback', { contentType: 'application/json', body: JSON.stringify({
      datasetId: a.id, foreignDatasetId: b.id, siblingWorkspaceId: scopes.emptyWorkspace.id,
      schema: preview, foreignSchema: UNDECLARED,
    }) });
  }, { timeout: READBACK_READY });
});
