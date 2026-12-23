interface CallRow {
  trace_id?: string;
  status?: string;
}

const TERMINAL_CALL_STATUSES = new Set([
  "completed",
  "dropped",
  "ended",
  "error",
  "failed",
  "not-connected",
  "ok",
]);

const isSelectableForAnnotation = (row: CallRow) =>
  TERMINAL_CALL_STATUSES.has(String(row?.status || "").toLowerCase());

export const selectedTraceIds = (selectedRows: CallRow[]) =>
  selectedRows.map((row) => row.trace_id).filter(Boolean);

interface SelectionContext {
  selectedRows: CallRow[];
  pageRowCount: number;
  page: number;
  pageLimit: number;
  provenNext: boolean;
  count?: unknown;
  countIsLowerBound?: unknown;
}

// What a host needs to offer "select all matching" beside the picked rows.
export const callLogsSelectionMeta = ({
  selectedRows,
  pageRowCount,
  page,
  pageLimit,
  provenNext,
  count,
  countIsLowerBound,
}: SelectionContext) => {
  const traceIds = selectedTraceIds(selectedRows);
  return {
    traceIds,
    selectedCount: traceIds.length,
    unavailableSelectedCount: selectedRows.filter(
      (row) => row?.trace_id && !isSelectableForAnnotation(row),
    ).length,
    isAllOnPageSelected:
      pageRowCount > 0 && selectedRows.length === pageRowCount,
    currentPageSize: pageRowCount,
    // LLMTracingView's "select all matching filter" banner still reads
    // totalPages as an upper-bound estimate (totalPages * pageLimit) when the
    // backend hasn't reported an exact count. Publish only what the cursor
    // contract has proven: page+1 when a further page is proven to have rows,
    // otherwise page, never an unproven guess.
    totalPages: page + (provenNext ? 1 : 0),
    pageLimit,
    // Keep the backend's explicit lower-bound marker with the count; callers
    // must not present it as exact.
    totalMatching: typeof count === "number" ? count : null,
    totalMatchingIsLowerBound: countIsLowerBound === true,
  };
};
