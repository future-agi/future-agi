import type { BrowserContext, Locator, Page, Request } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor, ScopeActors } from '../../lib/scope-actors';
import type { StateProbe } from '../../lib/state-probe';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// model_hub/urls.py, ManualDatasetCreateRequestSerializer and DatasetAddRowsRequestSerializer.
const CREATE = '/model-hub/develops/create-dataset-manually/';
const path = (id: string, action: string) => `/model-hub/develops/${id}/${action}/`;
// mappingModel.js IMPORTS_PATH: GenerateRowsDialog's preview and commit.
const IMPORTS = '/model-hub/datasets/imports/';
// SyntheticDataSerializer and the flow-local labelled chat/embedding STANDIN.
const MODEL = 'gpt-4o-mini';
const COLUMNS = ['question', 'context', 'citation'];
const UI_READY = 60_000;
type Table = { result: { table: { row_id: string; [key: string]: any }[]; column_config: { id: string; name: string }[] } };
type Fixture = { id: string; kb: string; file: string; name: string; selected: string; row: string; passage: string; citation: string; original: string[]; questionColumn: string };

async function seed(scopes: ScopeActors, actor: ScopeActor, context: BrowserContext, probe: StateProbe, name: string): Promise<Fixture> {
  const model = await scopes.send(actor, 'POST', '/model-hub/custom_models/create/', {
    model_provider: 'openai', model_name: MODEL, input_token_cost: 0, output_token_cost: 0,
    config_json: { key: 'synthetic-standin-only', api_base: 'http://localhost:18083/v1' },
  });
  expect(model.status).toBe(200);
  const created = await scopes.send<{ result: { dataset_id: string } }>(actor, 'POST', CREATE, {
    dataset_name: name, number_of_rows: 1,
    columns: COLUMNS.map(column => ({ name: column, type: 'text', role: column === 'question' ? 'input' : 'metadata' })),
  });
  expect(created.status).toBe(200);
  const id = created.body.result.dataset_id;
  const selected = `selected-${name}`;
  const added = await scopes.send(actor, 'POST', path(id, 'add_rows'), {
    rows: [selected, `unselected-${name}`].map(question => ({ cells: [{ column_name: 'question', value: question }] })),
  });
  expect(added.status).toBe(200);
  const table = await scopes.send<Table>(actor, 'GET', path(id, 'get-dataset-table'), undefined, { current_page_index: 0, page_size: 25 });
  expect(table.status).toBe(200);
  const original = table.body.result.table.map(row => row.row_id);
  const questionColumn = table.body.result.column_config.find(column => column.name === 'question')!.id;
  expect(table.body.result.table.map(row => row[questionColumn].cell_value)).toEqual([null, selected, `unselected-${name}`]);
  // LegacyKnowledgeBaseMutationRequestSerializer plus CreateKnowledgeBaseView's multipart file input.
  const passage = `Refunds for ${name} take exactly seven days.`;
  const upload = await context.request.post(`${E2E.apiUrl}/model-hub/knowledge-base/`, {
    headers: scopes.headers(actor), multipart: { name: `${name}-kb`,
      file: { name: 'support.txt', mimeType: 'text/plain', buffer: Buffer.from(passage) } },
  });
  const uploaded = await upload.json();
  expect(upload.status(), JSON.stringify(uploaded)).toBe(200);
  const kb = uploaded.result.kb_id;
  const file = uploaded.result.file_ids[0];
  await expect.poll(async () => {
    const rows = await probe.pg<{ status: string; last_error: string | null }>('SELECT status, last_error FROM model_hub_knowledgebasefile WHERE id=$1', [kb]);
    if (rows[0]?.last_error) throw new Error(rows[0].last_error);
    return rows[0]?.status;
  }, POLL.ASYNC_JOB).toBe('Completed');
  // KBIndexer.process_content writes these real syn rows; model embeddings alone are substituted.
  const chunks = await probe.ch<{ keys: string[]; values: string[] }>(
    'SELECT metadata.key AS keys, metadata.value AS values FROM syn FINAL WHERE eval_id={kb:UUID} AND deleted=0', { kb });
  expect(chunks).toHaveLength(1);
  const metadata = Object.fromEntries(chunks[0].keys.map((key, index) => [key, chunks[0].values[index]]));
  expect(metadata.organization_id).toBe(actor.organizationId);
  expect(metadata.file_id).toBe(file);
  expect(metadata.chunk_text).toBe(passage);
  const citation = `kb:${kb}/file:${file}/chunk:${metadata.chunk_id}`;
  return { id, kb, file, name, selected, row: original[1], passage, citation, original, questionColumn };
}

