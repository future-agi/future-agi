import { test, expect } from '../../lib/fixtures';
import {
  deleteEveryShownRow, expectGridRows, liveRowIds, openDatasetData, scoreWordCount, WIDE_VIEWPORT,
} from '../../lib/dataset-grid';
import { columnId, deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// model_hub/serializers/dataset_splits.py: DatasetSplitWriteSerializer and
// DatasetSplitMembershipSerializer.
const splitsPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/splits/`;
const membershipPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/splits/membership/`;
const UI_READY = 60_000;

interface CreatedSplit { result: { id: string } }

test('DATA-E2E-206: select all and Delete under a split, Failed only and an expression removes only the rows shown', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-206', area: 'datasets',
    userGoal: 'Narrow a dataset with each toolbar filter, select all and delete, and lose only the rows that the filter showed',
    steps: ['open a dataset of nine rows: two in a split, two that fail an evaluation, two with a large number and three others',
      'choose the split in the split filter, select all, delete and confirm',
      'turn on Failed only, select all, delete and confirm',
      'write an expression over the number column in the filter panel, select all, delete and confirm',
      'open the dataset without a filter and see the three other rows'],
    backendChecks: ['before any delete, exactly two rows fail the evaluation',
      'after each delete, exactly the rows that the filter showed are gone and every other row is live',
      'the three rows that no filter showed keep their values and their evaluation results'],
    browserChecks: ['under each filter the table shows exactly the matching rows',
      'the expression window counts two of the five rows before it is applied',
      'the selection bar and the confirm window name the number of rows shown'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // EVAL_RESULT (90 s) + 12 UI_READY steps (720 s) + headroom.
  test.setTimeout(900_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize(WIDE_VIEWPORT);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const splitName = `hard-${suffix}`;
  const evalName = `short-answer-${suffix}`;
  const short = (label: string) => ({ answer: `${label} ${suffix}`, units: 1 });
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-filtered-delete-${suffix}`,
    columns: [{ name: 'answer', type: 'text' }, { name: 'units', type: 'integer' }],
    rows: [
      short('split-a'), short('split-b'),
      { answer: `one two three four five ${suffix}`, units: 2 },
      { answer: `six seven eight nine ten ${suffix}`, units: 3 },
      { answer: `large-a ${suffix}`, units: 90 }, { answer: `large-b ${suffix}`, units: 91 },
      short('kept-a'), short('kept-b'), short('kept-c'),
    ],
  });
  const inSplit = rowIds.slice(0, 2);
  const failing = rowIds.slice(2, 4);
  const large = rowIds.slice(4, 6);
  const kept = rowIds.slice(6);
  const sorted = (...groups: string[][]) => groups.flat().sort();
  try {
    await test.step('API: put two rows in a split and score all nine', async () => {
      const split = await actor.api.post<CreatedSplit>(splitsPath(datasetId), { name: splitName });
      await actor.api.post(membershipPath(datasetId), { row_ids: inSplit, add: [split.result.id] });
      await scoreWordCount(actor, probe, {
        datasetId, name: evalName, columnId: columnId(await readDataset(actor, datasetId), 'answer'),
        minWords: 1, maxWords: 3,
      });
      await expect.poll(async () => (await readDataset(actor, datasetId)).rows.map((row) => row.cells[evalName]),
        POLL.EVAL_RESULT).toEqual(rowIds.map((id) => (failing.includes(id) ? 'Failed' : 'Passed')));
    });
    const before = await readDataset(actor, datasetId);

    await test.step('the split filter: only the rows of the split go', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, rowIds);
      await page.getByRole('button', { name: 'All splits', exact: true }).click();
      await page.getByRole('menuitem', { name: new RegExp(`^${splitName}\\b`) }).click();
      await page.keyboard.press('Escape');
      // A menu that is still closing would take the next click.
      await expect(page.locator('.MuiPopover-root')).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByRole('button', { name: splitName, exact: true })).toBeVisible({ timeout: UI_READY });
      await deleteEveryShownRow(page, datasetId, inSplit);
      expect(await liveRowIds(probe, datasetId)).toEqual(sorted(failing, large, kept));
    });

    await test.step('Failed only: only the rows that fail go', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, sorted(failing, large, kept));
      await page.getByRole('button', { name: /^Failed only/ }).click();
      await deleteEveryShownRow(page, datasetId, failing);
      expect(await liveRowIds(probe, datasetId)).toEqual(sorted(large, kept));
    });

    await test.step('an expression: only the rows it matches go', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, sorted(large, kept));
      await page.getByRole('button', { name: 'Filter', exact: true }).click();
      await page.getByRole('tab', { name: 'Expression', exact: true }).click();
      await page.getByRole('button', { name: 'Write an expression', exact: true }).click();
      const dialog = page.getByRole('dialog').filter({ hasText: 'Filter by expression' });
      const input = dialog.getByRole('textbox', { name: 'Expression', exact: true });
      await input.fill('units > 50');
      // Typing opens the suggestions; Escape closes that list only.
      await input.press('Escape');
      await expect(dialog.getByText('Matches 2 of 5 rows', { exact: true })).toBeVisible({ timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Apply filter', exact: true }).click();
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await deleteEveryShownRow(page, datasetId, large);
      expect(await liveRowIds(probe, datasetId)).toEqual(sorted(kept));
    });

    await test.step('UI + API: the rows that no filter showed are as they were', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, kept);
      expect((await readDataset(actor, datasetId)).rows)
        .toEqual(before.rows.filter((row) => kept.includes(row.id)));
    });
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
