import { test, expect } from '../../lib/fixtures';
import { columnId, datasetUrl, deleteDataset, gridColumnText, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// ClassicRowUploadModal.jsx posts the file itself, as multipart, to this route.
const ADD_ROWS_FROM_FILE = '/model-hub/develops/add_rows_from_file/';
const UI_READY = 60_000;

test('DATA-E2E-201: rows from a CSV file are appended to an existing dataset', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-201', area: 'datasets',
    userGoal: 'Add the rows of a CSV file to a dataset that already has rows, without changing what is there',
    steps: ['open a dataset with three rows and two columns',
      'click Add rows and choose Upload a file',
      'pick a CSV with two rows and the same two columns, as Excel saves it in western Europe',
      'click Add rows in the window and see all five rows in the table'],
    backendChecks: ['the dataset holds five rows: the three old ones with their ids and values, then the two from the file in file order, with every umlaut and euro sign',
      'the dataset still has the same two columns, with the same ids and types'],
  }),
}, async ({ page, actor }, testInfo) => {
  // 6 UI_READY steps (360 s) + ASYNC_JOB (60 s) + headroom.
  test.setTimeout(480_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const oldRows = ['one', 'two', 'three'].map((n) => ({
    question: `old question ${n} ${suffix}`, answer: `old answer ${n} ${suffix}`,
  }));
  const newRows = ['four', 'five'].map((n) => ({
    question: `new question ${n} ${suffix}`, answer: `Größe ${n}: 5,00 € ${suffix}`,
  }));
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-append-${suffix}`,
    columns: [{ name: 'question', type: 'text' }, { name: 'answer', type: 'text' }],
    rows: oldRows,
  });
  try {
    const before = await readDataset(actor, datasetId);
    expect(before.rows).toEqual(oldRows.map((cells, index) => ({ id: rowIds[index], cells })));
    const questionId = columnId(before, 'question');

    await test.step('open the dataset', async () => {
      await page.goto(datasetUrl(datasetId), { waitUntil: 'domcontentloaded' });
      await expect.poll(() => gridColumnText(page, questionId), { timeout: UI_READY })
        .toEqual(oldRows.map((row) => row.question).sort());
    });

    await test.step('upload the CSV from Add rows', async () => {
      await page.getByTestId('add-rows-button').click();
      // DatasetOptions.jsx: the whole card is the button, so its name also carries the subtitle.
      await page.getByRole('button', { name: /^Upload a file/ }).click();
      const dialog = page.getByRole('dialog', { name: 'Upload a file' });
      // Excel writes semicolons and Windows-1252, which is Latin-1 but for signs such as the euro at 0x80.
      const csv = ['question;answer', ...newRows.map((row) => `${row.question};${row.answer}`)].join('\r\n');
      await dialog.locator('input[type="file"]').setInputFiles({
        name: 'more-rows.csv', mimeType: 'text/csv',
        buffer: Buffer.from(csv.replaceAll('€', '\x80'), 'latin1'),
      });
      const uploaded = page.waitForResponse((r) => new URL(r.url()).pathname === ADD_ROWS_FROM_FILE
        && r.request().method() === 'POST', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Add rows', exact: true }).click();
      expect((await uploaded).status()).toBe(200);
      await expect(page.getByText('Rows added to this dataset.', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    await test.step('API: old rows and columns are untouched and the new rows follow them', async () => {
      await expect.poll(async () => (await readDataset(actor, datasetId)).rows.length, POLL.ASYNC_JOB).toBe(5);
      const after = await readDataset(actor, datasetId);
      expect(after.rows.slice(0, 3)).toEqual(before.rows);
      expect(after.rows.slice(3).map((row) => row.cells)).toEqual(newRows);
      const shape = (columns: typeof after.columns) => columns.map(({ id, name, data_type }) => ({ id, name, data_type }));
      expect(shape(after.columns)).toEqual(shape(before.columns));
    });

    await test.step('UI: the table shows all five rows', () =>
      expect.poll(() => gridColumnText(page, questionId), { timeout: UI_READY })
        .toEqual([...oldRows, ...newRows].map((row) => row.question).sort()));
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
