// Expression column type in Add column: dialog open state and request/response
// shapes for computed dataset columns.
import { create } from "src/utils/zustand";

const CELL_ERROR_PREFIX = "Error · ";

// The type's value in Add column's Dynamic list.
export const EXPRESSION_COLUMN_TYPE = "expressionColumn";

// Offered only when the dataset-scoped expression endpoint is enabled.
export const expressionColumnOffered = (served = false) => Boolean(served);

export const EXPRESSION_COLUMN_OPTION = Object.freeze({
  label: "Expression",
  icon: "mdi:function-variant",
  value: EXPRESSION_COLUMN_TYPE,
  color: "text.primary",
  helpingText:
    'Compute a column from the row\'s other columns with the filter language, e.g. len(expected_reply) or language = "es".',
  keywords: ["expression", "formula", "computed", "derived", "len"],
});

/** `{open: null | {datasetId?, editId?}}`: Add column opens it; Configure edits. */
export const useExpressionColumnStore = create((set) => ({
  open: null,
  openFor: (value) => set(() => ({ open: value })),
  close: () => set(() => ({ open: null })),
}));

/**
 * Create / test / edit body for an expression column.
 */
export const expressionBody = ({ name, expr, reads = [] }) => ({
  new_column_name: name,
  expr,
  reads,
});

/**
 * Create or edit body, adding column_id and scope for edits
 * (`all` | `changed` | `failed`).
 */
export const expressionEditBody = (payload, editId, scope) => ({
  ...expressionBody(payload),
  ...(editId ? { column_id: editId, scope } : {}),
});

/** dry_run preview -> the form's `[{row, value, status, error}]` cells. */
export function previewCells(result) {
  return (result?.preview_results ?? []).map((p) => ({
    row: p.row_number,
    status: p.status === "error" ? "error" : "pass",
    error: p.error ?? null,
    value:
      p.status === "error"
        ? null
        : typeof p.output === "string" &&
            p.output.startsWith(`Row ${p.row_number} · ${CELL_ERROR_PREFIX}`)
          ? null
          : p.output,
  }));
}

/** operation-config metadata -> the form's initial name and expression. */
export const initialOf = (metadata) => ({
  name: String(metadata?.new_column_name ?? metadata?.name ?? ""),
  expr: String(metadata?.expr ?? ""),
});

/** The server's 400 text (`{result}` envelope) or a fallback. */
export const errorText = (e, fallback) =>
  (typeof e?.result === "string" && e.result) ||
  (typeof e?.response?.data?.result === "string" && e.response.data.result) ||
  (typeof e?.message === "string" && e.message) ||
  fallback;