// One generated batch: from the selected row only, or grounded in the owned knowledge base too.
type Batch = 'rows' | 'kb';

async function checkRows(scopes: ScopeActors, probe: StateProbe, actor: ScopeActor, data: Fixture, batches: Batch[], perturb?: string) {
  const response = await scopes.send<Table>(actor, 'GET', path(data.id, 'get-dataset-table'), undefined, { current_page_index: 0, page_size: 25 });
  expect(response.status).toBe(200);
  const { table, column_config: columns } = response.body.result;
  const col = (name: string) => columns.find(column => column.name === name)!.id;
  const selected = perturb === 'sources' ? `wrong-${data.selected}` : data.selected;
  const generated = (batch: Batch) => batch === 'kb'
    ? [`STANDIN | ${selected} | ${data.name}`, data.passage, perturb === 'citation' ? 'wrong-citation' : data.citation]
    : [`STANDIN | ${selected} | ${data.name}`, '', ''];
  const expected = [[null, null, null], [data.selected, "", ""], [`unselected-${data.name}`, "", ""], ...batches.map(generated)];
  expect(table.map(row => COLUMNS.map(name => row[col(name)].cell_value))).toEqual(expected);
  expect(table.slice(0, 3).map(row => row.row_id)).toEqual(data.original);
  const cells = await probe.pg<{ row_id: string; name: string; value: string | null }>(
    'SELECT r.id AS row_id, col.name, c.value FROM model_hub_row r JOIN model_hub_cell c ON c.row_id=r.id JOIN model_hub_column col ON col.id=c.column_id WHERE r.dataset_id=$1 AND NOT r.deleted AND NOT c.deleted ORDER BY r."order"', [data.id]);
  const persisted = new Map<string, Record<string, string | null>>();
  for (const cell of cells) persisted.set(cell.row_id, { ...persisted.get(cell.row_id), [cell.name]: cell.value });
  expect([...persisted].map(([id, values]) => ({ id, values: COLUMNS.map(column => values[column] ?? null) })))
    .toEqual(table.map((row, index) => ({ id: row.row_id, values: expected[index] })));
  expect(await probe.pg('SELECT organization_id, workspace_id FROM model_hub_dataset WHERE id=$1', [data.id]))
    .toEqual([{ organization_id: actor.organizationId, workspace_id: actor.workspaceId }]);
  return table.map(row => row.row_id);
}

async function openSelection(page: Page, data: Fixture, foreign: Fixture) {
  // DevelopDataV2.jsx getRowId uses row_id; AG Grid's selection checkbox is in the pinned row.
  await page.locator(`.ag-pinned-left-cols-container .ag-row[row-id="${data.row}"]`).getByRole('checkbox').check();
  await page.getByRole('button', { name: 'Generate more like these (1)', exact: true }).click();
  // GenerateRowsDialog.jsx: the mounted dialog; its "Based on" group starts on the selected rows.
  const dialog = page.getByTestId('generate-rows-dialog');
  await expect(dialog.getByRole('heading', { name: 'Generate rows', exact: true })).toBeVisible();
  await expect(dialog.getByText('Based on', { exact: true })).toBeVisible();
  const rows = dialog.getByRole('radio', { name: 'the 1 selected row', exact: true });
  await expect(rows).toBeChecked();
  // Only this organization's knowledge base is offered as a source.
  await dialog.getByRole('radio', { name: 'a knowledge base', exact: true }).check({ timeout: UI_READY });
  await dialog.getByRole('combobox', { name: 'Knowledge base', exact: true }).click();
  await expect(page.getByRole('option', { name: `${foreign.name}-kb`, exact: true })).toHaveCount(0);
  await page.getByRole('option', { name: `${data.name}-kb`, exact: true }).click();
  await rows.check();
  await expect(rows).toBeChecked();
  return dialog;
}

