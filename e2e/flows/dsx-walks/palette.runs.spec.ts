import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import { CREATE as EXPERIMENTS, MODEL, resultCells, seedScope } from '../datasets/experiment-scope-seed';

// Run against a candidate that claims palette.runs. Never override launch state.
// Both destinations use API-created data. Only the failed transport response is
// controlled; successful catalog reads and all destination reads reach the server.
const CREATE = '/model-hub/develops/create-dataset-manually/';
const RUNS = '/model-hub/experiment-runs/';
const catalogPath = (id: string) => `/model-hub/datasets/${id}/runs/`;
const headerPath = (id: string) => `${RUNS}${id}/`;
const UI_READY = 60_000;
const gate = () => {
  let release!: () => void;
  const promise = new Promise<void>(resolve => { release = resolve; });
  return { promise, release };
};
type CatalogRun = { run_id: string; dataset_id: string; dataset_version_id: string;
  experiment_id: string | null; name: string; label: string; status: string };
type Catalog = { status: boolean; result: { count: number; offset: number;
  has_more: boolean; next: number | null; results: CatalogRun[] } };
type Seed = { actor: ScopeActor; datasetId: string; datasetName: string;
  versionId: string; exampleId: string; runId: string; runName: string; label: string; output: string };
type Stored = { dataset_id: string; dataset_name: string; organization_id: string; workspace_id: string;
  version_id: string; version_organization_id: string; version_workspace_id: string;
  run_id: string; experiment_id: string | null; task_kind: string; status: string; ordinal: number;
  metadata: { name: string }; run_updated_at: string; item_id: string; example_id: string;
  trial_number: number; item_status: string; output: string; trace_id: string | null; item_updated_at: string };

