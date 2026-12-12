// Walk fixture for row 37c (OME-146): a dataset column whose source is custom Python code,
// so a walk can open that column's header menu and see its code door.
//
// Custom code is turned off in the product (frontend AddColumn/common.js
// EXECUTE_CODE_COLUMN_OFFERED = false; the server refuses every code preview, create, edit
// and re-run), so such a column cannot be made through the product. On a code column
// (originType "python_code", DataTab/common.js DynamicColumnOriginTypes) the column menu
// shows "Configure Dynamic Column" disabled, with CODE_COLUMNS_DISABLED_REASON as its
// tooltip, and opens nothing (DataTab/common.js columnActionMenuItems,
// AddColumn/ExecuteCode/codeDisabled.js isCodeColumn). That door is the only place the
// Execute code surface shows on a dataset.
//
// This is a test-only seed: one UPDATE of one plain data column's `source` (OTHERS ->
// python_code; model_hub/models/choices.py SourceChoices), reached only through a dataset
// that belongs to the test org AND carries the harness's disposable-name prefix. The
// dataset page reads a column's origin type from that field (origin_type = column.source).
// Cells, rows and the dataset are never written; no setting is read or changed.

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type PgLike = (
  text: string,
  values?: unknown[],
) => Promise<Array<Record<string, any>>>;

export const CODE_SOURCE = "python_code";

export class CodeColumnSeedError extends Error {
  constructor(message: string) {
    super(`code column seed: ${message}`);
    this.name = "CodeColumnSeedError";
  }
}

export interface CodeColumnSeedInput {
  columnId: string;
  datasetId: string;
  organizationId: string;
  /** The dataset's name; must start with the harness prefix `e2e-`. */
  datasetName: string;
}

// Tables and fields as model_hub/models/develop_dataset.py (Column, Dataset: no db_table, so
// model_hub_column / model_hub_dataset), `deleted` from tfc/utils/base_model.py BaseModel.
export const CODE_COLUMN_SEED_SQL = `UPDATE model_hub_column col SET source = 'python_code'
  FROM model_hub_dataset d
  WHERE col.id = $1 AND NOT col.deleted AND col.source = 'OTHERS' AND col.dataset_id = d.id
    AND d.id = $2 AND d.organization_id = $3 AND d.name LIKE 'e2e-%'
  RETURNING col.id::text AS id`;

const SOURCE_SQL = `SELECT col.source AS source, col.dataset_id::text AS dataset
  FROM model_hub_column col WHERE col.id = $1`;

/** Turns one plain column of a disposable e2e dataset into a code column. */
export async function seedCodeColumn(
  pg: PgLike,
  input: CodeColumnSeedInput,
): Promise<{ source: string }> {
  if (!input.datasetName.startsWith("e2e-"))
    throw new CodeColumnSeedError(
      "only disposable e2e- datasets may be seeded",
    );
  const updated = await pg(CODE_COLUMN_SEED_SQL, [
    input.columnId,
    input.datasetId,
    input.organizationId,
  ]);
  if (updated.length !== 1)
    throw new CodeColumnSeedError(
      `expected to update exactly one column, updated ${updated.length}`,
    );
  const [row] = await pg(SOURCE_SQL, [input.columnId]);
  if (!row || row.source !== CODE_SOURCE)
    throw new CodeColumnSeedError("the column is not a code column");
  if (row.dataset !== input.datasetId)
    throw new CodeColumnSeedError("the column left its dataset");
  return { source: row.source };
}
