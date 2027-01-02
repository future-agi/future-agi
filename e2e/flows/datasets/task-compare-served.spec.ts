import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/routes/sections/dashboard.jsx (:dataset/compare/tasks) and
// pages/dashboard/Develop/TaskCompare.jsx: the side-by-side workspace mounts when
// taskCompareServed() (src/api/develop/taskCompareServed.js) finds the contracted
// /model-hub/datasets/{dataset_id}/task-compare/ read, served on dev since Datasets V2.
const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const DELETE_DATASET = '/model-hub/develops/delete_dataset/';
// utils/axios.js endpoints.develop.datasetRuns.list: the workspace's runs read (useDatasetRuns).
const datasetRuns = (datasetId: string) => `/model-hub/datasets/${datasetId}/runs/`;
// sections/task-compare/TaskCompareWorkspace.jsx: the empty state shown with fewer than 2 runs.
const PICK_RUNS = 'Pick at least 2 runs to compare side by side.';
const UI_READY = 60_000;

type Envelope<T> = { result: T };

test('DATA-E2E-006: side-by-side route serves the task compare workspace for a dataset without runs', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-006',
    area: 'datasets',
    userGoal: 'A user who opens the side-by-side compare page of a dataset that has no runs yet sees the served task compare workspace asking for runs, with no error or not-in-release state.',
    steps: [
      'seed an empty dataset in the actor organization via create-dataset-manually',
      'sign in through the sign-in page',
      'open /dashboard/develop/<datasetId>/compare/tasks',
      'verify the workspace reads the dataset runs (200) and renders its pick-runs empty state, with no error boundary, error state or not-in-release notice',
      'delete the seeded dataset and confirm cleanup in Postgres',
    ],
    backendChecks: [
      'model_hub_dataset row exists in the actor organization and workspace before opening /compare/tasks',
      'GET /model-hub/datasets/<datasetId>/runs/ answers 200 for the seeded dataset',
      'delete_dataset marks the seeded model_hub_dataset row deleted=true after the page check',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `e2e-data6-tc-${suffix}`;

  const created = await actor.api.post<Envelope<{ dataset_id: string }>>(CREATE_DATASET, {
    dataset_name: datasetName,
    number_of_rows: 1,
    number_of_columns: 1,
  });
  const datasetId = created.result.dataset_id;
  await testInfo.attach('seeded-dataset', {
    contentType: 'application/json',
    body: JSON.stringify({
      datasetId,
      datasetName,
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    }),
  });

  try {
    const seededRows = await probe.pg<{ id: string; organization_id: string; workspace_id: string }>(
      'SELECT id, organization_id, workspace_id FROM model_hub_dataset WHERE id = $1 AND NOT deleted',
      [datasetId],
    );
    expect(seededRows).toEqual([{ id: datasetId, organization_id: actor.organizationId, workspace_id: actor.workspaceId }]);

    await signInThroughPage(page, actor);
    const runsRead = page.waitForResponse(r => new URL(r.url()).pathname === datasetRuns(datasetId)
      && r.request().method() === 'GET', { timeout: UI_READY });
    // journey: side by side is linked only from runs and results; a dataset without runs has no in-app link to it.
    await page.goto(`/dashboard/develop/${datasetId}/compare/tasks`, { waitUntil: 'domcontentloaded' });
    expect((await runsRead).status()).toBe(200);

    const workspace = page.getByTestId('task-compare');
    await expect(workspace).toBeVisible({ timeout: UI_READY });
    await expect(workspace.getByTestId('empty-state').getByText(PICK_RUNS, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('tc-boundary')).toHaveCount(0);
    await expect(page.getByTestId('error-state')).toHaveCount(0);
    await expect(page.getByTestId('task-compare-not-in-release')).toHaveCount(0);
  } finally {
    await actor.api.request('delete', DELETE_DATASET, { data: { dataset_ids: [datasetId] } });
  }

  const deletedRows = await probe.pg<{ deleted: boolean }>(
    'SELECT deleted FROM model_hub_dataset WHERE id = $1',
    [datasetId],
  );
  expect(deletedRows).toEqual([{ deleted: true }]);
});
