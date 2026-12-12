import { test, expect } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Draft: managed/browser execution and one-sided fallibility proofs are still owed.
// The launch sources door is separately owned; this spec must not override that gate.
// ManualDatasetSchemaRequestSerializer; develops/create-dataset-manually action.
const CREATE = '/model-hub/develops/create-dataset-manually/';
// frontend/src/utils/axios.js: develop.r2.importSources/importSource.
const sourcesPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/sources/`;
const sourcePath = (datasetId: string, sourceId: string) => `${sourcesPath(datasetId)}${sourceId}/`;
// README Writing a flow: browser first-paint budget, not a CDC/job wait.
const UI_READY = 60_000;

type Created = { result: { dataset_id: string } };
type Source = { id: string; name: string; window: string; on_refresh: string; paused: boolean };
type SourceList = { result: { sources: Source[]; total: number; page: number; page_size: number } };
type StoredSource = Source & {
  dataset_id: string; config: unknown; organization_id: string; workspace_id: string;
};

// Lifecycle only: no refresh, generated rows, connector credentials or job-completion claims.
test('DSX-WALK-IN-05: Edit, pause, resume and remove a saved dataset source without crossing scope.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-IN-05', area: 'dsx-walks',
    userGoal: 'Manage a saved dataset import source durably while keeping other datasets and scopes unchanged',
    steps: [
      'seed two owner datasets and credential-free saved dataset sources through the API; attach their IDs',
      'open Sources 1, edit the source name, pause and resume it, reloading after each change',
      'refuse foreign-organization and sibling-workspace source lists and mutations without changing either source',
      'remove the edited source in the UI and reload; retain the untouched control source',
    ],
    backendChecks: [
      'Postgres stores the exact source IDs, dataset scopes, names, preview configs, 7d window, append mode and paused state',
      'authorized source lists match the renamed, paused, resumed and removed states after UI actions and reloads',
      'foreign-organization and sibling-workspace GET, POST, PATCH and DELETE return 404 and leave both source rows unchanged',
      'removal hard-deletes only the selected source; the control source remains exact in Postgres and the list API',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const a = scopes.ownerA;
  const b = scopes.ownerB;
  const sibling = scopes.withWorkspace(a, scopes.emptyWorkspace.id);
  const stem = `e2e-dsx-in05-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const originalName = `${stem}-source`, editedName = `${stem}-edited`, controlName = `${stem}-control`;
  const makeDataset = async (dataset_name: string) => {
    const response = await scopes.send<Created>(a, 'POST', CREATE, {
      dataset_name, model_type: 'GenerativeLLM', number_of_rows: 0, number_of_columns: 1,
      columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    expect(response.status).toBe(200);
    return response.body.result.dataset_id;
  };
  const datasetId = await makeDataset(`${stem}-target`);
  const controlDatasetId = await makeDataset(`${stem}-origin`);
  await testInfo.attach('seeded-datasets', { contentType: 'application/json', body: JSON.stringify({
    datasetId, controlDatasetId, organizationId: a.organizationId, workspaceId: a.workspaceId,
    foreignOrganizationId: b.organizationId, siblingWorkspaceId: sibling.workspaceId,
  }) });

  // SourceCreateSerializer / ImportRequestSerializer: no credentials or connector config.
  const config = (from: string, to: string) => ({
    op: 'preview', source: { kind: 'dataset', dataset_id: from }, target: { dataset_id: to },
  });
  const importConfig = config(controlDatasetId, datasetId);
  const controlConfig = config(datasetId, controlDatasetId);
  const makeSource = async (id: string, name: string, sourceConfig: typeof importConfig) => {
    const response = await scopes.send<{ result: Source }>(a, 'POST', sourcesPath(id), { name, import: sourceConfig });
    expect(response.status).toBe(201);
    return response.body.result.id;
  };
  const sourceId = await makeSource(datasetId, originalName, importConfig);
  await testInfo.attach('seeded-source', { contentType: 'application/json', body: JSON.stringify({ datasetId, sourceId }) });
  const controlId = await makeSource(controlDatasetId, controlName, controlConfig);
  await testInfo.attach('seeded-control-source', { contentType: 'application/json', body: JSON.stringify({ controlDatasetId, controlId }) });

  const sourceFields = ({ id, name, window, on_refresh, paused }: Source): Source =>
    ({ id, name, window, on_refresh, paused });
  const expectedSource = (id: string, name: string, paused = false): Source =>
    ({ id, name, window: '7d', on_refresh: 'append', paused });
  const controlSource = expectedSource(controlId, controlName);
  const list = async (id: string) => {
    const response = await scopes.send<SourceList>(a, 'GET', sourcesPath(id));
    expect(response.status).toBe(200);
    return { ...response.body.result, sources: response.body.result.sources.map(sourceFields) };
  };
  // DatasetImportSource model: direct synchronous PG writes, no CDC or Temporal wait.
  const stored = () => probe.pg<StoredSource>(
    `SELECT s.id, s.dataset_id, s.name, s.config, s.window, s.on_refresh, s.paused,
       d.organization_id, d.workspace_id
     FROM model_hub_datasetimportsource s JOIN model_hub_dataset d ON d.id=s.dataset_id
     WHERE s.dataset_id=ANY($1::uuid[]) ORDER BY s.dataset_id, s.id`, [[datasetId, controlDatasetId]]);
  // ImportRequestSerializer supplies these defaults; DatasetImportSourcesView.post
  // stores imports.plain(config) unchanged. describe_source returns the same config as `import`.
  const storedConfig = (value: typeof importConfig) => ({ ...value, estimate_only: false, expected: 'empty' });
  const expectedStored = (id: string, dataset_id: string, name: string, value: typeof importConfig, paused = false): StoredSource => ({
    ...expectedSource(id, name, paused), dataset_id, config: storedConfig(value),
    organization_id: a.organizationId, workspace_id: a.workspaceId,
  });
  const controlStored = expectedStored(controlId, controlDatasetId, controlName, controlConfig);
  const assertState = async (name: string, paused: boolean, removed = false) => {
    const expected = removed ? [controlStored] : [expectedStored(sourceId, datasetId, name, importConfig, paused), controlStored];
    expected.sort((left, right) => left.dataset_id.localeCompare(right.dataset_id) || left.id.localeCompare(right.id));
    expect(await stored()).toEqual(expected);
    // PageSerializer defaults: page 0, page_size 25; each freshly minted dataset has one source.
    expect(await list(datasetId)).toEqual({ sources: removed ? [] : [expectedSource(sourceId, name, paused)],
      total: removed ? 0 : 1, page: 0, page_size: 25 });
    expect(await list(controlDatasetId)).toEqual({ sources: [controlSource], total: 1, page: 0, page_size: 25 });
  };
  await assertState(originalName, false);

  const context = await scopes.openContext(browser, a);
  try {
    const origins = new Set([new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin]);
    await context.route('**/*', route => origins.has(new URL(route.request().url()).origin)
      ? route.continue() : route.abort('blockedbyclient'));
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    // routes/paths.js develop + DatasetHeaderBar.jsx mounts SavedSourcesChip on this dataset route.
    await page.goto(`/dashboard/develop/${datasetId}`, { waitUntil: 'domcontentloaded' });
    const chip = page.getByTestId('import-sources-chip');
    const item = page.getByTestId('import-source');
    const responseFor = (method: string, path = sourcePath(datasetId, sourceId)) =>
      page.waitForResponse(response => new URL(response.url()).pathname === path && response.request().method() === method,
        { timeout: UI_READY });
    // Existing SavedSourcesChip.jsx hooks scope the popover; text/role locate its actions.
    const openSource = async (name: string, paused: boolean) => {
      await expect(chip).toHaveText('Sources 1', { timeout: UI_READY });
      await chip.click();
      await expect(item).toHaveCount(1, { timeout: UI_READY });
      await expect(item.getByText(name, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(item.getByText('Paused', { exact: true })).toHaveCount(paused ? 1 : 0, { timeout: UI_READY });
      await expect(item.getByRole('button', { name: paused ? 'Resume' : 'Pause', exact: true }))
        .toBeVisible({ timeout: UI_READY });
      if (paused) await expect(item.getByRole('button', { name: 'Refresh now', exact: true })).toBeDisabled({ timeout: UI_READY });
      else await expect(item.getByRole('button', { name: 'Refresh now', exact: true })).toBeEnabled({ timeout: UI_READY });
    };
    await openSource(originalName, false);
    await item.getByRole('button', { name: 'Edit', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit source', exact: true });
    await dialog.getByRole('textbox', { name: 'Source name', exact: true }).fill(editedName);
    const editing = responseFor('PATCH');
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    const edited = await editing;
    expect(edited.status()).toBe(200);
    expect(edited.request().postDataJSON()).toEqual({ name: editedName, window: '7d', on_refresh: 'append' });
    await expect(dialog).toBeHidden({ timeout: UI_READY });
    await expect(item.getByText(editedName, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(item.getByText(originalName, { exact: true })).toHaveCount(0, { timeout: UI_READY });
    await assertState(editedName, false);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await openSource(editedName, false);

    for (const paused of [true, false]) {
      const changing = responseFor('PATCH');
      await item.getByRole('button', { name: paused ? 'Pause' : 'Resume', exact: true }).click();
      const changed = await changing;
      expect(changed.status()).toBe(200);
      expect(changed.request().postDataJSON()).toEqual({ paused });
      await expect(item.getByRole('button', { name: paused ? 'Resume' : 'Pause', exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await assertState(editedName, paused);
      await page.reload({ waitUntil: 'domcontentloaded' });
      await openSource(editedName, paused);
    }

    for (const actor of [b, sibling]) {
      expect((await scopes.send(actor, 'GET', sourcesPath(datasetId))).status).toBe(404);
      expect((await scopes.send(actor, 'POST', sourcesPath(datasetId), { name: `${stem}-denied`, import: importConfig })).status).toBe(404);
      expect((await scopes.send(actor, 'PATCH', sourcePath(datasetId, sourceId), { name: `${stem}-denied`, paused: true })).status).toBe(404);
      expect((await scopes.send(actor, 'DELETE', sourcePath(datasetId, sourceId))).status).toBe(404);
      await assertState(editedName, false);
    }

    const removing = responseFor('DELETE');
    await item.getByRole('button', { name: 'Remove', exact: true }).click();
    expect((await removing).status()).toBe(200);
    await expect(chip).toHaveCount(0, { timeout: UI_READY });
    await expect(item).toHaveCount(0, { timeout: UI_READY });
    await assertState(editedName, false, true);
    // Await the real successful empty list after reload: absence alone could mean loading or an API failure.
    const reloadedList = responseFor('GET', sourcesPath(datasetId));
    await page.reload({ waitUntil: 'domcontentloaded' });
    const empty = await reloadedList;
    expect(empty.status()).toBe(200);
    // The UI list asks for page_size 100 (importSourcesApi.js) and the view echoes it.
    expect((await empty.json() as SourceList).result).toEqual({ sources: [], total: 0, page: 0, page_size: 100 });
    await expect(chip).toHaveCount(0, { timeout: UI_READY });
    await assertState(editedName, false, true);
  } finally {
    await context.close();
  }
});