// GenerateRowsDialog.jsx: preview drafts from the selected row, then commit them as a durable import job.
async function generateFromSelection(page: Page, dialog: Locator, data: Fixture) {
  await dialog.getByRole('spinbutton', { name: 'How many' }).fill('1');
  await dialog.getByRole('textbox', { name: 'Instructions', exact: true }).fill(data.name);
  await dialog.getByRole('textbox', { name: 'Search Model', exact: true }).click();
  await page.getByLabel('Search Model', { exact: true }).fill(MODEL);
  await page.getByText(MODEL, { exact: true }).last().click();
  const imports = (op: string) => (request: Request) => new URL(request.url()).pathname === IMPORTS &&
    request.method() === 'POST' && request.postDataJSON()?.op === op && !request.postDataJSON()?.estimate_only;
  const previewRequest = page.waitForRequest(imports('preview'));
  await dialog.getByRole('button', { name: 'Generate', exact: true }).click();
  const preview = await previewRequest;
  const previewed = await preview.response();
  const previewBody = await previewed!.json();
  expect(previewed!.status(), JSON.stringify(previewBody)).toBe(200);
  const source = { kind: 'generate', basis: 'rows', row_ids: [data.row], n: 1, keep: [], instructions: data.name, model: MODEL };
  expect(preview.postDataJSON()).toEqual({ op: 'preview', source, target: { dataset_id: data.id } });
  await expect(dialog.getByRole('heading', { name: 'Generated rows', exact: true })).toBeVisible();
  await expect(dialog.getByTestId('generate-draft')).toHaveCount(1);
  await expect(dialog.getByTestId('generate-input')).toHaveText(`STANDIN | ${data.selected} | ${data.name}`);
  const commitRequest = page.waitForRequest(imports('commit'));
  await dialog.getByRole('button', { name: 'Save 1 row', exact: true }).click();
  const commit = await commitRequest;
  const committed = await commit.response();
  expect(committed!.status(), JSON.stringify(await committed!.json())).toBe(202);
  expect(commit.postDataJSON()).toEqual({ op: 'commit', source, target: { dataset_id: data.id }, temp_ids: ['0'], edits: {},
    preview_id: previewBody.result.preview_id, idempotency_key: expect.any(String) });
  await expect(page.getByText('1 generated row saved.', { exact: true })).toBeVisible();
  await expect(dialog).toHaveCount(0);
  return source;
}

