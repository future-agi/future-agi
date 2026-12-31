import { test, expect } from '../../lib/fixtures';
import { columnId, datasetUrl, deleteDataset, gridColumnText, readDataset, seedDataset } from '../../lib/dataset-seed';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const LIST_DATASETS = '/model-hub/develops/get-datasets/';
const DELETE_DATASET = '/model-hub/develops/delete_dataset/';
const UI_READY = 60_000;

// Finished experiments: starting one through the product calls a model.
const SEED_EXPERIMENTS = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from accounts.models.user import User
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
args = json.loads(os.environ["SEED_ARGS"])
ds = Dataset.no_workspace_objects.get(id=args["datasetId"], organization_id=args["organizationId"])
user = User.objects.get(email=args["email"])
ids = [
    str(ExperimentsTable.no_workspace_objects.create(
        dataset=ds, user_id=user.id, name=name, status=StatusType.COMPLETED.value,
    ).id)
    for name in args["names"]
]
print(json.dumps({"ids": ids}))
`;

interface DatasetList { result: { datasets: { id: string; number_of_experiments: number }[] } }

test('DATA-E2E-205: deleting a dataset names its experiments and removes them with it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-205', area: 'datasets',
    userGoal: 'Delete a dataset that has experiments, knowing before confirming how many go with it',
    steps: ['open a dataset with two finished experiments', 'choose Delete from More actions',
      'read the number of experiments in the window and keep the dataset',
      'choose Delete again and confirm'],
    backendChecks: ['keeping the dataset deletes nothing',
      'after the delete, the dataset and both experiments are marked deleted',
      'the dataset list no longer returns the dataset, and a second dataset stays'],
    browserChecks: ['the window says that two experiments on this dataset will be deleted too',
      'the page returns to the dataset list'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // The container seed (120 s) + 6 UI_READY steps (360 s) + headroom.
  test.setTimeout(540_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const name = `e2e-delete-${suffix}`;
  const question = `question ${suffix}`;
  const columns: { name: string; type: 'text' }[] = [{ name: 'question', type: 'text' }];
  const { datasetId } = await seedDataset(actor, { name, columns, rows: [{ question }] });
  const other = await seedDataset(actor, { name: `e2e-keep-${suffix}`, columns, rows: [{ question }] });
  const byId = (rows: DatasetList['result']['datasets']) =>
    rows.map(({ id, number_of_experiments }) => ({ id, number_of_experiments }))
      .sort((a, b) => a.id.localeCompare(b.id));
  const listed = async () => byId((await actor.api.get<DatasetList>(LIST_DATASETS,
    { search_text: suffix, page: 0, page_size: 100 })).result.datasets);
  try {
    const container = resolveBackendContainer();
    const stdout = runDocker(`Seed finished experiments in ${container}`, [
      'exec', '-e',
      `SEED_ARGS=${JSON.stringify({ datasetId, organizationId: actor.organizationId, email: actor.email,
        names: [`e2e-exp-a-${suffix}`, `e2e-exp-b-${suffix}`] })}`,
      container, 'sh', '-c',
      `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_EXPERIMENTS}'`,
    ]);
    const { ids } = JSON.parse(stdout.trim().split('\n').pop() ?? '') as { ids: string[] };
    expect(ids).toHaveLength(2);
    const deletedFlags = async () => ({
      dataset: (await probe.pg<{ deleted: boolean }>(
        'SELECT deleted FROM model_hub_dataset WHERE id = $1', [datasetId])).map((row) => row.deleted),
      experiments: (await probe.pg<{ deleted: boolean }>(
        'SELECT deleted FROM model_hub_experimentstable WHERE id = ANY($1::uuid[])', [ids])).map((row) => row.deleted),
    });
    const both = byId([{ id: datasetId, number_of_experiments: 2 },
      { id: other.datasetId, number_of_experiments: 0 }]);
    expect(await listed()).toEqual(both);

    const dialog = page.getByRole('dialog', { name: `Delete "${name}"?`, exact: true });
    const openDelete = async () => {
      await page.getByRole('button', { name: 'More actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Delete', exact: true }).click();
      await expect(dialog).toContainText('2 experiments on this dataset will be deleted too.', { timeout: UI_READY });
    };

    await test.step('open the dataset', async () => {
      const questionId = columnId(await readDataset(actor, datasetId), 'question');
      await page.goto(datasetUrl(datasetId), { waitUntil: 'domcontentloaded' });
      await expect.poll(() => gridColumnText(page, questionId), { timeout: UI_READY }).toEqual([question]);
    });

    await test.step('the window names both experiments; Keep deletes nothing', async () => {
      await openDelete();
      await dialog.getByRole('button', { name: 'Keep', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      expect(await listed()).toEqual(both);
      expect(await deletedFlags()).toEqual({ dataset: [false], experiments: [false, false] });
    });

    await test.step('confirm the delete', async () => {
      await openDelete();
      const deleted = page.waitForResponse((r) => new URL(r.url()).pathname === DELETE_DATASET
        && r.request().method() === 'DELETE', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
      expect((await deleted).status()).toBe(200);
      await expect(page.getByText(`Deleted "${name}"`, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect.poll(() => new URL(page.url()).pathname, { timeout: UI_READY }).toBe('/dashboard/develop');
    });

    await test.step('API and storage: the dataset and its experiments are gone, the other dataset stays', async () => {
      expect(await listed()).toEqual([{ id: other.datasetId, number_of_experiments: 0 }]);
      expect(await deletedFlags()).toEqual({ dataset: [true], experiments: [true, true] });
    });
  } finally {
    await deleteDataset(actor, datasetId);
    await deleteDataset(actor, other.datasetId);
  }
});