test('@DSX-WALK-RES-67: find recorded runs from the dataset landing page, recover a failed read and open only the owning organization’s results', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-RES-67', area: 'dsx-walks',
    userGoal: 'Find my dataset run by name or label in the command palette and open its saved run panel',
    steps: ['seed a named dataset, immutable version and completed external run in each organization through served APIs',
      'open the dataset from the Datasets landing grid and invoke the command palette',
      'hold the catalog request, fail it explicitly, then retry against the real endpoint',
      'search by exact run name and label, then activate by keyboard and mouse',
      'read the exact SDK run title and honest no-traces message, then reload',
      'verify foreign names are absent and foreign catalog, header and result-write requests are refused',
      'open a genuinely empty catalog and verify no run options exist before searching',
      'find an experiment-backed run from the landing grid and open its persisted Data view'],
    backendChecks: ['Postgres joins each run and result item to the exact dataset version, organization and workspace',
      'catalog count, identities, names, labels and completed status match the seeded rows',
      'foreign catalog/header reads and result writes return exactly 404',
      'run and item contents and update timestamps remain unchanged after navigation and refused writes'],
    browserChecks: ['the Runs group contains the exact run command and caption from the real catalog response',
      'a foreign run name never appears in the owning dataset’s Runs group',
      'activation reaches the exact dataset/run URL and renders the persisted SDK run title',
      'the no-traces state is explicit and survives reload; an empty catalog offers no run command',
      'loading and failure never masquerade as no matches or an Ask Falcon suggestion',
      'keyboard retry keeps the search and restores command focus through the real successful response',
      'ArrowDown while loading preserves selection so Enter alone opens the recovered run without refocusing or changing the search',
      'an experiment-backed command reaches its exact Data URL and persisted output'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(720_000);
  const ui = expect.configure({ timeout: UI_READY });
  const stem = `dsx-palette-${testInfo.workerIndex}-${randomUUID()}`;
  const seeds: Seed[] = [];
  for (const [tag, actor] of [['a', scopes.ownerA], ['b', scopes.ownerB]] as const) {
    const datasetName = `${stem}-dataset-${tag}`;
    const runName = `${stem}-run-${tag}`;
    const created = await scopes.send<{ result: { dataset_id: string } }>(actor, 'POST', CREATE, {
      dataset_name: datasetName, model_type: 'GenerativeLLM', number_of_rows: 1, number_of_columns: 1,
      columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    expect(created.status).toBe(200);
    const datasetId = created.body.result.dataset_id;
    await testInfo.attach(`seeded-dataset-${tag}`, { contentType: 'application/json', body: JSON.stringify({
      datasetId, datasetName, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    }) });
    const rows = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_row WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [datasetId]);
    expect(rows).toHaveLength(1);
    const columns = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_column WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [datasetId]);
    const cells = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_cell WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [datasetId]);
    const exampleId = randomUUID();
    const version = await scopes.send<{ result: { id: string } }>(actor, 'POST',
      `/model-hub/datasets/${datasetId}/versions/`, { description: runName,
        items: [{ example_id: exampleId, legacy_row_id: rows[0].id,
          input: { question: 'Synthetic palette input' }, expected: { answer: 'Synthetic palette answer' } }],
      });
    expect(version.status).toBe(201);
    const versionId = version.body.result.id;
    await testInfo.attach(`seeded-version-${tag}`, { contentType: 'application/json', body: JSON.stringify({
      datasetId, versionId, exampleId, rows, columns, cells,
    }) });
    const runId = randomUUID();
    const made = await scopes.send<{ result: { id: string; label: string } }>(actor, 'POST', RUNS, {
      run_id: runId, dataset_version_id: versionId, experiment_id: null,
      expected_items: [{ example_id: exampleId, trial_number: 1 }],
      evaluator_metric_ids: [], metadata: { name: runName },
    });
    expect(made.status).toBe(200);
    expect(made.body.result.id).toBe(runId);
    const label = made.body.result.label;
    expect(label).toMatch(/^#[1-9][0-9]*$/);
    await testInfo.attach(`seeded-run-${tag}`, { contentType: 'application/json', body: JSON.stringify({
      datasetId, versionId, exampleId, runId, runName, label,
    }) });
    const output = `Synthetic output ${tag}`;
    const written = await scopes.send(actor, 'POST', `${headerPath(runId)}results/`, {
      items: [{ example_id: exampleId, trial_number: 1, receipt_key: `${stem}-${tag}`,
        status: 'completed', output, score_refs: [] }],
    });
    expect(written.status).toBe(200);
    seeds.push({ actor, datasetId, datasetName, versionId, exampleId, runId, runName, label, output });
  }
  const storage = () => probe.pg<Stored>(
    `SELECT d.id AS dataset_id,d.name AS dataset_name,d.organization_id,d.workspace_id,
       v.id AS version_id,v.organization_id AS version_organization_id,v.workspace_id AS version_workspace_id,
       r.id AS run_id,r.experiment_id,r.task_kind,r.status,r.ordinal,r.metadata,r.updated_at::text AS run_updated_at,
       i.id AS item_id,i.example_id,i.trial_number,i.status AS item_status,i.output,i.trace_id,
       i.updated_at::text AS item_updated_at
     FROM model_hub_experimentrun r JOIN model_hub_dataset_version v ON v.id=r.dataset_version_id
     JOIN model_hub_dataset d ON d.id=v.dataset_id JOIN model_hub_experimentrunitem i ON i.run_id=r.id
     WHERE r.id=ANY($1::uuid[]) AND NOT d.deleted AND NOT v.deleted AND NOT r.deleted AND NOT i.deleted
     ORDER BY r.id,i.id`, [seeds.map(seed => seed.runId)]);
  const before = await storage();
  expect(before).toHaveLength(2);
  for (const seed of seeds) {
    expect(before.find(row => row.run_id === seed.runId)).toMatchObject({
      dataset_id: seed.datasetId, dataset_name: seed.datasetName, organization_id: seed.actor.organizationId,
      workspace_id: seed.actor.workspaceId, version_id: seed.versionId,
      version_organization_id: seed.actor.organizationId, version_workspace_id: seed.actor.workspaceId,
      experiment_id: null, task_kind: 'external', status: 'completed', ordinal: Number(seed.label.slice(1)),
      metadata: { name: seed.runName }, example_id: seed.exampleId, trial_number: 1,
      item_status: 'completed', output: seed.output, trace_id: null,
    });
  }
  await testInfo.attach('seeded-run-items-and-readback', { contentType: 'application/json', body: JSON.stringify(before) });
  const assertCatalog = (body: Catalog, seed: Seed) => {
    expect(body.status).toBe(true);
    expect(body.result).toMatchObject({ count: 1, offset: 0, has_more: false, next: null });
    expect(body.result.results).toHaveLength(1);
    expect(body.result.results[0]).toMatchObject({ run_id: seed.runId, dataset_id: seed.datasetId,
      dataset_version_id: seed.versionId, experiment_id: null, name: seed.runName,
      label: seed.label, status: 'completed' });
  };
  for (const [index, own] of seeds.entries()) {
    const foreign = seeds[1 - index];
    assertCatalog(await own.actor.api.get<Catalog>(catalogPath(own.datasetId), { limit: 500, offset: 0 }), own);
    const context = await scopes.openContext(browser, own.actor);
    const origins = [new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin];
    await context.route(url => ['http:', 'https:'].includes(url.protocol) && !origins.includes(url.origin), route => route.abort());
    const failure = gate();
    const retry = gate();
    let phase: 'failure' | 'retry' | 'live' = 'failure';
    await context.route(url => origins.includes(url.origin) && url.pathname === catalogPath(own.datasetId), async route => {
      if (route.request().method() !== 'GET') return route.continue();
      if (phase === 'failure') {
        await failure.promise;
        await route.fulfill({ status: 503, json: {
          status: false, result: { message: 'Controlled catalog unavailability' },
        } });
      } else {
        if (phase === 'retry') await retry.promise;
        await route.continue();
      }
    });
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      await page.goto(`/dashboard/develop?q=${encodeURIComponent(stem)}`, { waitUntil: 'domcontentloaded' });
      const landing = page.getByRole('grid', { name: 'Datasets', exact: true });
      await ui(landing.getByRole('link', { name: own.datasetName, exact: true })).toBeVisible();
      await ui(landing.getByRole('link', { name: foreign.datasetName, exact: true })).toHaveCount(0);
      const catalogRead = page.waitForResponse(response => response.request().method() === 'GET'
        && new URL(response.url()).pathname === catalogPath(own.datasetId));
      await landing.getByRole('link', { name: own.datasetName, exact: true }).click();
      await ui(page).toHaveURL(url => url.pathname === `/dashboard/develop/${own.datasetId}`);
      await ui(page.locator('#fa-data-grid-shell')).toBeVisible();
      await page.keyboard.press('Control+Shift+P');
      const command = page.getByRole('combobox', { name: 'Command', exact: true });
      await ui(command).toBeVisible();
      const runs = page.locator('[data-palette-group="Runs"]');
      const option = runs.locator(`[data-command="run.${own.runId}"]`);
      const feedback = page.getByRole('region', { name: 'Runs', exact: true });
      await command.fill(own.runName);
      await ui(feedback.getByRole('status')).toHaveText('Loading runs…');
      await ui(runs.getByRole('option')).toHaveCount(0);
      await ui(page.getByRole('option', { name: /^Ask Falcon: / })).toHaveCount(0);
      await ui(page.getByText(`No matches for “${own.runName}”`, { exact: true })).toHaveCount(0);
      await ui(page.getByText('No runs yet for this dataset.', { exact: true })).toHaveCount(0);
      await ui(page.getByRole('listbox').getByRole('option')).toHaveCount(0);
      await page.keyboard.press('ArrowDown');
      failure.release();
      expect((await catalogRead).status()).toBe(503);
      await ui(feedback.getByRole('alert')).toHaveText("Couldn't load runs. Try again.");
      await ui(runs.getByRole('option')).toHaveCount(0);
      await ui(page.getByRole('option', { name: /^Ask Falcon: / })).toHaveCount(0);
      await ui(page.getByText(`No matches for “${own.runName}”`, { exact: true })).toHaveCount(0);
      await ui(page.getByText('No runs yet for this dataset.', { exact: true })).toHaveCount(0);
      phase = 'retry';
      const retried = page.waitForResponse(response => response.request().method() === 'GET'
        && new URL(response.url()).pathname === catalogPath(own.datasetId) && response.status() === 200);
      await ui(command).toBeFocused();
      await page.keyboard.press('Tab');
      await ui(feedback.getByRole('button', { name: 'Retry runs', exact: true })).toBeFocused();
      await page.keyboard.press('Enter');
      await ui(command).toBeFocused();
      await ui(feedback.getByRole('status')).toHaveText('Loading runs…');
      await ui(command).toHaveValue(own.runName);
      await ui(feedback.getByRole('button', { name: 'Retry runs', exact: true })).toHaveCount(0);
      await ui(page.getByRole('listbox').getByRole('option')).toHaveCount(0);
      await page.keyboard.press('ArrowDown');
      phase = 'live';
      retry.release();
      const response = await retried;
      expect(response.status()).toBe(200);
      assertCatalog(await response.json() as Catalog, own);
      await ui(feedback).toHaveCount(0);
      await ui(runs.getByRole('option')).toHaveCount(1);
      await ui(option.getByText(`${own.label} ${own.runName}`, { exact: true })).toBeVisible();
      await ui(command).toHaveValue(own.runName);
      await ui(command).toBeFocused();
      await ui(option).toHaveAttribute('aria-selected', 'true');
      await ui(command).toHaveAttribute('aria-activedescendant', 'fa-cmd-0');
      // No extra arrow key, fill, focus or locator.press may repair the selection.
      await page.keyboard.press('Enter');
      await ui(command).toBeHidden();
      await ui(page).toHaveURL(url => url.pathname === `/dashboard/develop/${own.datasetId}`
        && url.searchParams.get('tab') === 'experiments' && url.searchParams.get('run') === own.runId);
      const panel = page.getByTestId('experiment-run-traces-panel');
      const assertPanel = async () => {
        await ui(panel).toHaveAttribute('data-run-id', own.runId);
        await ui(panel.getByText(`SDK run ${own.label} ${own.runName}`, { exact: true })).toBeVisible();
        await ui(panel.getByTestId('experiment-run-traces-count')).toHaveText('0 items with a trace');
        await ui(panel.getByText('No trace of this run is in the trace store yet.', { exact: true })).toBeVisible();
        await ui(panel.getByTestId('experiment-run-traces-error')).toHaveCount(0);
      };
      await assertPanel();
      // Preserve label search, foreign-name refusal and mouse activation checks
      // after proving that recovery itself needs no extra focus or search action.
      await page.keyboard.press('Control+Shift+P');
      await ui(command).toBeVisible();
      await command.fill(own.label);
      await ui(option).toBeVisible();
      await command.fill(foreign.runName);
      await ui(runs.getByRole('option')).toHaveCount(0);
      await ui(feedback.getByRole('status')).toHaveText(`No runs match “${foreign.runName}”.`);
      await command.fill(own.runName);
      await ui(option).toHaveAttribute('aria-selected', 'true');
      await option.click();
      await ui(command).toBeHidden();
      await ui(page).toHaveURL(url => url.pathname === `/dashboard/develop/${own.datasetId}`
        && url.searchParams.get('tab') === 'experiments' && url.searchParams.get('run') === own.runId);
      await assertPanel();
      await page.reload({ waitUntil: 'domcontentloaded' });
      await assertPanel();
    } finally {
      failure.release();
      retry.release();
      await context.close();
    }
    for (const path of [catalogPath(foreign.datasetId), headerPath(foreign.runId)]) {
      const denied = await scopes.send(own.actor, 'GET', path);
      expect(denied.status).toBe(404);
      expect(JSON.stringify(denied.body)).not.toContain(foreign.runName);
    }
    const deniedWrite = await scopes.send(own.actor, 'POST', `${headerPath(foreign.runId)}results/`, {
      items: [{ example_id: foreign.exampleId, trial_number: 1, receipt_key: `${stem}-denied-${index}`,
        status: 'completed', output: 'Must not replace the owned result', score_refs: [] }],
    });
    expect(deniedWrite.status).toBe(404);
    expect(await storage()).toEqual(before);
    assertCatalog(await own.actor.api.get<Catalog>(catalogPath(own.datasetId), { limit: 500, offset: 0 }), own);
  }

  // A successful empty read is checked separately from a failure or pending read.
  const emptyName = `${stem}-empty`;
  const empty = await scopes.send<{ result: { dataset_id: string } }>(scopes.ownerA, 'POST',
    '/model-hub/develops/create-empty-dataset/', { new_dataset_name: emptyName });
  expect(empty.status).toBe(200);
  const emptyId = empty.body.result.dataset_id;
  await testInfo.attach('seeded-empty-dataset', { contentType: 'application/json', body: JSON.stringify({ datasetId: emptyId, name: emptyName }) });
  const context = await scopes.openContext(browser, scopes.ownerA);
  const origins = [new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin];
  await context.route(url => ['http:', 'https:'].includes(url.protocol) && !origins.includes(url.origin), route => route.abort());
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    await page.goto(`/dashboard/develop?q=${encodeURIComponent(emptyName)}`, { waitUntil: 'domcontentloaded' });
    const catalogRead = page.waitForResponse(response => response.request().method() === 'GET'
      && new URL(response.url()).pathname === catalogPath(emptyId));
    await page.getByRole('grid', { name: 'Datasets', exact: true }).getByRole('link', { name: emptyName, exact: true }).click();
    await ui(page).toHaveURL(url => url.pathname === `/dashboard/develop/${emptyId}`);
    await ui(page.locator('#fa-data-grid-shell')).toBeVisible();
    await page.keyboard.press('Control+Shift+P');
    const command = page.getByRole('combobox', { name: 'Command', exact: true });
    await ui(command).toBeVisible();
    const response = await catalogRead;
    expect(response.status()).toBe(200);
    expect(await response.json()).toMatchObject({ status: true,
      result: { count: 0, offset: 0, has_more: false, next: null, results: [] } });
    const emptyFeedback = page.getByRole('region', { name: 'Runs', exact: true });
    await ui(command).toHaveValue('');
    await ui(emptyFeedback.getByRole('status')).toHaveText('No runs yet for this dataset.');
    // Check the unfiltered catalog first, not merely a name from another dataset.
    await ui(page.locator('[data-palette-group="Runs"] [role="option"]')).toHaveCount(0);
    await command.fill(seeds[0].runName);
    await ui(emptyFeedback.getByRole('status')).toHaveText('No runs yet for this dataset.');
    await ui(page.locator('[data-palette-group="Runs"] [role="option"]')).toHaveCount(0);
  } finally { await context.close(); }
  // Qualify the experiment-backed branch as well as the external SDK branch.
  // Reuse the existing served-API seed and the owned mock-llm, not SQL writes.
  // eval_runner.py: the seed's eval names (e2e-scope-eval-<suffix>) are limited to 50 characters.
  const suffix = `pn-${testInfo.workerIndex}-${randomUUID().slice(0, 8)}`;
  const nativeSeed = await seedScope(scopes.ownerA, probe, suffix, scopes);
  const experimentName = `palette experiment ${suffix}`;
  const templates = await probe.pg<{ template_id: string }>(
    'SELECT template_id::text FROM model_hub_userevalmetric WHERE dataset_id=$1 AND name=$2 AND NOT deleted',
    [nativeSeed.datasetId, nativeSeed.evalName]);
  expect(templates).toHaveLength(1);
  const createdExperiment = await scopes.send<{ result: string }>(scopes.ownerA, 'POST', EXPERIMENTS, {
    name: experimentName, dataset_id: nativeSeed.datasetId, experiment_type: 'llm',
    column_id: null, row_ids: [nativeSeed.rowIds[0]],
    prompt_config: [{ name: experimentName, prompt_id: nativeSeed.promptId,
      prompt_version: nativeSeed.promptVersion, model: MODEL, model_params: { max_tokens: 1000 } }],
    user_eval_metrics: [{ template_id: templates[0].template_id, name: `palette-score-${suffix}`,
      model: MODEL, config: { mapping: { output: nativeSeed.columnId } } }],
  });
  expect(createdExperiment.status).toBe(200);
  const match = /experiment_id=([0-9a-f-]{36})/.exec(createdExperiment.body.result);
  expect(match).not.toBeNull();
  const experimentId = match![1];
  await expect.poll(async () => (await resultCells(probe, experimentId)).map(cell => ({
    source: cell.source, value: cell.value, status: cell.status,
  })), POLL.ASYNC_JOB).toEqual([
    { source: 'experiment', value: `echo: [{"type":"text","text":"SCOPE:${suffix}"}]`, status: 'pass' },
    { source: 'experiment_evaluation', value: 'Passed', status: 'pass' },
  ]);
  const readNativeCatalog = () => scopes.ownerA.api.get<Catalog>(catalogPath(nativeSeed.datasetId), { limit: 500, offset: 0 });
  await expect.poll(async () => (await readNativeCatalog()).result.results.map(run => ({
    experiment_id: run.experiment_id, status: run.status,
  })), POLL.ASYNC_JOB).toEqual([{ experiment_id: experimentId, status: 'completed' }]);
  const nativeCatalog = await readNativeCatalog();
  expect(nativeCatalog.status).toBe(true);
  expect(nativeCatalog.result).toMatchObject({ count: 1, offset: 0, has_more: false, next: null });
  expect(nativeCatalog.result.results).toHaveLength(1);
  const nativeRun = nativeCatalog.result.results[0];
  expect(nativeRun).toMatchObject({ dataset_id: nativeSeed.datasetId,
    experiment_id: experimentId, status: 'completed' });
  const nativeBefore = await resultCells(probe, experimentId);
  await testInfo.attach('seeded-native-run', { contentType: 'application/json', body: JSON.stringify({
    ...nativeSeed, experimentId, experimentName, run: nativeRun,
  }) });
  const nativeContext = await scopes.openContext(browser, scopes.ownerA);
  await nativeContext.route(url => ['http:', 'https:'].includes(url.protocol)
    && !origins.includes(url.origin), route => route.abort());
  try {
    const page = await nativeContext.newPage();
    page.setDefaultTimeout(UI_READY);
    const datasetName = `e2e-scope-${suffix}`;
    await page.goto(`/dashboard/develop?q=${encodeURIComponent(datasetName)}`, { waitUntil: 'domcontentloaded' });
    await page.getByRole('grid', { name: 'Datasets', exact: true })
      .getByRole('link', { name: datasetName, exact: true }).click();
    await ui(page).toHaveURL(url => url.pathname === `/dashboard/develop/${nativeSeed.datasetId}`);
    await ui(page.locator('#fa-data-grid-shell')).toBeVisible();
    await page.keyboard.press('Control+Shift+P');
    const command = page.getByRole('combobox', { name: 'Command', exact: true });
    await ui(command).toBeVisible();
    await command.fill(nativeRun.name);
    const option = page.locator(`[data-palette-group="Runs"] [data-command="run.${nativeRun.run_id}"]`);
    await ui(option.getByText(`${nativeRun.label} ${nativeRun.name}`, { exact: true })).toBeVisible();
    await option.click();
    await ui(command).toBeHidden();
    await ui(page).toHaveURL(url => url.pathname === `/dashboard/develop/experiment/${experimentId}/data`);
    const grid = page.locator('[data-results-grid-root]');
    await ui(grid.getByRole('row').filter({ hasText: `echo: [{"type":"text","text":"SCOPE:${suffix}"}]` }).first()).toBeVisible();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(grid.getByRole('row').filter({ hasText: `echo: [{"type":"text","text":"SCOPE:${suffix}"}]` }).first()).toBeVisible();
  } finally { await nativeContext.close(); }
  for (const path of [catalogPath(nativeSeed.datasetId), headerPath(nativeRun.run_id), `${EXPERIMENTS}${experimentId}/`]) {
    expect((await scopes.send(scopes.ownerB, 'GET', path)).status).toBe(404);
  }
  expect(await resultCells(probe, experimentId)).toEqual(nativeBefore);
  const after = await storage();
  expect(after).toEqual(before);
  await testInfo.attach('final-postgres-readback', { contentType: 'application/json', body: JSON.stringify(after) });
});
