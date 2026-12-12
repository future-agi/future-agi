import { randomBytes } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import { inspectManagedMock } from '../../lib/managed-mock';
import { MockUpstream } from '../../lib/upstream';

// Pinned source: b6411f0929993f3c235c0a21c9af719397be78ef.
// Requires the candidate's real dataset.collab.translate claim. No launch override,
// product-response mocking, custom-model shadowing, or database writes.
// The existing managed-mock inspector must qualify inference before any request.
const CREATE = '/model-hub/develops/create-dataset-manually/';
const LIST = '/model-hub/develops/get-datasets/';
const UI_READY = 60_000;
const translatePath = (id: string) => `/model-hub/datasets/${id}/translate/`;
type Created = { status: boolean; result: { dataset_id: string; rows_created: number; columns_created: number } };
type Table = { result: { table: { row_id: string }[]; column_config: { id: string; name: string }[] } };
type Listed = { result: { datasets: { id: string; name: string }[]; total_count: number } };
type Info = { status: boolean; result: {
  model: string | null; statistics_included: boolean; dataset_language: string | null;
  other_language_rows: { count: number; row_ids: string[] };
  fields: { column_id: string; name: string; language: string | null; available: string[] }[];
} };
type Translated = { status: boolean; result: {
  target: string; target_name: string; model: string; cost_usd: number | null;
  translations: { column_id: string; name: string; source_language: string; text: string; cached: boolean }[];
} };
type Seed = { dataset: string; name: string; rows: string[]; column: string; values: string[] };
type SourceCell = { id: string; row_id: string; column_id: string; value: string | null };
type Cached = { id: string; dataset_id: string; organization_id: string; workspace_id: string;
  model: string; target: string; source_language: string; text: string };

