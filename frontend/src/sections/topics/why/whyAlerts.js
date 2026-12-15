import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { changeIsWorse, changeOf, formatValue, metricLabel } from "./whyApi";

// Alerts made from a saved change explanation. Each one is an ordinary alert
// in Alerts with a fixed threshold read off the explanation: the normal
// range's edge for normal ups and downs, the level after a change for the
// worse that has since recovered, or the level before a change for the
// better. Only a number an alert type reads the same way gets one: a
// pass/fail eval's Passed share or a score eval's mean, explained hour by
// hour. Error rate, cost, span count and latency have no alert
// type that reads the same number (span response time is an average, not a
// percentile), so they get none.

export const ALERT_KIND = Object.freeze({
  REPEAT: "repeat",
  OUTSIDE: "outside",
  REVERSED: "reversed",
});

/** The menu's word for each alert, at most three words. */
export const ALERT_LABEL = {
  [ALERT_KIND.REPEAT]: "Alert on repeat",
  [ALERT_KIND.OUTSIDE]: "Alert outside range",
  [ALERT_KIND.REVERSED]: "Alert if reversed",
};

/** The alert types (Alerts' metric types) an explanation can map to. */
export const MONITOR_TYPE = Object.freeze({
  EVAL: "evaluation_metrics",
});

// How often an alert checks its number, in minutes, per explanation bucket.
// An alert reads the interval before each check, which is an explanation's
// hour; no alert reads a UTC calendar day, so a daily explanation gets none.
export const ALERT_EVERY_MINUTES = Object.freeze({ hour: 60 });

/** The drawer's line for each bucket. */
export const CHECKED_EVERY = Object.freeze({
  hour: "Checked every hour",
});

// The longest alert name Alerts keeps, in characters.
export const NAME_MAX = 255;

// The label whose share a pass/fail eval's alert watches.
const PASSED = "Passed";

// Each eval output an alert can watch, as Alerts' list of the project's evals
// names it (GET /tracer/trace/get_eval_names/).
const LISTED_OUTPUT = Object.freeze({ PASS_FAIL: "Pass/Fail", SCORE: "score" });

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

// The server saves an eval's output as PASS_FAIL or SCORE; any spelling of
// those is read the same way.
const outputOf = (metric) =>
  String(metric?.output ?? "")
    .trim()
    .toUpperCase()
    .replace(/[^A-Z]+/g, "_");

const capitalised = (text) =>
  text ? `${text[0].toUpperCase()}${text.slice(1)}` : "";

/**
 * The alert type that watches the explained number, or null when none does:
 * `{ type, metric, output, choice, unit, name, worseUp }`. `name` is the
 * number as the alert names it, `worseUp` whether a rise is the bad side.
 * Only an eval's number is watched the way the explanation reads it.
 */
export function monitorFor(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type !== "eval_metric" || !isText(metric.id)) return null;
  const output = outputOf(metric);
  if (!LISTED_OUTPUT[output]) return null;
  return {
    type: MONITOR_TYPE.EVAL,
    metric: metric.id,
    output,
    choice: output === "PASS_FAIL" ? PASSED : null,
    unit: "%",
    name: capitalised(metricLabel(explanation)) || "Eval",
    worseUp: false,
  };
}

// Only an explanation of the whole project maps to an alert, which watches
// the whole project.
function wholeProject(explanation) {
  const scope = explanation?.request?.scope;
  if (!scope || typeof scope !== "object") return true;
  return Object.values(scope).every(
    (value) =>
      value === null ||
      value === undefined ||
      value === "" ||
      (Array.isArray(value) && value.length === 0) ||
      (typeof value === "object" && Object.keys(value).length === 0),
  );
}

// The normal range the change point read, or the one the odds carry.
function bandOf(result) {
  const band = result?.change?.normal_band;
  if (isNumber(band?.lo) && isNumber(band?.hi)) return band;
  const odds = result?.odds;
  if (isNumber(odds?.lo) && isNumber(odds?.hi)) return odds;
  return null;
}

