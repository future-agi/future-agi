import { test, expect } from '../../lib/fixtures';
import { deleteEveryShownRow, expectGridRows, liveRowIds, openDatasetData, WIDE_VIEWPORT } from '../../lib/dataset-grid';
import { deleteDataset, readDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// DatasetVersionCreateSerializer: row changes against the latest version, null for the first one.
const versionsPath = (datasetId: string) => `/model-hub/datasets/${datasetId}/versions/`;
const UI_READY = 60_000;

interface SavedVersion { result: { version: { id: string; number: number }; row_id_map: Record<string, string> } }

test('DATA-E2E-207: select all and Delete in "Rows added after v1" removes only the added rows', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-207', area: 'datasets',
    userGoal: 'Remove the rows that were added after a saved version without losing the rows of that version',
    steps: ['save version 1 with four rows and version 2 with two rows more',
      'open version 1 and read what changed since',
      'open the two added rows of the latest version',
      'select all, delete and confirm',
      'close the view and see the four rows of version 1'],
    backendChecks: ['the delete request answers 200 and only the two added rows are gone',
      'the four rows of version 1 are live and keep their values'],
    browserChecks: ['the view "Rows added after v1" shows exactly the two added rows',
      'the selection bar and the confirm window name two rows'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 8 UI_READY steps (480 s) + headroom.
  test.setTimeout(540_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize(WIDE_VIEWPORT);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const { datasetId, rowIds: seededIds } = await seedDataset(actor, {
    name: `e2e-added-after-${suffix}`,
    columns: [{ name: 'question', type: 'text' }],
    rows: ['a', 'b', 'c'].map((label) => ({ question: `first ${label} ${suffix}` })),
  });
  const addRows = (baseVersionId: string | null, labels: string[]) =>
    actor.api.post<SavedVersion>(versionsPath(datasetId), {
      base_version_id: baseVersionId,
      description: `add ${labels.length}`,
      operations: labels.map((label) => ({
        op: 'add_row', temp_id: `new-${label}`, cells: { question: `${label} ${suffix}` },
      })),
    });
  try {
    const { v1Rows, added } = await test.step('API: save version 1, then version 2 with two rows more', async () => {
      // Adding rows saves no version: the first save has no version to start from.
      const first = (await addRows(null, ['first d'])).result;
      expect(first.version.number).toBe(1);
      const second = (await addRows(first.version.id, ['later e', 'later f'])).result;
      expect(second.version.number).toBe(2);
      const rows = {
        v1Rows: [...seededIds, ...Object.values(first.row_id_map)],
        added: Object.values(second.row_id_map),
      };
      expect([rows.v1Rows.length, rows.added.length]).toEqual([4, 2]);
      expect(await liveRowIds(probe, datasetId)).toEqual([...rows.v1Rows, ...rows.added].sort());
      return rows;
    });
    const before = await readDataset(actor, datasetId);

    await test.step('open version 1, then the rows added after it', async () => {
      await openDatasetData(page, datasetId, { version: '1' });
      const viewing = page.getByRole('region', { name: 'Viewing v1', exact: true });
      await viewing.getByRole('button', { name: /^Changes since v1 .*2 added/ }).click();
      await page.getByRole('button', { name: '2 added', exact: true }).click();
      await expect(page.getByText('Rows added after v1', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expectGridRows(page, added);
    });

    await test.step('select all and delete: the rows of version 1 stay', async () => {
      await deleteEveryShownRow(page, datasetId, added);
      expect(await liveRowIds(probe, datasetId)).toEqual([...v1Rows].sort());
    });

    await test.step('UI + API: the latest table holds version 1 with its values', async () => {
      await openDatasetData(page, datasetId);
      await expectGridRows(page, v1Rows);
      expect((await readDataset(actor, datasetId)).rows)
        .toEqual(before.rows.filter((row) => v1Rows.includes(row.id)));
    });
  } finally {
    await deleteDataset(actor, datasetId);
  }
});
