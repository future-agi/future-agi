import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/routes/sections/dashboard.jsx (:dataset/compare/tasks) and
// pages/dashboard/Develop/TaskCompare.jsx (render when taskCompareServed is false).
const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const DELETE_DATASET = '/model-hub/develops/delete_dataset/';
const UI_READY = 60_000;

type Envelope<T> = { result: T };

test('DATA-E2E-007: side-by-side route renders Not available in this release and returns cleanly to the dataset', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-007',
    area: 'datasets',
    userGoal: 'A user who opens a dataset side-by-side compare deep link on a build without task-compare reads sees the Not available in this release state and navigates safely back to the dataset page.',
    steps: [
      'seed an empty dataset in the actor organization via create-dataset-manually',
      'open /dashboard/develop/<datasetId>/compare/tasks with an unsafe external ?from value',
      'verify the Side by side heading, "Not available in this release" notice, and Back link targeting /dashboard/develop/<datasetId>',
      'click Back and verify navigation lands on /dashboard/develop/<datasetId>',
      'delete the seeded dataset and confirm cleanup in Postgres',
    ],
    backendChecks: [
      'model_hub_dataset row exists in the actor organization and workspace before opening /compare/tasks',
      'delete_dataset marks the seeded model_hub_dataset row deleted=true after the navigation check',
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
    const seededRows = await probe.pg<{ id: string; organization_id: string }>(
      'SELECT id, organization_id FROM model_hub_dataset WHERE id = $1 AND NOT deleted',
      [datasetId],
    );
    expect(seededRows).toHaveLength(1);
    expect(seededRows[0].organization_id).toBe(actor.organizationId);

    const datasetPagePath = `/dashboard/develop/${datasetId}`;
    await page.goto(`${datasetPagePath}/compare/tasks?from=${encodeURIComponent('//evil.example/redirect')}`, {
      waitUntil: 'domcontentloaded',
    });

    const box = page.getByTestId('task-compare-not-in-release');
    await expect(box).toBeVisible({ timeout: UI_READY });
    await expect(box.getByRole('heading', { name: 'Side by side' })).toBeVisible();
    await expect(box.getByText('Not available in this release')).toBeVisible();

    const backLink = box.getByRole('link', { name: 'Back' });
    await expect(backLink).toHaveAttribute('href', datasetPagePath);
    await backLink.click();

    await expect(page).toHaveURL((url) => url.pathname === datasetPagePath, { timeout: UI_READY });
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
