import type { Page, Response } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { expectGridRows, openDatasetData, WIDE_VIEWPORT } from '../../lib/dataset-grid';
import { columnId, deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// DatasetSchemaWriteSerializer ({declared, enforce}); reject is chosen in the browser.
const schemaPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/schema/`;
const addRowsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/add_rows/`;
const updateCellPath = (datasetId: string) => `/model-hub/develops/${datasetId}/update_cell_value/`;
// ClassicRowUploadModal.jsx posts the file itself, as multipart, to this route.
const ADD_ROWS_FROM_FILE = '/model-hub/develops/add_rows_from_file/';
const UI_READY = 60_000;

const posted = (page: Page, path: string) => page.waitForResponse(
  (r) => new URL(r.url()).pathname === path && r.request().method() === 'POST', { timeout: UI_READY });

// model_hub/services/dataset_schema.py: the refusal names the row, the column and the reason.
const REASON = 'level must be one of easy, hard.';

async function expectRefusal(response: Response, words: string) {
  const text = await response.text();
  expect(response.status(), text).toBe(400);
  expect(text).toContain(words);
}

test('DATA-E2E-210: a dataset set to reject refuses an import and a cell edit that break its schema', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-210', area: 'datasets',
    userGoal: 'Keep wrong values out of a dataset: only rows that match its schema may be added or edited',
    steps: ['open the schema of a dataset whose level column allows easy and hard',
      'choose Reject and confirm',
      'upload a CSV in which one of two rows has another level',
      'type another level into a cell of the table',
      'upload a CSV in which both rows match'],
    backendChecks: ['the schema is stored with reject',
      'the wrong import is refused with its row, the column and the reason, and neither of its rows is added',
      'the wrong cell edit is refused in the same words, and the cell keeps its value',
      'the same wrong row is refused through the API',
      'the matching import adds its two rows after the old ones'],
    browserChecks: ['the table shows the old value again after the refused edit'],
  }),
}, async ({ page, actor }, testInfo) => {
  // 9 UI_READY steps (540 s) + ASYNC_JOB (60 s) + headroom.
  test.setTimeout(660_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize(WIDE_VIEWPORT);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const row = (label: string, level: string) => ({ question: `${label} ${suffix}`, level });
  const oldRows = [row('old one', 'easy'), row('old two', 'hard')];
  const wrongRows = [row('new one', 'easy'), row('new two', 'extreme')];
  const rightRows = [row('new three', 'hard'), row('new four', 'easy')];
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-schema-${suffix}`,
    columns: [{ name: 'question', type: 'text' }, { name: 'level', type: 'text' }],
    rows: oldRows,
  });
  const upload = async (rows: typeof oldRows) => {
    await page.getByTestId('add-rows-button').click();
    // DatasetOptions.jsx: the whole card is the button, so its name also carries the subtitle.
    await page.getByRole('button', { name: /^Upload a file/ }).click();
    const dialog = page.getByRole('dialog', { name: 'Upload a file' });
    await dialog.locator('input[type="file"]').setInputFiles({
      name: 'rows.csv', mimeType: 'text/csv',
      buffer: Buffer.from(['question,level', ...rows.map((r) => `${r.question},${r.level}`)].join('\n')),
    });
    const answered = posted(page, ADD_ROWS_FROM_FILE);
    await dialog.getByRole('button', { name: 'Add rows', exact: true }).click();
    return { dialog, response: await answered };
  };
  try {
    await actor.api.put(schemaPath(datasetId), {
      enforce: 'off',
      declared: {
        type: 'object', required: ['question', 'level'],
        properties: { question: { type: 'string' }, level: { type: 'string', enum: ['easy', 'hard'] } },
      },
    });
    const before = await readDataset(actor, datasetId);
    const levelId = columnId(before, 'level');
    const unchanged = async () => expect((await readDataset(actor, datasetId)).rows).toEqual(before.rows);

    await test.step('choose Reject in the schema and confirm', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, rowIds);
      await page.getByRole('button', { name: 'More actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Schema', exact: true }).click();
      await page.getByRole('group', { name: 'Schema enforcement', exact: true })
        .getByRole('button', { name: /^Reject/ }).click();
      const saved = page.waitForResponse((r) => new URL(r.url()).pathname === schemaPath(datasetId)
        && r.request().method() === 'PUT', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Reject from now on', exact: true }).click();
      expect((await saved).status()).toBe(200);
      const stored = await actor.api.get<{ result: { enforce: string } }>(schemaPath(datasetId));
      expect(stored.result.enforce).toBe('reject');
    });

    await test.step('a file with one wrong row adds nothing', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, rowIds);
      const { response } = await upload(wrongRows);
      await expectRefusal(response, `Row 2: ${REASON}`);
      await unchanged();
    });

    await test.step('a wrong value typed into a cell is not kept', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, rowIds);
      const cell = page.locator(`.ag-row[row-id="${rowIds[0]}"] [col-id="${levelId}"]`);
      await cell.dblclick();
      await page.locator('.ag-popup-editor textarea').fill('extreme');
      const answered = posted(page, updateCellPath(datasetId));
      // The grid saves a cell when it loses the focus.
      await page.locator(`.ag-header-cell[col-id="${levelId}"]`).click();
      await expectRefusal(await answered, REASON);
      await unchanged();
      await expect(cell).toHaveText('easy', { timeout: UI_READY });
    });

    await test.step('API: the same row is refused there too', async () => {
      const refused = await actor.api.request('post', addRowsPath(datasetId), { data: { rows: [{
        cells: Object.entries(wrongRows[1]).map(([column_name, value]) => ({ column_name, value })),
      }] } });
      expect(refused.status).toBe(400);
      expect(JSON.stringify(refused.body)).toContain(REASON);
      await unchanged();
    });

    await test.step('a file whose rows match is added', async () => {
      const { dialog, response } = await upload(rightRows);
      expect(response.status()).toBe(200);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expect.poll(async () => (await readDataset(actor, datasetId)).rows.map((r) => r.cells), POLL.ASYNC_JOB)
        .toEqual([...oldRows, ...rightRows]);
    });
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
