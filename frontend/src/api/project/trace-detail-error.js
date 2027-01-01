const SPAN_LIMIT_RE = /more than 1,000 spans|span_limit_exceeded/i;

export function getTraceDetailErrorMessage(error) {
  const msg =
    error?.result ??
    error?.message ??
    error?.response?.data?.result ??
    error?.response?.data?.message;
  return typeof msg === "string" ? msg : "";
}

export function isSpanLimitTraceError(error) {
  const status = error?.statusCode ?? error?.response?.status;
  if (status !== 503) return false;
  const code = error?.code ?? error?.response?.data?.code;
  if (code === "span_limit_exceeded") return true;
  return SPAN_LIMIT_RE.test(getTraceDetailErrorMessage(error));
}

export function shouldRetryTraceDetail(failureCount, error) {
  if (isSpanLimitTraceError(error)) return false;
  const status = error?.statusCode ?? error?.response?.status;
  if (typeof status === "number" && status >= 400 && status < 500) return false;
  return failureCount < 3;
}

const SPAN_LIMIT_MESSAGE =
  "This trace has more than 1,000 spans, which is more than can be shown here. Filter the span list by this trace ID to see its spans.";
const PARTIAL_TRACE_ERROR = Object.assign(new Error(SPAN_LIMIT_MESSAGE), {
  statusCode: 503,
  code: "span_limit_exceeded",
  result: SPAN_LIMIT_MESSAGE,
});

/**
 * The trace of a trace-detail answer, for a view that needs all its spans.
 * Throws the span-limit error when only the first ones came.
 */
export function requireAllSpans(trace) {
  if (trace?.spans_truncated) throw PARTIAL_TRACE_ERROR;
  return trace;
}

/**
 * A trace-detail query for a view that does not say when spans are left out:
 * a trace that came with only its first spans is an error there.
 */
export function refusePartialTrace(query) {
  if (!query.data?.spans_truncated) return query;
  return {
    ...query,
    data: undefined,
    error: PARTIAL_TRACE_ERROR,
    status: "error",
    isError: true,
    isSuccess: false,
  };
}
