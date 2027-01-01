import axios, { endpoints } from "src/utils/axios";
import { datasetVersionsQueryOptions } from "src/api/develop/dataset-versions";
import { deleteRowsClassic } from "../Versions/classicWrites";
import { isPendingRowId } from "../Versions/pendingRows";
import { viewTableRequest } from "../Versions/versionedSource";
import { describeShownRows, gridSort, searchFor } from "./shownRows";

// Rows behind the grid's selection. Explicit selections read the loaded row
// nodes; "select all" re-reads the rows the grid shows (shownRows.js) so
// actions get real ids and their saved splits, page by page (HO D6: every
// matching row, past 500; the table answers at most BULK_ROW_CAP rows a page).
// A select-all that can't be tied to the rows on the page is refused.

export const BULK_ROW_CAP = 500;

// 39 bytes an id keeps a request that names this many under the server's
// 10 MiB body limit.
export const MAX_NAMED_ROWS = 250_000;

/**
 * Nothing was sent; the message says why, for the person who clicked.
 * `changed`: the grid shows other rows now, so the selection is void.
 */
export class SelectionUnresolved extends Error {
  constructor(message, { changed = false } = {}) {
    super(message);
    this.changed = changed;
  }
}

const STILL_LOADING = "The rows are still loading. Try again in a moment.";
const rowsChanged = () =>
  new SelectionUnresolved(
    "The rows changed since you selected them. Check them and select again.",
    { changed: true },
  );

/** The sentence for a failed action on the selection. */
export const selectionProblem = (error, fallback) =>
  error instanceof SelectionUnresolved ? error.message : fallback;

const pick = (row) => ({
  row_id: row?.row_id,
  split_ids: row?.row_meta?.split_ids ?? [],
  pending: row?.__pending ?? null,
});

const savedIds = (ids) => (ids ?? []).filter((id) => !isPendingRowId(id));

/** The server's rule too (dataset_row_delete.py): 1%, at most 100 rows. */
const clearlyDifferent = (expected, got) =>
  Math.abs(got - expected) > Math.min(Math.floor(expected / 100), 100);

/**
 * The selection as the person sees it now, with the number of rows the bar
 * and the confirm name. A select-all counts by the grid's last read, so it is
 * refused unless that read was of the rows described now.
 */
export function takeSelection({
  datasetId,
  api,
  selectAll,
  toggledNodes,
  versioned = true,
}) {
  const shown = describeShownRows(datasetId, {
    versioned,
    sort: gridSort(api),
  });
  const taken = {
    datasetId,
    api,
    selectAll: Boolean(selectAll),
    toggledNodes: [...(toggledNodes ?? [])],
    versioned,
    shown,
  };
  if (!selectAll) return { ...taken, count: taken.toggledNodes.length };
  const context = api?.getGridOption?.("context");
  if (shown.waiting || context?.shownKey !== shown.key)
    throw new SelectionUnresolved(STILL_LOADING);
  const total = context.totalRowCount;
  return {
    ...taken,
    // Rows that are not saved yet trail the table and are not in its total.
    tableRows: context.filteredRowCount ?? total,
    count: selectedCount({ selectAll, toggledNodes, total }),
  };
}

const assertStillShown = ({ datasetId, api, versioned, selectAll, shown }) => {
  if (!selectAll) return;
  const now = describeShownRows(datasetId, { versioned, sort: gridSort(api) });
  if (now.key !== shown.key) throw rowsChanged();
};

