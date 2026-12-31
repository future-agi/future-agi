import { test, expect } from '../../lib/mock-model-fixtures';
import { expectGridRows, openDatasetData, selectGridRow, selectionBar, WIDE_VIEWPORT } from '../../lib/dataset-grid';
import { columnId, deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { clearMockReplies, mockCalls, setMockReplies } from '../../lib/mock-replies';
import { resolveBackendContainer } from '../../lib/simulate-seed';
import { POLL } from '../../lib/state-probe';

// ClassifyColumnRequestSerializer: a model picks one of the labels for each row.
const classifyPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/classify-column/`;
// RerunOperationView: recomputes a classification, extraction, API or code column.
const rerunPath = (id: string) => `/model-hub/columns/${id}/rerun-operation/`;
const UI_READY = 60_000;

// Creating a prompt column through the product runs its prompt, so the column
// alone is stored here; nothing runs it.
const SEED_PROMPT_COLUMN = `
import json, os, uuid
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
args = json.loads(os.environ["SEED_ARGS"])
ds = Dataset.no_workspace_objects.get(id=args["datasetId"], organization_id=args["organizationId"])
column = Column.no_workspace_objects.create(
    dataset=ds,
    name=args["name"],
    data_type="text",
    source=SourceChoices.RUN_PROMPT.value,
    source_id=str(uuid.uuid4()),
)
ds.column_order = [*(ds.column_order or []), str(column.id)]
ds.save(update_fields=["column_order"])
print(json.dumps({"columnId": str(column.id)}))
`;

interface StoredCell { row_id: string; id: string; value: string | null; status: string; updated_at: string }

test('DATA-E2E-204: Run on selected rows recomputes a classification column for the selected row only', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-204', area: 'datasets',
    userGoal: 'Classify one row again after its answer was wrong, without touching or paying for the other rows',
    steps: ['open a dataset with a text column, a classification column and a prompt column',
      'select one row', 'click Run in the selection bar and read the list',
      'choose the classification column and run it',
      'see the new label of the selected row and the old labels of the others'],
    backendChecks: ['the model is called once, with the text of the selected row',
      'the cell of the selected row holds the new label',
      'the cells of the other rows are the same stored cells, with the same value, status and time of change',
      'every other column keeps its values and no row is added or removed'],
    browserChecks: ['the window lists the classification column and the prompt column'],
  }),
}, async ({ page, actor, probe, mockModel }, testInfo) => {
  // 2 ASYNC_JOB (120 s) + the container seed (120 s) + 6 UI_READY steps (360 s) + headroom.
  test.setTimeout(660_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize(WIDE_VIEWPORT);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const sentiment = `sentiment-${suffix}`;
  const promptName = `prompt-${suffix}`;
  const reviews = ['harbour', 'museum', 'station'].map((place) => `visit to the ${place} ${suffix}`);
  // One scenario per run of the column, so each run's model calls are counted alone.
  const firstRun = `sentiment-first-${suffix}`;
  const secondRun = `sentiment-second-${suffix}`;
  const answerAll = (scenario: string, label: string) =>
    setMockReplies(scenario, reviews.map((review) => ({ user_contains: review, body: label })));
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-run-selected-${suffix}`,
    columns: [{ name: 'review', type: 'text' }],
    rows: reviews.map((review) => ({ review })),
  });
  const labels = async () => (await readDataset(actor, datasetId)).rows.map((row) => row.cells[sentiment]);
  try {
    await test.step('API: classify every row as positive', async () => {
      await mockModel.assertReady();
      answerAll(firstRun, 'positive');
      await actor.api.post(classifyPath(datasetId), {
        column_id: columnId(await readDataset(actor, datasetId), 'review'), labels: ['positive', 'negative'],
        language_model_id: mockModel.model, concurrency: 1, new_column_name: sentiment,
      });
      await expect.poll(labels, POLL.ASYNC_JOB).toEqual(['positive', 'positive', 'positive']);
      expect(mockCalls(firstRun)).toHaveLength(3);
      clearMockReplies(firstRun);
    });
    const container = resolveBackendContainer();
    runDocker(`Seed a prompt column in ${container}`, [
      'exec', '-e',
      `SEED_ARGS=${JSON.stringify({ datasetId, organizationId: actor.organizationId, name: promptName })}`,
      container, 'sh', '-c',
      `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_PROMPT_COLUMN}'`,
    ]);
    const before = await readDataset(actor, datasetId);
    const sentimentId = columnId(before, sentiment);
    const cells = () => probe.pg<StoredCell>(
      `SELECT row_id::text AS row_id, id::text AS id, value, status, updated_at::text AS updated_at
         FROM model_hub_cell WHERE column_id = $1 AND NOT deleted ORDER BY row_id`, [sentimentId]);
    const cellsBefore = await cells();
    expect(cellsBefore).toHaveLength(3);
    // From now on every row would become negative: a run of the whole column shows.
    answerAll(secondRun, 'negative');

    await test.step('select one row and read what can run', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, rowIds);
      await selectGridRow(page, rowIds[0]);
      await selectionBar(page).getByRole('button', { name: 'Run', exact: true }).click();
    });

    const dialog = page.getByRole('dialog', { name: 'Run Evals & Prompts', exact: true });
    await test.step('run the classification column on the selected row', async () => {
      // The list appears once both of its reads are back, so the whole list is the check.
      await expect(dialog.locator('.ag-row [col-id="content"]'))
        .toHaveText([sentiment, promptName], { timeout: UI_READY });
      await dialog.locator('.ag-row').filter({ hasText: sentiment }).locator('.ag-checkbox-input')
        .click({ force: true });
      const started = page.waitForResponse((r) => new URL(r.url()).pathname === rerunPath(sentimentId)
        && r.request().method() === 'POST', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Run', exact: true }).click();
      expect((await started).status()).toBe(200);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    await test.step('API + storage: only the selected row has a new label', async () => {
      await expect.poll(labels, POLL.ASYNC_JOB).toEqual(['negative', 'positive', 'positive']);
      await expect.poll(async () => (await readDataset(actor, datasetId)).columns
        .find((column) => column.id === sentimentId)?.status, POLL.ASYNC_JOB).toBe('Completed');
      const others = (rows: StoredCell[]) => rows.filter((cell) => cell.row_id !== rowIds[0]);
      expect(others(await cells())).toEqual(others(cellsBefore));
      const calls = mockCalls(secondRun);
      expect(calls).toHaveLength(1);
      expect(calls[0]).toContain(reviews[0]);
      expect((await readDataset(actor, datasetId)).rows).toEqual(before.rows.map((row, index) =>
        (index === 0 ? { ...row, cells: { ...row.cells, [sentiment]: 'negative' } } : row)));
    });

    await test.step('UI: the table shows the new label once and the old one twice', async () => {
      await expect.poll(async () => (await page.locator(`.ag-row[row-id] [col-id="${sentimentId}"]`)
        .allTextContents()).map((text) => text.trim()).sort(), { timeout: UI_READY })
        .toEqual(['negative', 'positive', 'positive']);
    });
  } finally {
    clearMockReplies(firstRun);
    clearMockReplies(secondRun);
    await deleteDataset(actor, datasetId);
  }
});
