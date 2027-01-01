// L1 (the capability contract): the dataset page's writes on the real backend.
// Dev has no dataset versions, so a hand edit, a row delete or a row copy
// is written at once through the endpoints today's product uses, with the
// bodies dev's serializers read:
//   POST   develops/{id}/update_cell_value/  {row_id, column_id, new_value}
//   DELETE develops/{id}/delete_row/         {row_ids, selected_all_rows, selection, confirmed_count}
//   POST   datasets/{id}/duplicate-rows/     {row_ids, num_copies, selected_all_rows}
//   POST   develops/clone-dataset/{id}/      {} (dev names it "Copy of <name>")
// None of them sends a DSX-only field (`pending`, `dry_run`, `scope`).
import axios, { endpoints } from "src/utils/axios";
import { MAX_VERSION_SNAPSHOT_ROWS } from "src/sections/develop/snapshotSizeWarning";
import { enqueueCellWrite } from "../cellWriteQueue";
import { useChangeSetStore } from "./changeSetStore";

/** The cell value as dev stores it from text: objects as JSON, null as "". */
export function cellValueText(value) {
  if (value == null) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/**
 * Call before a cell is written at once. The function it returns, called when
 * the value is stored, drops the change that was pending on the cell (a row
 * layout's button leaves one): it would hide the new value, and Save version
 * would write over it.
 */
export function replacesPendingCell(datasetId, rowId, columnId) {
  const pending = () =>
    useChangeSetStore
      .getState()
      .getOps(datasetId)
      .find(
        (o) =>
          o.op === "update_cell" &&
          o.row_id === rowId &&
          o.column_id === columnId,
      );
  const replaced = pending();
  return () => {
    // A change made while the write was on its way is newer: it stays.
    if (replaced && pending() === replaced)
      useChangeSetStore.getState().revert(datasetId, replaced.id);
  };
}

/** Write one cell via the shared paced/retry queue. Resolves on save; rejects on refusal. */
export function writeCellClassic({ datasetId, rowId, columnId, value }) {
  const stored = replacesPendingCell(datasetId, rowId, columnId);
  const newValue = cellValueText(value);
  return enqueueCellWrite({
    datasetId,
    rowId,
    columnId,
    displayValue: newValue,
    write: () =>
      axios.post(endpoints.develop.updateCellValue(datasetId), {
        row_id: rowId,
        column_id: columnId,
        new_value: newValue,
      }),
    onSaved: stored,
    retainOnExhaust: false,
  });
}

/**
 * Delete rows now (soft delete on dev; there is no restore). `allExcept`
 * deletes every row of the dataset but `rowIds`. The server applies no filter
 * to that form, so send it only when nothing narrows the grid. `selection`
 * (`{filters, search, exclude_row_ids}`) deletes the rows a filtered table
 * shows. It goes with no row and `selected_all_rows: false`, so a server that
 * does not know it refuses instead of deleting every row. `confirmedCount` is
 * the number the person confirmed; the server refuses another one.
 */
export function deleteRowsClassic({
  datasetId,
  rowIds = [],
  allExcept = false,
  selection,
  confirmedCount,
}) {
  return axios.delete(endpoints.develop.deleteDatasetRow(datasetId), {
    data: {
      row_ids: rowIds,
      selected_all_rows: allExcept,
      ...(selection && { selection }),
      ...(confirmedCount != null && { confirmed_count: confirmedCount }),
    },
  });
}

/** Rows one staged delete can name (dataset_version_save.py string_ids). */
export const MAX_STAGED_DELETE_ROWS = 10_000;

/**
 * True when a version could never save this delete: it names too many rows,
 * or the dataset (`datasetRows`, unfiltered) is above the snapshot limit.
 * Such a delete is written at once instead of being staged.
 */
export const deleteTooBigToStage = ({ count, datasetRows }) =>
  count > MAX_STAGED_DELETE_ROWS ||
  (Number(datasetRows) || 0) > MAX_VERSION_SNAPSHOT_ROWS;

export const DELETE_NEEDS_NO_PENDING =
  "Save or discard your unsaved changes first. This delete happens at once and can't be undone.";

/**
 * The dataset's row count from the page's unfiltered first read, if loaded
 * (its key is getDatasetQueryKey's; importing that module here is a cycle).
 */
export const datasetRowsNow = (queryClient, datasetId) =>
  queryClient.getQueryData(["dataset-detail", datasetId, 0, [], [], ""])?.data
    ?.result?.metadata?.total_rows;

/** Copy rows now; dev writes them at once and answers `new_row_ids`. */
export function duplicateRowsClassic({ datasetId, rowIds, copies = 1 }) {
  return axios.post(endpoints.develop.duplicateDatasetRows(datasetId), {
    row_ids: rowIds,
    num_copies: Number(copies) || 1,
    selected_all_rows: false,
  });
}

/** Copy a whole dataset now; dev names the copy "Copy of <name>". */
export function cloneDatasetClassic(datasetId) {
  return axios.post(endpoints.develop.cloneDataset(datasetId), {});
}

/**
 * The sentence of a refused write: the backend's own (a string `result`,
 * as GeneralMethods.bad_request answers), else `fallback`.
 */
export function refusalSentence(error, fallback) {
  const r = error?.result ?? error?.response?.data?.result;
  if (typeof r === "string" && r.trim()) return r.trim();
  const m = error?.response?.data?.message ?? error?.message;
  return typeof m === "string" && m.trim() && !/^Request failed/i.test(m)
    ? m.trim()
    : fallback;
}

/** The server refused because the rows are no longer the ones on the page. */
export const isConflict = (error) =>
  (error?.statusCode ?? error?.response?.status) === 409;

/** `1 row` / `3 rows`. */
export const rowsWord = (n) => `${n} row${n === 1 ? "" : "s"}`;
