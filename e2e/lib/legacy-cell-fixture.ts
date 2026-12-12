// J03.L1-legacy (HR-JRN-09): a test-only seeder for the legacy cell shape, Cell.dataset = NULL
// with the row and column parents preserved. The public create path always sets
// Cell.dataset, so the shape cannot be made through the product. UpdateCellValueView
// authorizes such a cell through its row's dataset (develop_dataset.py: the
// `Q(dataset_id=dataset_id) | Q(dataset__isnull=True)` lookup with row_id__in the
// request's scoped rows), which is the path this subcase exercises.
//
// This is the one direct write the task allows: a single UPDATE of one cell's own
// dataset FK, reached only through a dataset that belongs to the test org AND carries
// the harness's disposable-name prefix. Row, column and dataset rows are never written.

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type PgLike = (text: string, values?: unknown[]) => Promise<Array<Record<string, any>>>;

export class LegacySeedError extends Error {
  constructor(message: string) { super(`legacy seed: ${message}`); this.name = 'LegacySeedError'; }
}

export interface LegacySeedInput {
  cellId: string; datasetId: string; organizationId: string;
  /** The dataset's name; must start with the harness prefix `e2e-`. */
  datasetName: string;
}
export interface LegacyShape { cellDataset: string | null; rowDataset: string | null; columnDataset: string | null }

export const LEGACY_NULL_SEED_SQL = `UPDATE model_hub_cell c SET dataset_id = NULL
  FROM model_hub_row r, model_hub_dataset d
  WHERE c.id = $1 AND NOT c.deleted AND r.id = c.row_id AND r.dataset_id = d.id
    AND d.id = $2 AND d.organization_id = $3 AND d.name LIKE 'e2e-%'
  RETURNING c.id::text AS id`;

const SHAPE_SQL = `SELECT c.dataset_id::text AS cell_dataset, r.dataset_id::text AS row_dataset,
    col.dataset_id::text AS column_dataset
  FROM model_hub_cell c JOIN model_hub_row r ON r.id = c.row_id JOIN model_hub_column col ON col.id = c.column_id
  WHERE c.id = $1`;

export async function seedLegacyNullCell(pg: PgLike, input: LegacySeedInput): Promise<LegacyShape> {
  if (!input.datasetName.startsWith('e2e-')) throw new LegacySeedError('only disposable e2e- datasets may be seeded');
  const updated = await pg(LEGACY_NULL_SEED_SQL, [input.cellId, input.datasetId, input.organizationId]);
  if (updated.length !== 1) throw new LegacySeedError(`expected to update exactly one cell, updated ${updated.length}`);
  const [row] = await pg(SHAPE_SQL, [input.cellId]);
  const shape: LegacyShape = { cellDataset: row?.cell_dataset ?? null, rowDataset: row?.row_dataset ?? null,
    columnDataset: row?.column_dataset ?? null };
  if (!row || shape.cellDataset !== null) throw new LegacySeedError('the cell still has a dataset');
  if (shape.rowDataset !== input.datasetId || shape.columnDataset !== input.datasetId) {
    throw new LegacySeedError('row or column parent is not the seeded dataset');
  }
  return shape;
}