test('DATA-E2E-037: selected examples generate persisted knowledge-grounded rows', {
  tag: ['@flow'], annotation: flowAnnotation({ id: 'DATA-E2E-037', area: 'datasets',
    userGoal: 'Generate and persist rows like selected examples, optionally grounded in an owned knowledge base, without including other rows or changing existing data',
    steps: ['provision two synthetic organizations and upload each knowledge base through the public API',
      'select one saved row, open Generate more like these, see the selected row as the source and only owned knowledge bases offered',
      'generate drafts from the selected row and save them, then reload and do it again',
      'generate from the selected row grounded in the knowledge base and replay its saved source IDs, then read exact persisted rows and citations',
      'reject foreign dataset, row and knowledge-base IDs and sibling workspace requests'],
    backendChecks: ['only selected examples and scoped indexed passages reach the model',
      'the preview and commit requests carry exactly the selected row and the commit saves the reviewed preview',
      'generated rows and exact source citations agree in API, PostgreSQL and reloaded UI; saved source IDs replay',
      'foreign organization and sibling workspace references are refused without writes'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  // Provision 120 + two actors * (ASYNC_JOB 60 + eight UI_READY 480) seconds.
  test.setTimeout(1_200_000);
  const perturb = process.env.E2E_MORE_PERTURB;
  if (perturb && !['sources', 'citation', 'isolation'].includes(perturb)) throw new Error('Unknown perturbation');
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const contexts = await Promise.all([scopes.openContext(browser, scopes.ownerA), scopes.openContext(browser, scopes.ownerB)]);
  try {
    for (const context of contexts) await context.route('**/*', route => {
      const url = new URL(route.request().url());
      return url.hostname === 'localhost' || ['data:', 'blob:'].includes(url.protocol) ? route.continue() : route.abort('blockedbyclient');
    });
    const fixtures = [];
    for (const [index, actor] of [scopes.ownerA, scopes.ownerB].entries()) {
      fixtures.push(await seed(scopes, actor, contexts[index], probe, `e2e-more-${index}-${suffix}`));
    }
    await testInfo.attach('source-identities', { contentType: 'application/json', body: JSON.stringify({ fixtures,
      organizations: [scopes.ownerA.organizationId, scopes.ownerB.organizationId], modelBoundary: 'chat and embeddings: labelled STANDIN' }) });
    for (const [index, actor] of [scopes.ownerA, scopes.ownerB].entries()) {
      const data = fixtures[index];
      const foreign = fixtures[1 - index];
      const page = await contexts[index].newPage();
      page.setDefaultTimeout(UI_READY);
      await page.goto(`/dashboard/develop/${data.id}?tab=data`);
      const source = await generateFromSelection(page, await openSelection(page, data, foreign), data);
      await checkRows(scopes, probe, actor, data, ['rows'], perturb);
      await page.reload();
      expect(await generateFromSelection(page, await openSelection(page, data, foreign), data)).toEqual(source);
      await page.reload();
      await checkRows(scopes, probe, actor, data, ['rows', 'rows']);
      // The selection dialog grounds on rows or a knowledge base, not both; the append API takes both source IDs.
      const config = { generation_mode: 'append', model: MODEL, num_rows: 1,
        columns: COLUMNS.map(name => ({ name, data_type: 'text' })),
        dataset: { name: data.name, description: data.name, instructions: '' },
        reference_row_ids: [data.row], kb_id: data.kb };
      const grounded = await scopes.send(actor, 'POST', path(data.id, 'add_synthetic_data'), config);
      expect(grounded.status, JSON.stringify(grounded.body)).toBe(200);
      await checkRows(scopes, probe, actor, data, ['rows', 'rows', 'kb'], perturb);
      const saved = await scopes.send<{ result: { data: unknown } }>(actor, 'GET', path(data.id, 'synthetic-config'), undefined, { generation_mode: 'append' });
      expect(saved.body.result.data).toEqual(config);
      const replay = await scopes.send(actor, 'PUT', path(data.id, 'update-synthetic-config'), { ...config, regenerate: true });
      expect(replay.status, JSON.stringify(replay.body)).toBe(200);
      const identities = await checkRows(scopes, probe, actor, data, ['rows', 'rows', 'kb', 'kb']);
      await page.reload();
      await expect(page.locator(`.ag-row [col-id="${data.questionColumn}"]`)).toHaveText([
        'Empty', data.selected, `unselected-${data.name}`, ...Array(4).fill(`STANDIN | ${data.selected} | ${data.name}`),
      ], { timeout: UI_READY });
      await testInfo.attach(`grounded-${index}`, { contentType: 'image/png', body: await page.screenshot({ fullPage: true }) });
      const refused = perturb === 'isolation' ? 200 : 404;
      for (const patch of [{ kb_id: foreign.kb }, { reference_row_ids: [foreign.row] }]) {
        expect((await scopes.send(actor, 'POST', path(data.id, 'add_synthetic_data'), { ...config, ...patch })).status).toBe(refused);
      }
      const target = { dataset_id: data.id };
      expect((await scopes.send(actor, 'POST', IMPORTS, { op: 'preview', source: { ...source, row_ids: [foreign.row] }, target })).status)
        .toBe(refused);
      const outsiders = [index === 0 ? scopes.ownerB : scopes.ownerA];
      if (index === 0) outsiders.push(scopes.withWorkspace(actor, scopes.emptyWorkspace.id));
      for (const outsider of outsiders) {
        expect((await scopes.send(outsider, 'POST', path(data.id, 'add_synthetic_data'), config)).status).toBe(404);
        expect((await scopes.send(outsider, 'PUT', path(data.id, 'update-synthetic-config'), { ...config, regenerate: true })).status).toBe(404);
        expect((await scopes.send(outsider, 'POST', IMPORTS, { op: 'preview', source, target })).status).toBe(404);
      }
      expect(await checkRows(scopes, probe, actor, data, ['rows', 'rows', 'kb', 'kb'])).toEqual(identities);
    }
  } finally { await Promise.all(contexts.map(context => context.close())); }
});
