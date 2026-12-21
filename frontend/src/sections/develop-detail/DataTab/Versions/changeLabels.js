// Names and media values for the Save version list and the default
// description: the row number and column name the grid shows right now, and
// media as a thumbnail or file chip, never a data: URL. No React, no I/O.

const KEY_LIKE =
  /^(column_\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;

/** The AG Grid api behind the context's ref (or an api itself), else null. */
export const gridApiOf = (ref) => {
  const cur = ref && "current" in ref ? ref.current : ref;
  const api = cur?.api ?? cur;
  return api && typeof api.getRowNode === "function" ? api : null;
};

/** The distinct columns with an edited cell, in the order first edited. */
export const editedColumnIds = (ops) => [
  ...new Set(
    (ops ?? []).filter((o) => o.op === "update_cell").map((o) => o.column_id),
  ),
];

const orderLabel = (order) =>
  Number.isFinite(order) ? `Row ${order + 1}` : null;

/**
 * `Row 2` as the grid's Row column shows it: the grid's own row first, then
 * the saved version's row, then `New row N` for a pending new row.
 */
export function rowLabelFor(rowId, { gridApi, rowsById, newRowNumber } = {}) {
  const fromGrid = orderLabel(gridApi?.getRowNode?.(rowId)?.data?.order);
  if (fromGrid) return fromGrid;
  const fromSaved = orderLabel(rowsById?.get?.(rowId)?.order);
  if (fromSaved) return fromSaved;
  const n = newRowNumber?.(rowId);
  return n ? `New row ${n}` : "A row";
}

/**
 * The column's CURRENT display name: the grid header (after renames, in the
 * same unsaved session), a column added with these changes, then the saved
 * version's name. Internal keys are never shown.
 */
export function columnLabel(
  columnId,
  { gridApi, columnsById, createdCols } = {},
) {
  const header = gridApi?.getColumn?.(columnId)?.getColDef?.()?.headerName;
  const name =
    (typeof header === "string" && header.trim()) ||
    createdCols?.find((c) => c.id === columnId)?.name ||
    columnsById?.get?.(columnId)?.name;
  if (name && !KEY_LIKE.test(String(name))) return String(name);
  return "A column";
}

const IMAGE_URL = /\.(png|jpe?g|gif|webp|svg|bmp|avif)$/i;
const FILE_URL = /\.(pdf|docx?|xlsx?|csv|txt|mp3|wav|m4a|ogg|mp4|mov|webm)$/i;

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return null;
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${Math.round(kb * 10) / 10} KB`;
  return `${Math.round((kb / 1024) * 10) / 10} MB`;
}

const dataUrlBytes = (value) => {
  const body = value.slice(value.indexOf(",") + 1);
  const pad = body.endsWith("==") ? 2 : body.endsWith("=") ? 1 : 0;
  return Math.max(0, Math.floor((body.length * 3) / 4) - pad);
};

const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

const FALLBACK_NAME = { image: "Image", file: "File" };

/**
 * `{kind: "image" | "file", name, size?, src?}` for a media cell value (a
 * data: URL, a media URL or a JSON list of them: the first one), else null.
 */
export function mediaValueInfo(value) {
  let v = value;
  if (typeof v === "string" && /^\s*\[/.test(v)) {
    try {
      const list = JSON.parse(v);
      v = Array.isArray(list) ? list[0] : v;
    } catch {
      return null;
    }
  } else if (Array.isArray(v)) v = v[0];
  if (typeof v !== "string") return null;
  const s = v.trim();
  if (s.startsWith("data:")) {
    const [head] = s.split(",");
    const mime = head.slice(5).split(";")[0];
    const kind = mime.startsWith("image/") ? "image" : "file";
    const named = /;name=([^;,]*)/.exec(head);
    return {
      kind,
      name: named ? decode(named[1]) : FALLBACK_NAME[kind],
      size: formatBytes(dataUrlBytes(s)),
      ...(kind === "image" ? { src: s } : {}),
    };
  }
  if (/^https?:\/\//i.test(s)) {
    const file = decode(s.split(/[?#]/)[0].split("/").pop() ?? "");
    if (IMAGE_URL.test(file)) return { kind: "image", name: file, src: s };
    if (FILE_URL.test(file)) return { kind: "file", name: file };
  }
  return null;
}
