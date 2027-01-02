// Upload results: which dataset row each uploaded line names, and the dataset
// version its run is pinned to. The server plans an external run by a version's
// example ids (futureagi/model_hub/services/experiment_run_writes.py), while a
// file names a row by its number in the table, by its row id or by an example id.
import { v5 as uuidv5 } from "uuid";
import axios, { endpoints } from "src/utils/axios";

const TABLE_PAGE = 500;
const ITEM_PAGE = 500;

/**
 * The example id that every version gives a row of the table
 * (DatasetVersionItem.example_id_for_legacy_row): runs are stored under it, so
 * the rule never changes.
 */
export const exampleIdOfRow = (rowId) =>
  uuidv5(`futureagi:dataset-row:${rowId}`, uuidv5.URL);

const resultOf = (res, sentence) => {
  const result = res?.data?.result;
  if (!result || typeof result !== "object") throw new Error(sentence);
  return result;
};

/** Every row of a table, in its order: `{columns, rows}`. */
async function readTable(url) {
  const rows = [];
  let columns = [];
  for (let page = 0; ; page += 1) {
    // eslint-disable-next-line no-await-in-loop -- the total is known only from a page
    const res = await axios.get(url, {
      params: { page_size: TABLE_PAGE, current_page_index: page },
    });
    const result = resultOf(res, "The dataset's rows could not be read.");
    if (page === 0) columns = result.column_config ?? [];
    const table = result.table ?? [];
    rows.push(...table);
    const total = Number(result.metadata?.total_rows);
    if (!table.length || (Number.isFinite(total) && rows.length >= total))
      return { columns, rows };
  }
}

/** The examples of a version: `{byRow: {row id: example id}, ids: Set}`. */
async function readExamples(datasetId, versionId) {
  const byRow = new Map();
  const ids = new Set();
  for (let offset = 0; ; offset += ITEM_PAGE) {
    // eslint-disable-next-line no-await-in-loop -- pages are read until the last one
    const res = await axios.get(
      endpoints.develop.versions.detail(datasetId, versionId),
      { params: { limit: ITEM_PAGE, offset } },
    );
    const result = resultOf(res, "The dataset version could not be read.");
    (result.items ?? []).forEach((item) => {
      ids.add(item.example_id);
      if (item.legacy_row) byRow.set(String(item.legacy_row), item.example_id);
    });
    if (!result.has_more) return { byRow, ids };
  }
}

/** Save the current values of `rows` as a snapshot version (its id). */
async function captureRows(datasetId, columns, rows) {
  const names = columns.map((c) => c.name);
  const res = await axios.post(endpoints.develop.versions.list(datasetId), {
    items: rows.map((row) => ({
      input: Object.fromEntries(
        columns.map((c) => [c.name, row[c.id]?.cell_value ?? null]),
      ),
      legacy_row_id: row.row_id,
    })),
    description: "Uploaded results snapshot",
    // A capture, as the upload script saves one: never the latest version.
    metadata: { capture: "external-runner-v1", column_order: names },
  });
  return resultOf(res, "The rows could not be saved as a version.").id;
}

const named = (line, sentence) => new Error(`Line ${line}: ${sentence}`);

const withoutRepeats = (items) => {
  const seen = new Map();
  items.forEach(({ example_id: id, trial_number: trial, line }) => {
    const key = `${id}:${trial}`;
    if (seen.has(key))
      throw named(
        line,
        `the same row and trial as line ${seen.get(key)}. Send each once.`,
      );
    seen.set(key, line);
  });
  return items;
};

/**
 * The uploaded lines with the example id of the row each names, and the
 * version to pin the run to: the picked one, or for the current rows a snapshot
 * of the rows the file names. Throws a sentence that names the line.
 * @param {{datasetId: string, datasetVersionId?: string|null,
 *   fullVersionId?: string|null, items: object[]}} upload
 *   items: parseUploadedResults' (`row`: {number} or {id}); fullVersionId: the
 *   version that holds the most rows (datasetVersionChoice.fullestVersion)
 * @returns {Promise<{datasetVersionId: string, items: object[]}>}
 */
export async function resolveUploadedRows({
  datasetId,
  datasetVersionId = null,
  fullVersionId = null,
  items = [],
}) {
  const { columns, rows } = await readTable(
    datasetVersionId
      ? endpoints.develop.versions.table(datasetId, datasetVersionId)
      : endpoints.develop.getDatasetDetail(datasetId),
  );
  const rowIds = new Map(rows.map((row) => [String(row.row_id), row]));
  const known = datasetVersionId
    ? await readExamples(datasetId, datasetVersionId)
    : { byRow: new Map(), ids: new Set() };
  // Example ids of the current rows. A row that was imported with its own id has
  // that one instead, and only a version says so: read when an id is still open.
  const rowOfExample = new Map();
  const someIdOpen = () =>
    items.some(
      ({ row }) => row.id && !rowIds.has(row.id) && !rowOfExample.has(row.id),
    );
  if (!datasetVersionId && someIdOpen())
    rowIds.forEach((_, rowId) =>
      rowOfExample.set(exampleIdOfRow(rowId), rowId),
    );
  if (!datasetVersionId && fullVersionId && someIdOpen())
    (await readExamples(datasetId, fullVersionId)).byRow.forEach(
      (exampleId, rowId) => rowOfExample.set(exampleId, rowId),
    );

  const placed = items.map((item) => {
    const { number, id } = item.row;
    if (number != null) {
      const row = rows[number - 1];
      if (!row)
        throw named(
          item.line,
          `there is no row ${number}. The dataset has ${rows.length.toLocaleString("en-US")} ${rows.length === 1 ? "row" : "rows"}.`,
        );
      return { item, rowId: String(row.row_id) };
    }
    if (rowIds.has(id)) return { item, rowId: id };
    if (datasetVersionId && known.ids.has(id)) return { item, exampleId: id };
    const rowId = rowOfExample.get(id);
    if (rowId && rowIds.has(rowId)) return { item, rowId };
    throw named(item.line, `no row of this dataset has the id ${id}.`);
  });

  let version = datasetVersionId;
  let byRow = known.byRow;
  if (!version) {
    const wanted = [...new Set(placed.map((p) => p.rowId))];
    version = await captureRows(
      datasetId,
      columns,
      wanted.map((rowId) => rowIds.get(rowId)),
    );
    ({ byRow } = await readExamples(datasetId, version));
  }
  return {
    datasetVersionId: version,
    items: withoutRepeats(
      placed.map(({ item, rowId, exampleId }) => {
        const example = exampleId ?? byRow.get(rowId);
        if (!example)
          throw named(item.line, "its row is not in this dataset version.");
        return { ...item, example_id: example };
      }),
    ),
  };
}
