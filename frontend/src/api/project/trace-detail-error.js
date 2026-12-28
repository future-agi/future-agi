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
