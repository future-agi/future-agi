// Which rows the Data grid shows, described once. The grid reads its pages by
// this description, and the count, the confirm and every "all rows" action
// use the same one, so an action can't cover rows the grid does not show.
// Anything new that narrows the grid belongs here.
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { useDevelopFilterStore } from "src/sections/develop-detail/states";
import { transformFilter, validateFilter } from "../DevelopFilters/common";
import {
  currentTableView,
  versionedQueryOptions,
} from "../Versions/versionedSource";
import { snapshotFilters } from "../Versions/snapshotFilters";
import {
  getDataGridFilters,
  getDataGridSearch,
  getDataGridView,
} from "./useDataGridView";

const columnFilters = () =>
  useDevelopFilterStore
    .getState()
    .filters.filter(validateFilter)
    .map(transformFilter);

/** The table read's search parameter for a search text, as an object. */
export const searchFor = (search) =>
  search ? { key: search, type: ["text", "image", "audio"] } : null;

/** The table read's sort for AG Grid's sorted columns, the first one first. */
export const sortFor = (columns) =>
  (columns ?? [])
    .filter((column) => column.sort)
    .map(({ colId, sort }) => ({
      column_id: colId,
      type: sort === "asc" ? "ascending" : "descending",
    }));

/** The grid's sort now, as its data source gets it. */
export const gridSort = (api) =>
  sortFor(
    [...(api?.getColumnState?.() ?? [])].sort(
      (a, b) => (a.sortIndex ?? 0) - (b.sortIndex ?? 0),
    ),
  );

/**
 * The rows the grid shows now. `versioned` is false for scenario grids, which
 * read neither versions nor the toolbar's system filters.
 * - `view`     a version table (as of vN, or the rows added since vN) or null
 * - `filters`  column filters, system filters, splits and linked rows; with a
 *              `view`, only those its saved rows can answer
 * - `search`   the search text or ""
 * - `sort`     the table leaves out rows that have no value to sort by
 * - `waiting`  a linked view names splits that are not filters yet
 * - `filtered` a view, a filter or a search is on
 * - `plain`    nothing narrows it: every row of the dataset's latest rows
 * - `key`      equal for two descriptions of the same rows
 */
export function describeShownRows(
  datasetId,
  { versioned = true, sort = [] } = {},
) {
  const view = versioned ? currentTableView(datasetId) : null;
  const active = versioned ? getDataGridFilters(datasetId) : columnFilters();
  const filters = view ? snapshotFilters(active) : active;
  const search = getDataGridSearch() || "";
  const waiting =
    versioned && Boolean(getDataGridView(datasetId).pendingSplitNames);
  const filtered = Boolean(view || filters.length || search || waiting);
  return {
    datasetId,
    versioned,
    view,
    filters,
    search,
    sort,
    waiting,
    filtered,
    plain: !filtered && !sort.length,
    key: JSON.stringify([datasetId, view, filters, search, sort, waiting]),
  };
}

/** One page of the described rows, as the grid reads it. */
export const shownRowsQuery = (queryClient, shown, page, extra = {}) =>
  shown.versioned
    ? versionedQueryOptions(
        queryClient,
        shown.datasetId,
        page,
        shown.filters,
        shown.sort,
        shown.search,
        { ...extra, view: shown.view },
      )
    : getDatasetQueryOptions(
        shown.datasetId,
        page,
        shown.filters,
        shown.sort,
        shown.search,
        extra,
      );