async function readShownRows(shown) {
  const params = {
    page_size: BULK_ROW_CAP,
    filters: JSON.stringify(shown.filters),
    sort: JSON.stringify(shown.sort),
    ...(shown.search && { search: JSON.stringify(searchFor(shown.search)) }),
  };
  let request = {
    url: endpoints.develop.getDatasetDetail(shown.datasetId),
    params,
  };
  if (shown.view) {
    const res = await datasetVersionsQueryOptions(shown.datasetId).queryFn();
    request = viewTableRequest(
      shown.datasetId,
      shown.view,
      res?.data?.result?.versions ?? [],
      params,
    );
  }
  const table = [];
  const seen = new Set();
  for (let page = 0; page !== null; ) {
    const { data } = await axios.get(request.url, {
      params: { ...request.params, current_page_index: page },
    });
    const rows = data?.result?.table ?? [];
    rows.forEach((r) => {
      if (seen.has(r.row_id)) return;
      seen.add(r.row_id);
      table.push(r);
    });
    page = nextPageOf(data?.result?.metadata, page, rows.length);
  }
  return table;
}

/** The rows of a selection taken with takeSelection. */
async function rowsOf(selection) {
  const { api, selectAll, toggledNodes, shown, tableRows } = selection;
  if (!selectAll)
    return toggledNodes
      .map((id) => api?.getRowNode?.(id)?.data ?? { row_id: id })
      .map(pick)
      .filter((r) => r.row_id);
  if (tableRows > MAX_NAMED_ROWS)
    throw new SelectionUnresolved(
      `This works on up to ${MAX_NAMED_ROWS.toLocaleString("en-US")} rows at once. Filter the rows first.`,
    );
  const table = await readShownRows(shown);
  assertStillShown(selection);
  // Another number than the grid counted is not what the person selected.
  if (clearlyDifferent(tableRows, table.length)) throw rowsChanged();
  const excluded = new Set(toggledNodes);
  return table.filter((r) => !excluded.has(r.row_id)).map(pick);
}

/** @returns {Promise<Array<{row_id, split_ids, pending}>>} */
export const resolveSelectedRows = async (args) => rowsOf(takeSelection(args));

/**
 * Delete the rows of a confirmed selection (takeSelection). The short "every
 * row" form is only for a grid nothing narrows: the server applies no filter
 * to it. A narrowed grid sends its filters, search and sort, which the server
 * resolves as the table read does; a version's rows are named. Each sends the confirmed
 * number, and the server refuses to delete another one.
 * @returns {Promise<number|undefined>} how many rows were deleted
 */
export async function deleteSelectedRows(selection) {
  const { datasetId, selectAll, toggledNodes, shown, count } = selection;
  assertStillShown(selection);
  const unticked = savedIds(toggledNodes);
  let body;
  if (selectAll && shown.plain) {
    body = { rowIds: unticked, allExcept: true, confirmedCount: count };
  } else if (selectAll && !shown.view) {
    body = {
      selection: {
        filters: shown.filters,
        ...(shown.search && { search: searchFor(shown.search) }),
        ...(shown.sort.length && { sort: shown.sort }),
        exclude_row_ids: unticked,
      },
      confirmedCount: count,
    };
  } else {
    const rows = await rowsOf(selection);
    const rowIds = savedIds(
      rows.filter((r) => !r.pending).map((r) => r.row_id),
    );
    body = { rowIds, confirmedCount: selectAll ? count : rowIds.length };
  }
  if (!(body.confirmedCount > 0))
    throw new SelectionUnresolved("No saved rows are selected.");
  const { data } = await deleteRowsClassic({ datasetId, ...body });
  return data?.deleted_rows;
}

/**
 * The next page to read, or null: the table's `has_more` /
 * `next_page_index`, else a full page means there may be more.
 */
export function nextPageOf(meta, page, got) {
  if (!got) return null;
  if (meta && typeof meta.has_more === "boolean")
    return meta.has_more ? meta.next_page_index ?? page + 1 : null;
  if (Number.isFinite(meta?.total_pages))
    return page + 1 < meta.total_pages ? page + 1 : null;
  return got >= BULK_ROW_CAP ? page + 1 : null;
}

/** Number of selected rows from AG Grid's server-side selection state. */
export function selectedCount({ selectAll, toggledNodes, total }) {
  return selectAll
    ? Math.max(0, (total ?? 0) - (toggledNodes?.length ?? 0))
    : toggledNodes?.length ?? 0;
}
