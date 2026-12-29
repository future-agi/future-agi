import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  changeIsWorse,
  changeOf,
  formatValue,
  metricLabel,
  topicMeasureName,
  unitOf,
} from "./whyApi";

// Alerts made from a saved change explanation. Each one is an ordinary alert
// in Alerts with a fixed threshold read off the explanation: the normal
// range's edge for normal ups and downs, the level after a change for the
// worse that has since recovered, or the level before a change for the
// better. Only a number an alert type reads the same way gets one: a
// pass/fail eval's Passed share or a score eval's mean, explained hour by
// hour, and a live topic's rate measure (resolution rate, escalation rate,
// a pass/fail eval's share), which Topics' own alerts read over the last
// 24 hours, and the whole project's cost, which Alerts' daily cost reads as
// the spend of the last 24 hours (costAlertPlan). Error rate, span count and
// latency have no alert type that reads the same number (span response time
// is an average, not a percentile), so they get none.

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
  TOPIC: "topic_measure",
  // The project's spend over the last 24 hours, in USD.
  COST: "daily_cost",
});

/** The conditions a topic alert (Topics' own alerts) can watch. */
export const TOPIC_CONDITION = Object.freeze({
  BELOW: "measure_below",
  // Fires when the measure crosses from below to above it.
  ABOVE: "measure_above",
  // Fires when the last 24 hours read this many points under the 7 days
  // before yesterday.
  DROP: "measure_drop_points",
});

/** The drawer's line for a topic alert. */
export const TOPIC_CHECKED = "Checked every hour, on the last 24 hours";

// The longest name Topics keeps for a topic alert, in characters.
export const TOPIC_NAME_MAX = 200;

// A repeat of a drop is watched for at half the drop, in points, and at most
// this many: "drops 10+ points".
export const REPEAT_POINTS_MAX = 10;

