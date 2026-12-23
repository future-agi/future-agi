import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import type { TestActor } from './provisioning';

// Shared by the dataset screen flows: a dataset with named, typed columns and
// known rows, and one reader for what the server stores.

// Bodies pinned from model_hub/serializers: ManualDatasetSchemaRequestSerializer
// ({dataset_name, number_of_rows, columns: [{name, type}]}) and
// DatasetAddRowsRequestSerializer (rows keep the id given; cells name their column).
const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const DELETE_DATASET = '/model-hub/develops/delete_dataset/';
const addRowsPath = (datasetId: string) => `/model-hub/develops/${datasetId}/add_rows/`;
const tablePath = (datasetId: string) => `/model-hub/develops/${datasetId}/get-dataset-table/`;

export type ColumnType = 'text' | 'integer';
export type CellInput = string | number;

export interface DatasetColumn {
  id: string;
  name: string;
  data_type: string;
  origin_type: string | null;
  status: string | null;
}

export interface StoredDataset {
  columns: DatasetColumn[];
  /** In dataset order; `cells` is keyed by column name. */
  rows: { id: string; cells: Record<string, string | null> }[];
}

export interface SeededDataset {
  datasetId: string;
  rowIds: string[];
}

export async function seedDataset(
  actor: TestActor,
  spec: { name: string; columns: { name: string; type: ColumnType }[]; rows: Record<string, CellInput>[] },
): Promise<SeededDataset> {
  const created = await actor.api.post<{ result: { dataset_id: string } }>(CREATE_DATASET, {
    dataset_name: spec.name, number_of_rows: 0, columns: spec.columns,
  });
  const datasetId = created.result.dataset_id;
  const rowIds = spec.rows.map(() => randomUUID());
  await actor.api.post(addRowsPath(datasetId), {
    rows: spec.rows.map((cells, index) => ({
      id: rowIds[index],
      cells: Object.entries(cells).map(([column_name, value]) => ({ column_name, value })),
    })),
  });
  return { datasetId, rowIds };
}

/** The stored dataset, from the table endpoint the grid reads. */
export async function readDataset(actor: TestActor, datasetId: string): Promise<StoredDataset> {
  const body = await actor.api.get<{ result: {
    column_config: DatasetColumn[];
    table: ({ row_id: string } & Record<string, unknown>)[];
  } }>(tablePath(datasetId), { current_page_index: 0, filters: '[]', sort: '[]', page_size: 100 });
  const columns = body.result.column_config;
  return {
    columns,
    rows: body.result.table.map((row) => ({
      id: row.row_id,
      cells: Object.fromEntries(columns.map((column) => {
        const cell = row[column.id] as { cell_value?: string | null } | undefined;
        return [column.name, cell?.cell_value ?? null];
      })),
    })),
  };
}

export function columnId(dataset: StoredDataset, name: string): string {
  const matches = dataset.columns.filter((column) => column.name === name);
  if (matches.length !== 1) throw new Error(`expected one column "${name}", found ${matches.length}`);
  return matches[0].id;
}

/** Cleanup: the status is ignored, so a dataset the flow already deleted is fine. */
export async function deleteDataset(actor: TestActor, datasetId: string): Promise<void> {
  await actor.api.request('delete', DELETE_DATASET, { data: { dataset_ids: [datasetId] } });
}

export const datasetUrl = (datasetId: string) => `/dashboard/develop/${datasetId}?tab=data`;

/** One column's cells as the grid shows them, sorted: AG Grid's DOM order is not the row order. */
export const gridColumnText = async (page: Page, id: string): Promise<string[]> =>
  (await page.locator(`.ag-row[row-id] [col-id="${id}"]`).allTextContents())
    .map((text) => text.trim()).sort();
