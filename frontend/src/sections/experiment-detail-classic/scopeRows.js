// Reading the rows a run will use. The dataset table clamps every page, so a
// single request never stands for a whole scope: read page after page.
import axios from "src/utils/axios";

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
  let scanned = 0;
  let total = null;
  for (let page = 0; ; page += 1) {
    // eslint-disable-next-line no-await-in-loop
    const res = await get(url, {
      ...(signal && { signal }),
      params: {
        ...params,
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

