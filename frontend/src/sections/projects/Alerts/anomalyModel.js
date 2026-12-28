// Anomaly detection monitors (tracer/utils/monitor_anomaly.py): how long one
// baseline period is, how far back the history may reach, and what the last
// evaluation of the monitor said. Pure.

export const ANOMALY_MAX_HISTORY_DAYS = 90;
export const ANOMALY_MIN_HISTORY_PERIODS = 3;
// A monthly total is judged against at least one window of past daily totals.
export const ANOMALY_MONTHLY_MIN_HISTORY_DAYS = 30;

const MINUTE = 60;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

const DAILY_METRICS = ["daily_tokens_spent", "daily_cost"];

/** Length of one evaluation period in seconds: a day for the daily metrics, 30
 * days for the monthly one, otherwise the check frequency (minutes). */
export function evaluationPeriodSeconds({ metricType, alertFrequency } = {}) {
  if (DAILY_METRICS.includes(metricType)) return DAY;
  if (metricType === "monthly_tokens_spent") return 30 * DAY;
  const minutes = Number(alertFrequency);
  return Number.isFinite(minutes) && minutes > 0 ? minutes * MINUTE : 0;
}

const plural = (n, unit) => `${n} ${unit}${n === 1 ? "" : "s"}`;

function durationLabel(seconds) {
  if (seconds > 0 && seconds % DAY === 0) return plural(seconds / DAY, "day");
  if (seconds > 0 && seconds % HOUR === 0)
    return plural(seconds / HOUR, "hour");
  return plural(Math.round(seconds / MINUTE), "minute");
}

/** `1 hour`, `5 minutes`, `1 day`: the length of one baseline period. */
export function periodLengthLabel(monitor) {
  const seconds = evaluationPeriodSeconds(monitor);
  return seconds > 0 ? durationLabel(seconds) : "";
}

/** Most past periods whose total span stays within the 90-day cap. */
export function maxHistoryPeriods(monitor) {
  const seconds = evaluationPeriodSeconds(monitor);
  if (seconds <= 0) return 90;
  return Math.min(90, Math.floor((ANOMALY_MAX_HISTORY_DAYS * DAY) / seconds));
}

/** `Each period is 1 hour, so the baseline covers the last 7 hours.` */
export function anomalyHistorySentence({ periods, ...monitor } = {}) {
  const seconds = evaluationPeriodSeconds(monitor);
  const count = Number(periods);
  if (seconds <= 0 || periods === "" || periods == null) return "";
  if (!Number.isInteger(count) || count < 1) return "";
  return `Each period is ${durationLabel(seconds)}, so the baseline covers the last ${durationLabel(seconds * count)}.`;
}

/** One calm line about the monitor's last check, or "". */
export function anomalyStateNote(alert) {
  const type = alert?.thresholdType ?? alert?.threshold_type;
  if (type !== "anomaly_detection") return "";
  const state = alert?.lastEvaluationState ?? alert?.last_evaluation_state;
  if (state === "insufficient_history") {
    // TODO: render the requirement from the API instead of this copy of the
    // worker's rule (tracer/utils/monitor_anomaly.py).
    const needed =
      alert?.metric_type === "monthly_tokens_spent"
        ? `${ANOMALY_MONTHLY_MIN_HISTORY_DAYS} past days of data are`
        : `${ANOMALY_MIN_HISTORY_PERIODS} past evaluation periods with data are`;
    return `Last check: not enough history yet. At least ${needed} needed, so no alert can be sent.`;
  }
  if (state === "normal") return "Last check: inside the expected range.";
  if (state === "anomaly") return "Last check: outside the expected range.";
  return "";
}
