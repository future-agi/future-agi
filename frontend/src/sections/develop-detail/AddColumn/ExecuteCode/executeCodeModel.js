// Request body for the Execute Custom Code column. The per-cell time limit
// is an integer from 1 to 30 seconds and defaults to 10.

export const EXECUTE_CODE_TIMEOUT = { min: 1, max: 30, default: 10 };

/** Whole seconds inside the allowed range; the default for anything unusable. */
export const clampTimeoutSeconds = (value) => {
  const n = Math.round(Number(value));
  if (value === "" || value == null || !Number.isFinite(n)) {
    return EXECUTE_CODE_TIMEOUT.default;
  }
  return Math.min(
    EXECUTE_CODE_TIMEOUT.max,
    Math.max(EXECUTE_CODE_TIMEOUT.min, n),
  );
};

/** The add / edit request body: the form values plus `timeout_s`. */
export const buildExecuteCodePayload = ({ timeout_s, ...rest }) => ({
  ...rest,
  timeout_s: clampTimeoutSeconds(timeout_s),
});
