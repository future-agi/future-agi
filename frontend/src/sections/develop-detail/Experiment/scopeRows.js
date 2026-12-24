// Reading the rows a run will use. The dataset table clamps every page, so a
// single request never stands for a whole scope: read page after page.
import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { pickedRowsFilters } from "src/sections/develop-detail/DataTab/DataGrid/dataGridView";
import { pinnedVersionOf, scopeRequestOf } from "./useVersionScope";

/** The largest page the dataset table returns. */
export const TABLE_PAGE_ROWS = 500;
/** How many rows Review reads to preview a sample or split scope. */
export const PREVIEW_ROW_LIMIT = 5000;

/**
 * Read a table page by page, up to `limit` rows. If `rowIds` are given,
 * retain only those rows and stop once they have all been found.
 * `complete` is false only when the limit stopped the read early.
 * @returns {Promise<{rows: object[], complete: boolean, total: number|null}>}
 */
export async function readAllTableRows(
  url,
  params = {},
  { limit = Infinity, get = axios.get, rowIds, signal } = {},
) {
  const rows = [];
  const remaining = rowIds?.length ? new Set(rowIds) : null;
  const query = remaining
    ? {
        ...params,
        filters: JSON.stringify([
          ...JSON.parse(params.filters ?? "[]"),
          ...pickedRowsFilters([...remaining]),
        ]),
      }
    : params;
  let scanned = 0;
  let total = null;
  for (let page = 0; ; page += 1) {
    // eslint-disable-next-line no-await-in-loop -- pages must be fetched sequentially until cursor exhaustion
    const res = await get(url, {
      ...(signal && { signal }),
      params: {
        ...query,
        page_size: TABLE_PAGE_ROWS,
        current_page_index: page,
      },
    });
    const result = res?.data?.result ?? {};
    const table = result.table ?? [];
    const reported = Number(result.metadata?.total_rows);
    if (result.metadata?.total_rows != null && Number.isFinite(reported))
      total = reported;
    scanned += table.length;
    if (remaining) {
      for (const row of table) {
        if (remaining.delete(row?.row_id)) rows.push(row);
      }
    } else {
      rows.push(...table);
    }
    if (
      remaining?.size === 0 ||
      !table.length ||
      (total != null && scanned >= total)
    )
      return { rows, complete: true, total };
    if (scanned >= limit) return { rows, complete: false, total };
  }
}

/**
 * The rows in scope of the pinned version (splits, or every row for a
 * sample), for Review's warnings. A scope larger than the preview limit
 * comes back incomplete, and Review then uses the dataset's own column
 * statistics instead.
 */
export function useScopePreviewRows({
  datasetId,
  versions,
  versionId,
  splitIds = [],
  all = false,
}) {
  const pinned = pinnedVersionOf(versions, versionId);
  return useQuery({
    queryKey: [
      "experiment-create",
      "review-scope-rows",
      datasetId,
      pinned.versionId ?? "latest",
      [...splitIds].sort().join(","),
      all ? "all" : "splits",
    ],
    queryFn: () => {
      const { url, params } = scopeRequestOf({ datasetId, pinned, splitIds });
      return readAllTableRows(url, params, { limit: PREVIEW_ROW_LIMIT });
    },
    enabled: Boolean(datasetId) && (splitIds.length > 0 || all),
    staleTime: 30_000,
  });
}

/** Fall back to the scoped table if the sample didn't contain the chosen IDs. */
export function useSelectedScopeRows({
  datasetId,
  pinned,
  splitIds = [],
  rowIds = [],
  enabled,
}) {
  const { url, params } = scopeRequestOf({ datasetId, pinned, splitIds });
  return useQuery({
    queryKey: [
      "experiment-create",
      "selected-scope-rows",
      datasetId,
      pinned?.versionId ?? "latest",
      [...splitIds].sort(),
      [...rowIds].sort(),
    ],
    queryFn: ({ signal }) =>
      readAllTableRows(
        url,
        pinned?.versionId ? { ...params, compare: "none" } : params,
        {
          rowIds,
          signal,
        },
      ),
    enabled: Boolean(datasetId && rowIds.length && enabled),
    retry: false,
    meta: { errorHandled: true },
  });
}
