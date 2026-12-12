import { test, expect } from '@playwright/test';
import { seedLegacyNullCell, LEGACY_NULL_SEED_SQL, LegacySeedError, type PgLike } from '../lib/legacy-cell-fixture';

const ids = { cellId: 'c-1', datasetId: 'd-1', organizationId: 'o-1', datasetName: 'e2e-j03-1-abc' };

function fakePg(answers: Array<Record<string, unknown>[]>) {
  const calls: Array<{ text: string; values: unknown[] }> = [];
  const pg: PgLike = async (text, values = []) => {
    calls.push({ text, values });
    return answers.shift() ?? [];
  };
  return { pg, calls };
}

test('the seed is one UPDATE scoped to the disposable org and dataset, parents untouched', async () => {
  const { pg, calls } = fakePg([[{ id: 'c-1' }], [{ cell_dataset: null, row_dataset: 'd-1', column_dataset: 'd-1' }]]);
  const shape = await seedLegacyNullCell(pg, ids);
  expect(shape).toEqual({ cellDataset: null, rowDataset: 'd-1', columnDataset: 'd-1' });
  expect(calls[0].text).toBe(LEGACY_NULL_SEED_SQL);
  expect(calls[0].values).toEqual(['c-1', 'd-1', 'o-1']);
  // Only the cell's own dataset FK is written; row, column and dataset rows are never written.
  expect(LEGACY_NULL_SEED_SQL).toMatch(/^\s*UPDATE model_hub_cell /);
  expect(LEGACY_NULL_SEED_SQL).toMatch(/SET dataset_id = NULL/);
  expect(LEGACY_NULL_SEED_SQL).toMatch(/organization_id = \$3/);
  expect(LEGACY_NULL_SEED_SQL).toMatch(/c\.id = \$1/);
  expect(calls).toHaveLength(2);
  expect(calls.slice(1).every(call => /^\s*SELECT /.test(call.text))).toBe(true);
});

test('refuses a dataset that is not a disposable e2e dataset, before any query', async () => {
  const { pg, calls } = fakePg([]);
  await expect(seedLegacyNullCell(pg, { ...ids, datasetName: 'customer-data' })).rejects.toBeInstanceOf(LegacySeedError);
  expect(calls).toHaveLength(0);
});

test('fails when the update does not hit exactly one cell', async () => {
  for (const rows of [[], [{ id: 'a' }, { id: 'b' }]]) {
    const { pg } = fakePg([rows]);
    await expect(seedLegacyNullCell(pg, ids)).rejects.toBeInstanceOf(LegacySeedError);
  }
});

test('fails when the legacy shape is wrong: cell not NULL, or a parent changed', async () => {
  for (const shape of [
    { cell_dataset: 'd-1', row_dataset: 'd-1', column_dataset: 'd-1' },
    { cell_dataset: null, row_dataset: null, column_dataset: 'd-1' },
    { cell_dataset: null, row_dataset: 'd-1', column_dataset: 'd-2' },
  ]) {
    const { pg } = fakePg([[{ id: 'c-1' }], [shape]]);
    await expect(seedLegacyNullCell(pg, ids)).rejects.toBeInstanceOf(LegacySeedError);
  }
});

test('the UPDATE statement itself carries the e2e- name scope and the org join', () => {
  expect(LEGACY_NULL_SEED_SQL).toMatch(/d\.name LIKE 'e2e-%'/);
  expect(LEGACY_NULL_SEED_SQL).toMatch(/d\.organization_id = \$3/);
  // The scope must sit in the UPDATE itself, not in a separate prior SELECT.
  expect(LEGACY_NULL_SEED_SQL.indexOf("LIKE 'e2e-%'")).toBeGreaterThan(LEGACY_NULL_SEED_SQL.indexOf('WHERE'));
});

test('a non-e2e dataset in the same org is never updated, even if the caller passes an e2e name', async () => {
  const datasets = [{ id: 'd-1', org: 'o-1', name: 'customer-data' }];
  const updated: string[] = [];
  const pg: PgLike = async (text, values = []) => {
    if (/^\s*UPDATE /.test(text)) {
      const d = datasets.find(x => x.id === values[1] && x.org === values[2]);
      const scoped = /d\.name LIKE 'e2e-%'/.test(text) ? !!d && d.name.startsWith('e2e-') : !!d;
      if (!scoped) return [];
      updated.push(String(values[0]));
      return [{ id: values[0] }];
    }
    return [{ cell_dataset: null, row_dataset: 'd-1', column_dataset: 'd-1' }];
  };
  await expect(seedLegacyNullCell(pg, ids)).rejects.toBeInstanceOf(LegacySeedError);
  expect(updated).toEqual([]);
});
