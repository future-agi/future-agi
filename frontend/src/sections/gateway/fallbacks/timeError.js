import { parseAlertDurationMs } from "../constants/alerting";

export const NEEDS_UNIT = "Use a time with a unit, like 30s or 500ms.";
export const NEEDS_MORE_THAN_ZERO = "Use a time above zero, like 30s or 500ms.";

export function timeError(value, { allowZero = false } = {}) {
  if (value === "") return "";
  const ms = parseAlertDurationMs(value);
  if (ms === null) return NEEDS_UNIT;
  return ms > 0 || allowZero ? "" : NEEDS_MORE_THAN_ZERO;
}
