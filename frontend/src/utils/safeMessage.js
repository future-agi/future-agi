// The checks that decide whether server text may be shown to a person. Pure,
// so both the safe-message filter (errorUtils.js) and the refusal reader
// (refusal.js) apply the same rules.

// "Large": text past this many characters collapses to a fallback.
export const SAFE_MESSAGE_MAX_LENGTH = 240;

// TrajectDB writes its errors as "Code: 62. DB::Exception: …" and the API's
// TrajectDB client starts its own with "TrajectDB". ClickHouse stays: error
// text saved before the move to TrajectDB still names it.
export const INTERNAL_ERROR_MARKERS =
  /DB::|TrajectDB|ClickHouse|Stack\s*trace|Traceback|Code:\s*\d+|maximum:\s*\d+|elapsed\s+\d+/i;
// Query text as the ORM and query builders print it (upper-case SELECT), or a
// lower-case "select *". Case-sensitive on purpose: user-facing messages such
// as "Please select a supported model" say "select" in prose and must still
// be shown.
export const SQL_QUERY_MARKER = /\bSELECT\s|\bselect\s+\*/;

const LINE_BREAK = /[\r\n]/;

/** True when the text fits the length cap and is one line. */
export function isShowableShape(
  text,
  { maxLength = SAFE_MESSAGE_MAX_LENGTH } = {},
) {
  return (
    typeof text === "string" &&
    text.length > 0 &&
    text.length <= maxLength &&
    !LINE_BREAK.test(text)
  );
}

/** True when the text names no internal error detail and no query text. */
export const hasNoInternalDetail = (text) =>
  !INTERNAL_ERROR_MARKERS.test(text) && !SQL_QUERY_MARKER.test(text);

/**
 * True when server text may be shown as it is: one line within the length
 * cap, with no internal error marker and no query text.
 */
export const isShowableText = (text, options) =>
  isShowableShape(text, options) && hasNoInternalDetail(text);
