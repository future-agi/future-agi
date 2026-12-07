import type {
  HarnessScenarioActorRefApi,
  HarnessScenarioBatchApi,
} from "src/generated/api-contracts/api.schemas";

export const SCENARIO_BATCH_SOURCE = {
  DERIVED: "derived",
  MANUAL: "manual",
  CHAT: "chat",
  EXTEND: "extend",
  REBUILD: "rebuild",
  SESSION: "session",
  CALL: "call",
  TRACE: "trace",
  TRANSCRIPT: "transcript",
  DATASET: "dataset",
  EPOCH: "epoch",
  RELEASE: "release",
  BACKFILL: "backfill",
} as const;

export type ScenarioBatchSource =
  (typeof SCENARIO_BATCH_SOURCE)[keyof typeof SCENARIO_BATCH_SOURCE];

export const UNBATCHED_GROUP_ID = "__unbatched__";

export type ScenarioBatchActor = HarnessScenarioActorRefApi;

export type ScenarioBatch = Omit<
  HarnessScenarioBatchApi,
  "source" | "version_label" | "added_by" | "added_at"
> & {
  readonly source: string;
  readonly version_label: string | null;
  readonly added_by: ScenarioBatchActor | null;
  readonly added_at: string | null;
};

export interface BatchedScenariosGroup<RowType> {
  readonly batch: ScenarioBatch;
  readonly rows: RowType[];
}

export function groupScenariosByBatch<
  RowType extends { readonly batch?: ScenarioBatch | null },
>(rows: readonly RowType[]): BatchedScenariosGroup<RowType>[] {
  if (rows.length === 0) return [];

  const groupsById = new Map<string, BatchedScenariosGroup<RowType>>();
  const unbatchedRows: RowType[] = [];

  rows.forEach((row) => {
    const batch = row.batch;
    if (!batch) {
      unbatchedRows.push(row);
      return;
    }
    const existing = groupsById.get(batch.id);
    if (existing) {
      existing.rows.push(row);
    } else {
      groupsById.set(batch.id, { batch, rows: [row] });
    }
  });

  const sortedBatchedGroups = [...groupsById.values()].sort((first, second) => {
    const firstTime = first.batch.added_at
      ? Date.parse(first.batch.added_at) || 0
      : 0;
    const secondTime = second.batch.added_at
      ? Date.parse(second.batch.added_at) || 0
      : 0;
    return secondTime - firstTime;
  });

  if (unbatchedRows.length > 0) {
    sortedBatchedGroups.push({
      batch: {
        id: UNBATCHED_GROUP_ID,
        label: "Earlier scenarios",
        source: SCENARIO_BATCH_SOURCE.BACKFILL,
        version_label: null,
        added_by: null,
        added_at: null,
      },
      rows: unbatchedRows,
    });
  }

  return sortedBatchedGroups;
}
