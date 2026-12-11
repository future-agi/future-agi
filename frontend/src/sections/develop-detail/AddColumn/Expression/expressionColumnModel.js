// Expression column type in Add column: dialog open state and request/response
// shapes for computed dataset columns.
import { isContractedApiPath } from "src/api/contracts/api-surface";
import { create } from "src/utils/zustand";

const CELL_ERROR_PREFIX = "Error · ";

// The type's value in Add column's Dynamic list.
export const EXPRESSION_COLUMN_TYPE = "expressionColumn";

export const EXPRESSION_COLUMN_ROUTE =
  "/model-hub/develops/{dataset_id}/add_expression_column/";

// Offered only when the deployment's OpenAPI contract serves the endpoint.
export const expressionColumnOffered = (served = true) =>
  Boolean(served) && isContractedApiPath(EXPRESSION_COLUMN_ROUTE);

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
 * Accepts either `expressionBody({ name, expr, reads })` or the release
 * `(payload, columns)` signature.
 */
export const expressionBody = ({ name, expr, reads }, columns = []) => {
  const resolvedReads = Array.isArray(reads)
    ? reads
    : Array.isArray(columns)
      ? columns
          .map((c) => (typeof c === "string" ? c : c?.field || c?.id))
          .filter(Boolean)
      : [];
  return {
    new_column_name: name,
    expr,
    reads: resolvedReads,
  };
};

/**
 * Create or edit body, adding column_id and scope for edits
 * (`all` | `changed` | `failed`).
 * Matches the release 4-arg signature `expressionEditBody({ name, expr }, columns, editId, scope)`.
 */
export const expressionEditBody = (payload, columns, editId, scope) => ({
  ...expressionBody(payload, columns),
  ...(editId ? { column_id: editId, ...(scope ? { scope } : {}) } : {}),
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
