import { test, expect as baseExpect, signInThroughPage } from '../../lib/page-sign-in';
import { columnId, deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// model_hub/urls.py; DatasetListQuerySerializer, DatasetAddEmptyRowsRequestSerializer,
// DatasetAddRowsRequestSerializer, DatasetAddRowsFromExistingRequestSerializer,
// MergeDatasetRequestSerializer and DuplicateRowsRequestSerializer.
const LIST = '/model-hub/develops/get-datasets/';
const addEmptyRowsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/add_empty_rows/`;
const addRowsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/add_rows/`;
const copyRowsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/add_rows_from_existing_dataset/`;
const mergePath = (sourceId: string) => `/model-hub/datasets/${sourceId}/merge/`;
const duplicateRowsPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/duplicate-rows/`;
// EditColumnName.jsx saves with PUT; UploadFileModal.jsx imports with POST.
const renamePath = (datasetId: string, column: string) =>
  `/model-hub/develops/${datasetId}/update_column_name/${column}/`;
const IMPORT_FILE = '/model-hub/develops/create-dataset-from-local-file/';
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's Dataset item.
const NAV_DATASET = 'Dataset';
const UI_READY = 60_000;
const expect = baseExpect.configure({ timeout: UI_READY });

const SEEDED_ROWS = 3;
const ROWS_PER_REQUEST = 5;

test('DATA-E2E-213: a dataset names bad input before it is sent and keeps one number per row', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-213', area: 'datasets',
    userGoal: 'Learn what is wrong with a column name or a CSV file before anything is saved, and trust the row numbers when several people add rows at once',
    steps: [
      'API seed a dataset with three rows, then add empty and filled rows, copy and merge rows from another dataset and duplicate a row, all at the same time',
      'sign in, click Dataset in the sidebar and open the dataset',
      'rename a column to spaces only, then to a real name',
      'go back to the list, click New dataset and choose Upload a file',
      'name the dataset and pick a CSV with a quote that is never closed',
    ],
    backendChecks: [
      'every row of the dataset has its own number, with no gap, after the overlapping requests',
      'a malformed sort on the dataset list is refused with a 400 that names sort',
      'the name of only spaces is never sent, and the real name is stored on the same column',
      'the malformed file is never sent and no dataset with its name exists',
    ],
    browserChecks: [
      'the rename window says the column name is required',
      'the upload window names the line of the open quote and keeps Import off',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seeding 60 s, sign-in 60 s, ten UI_READY waits.
  test.setTimeout(720_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `e2e-bad-input-${suffix}`;
  const uploadName = `e2e-open-quote-${suffix}`;
  const newColumnName = `prompt_${suffix}`;
  const { datasetId } = await seedDataset(actor, {
    name: datasetName,
    columns: [{ name: 'question', type: 'text' }],
    rows: Array.from({ length: SEEDED_ROWS }, (_, index) => ({ question: `question ${index} ${suffix}` })),
  });
  const questionId = columnId(await readDataset(actor, datasetId), 'question');
  const { datasetId: sourceId } = await seedDataset(actor, {
    name: `e2e-copy-source-${suffix}`,
    columns: [{ name: 'question', type: 'text' }],
    rows: Array.from({ length: ROWS_PER_REQUEST }, (_, index) => ({ question: `copied ${index} ${suffix}` })),
  });
  const sourceQuestionId = columnId(await readDataset(actor, sourceId), 'question');
  await testInfo.attach('dataset', { contentType: 'application/json',
    body: JSON.stringify({ datasetId, sourceId, questionId, datasetName, uploadName }) });

  const sent: string[] = [];
  page.on('request', (r) => sent.push(`${r.method()} ${new URL(r.url()).pathname}`));

  try {
    await test.step('backend check 1: overlapping appends never share a row number', async () => {
      const filledRows = Array.from({ length: ROWS_PER_REQUEST }, (_, index) =>
        ({ cells: [{ column_name: 'question', value: `added ${index} ${suffix}` }] }));
      const copy = { source_dataset_id: sourceId, column_mapping: { [sourceQuestionId]: questionId } };
      const [seeded] = await probe.pg<{ id: string }>(
        'SELECT id FROM model_hub_row WHERE dataset_id = $1 AND "order" = 0', [datasetId]);
      const appends = [
        { path: addEmptyRowsPath(datasetId), data: { num_rows: ROWS_PER_REQUEST } },
        { path: addRowsPath(datasetId), data: { rows: filledRows } },
        { path: copyRowsPath(datasetId), data: copy },
        { path: mergePath(sourceId), data: { target_dataset_id: datasetId, selected_all_rows: true } },
        { path: duplicateRowsPath(datasetId), data: { row_ids: [seeded.id], num_copies: ROWS_PER_REQUEST } },
      ];
      const answers = await Promise.all(appends.map(({ path, data }) => actor.api.request('post', path, { data })));
      expect(answers.map((answer) => answer.status)).toEqual(appends.map(() => 200));
      const stored = await probe.pg<{ order: number }>(
        'SELECT "order" FROM model_hub_row WHERE dataset_id = $1 AND NOT deleted ORDER BY "order"', [datasetId]);
      expect(stored.map((row) => Number(row.order)))
        .toEqual(Array.from({ length: SEEDED_ROWS + appends.length * ROWS_PER_REQUEST }, (_, index) => index));
    });

    await test.step('backend check 2: a malformed sort is a 400 that names it', async () => {
      const refused = await actor.api.request('get', LIST, { params: { page: 0, sort: '[1]' } });
      expect(refused.status, JSON.stringify(refused.body)).toBe(400);
      expect(JSON.stringify(refused.body)).toContain('sort');
    });

    await signInThroughPage(page, actor);
    const datasetsLink = page.getByRole('navigation').getByRole('link', { name: NAV_DATASET, exact: true });
    await datasetsLink.click();
    await page.getByText(datasetName, { exact: true }).click();
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(datasetName);

    await test.step('backend check 3: a name of only spaces is refused in the window', async () => {
      const header = page.locator(`.ag-header-cell[col-id="${questionId}"]`);
      await header.getByRole('button', { name: 'question column menu', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Edit Column Name', exact: true }).click();
      const dialog = page.getByRole('dialog').filter({ has: page.getByText('Edit Column Name', { exact: true }) });
      const name = dialog.getByPlaceholder('Enter column name');
      const save = dialog.getByRole('button', { name: 'Save', exact: true });
      const rename = `PUT ${renamePath(datasetId, questionId)}`;

      await name.fill('   ');
      await save.click();
      await expect(dialog.getByText('Column name is required', { exact: true })).toBeVisible();
      expect(sent.filter((request) => request === rename)).toEqual([]);

      await name.fill(newColumnName);
      const renamed = page.waitForResponse((r) => r.request().method() === 'PUT'
        && new URL(r.url()).pathname === renamePath(datasetId, questionId), { timeout: UI_READY });
      await save.click();
      expect((await renamed).status()).toBe(200);
      await expect(dialog).toBeHidden();
      await expect(header.getByRole('button', { name: `${newColumnName} column menu`, exact: true })).toBeVisible();
      expect(await probe.pg('SELECT name FROM model_hub_column WHERE id = $1 AND NOT deleted', [questionId]))
        .toEqual([{ name: newColumnName }]);
    });

    await test.step('backend check 4: a CSV with an open quote is stopped in the preview', async () => {
      await datasetsLink.click();
      await page.getByRole('button', { name: 'New dataset', exact: true }).click();
      await page.getByText('Upload a file', { exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Upload a file', exact: true });
      await dialog.locator('input[type="file"]').setInputFiles({
        name: 'open-quote.csv', mimeType: 'text/csv', buffer: Buffer.from('a,b\n"unclosed,1\nx,2\n'),
      });
      await expect(dialog.getByTestId('upload-problem')).toHaveText(
        'The CSV has a quote that is never closed. Correct the file and upload it again; no rows will be imported.');
      await expect(dialog.getByText('Line 2: This quote is never closed', { exact: true })).toBeVisible();
      await dialog.getByPlaceholder('Dataset name').fill(uploadName);
      await expect(dialog.getByRole('button', { name: /^Import/ })).toBeDisabled();
      expect(sent.filter((request) => request === `POST ${IMPORT_FILE}`)).toEqual([]);
      expect(await probe.pg('SELECT id FROM model_hub_dataset WHERE name = $1', [uploadName])).toEqual([]);
    });
  } finally {
    await deleteDataset(actor, datasetId);
    await deleteDataset(actor, sourceId);
  }
});
