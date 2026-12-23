import { test, expect } from '../../lib/fixtures';
import { columnId, datasetUrl, deleteDataset, gridColumnText, readDataset, seedDataset } from '../../lib/dataset-seed';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';
import { POLL } from '../../lib/state-probe';

// ExtractJsonColumnRequestSerializer: the worker computes this column without a model.
const extractJsonPath = (datasetId: string) => `/model-hub/develops/${datasetId}/extract-json-column/`;
const UI_READY = 60_000;

// A prompt column is what the window does offer. Creating one through the
// product runs its prompt, so the column alone is stored here; nothing runs it.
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

test('DATA-E2E-204: Run on selected rows offers prompt columns but not a computed column', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-204', area: 'datasets',
    userGoal: 'Run prompts on a few selected rows without being offered a column that can only be recomputed as a whole',
    steps: ['open a dataset with a text column, an extracted JSON column and a prompt column',
      'select one row', 'click Run in the selection bar and read the list', 'cancel'],
    backendChecks: ['the extracted column is stored as a dynamic column with a value on every row',
      'opening and cancelling the window changes no stored value'],
    browserChecks: ['the window lists the prompt column and nothing else'],
  }),
}, async ({ page, actor }, testInfo) => {
  // ASYNC_JOB (60 s) + the container seed (120 s) + 5 UI_READY steps (300 s) + headroom.
  test.setTimeout(540_000);
  page.setDefaultTimeout(UI_READY);
  // DevelopDataSelectionActive.jsx shows Run in the bar itself from 1700 px on; below that it is under More.
  await page.setViewportSize({ width: 1760, height: 950 });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const cities = [`Paris ${suffix}`, `Oslo ${suffix}`];
  const cityName = `city-${suffix}`;
  const promptName = `prompt-${suffix}`;
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-run-selected-${suffix}`,
    columns: [{ name: 'payload', type: 'text' }],
    rows: cities.map((city) => ({ payload: JSON.stringify({ city }) })),
  });
  try {
    const seeded = await readDataset(actor, datasetId);
    await actor.api.post(extractJsonPath(datasetId), {
      column_id: columnId(seeded, 'payload'), json_key: 'city', concurrency: 1, new_column_name: cityName,
    });
    await expect.poll(async () => (await readDataset(actor, datasetId)).rows.map((row) => row.cells[cityName]),
      POLL.ASYNC_JOB).toEqual(cities);
    const container = resolveBackendContainer();
    runDocker(`Seed a prompt column in ${container}`, [
      'exec', '-e',
      `SEED_ARGS=${JSON.stringify({ datasetId, organizationId: actor.organizationId, name: promptName })}`,
      container, 'sh', '-c',
      `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_PROMPT_COLUMN}'`,
    ]);
    const before = await readDataset(actor, datasetId);
    expect(before.columns).toHaveLength(3);
    const originOf = (name: string) => before.columns.find((column) => column.name === name)?.origin_type;
    expect([originOf(cityName), originOf(promptName)]).toEqual(['extracted_json', 'run_prompt']);

    await test.step('open the dataset and select one row', async () => {
      await page.goto(datasetUrl(datasetId), { waitUntil: 'domcontentloaded' });
      await expect.poll(() => gridColumnText(page, columnId(before, cityName)), { timeout: UI_READY })
        .toEqual([...cities].sort());
      // AG Grid redraws the cell as it selects the row; the selected row is the assertion.
      await page.locator(`.ag-row[row-id="${rowIds[0]}"] .ag-checkbox-input`).first().click({ force: true });
      await expect(page.locator(`.ag-row.ag-row-selected[row-id="${rowIds[0]}"]`).first())
        .toBeVisible({ timeout: UI_READY });
    });

    await test.step('Run lists the prompt column only', async () => {
      await page.getByRole('button', { name: 'Run', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Run Evals & Prompts', exact: true });
      // The list appears once both of its reads are back, so the whole list is the check.
      await expect(dialog.locator('.ag-row [col-id="content"]')).toHaveText([promptName], { timeout: UI_READY });
      await expect(dialog.getByText(cityName)).toHaveCount(0);
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    await test.step('API: nothing was run or cleared', async () => {
      expect((await readDataset(actor, datasetId)).rows).toEqual(before.rows);
    });
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
