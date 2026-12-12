import { test, expect } from "@playwright/test";
import {
  CODE_COLUMN_SEED_SQL,
  CodeColumnSeedError,
  seedCodeColumn,
  type PgLike,
} from "../lib/code-column-fixture";

const ids = {
  columnId: "col-1",
  datasetId: "d-1",
  organizationId: "o-1",
  datasetName: "e2e-ome146-37c-abc",
};

function fakePg(answers: Array<Record<string, unknown>[]>) {
  const calls: Array<{ text: string; values: unknown[] }> = [];
  const pg: PgLike = async (text, values = []) => {
    calls.push({ text, values });
    return answers.shift() ?? [];
  };
  return { pg, calls };
}

test("the seed is one UPDATE of one column source, scoped to the disposable org and dataset", async () => {
  const { pg, calls } = fakePg([
    [{ id: "col-1" }],
    [{ source: "python_code", dataset: "d-1" }],
  ]);
  expect(await seedCodeColumn(pg, ids)).toEqual({ source: "python_code" });
  expect(calls[0].text).toBe(CODE_COLUMN_SEED_SQL);
  expect(calls[0].values).toEqual(["col-1", "d-1", "o-1"]);
  // Only the column's own source is written; cells, rows and the dataset are never written.
  expect(CODE_COLUMN_SEED_SQL).toMatch(/^\s*UPDATE model_hub_column /);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/SET source = 'python_code'\s/);
  expect(calls).toHaveLength(2);
  expect(/^\s*SELECT /.test(calls[1].text)).toBe(true);
});

test("only a plain, live column of an e2e- dataset in the org can be turned into a code column", () => {
  expect(CODE_COLUMN_SEED_SQL).toMatch(/col\.id = \$1/);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/col\.source = 'OTHERS'/);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/NOT col\.deleted/);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/col\.dataset_id = d\.id/);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/d\.id = \$2/);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/d\.organization_id = \$3/);
  expect(CODE_COLUMN_SEED_SQL).toMatch(/d\.name LIKE 'e2e-%'/);
  expect(CODE_COLUMN_SEED_SQL.indexOf("LIKE 'e2e-%'")).toBeGreaterThan(
    CODE_COLUMN_SEED_SQL.indexOf("WHERE"),
  );
});

test("refuses a dataset that is not a disposable e2e dataset, before any query", async () => {
  const { pg, calls } = fakePg([]);
  await expect(
    seedCodeColumn(pg, { ...ids, datasetName: "customer-data" }),
  ).rejects.toBeInstanceOf(CodeColumnSeedError);
  expect(calls).toHaveLength(0);
});

test("fails when the update does not hit exactly one column", async () => {
  for (const rows of [[], [{ id: "a" }, { id: "b" }]]) {
    const { pg } = fakePg([rows]);
    await expect(seedCodeColumn(pg, ids)).rejects.toBeInstanceOf(
      CodeColumnSeedError,
    );
  }
});

test("fails when the column read back is not a code column of the seeded dataset", async () => {
  for (const shape of [
    { source: "OTHERS", dataset: "d-1" },
    { source: "python_code", dataset: "d-2" },
  ]) {
    const { pg } = fakePg([[{ id: "col-1" }], [shape]]);
    await expect(seedCodeColumn(pg, ids)).rejects.toBeInstanceOf(
      CodeColumnSeedError,
    );
  }
});
