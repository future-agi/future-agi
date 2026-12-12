import { createHash, randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// Seed bodies: model_hub/serializers/{contracts,dataset_versions,external_metrics,
// experiment_run_api}.py; same recorded-run fixture as exp.results.summary.spec.ts.
// These are synthetic receipts, not a model execution or a judge-quality claim.
const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const RUNS = '/model-hub/experiment-runs/';
// CRUD envelopes: model_hub/serializers/leaderboards.py and views/leaderboards.py.
const BOARDS = '/model-hub/leaderboards/';
// Route and controls: frontend/src/sections/common/Leaderboards/{LeaderboardsList,
// LeaderboardBoard,LeaderboardEditor,LeaderboardTable}.jsx. No launch-gate bypass.
const BOARD_PAGE = '/dashboard/develop/leaderboards';
// README: eight short browser steps x 60s + 120s seed/API/PG headroom = 600s.
// Reads below follow committed synchronous responses; no Temporal or CDC polling.
const UI_READY = 60_000;

type CreatedDataset = { result: { dataset_id: string } };
type CreatedMetric = { result: { metric_id: string; evaluator_version_id: string } };
type CreatedVersion = { result: { id: string } };
type RunHeader = { result: {
  id: string; label: string; status: string;
  evaluator_bindings: { metric_id: string; evaluator_version_id: string }[];
} };
type SeededRun = { id: string; name: string; label: string };
type Definition = {
  name: string; dataset_ids: string[]; run_filter: string;
  columns: { key: string; label: string | null }[];
  sort: { column: string; dir: string };
};
type BoardRead = { status: boolean; result: {
  definition: Definition & { id: string };
  rows: { rank: number; run_id: string; label: string; name: string;
    dataset_id: string; dataset: string; experiment_id: string | null;
    values: Record<string, number>; n: Record<string, number> }[];
  columns: { key: string; label: string; output_type: string }[];
  datasets: { id: string; name: string }[];
  unranked: unknown[]; count: number; matched: number; next: number | null;
  left_out: { no_value: number; not_finished: number };
  filter_error: string | null; unavailable_dataset_count: number;
} };
type BoardList = { status: boolean; result: {
  results: { id: string; name: string; row_count: number }[];
  count: number; next: number | null;
} };

// Draft until a managed run and one-sided fallibility for every backend check
// are retained. The required flow id is the task's test-title naming exception.
test('DSX-WALK-RES-66: Create, rename and delete a ranked leaderboard without exposing it to another organization', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-RES-66', area: 'dsx-walks',
    userGoal: 'Keep a ranked leaderboard of recorded runs, edit it and remove it without another organization reading or changing it',
    steps: [
      'seed an immutable two-example version, an external metric and two recorded runs through the API',
      'create a leaderboard in the editor and read the exact ranked rows and assessed means',
      'rename the board, reload it and read the saved name and rankings',
      'refuse foreign list, detail, update and delete access while preserving the owner definition',
      'delete the board in the UI and verify its list, API and Postgres absence',
    ],
    backendChecks: [
      'owner reads rank the candidate first at 1 and the baseline second at 0.5, each over two assessed trials',
      'Postgres retains the exact created and renamed definition under the owner organization and workspace, then no row after deletion',
      'foreign list is empty and GET, PATCH and DELETE return 404 without changing the owner board',
      'owner list contains the minted board before deletion and is empty afterwards; deleted detail returns 404',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  const stem = `e2e-leaderboards-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `${stem}-examples`, metricName = `${stem}-quality`;
  // The board and the editor name an evaluator in words (metricDisplay.js
  // `metricTitle`): an identifier such as `a-b-c` reads `A b c`.
  const metricTitle = metricName.replace(/[_\-.]+/g, ' ').trim().replace(/^./, c => c.toUpperCase());
  const boardName = `${stem}-ranking`, renamed = `${stem}-renamed`;
  const created = await scopes.send<CreatedDataset>(a, 'POST', CREATE_DATASET, {
    dataset_name: datasetName, model_type: 'GenerativeLLM', number_of_rows: 2, number_of_columns: 1,
    columns: [{ name: 'input', type: 'text', role: 'input' }],
  });
  expect(created.status).toBe(200);
  const datasetId = created.body.result.dataset_id;
  await testInfo.attach('seeded-dataset', { contentType: 'application/json', body: JSON.stringify({ datasetId }) });
  const metric = await scopes.send<CreatedMetric>(a, 'POST', `/model-hub/datasets/${datasetId}/external-metrics/`, {
    name: metricName, output_type: 'pass_fail', higher_is_better: true,
    source_hash: createHash('sha256').update(`${stem}-scorer`).digest('hex'),
  });
  expect(metric.status).toBe(200);
  const { metric_id: metricId, evaluator_version_id: evaluatorId } = metric.body.result;
  await testInfo.attach('seeded-metric', { contentType: 'application/json', body: JSON.stringify({ metricId, evaluatorId }) });
  const examples = [randomUUID(), randomUUID()];
  const version = await scopes.send<CreatedVersion>(a, 'POST', `/model-hub/datasets/${datasetId}/versions/`, {
    description: stem,
    items: examples.map((example_id, i) => ({ example_id,
      input: { question: `synthetic-${i}` }, expected: { answer: `answer-${i}` } })),
  });
  expect(version.status).toBe(201);
  const versionId = version.body.result.id;
  await testInfo.attach('seeded-version', { contentType: 'application/json', body: JSON.stringify({ versionId, examples }) });
  const runs: SeededRun[] = [];
  for (const [variant, scores] of [['baseline', [0, 1]], ['candidate', [1, 1]]] as const) {
    const id = randomUUID(), name = `${stem}-${variant}`;
    const run = await scopes.send<RunHeader>(a, 'POST', RUNS, {
      run_id: id, dataset_version_id: versionId, experiment_id: null,
      expected_items: examples.map(example_id => ({ example_id, trial_number: 1 })),
      evaluator_metric_ids: [metricId], model_config: {}, metadata: { name },
    });
    expect(run.status).toBe(200);
    expect(run.body.result.id).toBe(id);
    expect(run.body.result.evaluator_bindings).toEqual([
      expect.objectContaining({ metric_id: metricId, evaluator_version_id: evaluatorId }),
    ]);
    runs.push({ id, name, label: run.body.result.label });
    await testInfo.attach(`seeded-${variant}`, { contentType: 'application/json', body: JSON.stringify(runs.at(-1)) });
    const written = await scopes.send(a, 'POST', `${RUNS}${id}/results/`, {
      items: examples.map((example_id, i) => ({ example_id, trial_number: 1,
        receipt_key: `${stem}-${variant}-${i}`, status: 'completed', output: { text: `${variant}-${i}` },
        latency_ms: 12, cost: 0,
        score_refs: [{ metric_id: metricId, evaluator_version_id: evaluatorId, status: 'assessed', value: scores[i] }],
      })),
    });
    expect(written.status).toBe(200);
    const finished = await scopes.send<RunHeader>(a, 'GET', `${RUNS}${id}/`);
    expect(finished.status).toBe(200);
    expect(finished.body.result.status).toBe('completed');
  }
  const [baseline, candidate] = runs;
  await testInfo.attach('seeded-ids', { contentType: 'application/json', body: JSON.stringify({
    datasetId, versionId, examples, metricId, evaluatorId, runs,
    organizationA: a.organizationId, workspaceA: a.workspaceId,
    organizationB: b.organizationId, workspaceB: b.workspaceId,
  }) });

  // Local metric IDs remain comparison keys for these same-dataset external pins:
  // model_hub/services/{evaluator_comparison_identity,results_catalog}.py.
  const definition = (name: string): Definition => ({
    name, dataset_ids: [datasetId], run_filter: '', columns: [{ key: metricId, label: null }],
    sort: { column: metricId, dir: 'desc' },
  });
  let boardId = '';
  const detail = () => `${BOARDS}${boardId}/`;
  const assertBoard = (body: BoardRead, name: string) => {
    expect(body.status).toBe(true);
    const result = body.result;
    expect(result.definition).toMatchObject({ id: boardId, ...definition(name) });
    expect(result).toMatchObject({ count: 2, matched: 2, next: null, unranked: [],
      left_out: { no_value: 0, not_finished: 0 }, filter_error: null, unavailable_dataset_count: 0,
      datasets: [{ id: datasetId, name: datasetName }] });
    expect(result.columns).toEqual([
      expect.objectContaining({ key: metricId, label: metricName, output_type: 'pass_fail' }),
    ]);
    expect(result.rows.map(row => ({ rank: row.rank, run_id: row.run_id, label: row.label,
      name: row.name, dataset_id: row.dataset_id, dataset: row.dataset,
      experiment_id: row.experiment_id, values: row.values, n: row.n }))).toEqual([
      { rank: 1, run_id: candidate.id, label: candidate.label, name: candidate.name,
        dataset_id: datasetId, dataset: datasetName, experiment_id: null,
        values: { [metricId]: 1 }, n: { [metricId]: 2 } },
      { rank: 2, run_id: baseline.id, label: baseline.label, name: baseline.name,
        dataset_id: datasetId, dataset: datasetName, experiment_id: null,
        values: { [metricId]: 0.5 }, n: { [metricId]: 2 } },
    ]);
  };
  // Table and JSON definition: model_hub/models/leaderboards.py. Parameterized,
  // read-only primary PG query after the view's atomic write response.
  const persisted = () => probe.pg<{ id: string; organization_id: string; workspace_id: string; definition: Definition }>(
    'SELECT id, organization_id, workspace_id, definition FROM model_hub_leaderboard WHERE id = $1', [boardId],
  );
  const assertPersisted = async (name: string) => {
    const rows = await persisted();
    await testInfo.attach(`persisted-${name}`, { contentType: 'application/json', body: JSON.stringify(rows) });
    expect(rows).toEqual([{ id: boardId, organization_id: a.organizationId,
      workspace_id: a.workspaceId, definition: definition(name) }]);
  };
  const context = await scopes.openContext(browser, a);
  await context.route('**/*', route => ['localhost', '127.0.0.1'].includes(new URL(route.request().url()).hostname)
    ? route.continue() : route.abort('blockedbyclient'));
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    page.setDefaultNavigationTimeout(UI_READY);
    const ui = expect.configure({ timeout: UI_READY });
    const board = page.getByTestId('leaderboard-board');
    const editor = page.getByRole('dialog');
    const assertRankedUi = async (name: string) => {
      await ui(board.getByRole('heading', { name, exact: true })).toBeVisible();
      await ui(board.getByTestId('leaderboard-counts')).toHaveText(`2 runs ranked by ${metricTitle}, highest first`);
      // LeaderboardBoard.jsx: an empty rule reads in plain words.
      await ui(board.getByTestId('leaderboard-rule')).toHaveText('Includes every finished run');
      // 52cb6ce71583 dropped the duplicate leader-summary strip above the table
      // (locked in by leaderboard-r4-board.test.jsx); leaderboard-counts names the
      // ranking rule (072a2345d7da) and row 1 below is the single leader display.
      await ui(board.getByTestId('leaderboard-leader-summary')).toHaveCount(0);
      const rows = board.getByTestId('leaderboard-row');
      await ui(rows).toHaveCount(2);
      // The header names the evaluator, its visually-hidden sort order (4d3b23c09c7b,
      // wording aligned to orderWords in 1967b77b3472), the shared scored-trial count
      // (every run has the same n, so it is shown once) and plain direction words
      // (52cb6ce71583 changed columnCaption from "% · ↑ better" to "Higher is better").
      await ui(board.getByRole('columnheader')).toHaveText([
        '#', 'Run', `${metricTitle}, highest firstn = 2Higher is better`,
      ]);
      // metricDisplay.js pass_fail -> fmtPct in common/format/fmt.js: 1 = 100%, .5 = 50.0%.
      // One dataset, so no Dataset column; the Run cell is the run's name.
      await ui(rows.nth(0).getByRole('cell')).toHaveText(['1', candidate.name, '100%']);
      await ui(rows.nth(1).getByRole('cell')).toHaveText(['2', baseline.name, '50.0%']);
      // The best value of the column carries the marker; the other does not.
      // 52cb6ce71583 added BestLegend below the table using the same BestMark testid,
      // so scope the cell-marker count to the table and verify the legend explicitly.
      await ui(board.getByTestId('leaderboard-table').getByTestId('leaderboard-best-marker')).toHaveCount(1);
      await ui(rows.nth(0).getByTestId('leaderboard-best-marker')).toHaveCount(1);
      await ui(rows.nth(1).getByTestId('leaderboard-best-marker')).toHaveCount(0);
      await ui(board.getByTestId('leaderboard-best-legend')).toHaveText('best value in each column');
      await ui(board.getByTestId('leaderboard-best-legend').getByTestId('leaderboard-best-marker')).toHaveCount(1);
      for (const run of runs) {
        await ui(rows.getByRole('link', { name: run.name, exact: true })).toHaveAttribute(
          'href', `/dashboard/develop/${datasetId}/compare/data?runs=${run.id}`,
        );
      }
      await ui(board.getByTestId('leaderboard-row-unranked')).toHaveCount(0);
    };
    await test.step('Open the leaderboard editor', async () => {
      await page.goto(BOARD_PAGE, { waitUntil: 'domcontentloaded' });
      await ui(page.getByRole('heading', { name: 'Leaderboards', exact: true })).toBeVisible();
      // The empty state repeats this action; both buttons open the same editor.
      await page.getByRole('button', { name: 'New leaderboard', exact: true }).first().click();
      await editor.getByRole('textbox', { name: 'Name', exact: true }).fill(boardName);
    }, { timeout: UI_READY });
    await test.step('Choose the seeded dataset', async () => {
      await editor.getByRole('combobox', { name: 'Datasets', exact: true }).fill(datasetName);
      await page.getByRole('option', { name: datasetName, exact: true }).click();
    }, { timeout: UI_READY });
    await test.step('Choose the metric and create the board', async () => {
      await editor.getByRole('combobox', { name: 'Rank by', exact: true }).fill(metricTitle);
      // The option also names the metric's unit ("pass rate, %"), so match its start.
      await page.getByRole('option', { name: new RegExp(`^${metricTitle}`) }).click();
      const saved = page.waitForResponse(response => new URL(response.url()).pathname === BOARDS
        && response.request().method() === 'POST', { timeout: UI_READY });
      await editor.getByRole('button', { name: 'Create leaderboard', exact: true }).click();
      const response = await saved;
      expect(response.status()).toBe(200);
      const body = await response.json() as BoardRead;
      boardId = body.result.definition.id;
      await testInfo.attach('created-board-id', { contentType: 'application/json', body: JSON.stringify({ boardId }) });
      assertBoard(body, boardName);
      await ui(board).toHaveAttribute('data-board-id', boardId);
    }, { timeout: UI_READY });
    await assertPersisted(boardName);
    await test.step('Read the exact ranked rows', async () => {
      await assertRankedUi(boardName);
      await testInfo.attach('ranked-ui', { contentType: 'application/json',
        body: JSON.stringify(await board.getByTestId('leaderboard-row').allTextContents()) });
    }, { timeout: UI_READY });
    await test.step('Rename the leaderboard', async () => {
      await board.getByRole('button', { name: 'Edit', exact: true }).click();
      await editor.getByRole('textbox', { name: 'Name', exact: true }).fill(renamed);
      const saved = page.waitForResponse(response => new URL(response.url()).pathname === detail()
        && response.request().method() === 'PATCH', { timeout: UI_READY });
      await editor.getByRole('button', { name: 'Save', exact: true }).click();
      const response = await saved;
      expect(response.status()).toBe(200);
      assertBoard(await response.json() as BoardRead, renamed);
      await ui(editor).toHaveCount(0);
    }, { timeout: UI_READY });
    await assertPersisted(renamed);
    await test.step('Reload the saved ranking', async () => {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await assertRankedUi(renamed);
    }, { timeout: UI_READY });

    const ownerList = await scopes.send<BoardList>(a, 'GET', BOARDS);
    expect(ownerList.status).toBe(200);
    expect(ownerList.body.status).toBe(true);
    expect(ownerList.body.result).toMatchObject({ count: 1, next: null });
    expect(ownerList.body.result.results.map(row => ({ id: row.id, name: row.name, row_count: row.row_count })))
      .toEqual([{ id: boardId, name: renamed, row_count: 2 }]);
    const foreignList = await scopes.send<BoardList>(b, 'GET', BOARDS);
    expect(foreignList.status).toBe(200);
    expect(foreignList.body.status).toBe(true);
    expect(foreignList.body.result).toMatchObject({ results: [], count: 0, next: null });
    for (const method of ['GET', 'PATCH', 'DELETE']) {
      const denied = await scopes.send(b, method, detail(), method === 'PATCH' ? { name: `${stem}-foreign` } : undefined);
      expect(denied.status, `foreign ${method}`).toBe(404);
    }
    const ownerRead = await scopes.send<BoardRead>(a, 'GET', detail());
    expect(ownerRead.status).toBe(200);
    assertBoard(ownerRead.body, renamed);
    await assertPersisted(renamed);
    await testInfo.attach('owner-read-after-denials', { contentType: 'application/json', body: JSON.stringify(ownerRead.body) });

    await test.step('Delete the leaderboard', async () => {
      await board.getByRole('button', { name: 'More actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Delete', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: `Delete “${renamed}”?`, exact: true });
      const deleted = page.waitForResponse(response => new URL(response.url()).pathname === detail()
        && response.request().method() === 'DELETE', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
      const response = await deleted;
      expect(response.status()).toBe(200);
      expect(await response.json()).toEqual({ status: true, result: { deleted: boardId } });
      await ui(page).toHaveURL(new RegExp(`${BOARD_PAGE}$`));
    }, { timeout: UI_READY });
    await test.step('Reload the list without the removed board', async () => {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await ui(page.getByText('No leaderboard yet', { exact: true })).toBeVisible();
      await ui(page.getByTestId('leaderboards-list-row')).toHaveCount(0);
      await ui(page.getByRole('link', { name: renamed, exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });
    const deletedRows = await persisted();
    await testInfo.attach('deleted-board-storage', { contentType: 'application/json', body: JSON.stringify({ boardId, rows: deletedRows }) });
    expect(deletedRows).toEqual([]);
    expect((await scopes.send(a, 'GET', detail())).status).toBe(404);
    const afterDelete = await scopes.send<BoardList>(a, 'GET', BOARDS);
    expect(afterDelete.status).toBe(200);
    expect(afterDelete.body.status).toBe(true);
    expect(afterDelete.body.result).toMatchObject({ results: [], count: 0, next: null });
  } finally {
    await context.close();
  }
});