// A value rounded the way formatValue shows it, so the alert's name and its
// threshold hold the same number.
function roundAs(value, unit) {
  if (!isNumber(value)) return null;
  const digits = unit === "%" && Math.abs(value) < 10 ? 1 : 0;
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

// The alert's name: the number's name, then the condition. A name longer than
// Alerts keeps loses the end of the number's name, never the condition.
// Counted in characters, so a cut never splits one.
function alertName(label, condition) {
  const room = NAME_MAX - Array.from(condition).length - 1;
  const chars = Array.from(label);
  const head =
    chars.length <= room
      ? label
      : `${chars
          .slice(0, room - 1)
          .join("")
          .trimEnd()}…`;
  return `${head} ${condition}`;
}

/**
 * The alert this explanation offers, or null: `{ kind, label, monitor,
 * operator, value, threshold, name, every, frequency }`. Normal ups and
 * downs get an alert when the number leaves the normal range on its bad
 * side; a change for the worse that has recovered, one when it is back at
 * the level it changed to; a change for the better, one when it is back at
 * the level before. A change in how the number is measured, or one not yet
 * explained, gets none. `value` is in the page's unit, `threshold` in the
 * alert's (an eval's share is 0–1, not 0–100). `every` is the explanation's
 * bucket and `frequency` the alert's check interval in minutes. An eval's
 * alert is only offered once alertOnOffer confirms it.
 */
export function alertPlan(explanation) {
  const monitor = monitorFor(explanation);
  if (!monitor || !wholeProject(explanation)) return null;
  const every = explanation?.request?.window?.bucket;
  const frequency = ALERT_EVERY_MINUTES[every];
  if (!isNumber(frequency)) return null;
  const result = explanation?.result;
  const verdict = result?.verdict?.kind;
  if (!isText(verdict)) return null;
  if (verdict === "unknown" || result.family === "measurement") return null;
  let kind;
  let raw;
  if (verdict === "noise") {
    const band = bandOf(result);
    if (!band) return null;
    kind = ALERT_KIND.OUTSIDE;
    raw = monitor.worseUp ? band.hi : band.lo;
  } else {
    const change = changeOf(result);
    const worse = changeIsWorse(explanation?.request, change?.delta);
    if (worse === true) {
      // Still at the level it changed to, the alert would fire at once.
      if (explanation?.truth_status !== "recovered") return null;
      kind = ALERT_KIND.REPEAT;
      raw = change.after;
    } else if (worse === false) {
      kind = ALERT_KIND.REVERSED;
      raw = change.before;
    } else {
      return null;
    }
  }
  const value = roundAs(raw, monitor.unit);
  // Alert thresholds cannot be negative, a pass rate cannot pass 100% (a
  // score has no such cap), and a fall below zero never happens.
  if (value === null || value < 0) return null;
  if (monitor.choice && value > 100) return null;
  if (!monitor.worseUp && value === 0) return null;
  const word = monitor.worseUp ? "above" : "below";
  const condition = `${word} ${formatValue(value, monitor.unit)}`;
  return {
    kind,
    label: ALERT_LABEL[kind],
    monitor,
    operator: monitor.worseUp ? "greater_than" : "less_than",
    value,
    threshold: monitor.unit === "%" ? Number((value / 100).toFixed(4)) : value,
    name: alertName(monitor.name, condition),
    every,
    frequency,
  };
}

/**
 * Alerts' list of the project's evals, read the way Alerts' own form reads
 * it and under the same key. The menu mounts it only while it is open, and
 * each mount reads it again.
 */
export function useAlertEvals(projectId) {
  return useQuery({
    queryKey: ["observe-evaluations", projectId],
    queryFn: () =>
      axios.get(endpoints.project.getTraceEvals(), {
        params: { project_id: projectId },
      }),
    select: (response) => response?.data?.result,
    enabled: Boolean(projectId),
    staleTime: 0,
    refetchOnMount: "always",
    // A list that cannot be read only leaves the alert out of the menu.
    meta: { errorHandled: true },
  });
}

/**
 * The plan, when Alerts' list of the project's evals (the one Alerts' own
 * form reads) says an alert can watch it: the eval is on the list with the
 * output the explanation read, and a pass/fail eval offers the Passed label.
 * Otherwise null, also while the list is loading or could not be read.
 */
export function alertOnOffer(plan, evals) {
  if (!plan || !Array.isArray(evals)) return null;
  const { metric, output, choice } = plan.monitor;
  const id = String(metric).toLowerCase();
  const listed = evals.find(
    (item) => String(item?.id ?? "").toLowerCase() === id,
  );
  if (!listed || listed.output_type !== LISTED_OUTPUT[output]) return null;
  if (!choice) return plan;
  return Array.isArray(listed.choices) && listed.choices.includes(choice)
    ? plan
    : null;
}

/**
 * The body that creates the plan's alert in Alerts. The server fills in the
 * organization too; it is sent when known, as Alerts' own form does.
 */
export function monitorPayload(
  plan,
  { projectId, organizationId = null } = {},
) {
  const { monitor } = plan;
  const body = {
    name: plan.name,
    project: projectId,
    ...(organizationId && { organization: organizationId }),
    metric_type: monitor.type,
    threshold_type: "static",
    threshold_operator: plan.operator,
    critical_threshold_value: plan.threshold,
    alert_frequency: plan.frequency,
    filters: {},
  };
  if (monitor.type === MONITOR_TYPE.EVAL) {
    body.metric = monitor.metric;
    if (monitor.choice) body.threshold_metric_value = monitor.choice;
  }
  return body;
}

/** Creates an alert in Alerts, through the same request Alerts makes. */
export async function createAlert(body) {
  const response = await axios.post(endpoints.project.createMonitor, body);
  return response?.data?.result ?? null;
}