// The days a topic drop alert compares the last 24 hours with: from 8 days
// ago to 1 day ago.
const DROP_BASE = Object.freeze({ fromDays: 8, toDays: 1 });
const DAY_MS = 24 * 60 * 60 * 1000;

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
function alertName(label, condition, max = NAME_MAX) {
  const room = max - Array.from(condition).length - 1;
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
 * alert is only offered once alertOnOffer confirms it. A live topic's rate
 * measure gets Topics' own alert instead (topicAlertPlan), and the whole
 * project's cost Alerts' daily cost (costAlertPlan).
 */
export function alertPlan(explanation, { now = Date.now() } = {}) {
  if (explanation?.request?.metric?.type === "topic_measure") {
    return topicAlertPlan(explanation, { now });
  }
  if (isCost(explanation)) return costAlertPlan(explanation);
  const monitor = monitorFor(explanation);
  if (!monitor || !wholeProject(explanation)) return null;
  const every = explanation?.request?.window?.bucket;
  const frequency = ALERT_EVERY_MINUTES[every];
  if (!isNumber(frequency)) return null;
  const watched = watchedLevel(explanation, monitor.worseUp);
  if (!watched) return null;
  const { kind, raw } = watched;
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

// The level an alert watches for and why, `{ kind, raw }`, or null: the
// normal range's edge on the bad side for normal ups and downs, the level
// after a change for the worse that has recovered (still there, an alert
// would fire at once), or the level before a change for the better. A change
// in how the number is measured, or one not yet explained, gets none.
function watchedLevel(explanation, worseUp) {
  const result = explanation?.result;
  const verdict = result?.verdict?.kind;
  if (!isText(verdict)) return null;
  if (verdict === "unknown" || result.family === "measurement") return null;
  if (verdict === "noise") {
    const band = bandOf(result);
    if (!band) return null;
    return { kind: ALERT_KIND.OUTSIDE, raw: worseUp ? band.hi : band.lo };
  }
  const change = changeOf(result);
  const worse = changeIsWorse(explanation?.request, change?.delta);
  if (worse === true) {
    if (explanation?.truth_status !== "recovered") return null;
    return { kind: ALERT_KIND.REPEAT, raw: change.after };
  }
  if (worse === false) {
    return { kind: ALERT_KIND.REVERSED, raw: change.before };
  }
  return null;
}

// The hours of an explanation's bucket that Alerts' daily cost reads
// together: the last 24 hours are 24 of an hour's cost, or one day's.
const COST_HOURS = Object.freeze({ hour: 24, day: 1 });
const COST_UNIT = "USD";

function isCost(explanation) {
  const metric = explanation?.request?.metric;
  return metric?.type === "system_metric" && metric.id === "cost";
}

// A cost rounded the way formatValue writes it: cents, or a tenth of one
// under a dollar.
function roundCost(value) {
  if (!isNumber(value)) return null;
  return Number(value.toFixed(Math.abs(value) >= 1 ? 2 : 3));
}

/**
 * The cost alert this explanation offers, or null: `{ kind, label, monitor,
 * operator, value, threshold, name, every, frequency, checked }`. Alerts'
 * daily cost reads the whole project's spend over the last 24 hours, every
 * hour. A day's cost is that number itself. An hour's cost is read as the
 * average hour of those 24: the day's spend passes 24 times an hourly level
 * only when its hours average past it, so `threshold` is 24 times `value`
 * and the name says "averaging"; the drawer says the check reads the last
 * 24 hours (`checked`). Cost is worse when it rises, so the alert
 * watches for the spend going above the level (watchedLevel). Normal ups
 * and downs get "Alert outside range" only for a day's cost: an hour's
 * normal range has no 24-hour equivalent. A cost of the project read
 * inside filters gets none, nor does a level of no cost.
 */
export function costAlertPlan(explanation) {
  if (!isCost(explanation) || !wholeProject(explanation)) return null;
  const every = explanation?.request?.window?.bucket;
  const hours = COST_HOURS[every];
  if (!isNumber(hours)) return null;
  const watched = watchedLevel(explanation, true);
  if (!watched) return null;
  // An hour's normal range is the spread of single hours: 24 of its top
  // hour is far past any day's spend, so such an alert would never fire.
  // A level (before or after a change) is the mean hour, which a day's
  // spend reads as 24 of.
  if (watched.kind === ALERT_KIND.OUTSIDE && hours !== 1) return null;
  const value = roundCost(watched.raw);
  if (value === null || value <= 0) return null;
  const level = formatValue(value, COST_UNIT);
  const name =
    hours === 1
      ? `Cost above ${level} a day`
      : `Cost averaging above ${level} an hour`;
  return {
    kind: watched.kind,
    label: ALERT_LABEL[watched.kind],
    monitor: {
      type: MONITOR_TYPE.COST,
      unit: COST_UNIT,
      name: "Cost",
      worseUp: true,
    },
    operator: "greater_than",
    value,
    threshold: roundCost(value * hours),
    name,
    every,
    frequency: ALERT_EVERY_MINUTES.hour,
    // Within the drawer's eight words; the name says it is an hour's
    // average when it is.
    checked: TOPIC_CHECKED,
  };
}

// A topic explanation asked inside filters reads only some of the topic's
// units; a topic alert reads all of them.
function filteredRequest(request) {
  const scope = request?.scope;
  if (Array.isArray(scope?.filters) && scope.filters.length > 0) return true;
  return Number(scope?.filter_count) > 0;
}

/**
 * What a topic alert watches for this explanation: `{ type, topicId, lens,
 * measure, higherIsBetter, name }`, or null. Only a live topic's measure
 * read in percent, over all its units, which way is better known: Topics'
 * alerts read a rate's share of the units of the last 24 hours. A report's
 * sample (`run_id`) is not watched, nor one no longer in the project.
 */
export function topicMonitorFor(explanation) {
  const request = explanation?.request;
  const metric = request?.metric;
  if (metric?.type !== "topic_measure" || isText(metric.run_id)) return null;
  if (explanation.topic_gone) return null;
  if (!isText(metric.id) || !isText(metric.topic_id) || !isText(metric.lens)) {
    return null;
  }
  if (typeof metric.higher_is_better !== "boolean") return null;
  if (unitOf(explanation?.result) !== "%") return null;
  if (filteredRequest(request)) return null;
  const measure =
    topicMeasureName(request) ||
    (isText(metric.measure_label) ? metric.measure_label.trim() : "");
  const topic = isText(metric.name) ? metric.name.trim() : "";
  const named = capitalised(measure) || "Measure";
  return {
    type: MONITOR_TYPE.TOPIC,
    topicId: metric.topic_id,
    lens: metric.lens,
    measure: metric.id,
    higherIsBetter: metric.higher_is_better,
    name: topic ? `${named} on ${topic}` : named,
  };
}

/**
 * The points a repeat of a drop is watched for: half the drop, rounded
 * down, between 1 and REPEAT_POINTS_MAX.
 */
export function repeatPoints(delta) {
  if (!isNumber(delta)) return null;
  const half = Math.floor(Math.abs(delta) / 2);
  return Math.min(REPEAT_POINTS_MAX, Math.max(1, half));
}

// The share of the days a drop alert compares with that came before the
// change began: that much of this drop reads as a new one at once.
function baseShareBefore(onset, now) {
  const at = Date.parse(onset);
  if (!Number.isFinite(at) || !Number.isFinite(now)) return 1;
  const from = now - DROP_BASE.fromDays * DAY_MS;
  const span = (DROP_BASE.fromDays - DROP_BASE.toDays) * DAY_MS;
  return Math.min(1, Math.max(0, (at - from) / span));
}

/**
 * The topic alert this explanation offers, or null: `{ kind, label,
 * monitor, condition, value, threshold, name, checked, frequency }`, with
 * `threshold` a fraction as Topics' alerts read it.
 *
 * - Normal ups and downs: an alert when the measure leaves the normal
 *   range on its bad side.
 * - A drop in a measure where higher is better: an alert when it drops
 *   again by half as much, at most 10 points ("drops 10+ points"). The drop
 *   alert compares the last 24 hours with the 7 days before yesterday, so
 *   it is offered only when what of this drop is still in those days reads
 *   under its threshold, or the measure has recovered.
 * - A rise in a measure where lower is better: an alert when it crosses
 *   halfway past the change again (at most 10 points past the level
 *   before), which Topics' alert sends on the crossing, not while it stays
 *   there.
 * - A change for the better: an alert when it is back past the level
 *   before.
 *
 * A change in how it is measured, or one not yet explained, gets none.
 */
export function topicAlertPlan(explanation, { now = Date.now() } = {}) {
  const monitor = topicMonitorFor(explanation);
  if (!monitor) return null;
  const result = explanation?.result;
  const verdict = result?.verdict?.kind;
  if (!isText(verdict)) return null;
  if (verdict === "unknown" || result.family === "measurement") return null;
  const up = monitor.higherIsBetter;
  let kind;
  let condition;
  let raw = null;
  let points = null;
  if (verdict === "noise") {
    const band = bandOf(result);
    if (!band) return null;
    kind = ALERT_KIND.OUTSIDE;
    condition = up ? TOPIC_CONDITION.BELOW : TOPIC_CONDITION.ABOVE;
    raw = up ? band.lo : band.hi;
  } else {
    const change = changeOf(result);
    const worse = changeIsWorse(explanation?.request, change?.delta);
    if (worse === true) {
      kind = ALERT_KIND.REPEAT;
      points = repeatPoints(change.delta);
      if (up) {
        const onset = result?.change?.onset?.t;
        const reads = Math.abs(change.delta) * baseShareBefore(onset, now);
        const recovered = explanation?.truth_status === "recovered";
        if (!recovered && reads >= points) return null;
        condition = TOPIC_CONDITION.DROP;
      } else {
        condition = TOPIC_CONDITION.ABOVE;
        raw = change.before + points;
      }
    } else if (worse === false) {
      kind = ALERT_KIND.REVERSED;
      condition = up ? TOPIC_CONDITION.BELOW : TOPIC_CONDITION.ABOVE;
      raw = change.before;
    } else {
      return null;
    }
  }
  let value;
  let words;
  if (condition === TOPIC_CONDITION.DROP) {
    value = points;
    words = `drops ${points}+ points`;
  } else {
    value = roundAs(raw, "%");
    // A share is from 0% to 100%, and one past either end never comes.
    if (value === null || value <= 0 || value >= 100) return null;
    const word = condition === TOPIC_CONDITION.BELOW ? "below" : "above";
    words = `${word} ${formatValue(value, "%")}`;
  }
  return {
    kind,
    label: ALERT_LABEL[kind],
    monitor,
    condition,
    value,
    threshold: Number((value / 100).toFixed(4)),
    name: alertName(monitor.name, words, TOPIC_NAME_MAX),
    checked: TOPIC_CHECKED,
    frequency: ALERT_EVERY_MINUTES.hour,
  };
}

/**
 * The topic's alert already watching what the plan would, from Topics'
 * list of the topic's alerts: Topics keeps one alert per topic, grouping,
 * condition and measure, and a second one changes it. Null when there is
 * none.
 */
export function sameTopicAlert(plan, alerts) {
  if (plan?.monitor?.type !== MONITOR_TYPE.TOPIC || !Array.isArray(alerts)) {
    return null;
  }
  const topicId = String(plan.monitor.topicId).toLowerCase();
  return (
    alerts.find(
      (alert) =>
        String(alert?.topic_id ?? "").toLowerCase() === topicId &&
        alert?.kind === plan.condition &&
        alert?.lens === plan.monitor.lens &&
        alert?.measure === plan.monitor.measure,
    ) ?? null
  );
}

/**
 * The body that creates the plan's topic alert in Topics (it is listed in
 * Alerts too). `emails` is where a new alert is sent; an alert already
 * watching the same keeps where it sends when none is given.
 */
export function topicAlertPayload(plan, { projectId, emails = [] } = {}) {
  const { monitor } = plan;
  return {
    project_id: projectId,
    topic_id: monitor.topicId,
    lens: monitor.lens,
    kind: plan.condition,
    measure: monitor.measure,
    threshold: plan.threshold,
    name: plan.name,
    ...(emails.length ? { emails } : {}),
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