test('@DSX-WALK-COLLAB-14: Translate a dataset field and section, retain the source, reuse the cache, and refuse another tenant.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-COLLAB-14', area: 'dsx-walks',
    userGoal: 'Read a foreign-language row in English without changing its source or exposing it to another organization.',
    steps: ['seed named datasets and text cells through the API in two organizations',
      'open the dataset from its list and use the grid Translate cell entry',
      'show metadata loading, abort the read, and recover the deep link through Retry',
      'assert the exact translation, copy it, hide it, and close the result',
      'reload, recover metadata through the section Retry, and reuse the persisted cache from both menus',
      'surface a real upstream-format refusal and deny foreign metadata and translation requests'],
    backendChecks: ['GET metadata invokes no inference',
      'Postgres holds the exact dataset-scoped translation while every source cell remains unchanged',
      'reload and section translation reuse the same cache record with zero incremental cost and no extra inference',
      'a malformed provider answer returns 502 and adds no cache entry',
      'tenant B can read its own metadata but receives exact 404 refusals for A; foreign row ids are also refused'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  expect(a.organizationId).not.toBe(b.organizationId);
  const routing = inspectManagedMock();
  await testInfo.attach('managed-mock-routing', { contentType: 'application/json', body: JSON.stringify(routing) });
  // Org A needs a managed model source: translation_model skips the org's own custom models, so
  // `available` stays empty without one. The spec owns that state by enabling managed models
  // through the API (the way gateway/managed-optin-credits.spec.ts does) and reading it back.
  const saved = await a.api.post<{ result: { version: number } }>(
    '/agentcc/gateways/default/update-config/', { managed_models: { enabled: true } });
  expect(saved.result.version).toBeGreaterThan(0);
  expect((await probe.pg<{ managed_models: { enabled: boolean } }>(
    `SELECT managed_models FROM agentcc_org_config WHERE organization_id = $1 AND is_active AND NOT deleted`,
    [a.organizationId])).map(row => row.managed_models.enabled)).toEqual([true]);
  const mock = new MockUpstream();
  const scenario = `${scopes.prefix}-translate`;
  const marker = `e2e-census-${randomBytes(12).toString('hex')}`;
  const source = `Hola, mi pedido no está aquí. ${marker}`;
  const translatedText = `Hello, my order is not here. ${marker}`;
  const stem = `${scopes.prefix}-translate`;
  const seed = async (actor: ScopeActor, suffix: string, values: string[]): Promise<Seed> => {
    const name = `${stem}-${suffix}`;
    const created = await actor.api.post<Created>(CREATE, {
      dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: values.length, number_of_columns: 1,
      columns: [{ name: 'question', type: 'text', role: 'input' }],
    });
    expect(created.status).toBe(true);
    expect(created.result).toMatchObject({ rows_created: values.length, columns_created: 1 });
    const dataset = created.result.dataset_id;
    await testInfo.attach(`seeded-dataset-${suffix}`, { contentType: 'application/json', body: JSON.stringify({
      dataset, name, organizationId: actor.organizationId, workspaceId: actor.workspaceId, userId: actor.userId,
    }) });
    const table = await actor.api.get<Table>(`/model-hub/develops/${dataset}/get-dataset-table/`);
    expect(table.result.table).toHaveLength(values.length);
    expect(table.result.column_config).toHaveLength(1);
    expect(table.result.column_config[0].name).toBe('question');
    const rows = table.result.table.map(row => row.row_id);
    const column = table.result.column_config[0].id;
    await testInfo.attach(`seeded-rows-and-column-${suffix}`, {
      contentType: 'application/json', body: JSON.stringify({ dataset, rows, column }),
    });
    for (const [index, row] of rows.entries()) {
      const updated = await scopes.send(actor, 'POST', `/model-hub/develops/${dataset}/update_cell_value/`, {
        row_id: row, column_id: column, new_value: values[index],
      });
      expect(updated.status).toBe(200);
    }
    return { dataset, name, rows, column, values };
  };
  const own = await seed(a, 'owner', [source, 'Hello, where is my order?', 'Please check the order for me.']);
  const other = await seed(b, 'other', [`Hola, gracias por mi pedido. ${stem}-other`]);
  // Read every live source cell, not just the one chosen for translation.
  const cells = (actor: ScopeActor, data: Seed) => probe.pg<SourceCell>(
    `SELECT c.id,c.row_id,c.column_id,c.value FROM model_hub_cell c
     JOIN model_hub_dataset d ON d.id=c.dataset_id
     JOIN model_hub_row r ON r.id=c.row_id AND r.dataset_id=d.id
     JOIN model_hub_column col ON col.id=c.column_id AND col.dataset_id=d.id
     WHERE d.id=$1 AND d.organization_id=$2 AND d.workspace_id=$3
       AND NOT d.deleted AND NOT c.deleted AND NOT r.deleted AND NOT col.deleted
     ORDER BY c.row_id,c.column_id,c.created_at,c.id`, [data.dataset, actor.organizationId, actor.workspaceId]);
  const cached = (actor: ScopeActor, data: Seed) => probe.pg<Cached>(
    `SELECT t.id::text,t.dataset_id,d.organization_id,d.workspace_id,t.model,t.target,t.source_language,t.text
     FROM model_hub_datasettranslation t JOIN model_hub_dataset d ON d.id=t.dataset_id
     WHERE d.id=$1 AND d.organization_id=$2 AND d.workspace_id=$3 AND NOT d.deleted ORDER BY t.id`,
    [data.dataset, actor.organizationId, actor.workspaceId]);
  const beforeA = await cells(a, own), beforeB = await cells(b, other);
  for (const [index, row] of own.rows.entries()) {
    expect(beforeA.filter(cell => cell.row_id === row && cell.column_id === own.column).at(-1)?.value).toBe(own.values[index]);
  }
  expect(beforeB.filter(cell => cell.row_id === other.rows[0]).at(-1)?.value).toBe(other.values[0]);
  await testInfo.attach('seeded-cell-ids-and-values', {
    contentType: 'application/json', body: JSON.stringify({ tenantA: beforeA, tenantB: beforeB }),
  });
  expect(await cached(a, own)).toEqual([]);
  expect(await cached(b, other)).toEqual([]);
  const path = translatePath(own.dataset);
  const body = { row_id: own.rows[0], column_ids: [own.column], target: 'en' };
  const info = await a.api.get<Info>(path, { row_id: own.rows[0], include_statistics: 'false' });
  expect(info.status).toBe(true);
  expect(info.result.statistics_included).toBe(false);
  expect(info.result.fields).toHaveLength(1);
  expect(info.result.fields[0]).toMatchObject({ column_id: own.column, name: 'question', language: 'es' });
  expect(info.result.fields[0].available).toContain('en');
  expect(info.result.model, 'A missing managed model is not a passing translation walk').toEqual(expect.any(String));
  expect(info.result.model).not.toBe('');
  const model = info.result.model;
  const summary = await a.api.get<Info>(path);
  expect(summary.result).toMatchObject({ dataset_language: 'en', other_language_rows: { count: 1, row_ids: [own.rows[0]] } });
  expect(await mock.inferenceCount(marker)).toBe(0);
  const context = await scopes.openContext(browser, a);
  // Browser calls reach the real app/API only. The managed-mock inspector above
  // separately qualifies backend inference; this is not a response fixture.
  await context.route(url => ['http:', 'https:'].includes(url.protocol) &&
    !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname), route => route.abort('blockedbyclient'));
  try {
    await mock.registerReplyRules(scenario, [{ user_contains: marker, body: JSON.stringify({ [own.column]: translatedText }) }]);
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    // Fault injection aborts GET transport only; every successful response is real.
    // Hold the first request until the loading UI is observed, without a sleep.
    let abortMetadata = true;
    let releaseMetadata!: () => void;
    const metadataGate = new Promise<void>(resolve => { releaseMetadata = resolve; });
    await page.route(url => url.pathname === path && url.searchParams.get('row_id') === own.rows[0], async route => {
      if (route.request().method() !== 'GET' || !abortMetadata) return route.fallback();
      await metadataGate;
      await route.abort('failed');
    });
    const metadataResponse = () => page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === path && url.searchParams.get('row_id') === own.rows[0] &&
        response.request().method() === 'GET';
    });
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    await page.goto(`/dashboard/develop?q=${encodeURIComponent(own.name)}`, { waitUntil: 'domcontentloaded' });
    await page.getByRole('link', { name: own.name, exact: true }).click();
    await expect.poll(() => new URL(page.url()).pathname).toBe(`/dashboard/develop/${own.dataset}`);
    const cell = page.locator(`.ag-row[row-id="${own.rows[0]}"] [col-id="${own.column}"]`);
    await expect(cell).toHaveText(source);
    await cell.click({ button: 'right' });
    await page.getByRole('menuitem', { name: /Translate cell…/ }).click();
    await expect(page.getByTestId('row-tab-row')).toHaveAttribute('aria-selected', 'true');
    await expect.poll(() => new URL(page.url()).searchParams.get('row')).toBe(own.rows[0]);
    const fieldMenu = page.getByTestId('field-more-menu');
    const section = page.getByTestId('row-section-input');
    const sectionInfo = section.getByTestId('section-translation-info');
    await expect(fieldMenu.getByRole('status')).toHaveText('Loading translation options…');
    await expect(sectionInfo).toHaveCount(0);
    releaseMetadata();
    await expect(fieldMenu.getByRole('alert')).toHaveText("Couldn't load translation options.");
    await expect(sectionInfo.getByText("Couldn't load translation options.", { exact: true })).toBeVisible();
    await expect(page.getByTestId('field-translate-to-en')).toHaveCount(0);
    await expect.poll(() => new URL(page.url()).searchParams.get('rtranslate')).toBe(own.column);
    expect(await mock.inferenceCount(marker)).toBe(0);
    abortMetadata = false;
    const recoveredMetadata = metadataResponse();
    await fieldMenu.getByRole('menuitem', { name: 'Retry translation options', exact: true }).click();
    const recovered = await recoveredMetadata;
    expect(recovered.status()).toBe(200);
    expect(await recovered.json()).toEqual(info);
    await expect(fieldMenu.getByRole('alert')).toHaveCount(0);
    await expect(sectionInfo).toHaveCount(0);
    await expect.poll(() => new URL(page.url()).searchParams.get('rtranslate')).toBeNull();
    await expect(page.getByTestId('field-translate-to-en')).toHaveText('English');
    expect(await mock.inferenceCount(marker)).toBe(0);
    const submit = async (testId: string) => {
      expect(inspectManagedMock(), 'Managed routing changed before translation').toEqual(routing);
      const pending = page.waitForResponse(response => new URL(response.url()).pathname === path && response.request().method() === 'POST');
      await page.getByTestId(testId).click();
      const response = await pending;
      return response;
    };
    const assertSuccess = async (response: Awaited<ReturnType<typeof submit>>, hit: boolean) => {
      expect(response.request().postDataJSON()).toEqual(body);
      expect(response.status()).toBe(200);
      const result = await response.json() as Translated;
      expect(result.status).toBe(true);
      expect(result.result).toMatchObject({ target: 'en', target_name: 'English', model,
        translations: [{ column_id: own.column, name: 'question', source_language: 'es', text: translatedText, cached: hit }] });
      expect(result.result.translations).toHaveLength(1);
      if (hit) expect(result.result.cost_usd).toBe(0);
      return result;
    };
    await assertSuccess(await submit('field-translate-to-en'), false);
    const field = page.getByTestId('field-translation');
    await expect(field.getByTestId('translation-text')).toHaveText(translatedText);
    await expect(field.getByText('question · Spanish → English', { exact: true })).toBeVisible();
    await expect(field.getByTestId('translation-status')).toHaveText(`Machine translation · ${model} · not saved`);
    await expect(field.getByTestId('translation-other-rows')).toHaveText('This dataset is mostly English. 1 row is in other languages');
    const stored = await cached(a, own);
    expect(stored).toHaveLength(1);
    expect(stored[0]).toEqual({ id: expect.any(String), dataset_id: own.dataset,
      organization_id: a.organizationId, workspace_id: a.workspaceId,
      model, target: 'en', source_language: 'es', text: translatedText });
    await testInfo.attach('persisted-translation', { contentType: 'application/json', body: JSON.stringify(stored) });
    expect(await cells(a, own)).toEqual(beforeA);
    expect(await mock.inferenceCount(marker)).toBe(1);
    await field.getByRole('button', { name: 'Copy', exact: true }).click();
    await expect(page.getByText('Translation copied', { exact: true })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(translatedText);
    await field.getByRole('button', { name: 'Hide', exact: true }).click();
    await expect(field.getByText('Every translation here is hidden.', { exact: true })).toBeVisible();
    await expect(field.getByTestId('translation-text')).toHaveCount(0);
    await field.getByRole('button', { name: 'Close', exact: true }).click();
    await expect(field).toHaveCount(0);
    abortMetadata = true;
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.getByTestId('row-tab-row')).toHaveAttribute('aria-selected', 'true');
    await expect(sectionInfo.getByRole('alert')).toHaveText("Couldn't load translation options.");
    await expect(section.getByRole('button', { name: 'Translate section', exact: true })).toHaveCount(0);
    abortMetadata = false;
    const sectionMetadata = metadataResponse();
    await sectionInfo.getByRole('button', { name: 'Retry translation options', exact: true }).click();
    const sectionRecovered = await sectionMetadata;
    expect(sectionRecovered.status()).toBe(200);
    expect(await sectionRecovered.json()).toEqual(info);
    await expect(sectionInfo).toHaveCount(0);
    await expect(section.getByRole('button', { name: 'Translate section', exact: true })).toBeEnabled();
    await page.getByTestId('field-more-question').click();
    await page.getByTestId('field-translate').click();
    await assertSuccess(await submit('field-translate-to-en'), true);
    await expect(field.getByTestId('translation-text')).toHaveText(translatedText);
    await expect(field.getByTestId('translation-status')).toHaveText(`Machine translation · ${model} · cached`);
    await field.getByRole('button', { name: 'Close', exact: true }).click();
    await section.getByRole('button', { name: 'Translate section', exact: true }).click();
    await assertSuccess(await submit('translate-to-en'), true);
    await expect(section.getByTestId('translation-text')).toHaveText(translatedText);
    await expect(section.getByTestId('translation-status')).toHaveText(`Machine translation · ${model} · cached`);
    await section.getByTestId('translation-block').getByRole('button', { name: 'Close', exact: true }).click();
    expect(await cached(a, own)).toEqual(stored);
    expect(await cells(a, own)).toEqual(beforeA);
    expect(await mock.inferenceCount(marker)).toBe(1);

    // Failure is from the real translation service parsing an invalid upstream
    // answer, never a mocked product response. It must not masquerade as success.
    await mock.registerReplyRules(scenario, [{ user_contains: marker, body: 'not-json' }]);
    await page.getByTestId('field-more-question').click();
    await page.getByTestId('field-translate').click();
    const failed = await submit('field-translate-to-fr');
    expect(failed.request().postDataJSON()).toEqual({ ...body, target: 'fr' });
    expect(failed.status()).toBe(502);
    expect(await failed.json()).toEqual({ status: false, result: 'Translation failed. Please try again.' });
    await expect(page.getByText('Translation failed. Please try again.', { exact: true })).toBeVisible();
    await expect(field).toHaveCount(0);
    expect(await cached(a, own)).toEqual(stored);
    expect(await mock.inferenceCount(marker)).toBe(2);

    const ownB = await scopes.send<Info>(b, 'GET', translatePath(other.dataset), undefined, { row_id: other.rows[0] });
    expect(ownB.status).toBe(200);
    expect(ownB.body.status).toBe(true);
    expect(ownB.body.result.fields[0].column_id).toBe(other.column);
    for (const method of ['GET', 'POST']) {
      const denied = await scopes.send(b, method, path, method === 'POST' ? body : undefined,
        method === 'GET' ? { row_id: own.rows[0] } : undefined);
      expect(denied.status).toBe(404);
      expect(denied.body).toEqual({ status: false, result: 'Dataset not found' });
    }
    const foreignRow = await scopes.send(a, 'POST', path, { ...body, row_id: other.rows[0] });
    expect(foreignRow.status).toBe(404);
    expect(foreignRow.body).toEqual({ status: false, result: 'Row not found' });
    const hidden = await b.api.get<Listed>(LIST, { search_text: own.name, page: 0, page_size: 25 });
    expect(hidden.result).toMatchObject({ datasets: [], total_count: 0 });
    expect(await cached(a, own)).toEqual(stored);
    expect(await cached(b, other)).toEqual([]);
    expect(await cells(a, own)).toEqual(beforeA);
    expect(await cells(b, other)).toEqual(beforeB);
    expect(await mock.inferenceCount(marker)).toBe(2);
  } finally {
    try { await context.close(); } finally { await mock.clearReplies(scenario); }
  }
});
