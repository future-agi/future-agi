import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { errorStatus } from "src/sections/projects/requestErrors";

// The saved change explanation the explainer page shows, and the pure
// readers that turn its snapshot into what the page draws. Every field of
// the snapshot may be missing or null (an older or partial run), so each
// reader falls back to an honest empty answer instead of a made-up one.

// ---------------------------------------------------------------- request

export const whyKeys = {
  explanation: (explanationId) => ["why", "explanation", explanationId],
};

// A run still working: the page polls until it completes or fails.
export const OPEN_STATUSES = ["pending", "running"];
export const POLL_MS = 2000;
// Refusals that a retry does not change.
const FINAL_ERRORS = new Set([400, 401, 402, 403, 404]);

/** Whether a read refused with this HTTP status can work on a retry. */
export const isFinalError = (status) => FINAL_ERRORS.has(status);

/**
 * The read's refetchInterval: every POLL_MS while the run is still
 * working, and not at all once the read has failed (the page then offers a
 * retry instead).
 */
export const pollInterval = (query) =>
  query?.state?.status !== "error" &&
  OPEN_STATUSES.includes(query?.state?.data?.status)
    ? POLL_MS
    : false;

/** The read's retry: twice, except for a refusal a retry does not change. */
export const shouldRetry = (count, error) =>
  !FINAL_ERRORS.has(errorStatus(error)) && count < 2;

/**
 * One explanation: `{status, stage, progress, request, result, …}`. The
 * path is resolved here, inside the read, so a path missing from the
 * generated contract fails the read instead of the page's render.
 */
export async function fetchExplanation(explanationId, signal) {
  const response = await axios.get(
    apiPath("/tracer/why/explanations/{explanation_id}/", {
      explanation_id: explanationId,
    }),
    { signal },
  );
  return response?.data?.result ?? null;
}

export function useWhyExplanation(explanationId, { enabled = true } = {}) {
  return useQuery({
    queryKey: whyKeys.explanation(explanationId),
    queryFn: ({ signal }) => fetchExplanation(explanationId, signal),
    enabled: enabled && Boolean(explanationId),
    refetchInterval: pollInterval,
    refetchOnWindowFocus: false,
    retry: shouldRetry,
  });
}

// ---------------------------------------------------------------- lanes

// The eight places a change can come from, in the strip's lane order. The
// ids are the backend's lane keys.
export const LANES = [
  "prompt",
  "model",
  "agent",
  "tool",
  "kb",
  "gateway",
  "eval",
  "traffic",
];

/** The chip's word for a lane. */
export const LANE_WORD = {
  prompt: "Prompt",
  model: "Model",
  agent: "Agent",
  tool: "Tool",
  kb: "KB",
  gateway: "Gateway",
  eval: "Eval",
  traffic: "Traffic",
};

/** The lane's full name, for the popover and the chip's label. */
export const LANE_LABEL = {
  prompt: "Prompts",
  model: "Model & provider",
  agent: "Agent versions",
  tool: "Tools & APIs",
  kb: "Knowledge base",
  gateway: "Gateway",
  eval: "Evals",
  traffic: "Kinds of requests",
};

export const LANE_ICON = {
  prompt: "solar:notes-linear",
  model: "solar:cpu-bolt-linear",
  agent: "solar:branching-paths-up-linear",
  tool: "solar:tuning-2-linear",
  kb: "solar:book-2-linear",
  gateway: "solar:routing-2-linear",
  eval: "solar:checklist-linear",
  traffic: "solar:users-group-rounded-linear",
};

export const STATE = Object.freeze({
  CAUSE: "cause",
  PARTLY: "partly",
  NOT_IT: "not_it",
  AFTER: "after",
  NOT_TESTED: "not_tested",
  NO_CHANGE: "no_change",
  NOT_CONNECTED: "not_connected",
});

// The strip reads "what it is" first, then "what it isn't", then the lanes
// with nothing to read.
export const STATE_ORDER = [
  STATE.CAUSE,
  STATE.PARTLY,
  STATE.NOT_IT,
  STATE.AFTER,
  STATE.NOT_TESTED,
  STATE.NO_CHANGE,
  STATE.NOT_CONNECTED,
];

/** The word in front of a state's group of chips; no-change has none. */
export const GROUP_LABEL = {
  [STATE.CAUSE]: "Cause",
  [STATE.PARTLY]: "Part cause",
  [STATE.NOT_IT]: "Not it",
  [STATE.AFTER]: "Came after",
  [STATE.NOT_TESTED]: "Not checked",
  [STATE.NO_CHANGE]: null,
  [STATE.NOT_CONNECTED]: "Connect",
};

/** The state in words, for the popover and screen readers. */
export const STATE_WORD = {
  [STATE.CAUSE]: "Cause",
  [STATE.PARTLY]: "Part cause",
  [STATE.NOT_IT]: "Not it",
  [STATE.AFTER]: "Came after",
  [STATE.NOT_TESTED]: "Not checked",
  [STATE.NO_CHANGE]: "No change",
  [STATE.NOT_CONNECTED]: "Not connected",
};

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

/**
 * A chip's accessible name: the word it shows first (so a voice command
 * that says it matches), the lane's full name when that is not the same
 * word, then the state, e.g. "KB (Knowledge base), Not connected".
 */
export function chipName(lane, state) {
  const word = LANE_WORD[lane] ?? String(lane);
  const label = LANE_LABEL[lane] ?? word;
  const name = label.startsWith(word) ? label : `${word} (${label})`;
  return STATE_WORD[state] ? `${name}, ${STATE_WORD[state]}` : name;
}

// Lanes the run itself found with no data source (`result.lanes`).
function unconnectedLanes(result) {
  const rows = Array.isArray(result?.lanes) ? result.lanes : [];
  return new Set(
    rows
      .filter((row) => row && row.state === STATE.NOT_CONNECTED)
      .map((row) => row.source),
  );
}

/**
 * The strip's eight chips in display order: by state, then lane order. A
 * lane the snapshot does not report, reports in a state the page does not
 * know, or that the run found with no data source, reads not connected: it
 * was not checked, so it never shows as "no change".
 */
export function stripSources(result) {
  const rows = Array.isArray(result?.sources) ? result.sources : [];
  const byLane = new Map();
  rows.forEach((row) => {
    if (row && LANES.includes(row.source) && !byLane.has(row.source)) {
      byLane.set(row.source, row);
    }
  });
  const unconnected = unconnectedLanes(result);
  return LANES.map((lane, index) => {
    const row = byLane.get(lane);
    let state = STATE_ORDER.includes(row?.state)
      ? row.state
      : STATE.NOT_CONNECTED;
    if (state === STATE.NO_CHANGE && unconnected.has(lane)) {
      state = STATE.NOT_CONNECTED;
    }
    return {
      lane,
      state,
      word: isText(row?.word) ? row.word : "",
      origin: isText(row?.origin) ? row.origin : "",
      eventId: isText(row?.event_id) ? row.event_id : null,
      index,
    };
  }).sort(
    (a, b) =>
      STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state) ||
      a.index - b.index,
  );
}

/** Consecutive chips of one state, each group once with its label. */
export function groupSources(sources) {
  const groups = [];
  sources.forEach((source) => {
    const last = groups[groups.length - 1];
    if (last && last.state === source.state) last.sources.push(source);
    else {
      groups.push({
        state: source.state,
        label: GROUP_LABEL[source.state],
        sources: [source],
      });
    }
  });
  return groups;
}

// ---------------------------------------------------------------- verdict

export const CONFIDENCE = Object.freeze({
  VERY_LIKELY: "very_likely",
  LIKELY: "likely",
  TIMING_ONLY: "timing_only",
  CANT_SEPARATE: "cant_separate",
});

export const CONFIDENCE_WORD = {
  [CONFIDENCE.VERY_LIKELY]: "Very likely",
  [CONFIDENCE.LIKELY]: "Likely",
  [CONFIDENCE.TIMING_ONLY]: "Only timing so far",
  [CONFIDENCE.CANT_SEPARATE]: "Can't separate yet",
};

/**
 * How sure the page says it is. The server already caps the verdict at
 * "Likely" while a lane is not checked; the page holds the same cap, so a
 * snapshot that says otherwise is never shown stronger than its strip.
 */
export function shownConfidence(result, sources = stripSources(result)) {
  const confidence = result?.confidence;
  if (!CONFIDENCE_WORD[confidence]) return null;
  const capped =
    sources.some((source) => source.state === STATE.NOT_CONNECTED) ||
    (Array.isArray(result?.confidence_capped_by) &&
      result.confidence_capped_by.length > 0);
  if (confidence === CONFIDENCE.VERY_LIKELY && capped) return CONFIDENCE.LIKELY;
  return confidence;
}

/**
 * The first line of the headline's ⓘ: how sure, in a word, and for a
 * "Likely" held there by sources that were not checked, how many, e.g.
 * "Likely · 6 sources not connected". Null with no confidence.
 */
export function confidenceLine(result, sources = stripSources(result)) {
  const shown = shownConfidence(result, sources);
  if (!shown) return null;
  const word = CONFIDENCE_WORD[shown];
  if (shown !== CONFIDENCE.LIKELY) return word;
  const missing = new Set(
    sources
      .filter((source) => source.state === STATE.NOT_CONNECTED)
      .map((source) => source.lane),
  );
  const named = Array.isArray(result?.confidence_capped_by)
    ? result.confidence_capped_by
    : [];
  // Lanes the server names that the strip shows as read: their read failed.
  const unread = new Set(
    named.filter((lane) => LANES.includes(lane) && !missing.has(lane)),
  );
  const noun = (n) => `${n} source${n === 1 ? "" : "s"}`;
  if (missing.size && unread.size) {
    const total = noun(missing.size + unread.size);
    const split = `${missing.size} not connected, ${unread.size} not read`;
    return `${word} · ${total}: ${split}`;
  }
  if (missing.size) return `${word} · ${noun(missing.size)} not connected`;
  if (unread.size) return `${word} · ${noun(unread.size)} not read`;
  return word;
}

// Checks that did not run say nothing about this verdict.
const UNRUN_CHECKS = new Set(["not_applicable", "not_available"]);

/** The checks the headline's ⓘ lists: those that ran, passed or failed. */
export function shownChecks(result) {
  const checks = Array.isArray(result?.checks) ? result.checks : [];
  return checks.filter(
    (check) =>
      check &&
      (isText(check.label) || isText(check.text)) &&
      !UNRUN_CHECKS.has(check.state),
  );
}

/** The change that leads: the cause, or else the largest measured part. */
export function leadEventId(result) {
  if (isText(result?.cause_event_id)) return result.cause_event_id;
  const steps = Array.isArray(result?.waterfall) ? result.waterfall : [];
  const step = steps.find((s) => s?.kind === "step" && isText(s.event_id));
  return step ? step.event_id : null;
}

export function eventById(result, eventId) {
  if (!eventId || !Array.isArray(result?.events)) return null;
  return result.events.find((event) => event?.id === eventId) ?? null;
}

/**
 * The same-days comparison for a change, when both sides carry a value:
 * `{ withValue, withoutValue, withCi, withoutCi, withN, withoutN }`.
 */
export function comparisonFor(result, eventId) {
  const cmp = eventId ? result?.comparisons?.[eventId] : null;
  const got = cmp?.with;
  const other = cmp?.without;
  if (!isNumber(got?.value) || !isNumber(other?.value)) return null;
  return {
    withValue: got.value,
    withoutValue: other.value,
    withCi: isNumber(got.ci) ? got.ci : null,
    withoutCi: isNumber(other.ci) ? other.ci : null,
    withN: isNumber(got.n) ? got.n : null,
    withoutN: isNumber(other.n) ? other.n : null,
  };
}

// ---------------------------------------------------------------- numbers

/** A time from the snapshot in ms, or null when it does not parse. */
export function timeOf(value) {
  const t = Date.parse(value ?? "");
  return Number.isFinite(t) ? t : null;
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];
const pad = (n) => String(n).padStart(2, "0");

/** "Nov 24, 22:10 UTC", or "" for a time that does not parse. */
export function formatWhen(value) {
  const t = timeOf(value);
  if (t === null) return "";
  const d = new Date(t);
  const day = `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
  return `${day}, ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

export function unitOf(result) {
  const unit = result?.series?.unit;
  return isText(unit) ? unit : "";
}

// `fixed` keeps the trailing zeros, so numbers read at the same decimals.
function trim(value, digits, fixed = false) {
  return Number(value.toFixed(digits)).toLocaleString("en-US", {
    minimumFractionDigits: fixed ? digits : 0,
    maximumFractionDigits: digits,
  });
}

/** A value in the metric's unit: "61%", "1,240 ms", "$0.042", "120". */
export function formatValue(value, unit) {
  if (!isNumber(value)) return "–";
  if (unit === "%") return `${trim(value, Math.abs(value) < 10 ? 1 : 0)}%`;
  if (unit === "ms") return `${trim(value, 0)} ms`;
  if (unit === "USD") {
    const digits = Math.abs(value) >= 1 ? 2 : 3;
    return `${value < 0 ? "−" : ""}$${trim(Math.abs(value), digits)}`;
  }
  return trim(value, Math.abs(value) < 10 ? 1 : 0);
}

/** A change without its sign: "31 points", "120 ms", "$0.015". */
export function formatAmount(amount, unit) {
  if (!isNumber(amount)) return "–";
  const size = Math.abs(amount);
  if (unit === "%") return `${trim(size, size < 10 ? 1 : 0)} points`;
  return formatValue(size, unit);
}

/**
 * The metric before and after the change: `{ before, after, delta }` from
 * the change point (the first segment's mean and the onset's step), or null
 * when nothing moved.
 */
export function changeOf(result) {
  const change = result?.change;
  const onset = change?.onset;
  const before = change?.segments?.[0]?.mean;
  if (change?.is_noise || !isNumber(onset?.delta) || !isNumber(before)) {
    return null;
  }
  return { before, after: before + onset.delta, delta: onset.delta };
}

// Which way is worse: an eval falling, or an error rate, a latency or a cost
// rising. Span counts have no better side.
const WORSE_WHEN_UP = new Set([
  "error_rate",
  "latency_p50",
  "latency_p95",
  "cost",
]);

/** true when the change is bad, false when good, null when it is neither. */
export function changeIsWorse(request, delta) {
  if (!isNumber(delta) || delta === 0) return null;
  const metric = request?.metric;
  if (metric?.type === "eval_metric") return delta < 0;
  if (WORSE_WHEN_UP.has(metric?.id)) return delta > 0;
  return null;
}

// System metrics whose saved label is a word the page does not show ("p95").
const METRIC_LABEL = { latency_p95: "latency (slowest 1 in 20)" };

/**
 * The measure in the page's words: the request's label, or the
 * explanation's, with the system metrics the page names itself mapped to
 * that name. "" with neither.
 */
export function metricLabel(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "system_metric" && METRIC_LABEL[metric.id]) {
    return METRIC_LABEL[metric.id];
  }
  if (isText(explanation?.request?.label)) return explanation.request.label;
  return isText(explanation?.label) ? explanation.label : "";
}

/** The page title: the question, e.g. "Why did error rate rise?". */
export function questionOf(explanation) {
  const label = metricLabel(explanation) || "this number";
  const change = changeOf(explanation?.result);
  if (change) return `Why did ${label} ${change.delta < 0 ? "drop" : "rise"}?`;
  // The change point ran and found nothing that moved.
  if (explanation?.result?.change) return `Did ${label} change?`;
  return `Why did ${label} change?`;
}

const dayOf = (value) => formatWhen(value).split(",")[0];

/**
 * "Nov 18 – Dec 1" from the explanation's window, or "". The window's end
 * is exclusive, so its last day is the day of the moment before it.
 */
export function windowLabel(request) {
  const start = dayOf(request?.window?.start);
  const end = timeOf(request?.window?.end);
  const last = end === null ? "" : dayOf(new Date(end - 1).toISOString());
  return start && last ? `${start} – ${last}` : "";
}

/**
 * When a saved explanation's numbers are from, and whether the change has
 * recovered since: `[{ key, text, tip }]`, e.g. "Numbers as of Dec 2, 00:00
 * UTC" and "Recovered on Dec 3".
 */
export function snapshotNotes(explanation) {
  const notes = [];
  const asOf = formatWhen(explanation?.snapshot_at);
  if (asOf) {
    notes.push({
      key: "snapshot",
      text: `Numbers as of ${asOf}`,
      tip: "When this explanation was saved",
    });
  }
  if (explanation?.truth_status === "recovered") {
    const day = formatWhen(explanation.recovered_at).split(",")[0];
    notes.push({
      key: "recovered",
      text: day ? `Recovered on ${day}` : "Recovered",
      tip: "The number has gone back since this was saved",
    });
  }
  return notes;
}

const NOISE_TIP =
  "How often normal ups and downs alone would make a gap this big.";
const RANGE_TIP = "Where the real gap most likely sits, 95 times in 100.";
const BAND_TIP = "Where this number sits on ordinary days.";

/**
 * The two "how sure" tiles from `result.odds`: the chance of noise, and the
 * likely range of the gap (or, with no change, the normal range). No odds,
 * no tiles: nothing is shown that the run did not measure.
 */
export function oddsTiles(result) {
  const odds = result?.odds;
  if (!odds || typeof odds !== "object") return [];
  const unit = unitOf(result);
  const tiles = [];
  if (isText(odds.bucket)) {
    tiles.push({
      key: "noise",
      value: odds.bucket,
      label: "Chance of noise",
      tooltip: NOISE_TIP,
    });
  }
  if (isNumber(odds.range)) {
    tiles.push({
      key: "range",
      value: `±${formatAmount(odds.range, unit)}`,
      label: "Likely range",
      tooltip: RANGE_TIP,
    });
  } else if (isNumber(odds.lo) && isNumber(odds.hi)) {
    tiles.push({
      key: "range",
      value: `${formatValue(odds.lo, unit)}–${formatValue(odds.hi, unit)}`,
      label: "Normal range",
      tooltip: BAND_TIP,
    });
  }
  return tiles;
}

// ---------------------------------------------------------------- breakdown

/**
 * `parts` and `total` rounded to `digits` decimals so that the rounded parts
 * add up to the rounded total, as the backend rounds a split: every part is
 * rounded down, then the units still missing go to the parts with the
 * largest remainders. The total rounds half away from zero. Returns
 * `[roundedParts, roundedTotal]`.
 */
export function largestRemainder(parts, total, digits) {
  const scale = 10 ** digits;
  const target =
    Math.floor(Math.abs(total) * scale + 0.5) * (total < 0 ? -1 : 1);
  const units = parts.map((part) => Math.floor(part * scale));
  const rest = target - units.reduce((sum, unit) => sum + unit, 0);
  const left = (i) => parts[i] * scale - units[i];
  const byRemainder = (a, b) =>
    rest > 0 ? left(b) - left(a) : left(a) - left(b);
  // The sort is stable, so parts that tie take the units in their order.
  const order = parts.map((_, i) => i).sort(byRemainder);
  order.slice(0, Math.abs(rest)).forEach((i) => {
    units[i] += rest > 0 ? 1 : -1;
  });
  // `+ 0` turns a negative zero into zero.
  return [units.map((unit) => unit / scale + 0), target / scale + 0];
}

/**
 * Decimals for the parts of a change: tenths below 5 and whole numbers
 * from 5, as the backend rounds a split, and for money cents (tenths of a
 * cent below $1), which whole numbers would lose.
 */
export function partDigits(delta, unit) {
  const size = isNumber(delta) ? Math.abs(delta) : 0;
  if (unit === "USD") return size < 1 ? 3 : 2;
  return size < 5 ? 1 : 0;
}

const MAX_DECIMALS = 6;

// The decimals `value`, already rounded to `digits`, is written with once
// its trailing zeros go: 2 for −10.45, 1 for −10.4, 0 for −31.
function decimalsUsed(value, digits) {
  const size = Math.abs(value);
  // From 1e21 up `toFixed` writes an exponent and no decimals.
  if (size >= 1e21) return 0;
  const text = size.toFixed(digits);
  const point = text.indexOf(".");
  return point === -1 ? 0 : text.slice(point + 1).replace(/0+$/, "").length;
}

// The decimals that write a number with three significant digits, as the
// verdict's headline writes its points ("30.2 of 31 points").
function headlineDecimals(value) {
  const size = Math.abs(value);
  return size > 0 ? Math.max(0, 2 - Math.floor(Math.log10(size))) : 0;
}

/**
 * Decimals for the waterfall: those the headline writes the change with,
 * or more when the points it counts as explained need them ("30.2 of 31
 * points" puts the cause at "−30.2").
 */
export function waterfallDigits(delta, explained) {
  const digits = [delta, explained].filter(isNumber).map(headlineDecimals);
  // A vanishing change would ask for more decimals than a number can show.
  return digits.length ? Math.min(Math.max(...digits), MAX_DECIMALS) : 1;
}

// Enough decimals to write a number exactly far enough to tell an exact
// half from one that only looks like it (30.15 is 30.1499… in binary).
const EXACT_DECIMALS = 100;

/**
 * `value` at `digits` decimals as the headline rounds it: the number as
 * stored, not as written, to the nearest, and an exact half to the even
 * neighbour. So 30.15, stored as 30.1499…, rounds to 30.1.
 */
export function roundLikeHeadline(value, digits) {
  if (!isNumber(value)) return 0;
  const size = Math.abs(value);
  // From 1e21 up `toFixed` writes an exponent; such a number has no
  // decimals to round.
  if (size >= 1e21) return value;
  // `toFixed` rounds the stored number, and an exact half up.
  let rounded = Number(size.toFixed(digits));
  const exact = size.toFixed(EXACT_DECIMALS);
  const point = exact.indexOf(".");
  const kept = exact.slice(0, digits ? point + 1 + digits : point);
  const tie = /^50*$/.test(exact.slice(point + 1 + digits));
  if (tie && Number(kept.at(-1)) % 2 === 0) rounded = Number(kept);
  // `+ 0` turns a negative zero into zero.
  return Math.sign(value) * rounded + 0;
}

/** A level in its unit at `digits` decimals: "92.4%", "1,240 ms". */
export function formatLevel(value, unit, digits) {
  if (!isNumber(value)) return "–";
  const rounded = Number(value.toFixed(digits));
  const sign = rounded < 0 ? "−" : "";
  const size = trim(Math.abs(rounded), digits);
  if (unit === "%") return `${sign}${size}%`;
  if (unit === "ms") return `${sign}${size} ms`;
  if (unit === "USD") return `${sign}$${size}`;
  return `${sign}${size}`;
}

/**
 * A part's size at `digits` decimals, with no sign and no unit: "10.40",
 * "30.2", "0.015". This is the one place a part's points are written: the
 * waterfall's bars and the cause rows write them through `formatPart`, and
 * the headline writes the cause's points with it directly, so one part
 * reads as the same string everywhere. With `fixed`, the trailing zeros
 * stay ("10.40", not "10.4"). Zero stays "0".
 */
export function formatPartSize(value, digits, fixed = true) {
  if (!isNumber(value)) return "–";
  const rounded = Number(value.toFixed(digits));
  return trim(Math.abs(rounded), digits, fixed && rounded !== 0);
}

/**
 * A signed part in its unit: "−30", "+2.5", "+120 ms", "+$0.015". With
 * `fixed`, every part keeps `digits` decimals, so the parts of one change
 * read alike: "−10.45" beside "+0.60", not "+0.6". Zero stays "0".
 */
export function formatPart(value, unit, digits, fixed = false) {
  if (!isNumber(value)) return "–";
  const rounded = Number(value.toFixed(digits));
  const sign = rounded < 0 ? "−" : rounded > 0 ? "+" : "";
  const size = formatPartSize(value, digits, fixed);
  if (unit === "ms") return `${sign}${size} ms`;
  if (unit === "USD") return `${sign}$${size}`;
  return `${sign}${size}`;
}

const STEP_KINDS = ["step", "joint"];
const LEAD_STATES = [STATE.NOT_TESTED, STATE.AFTER];
const isRow = (row) => Boolean(row) && typeof row === "object";
const listOf = (value) => (Array.isArray(value) ? value : []);
const lanesOf = (value) => listOf(value).filter((l) => LANES.includes(l));

// The open leads the backend names for a large unexplained rest.
function leadsOf(leads) {
  const lanes = lanesOf(leads?.sources);
  if (!LEAD_STATES.includes(leads?.state) || !lanes.length) return null;
  return { state: leads.state, lanes };
}

// The parts rounded so they add up to `total`. The cause, when there is
// one, keeps its own rounding, so its bar reads as the headline's points;
// the other parts, the rest included, share what is left with the
// largest-remainder rule.
function roundParts(values, causeIndex, total, digits) {
  if (causeIndex === -1) return largestRemainder(values, total, digits)[0];
  const scale = 10 ** digits;
  const fixed = roundLikeHeadline(values[causeIndex], digits);
  const left = Math.round(total * scale) - Math.round(fixed * scale);
  const others = values.filter((_, i) => i !== causeIndex);
  const [spread] = largestRemainder(others, left / scale, digits);
  return values.map((_, i) => {
    if (i === causeIndex) return fixed;
    return spread[i < causeIndex ? i : i - 1];
  });
}

/**
 * The waterfall from `result.waterfall`: `{ columns, delta, total, digits,
 * partDecimals, unit }`, or null with no measured part (a verdict on
 * timing alone, or nothing that moved) or no Before. The columns are Before, one per
 * measured part (changes that landed together share one), what is not
 * explained, and After: `{ key, kind, label, value | d, shown, eventIds,
 * lanes, cause, head, leads }`.
 *
 * Numbers agree with the headline, which writes three significant digits:
 * `digits` are the decimals it writes the change and the points it counts
 * with, and the change rounds to `total` the way it does. The cause keeps
 * its own rounding, so its bar reads the headline's points; the other
 * parts, the rest included, are rounded with the largest-remainder rule so
 * every printed part adds up to the printed change. Before is rounded to
 * the same decimals and After is that plus `total`, so the end bars agree
 * with the parts. `partDecimals` are the most decimals a printed part
 * needs, which every part is written with. The rest's column is left out
 * when it rounds to nothing.
 * `head` marks the one column that carries colour: the cause, else the
 * changes that landed together, else the largest part.
 */
export function waterfallModel(result) {
  const rows = listOf(result?.waterfall).filter(isRow);
  const steps = rows.filter(
    (row) => STEP_KINDS.includes(row.kind) && isNumber(row.d),
  );
  const anchors = rows.filter(
    (row) => row.kind === "anchor" && isNumber(row.value),
  );
  if (!steps.length || !anchors.length) return null;
  const restRow = rows.find((row) => row.kind === "rest") ?? null;
  const restD = isNumber(restRow?.d) ? restRow.d : 0;
  const before = anchors[0].value;
  const after =
    anchors.length > 1
      ? anchors[anchors.length - 1].value
      : before + steps.reduce((sum, step) => sum + step.d, 0) + restD;
  const delta = after - before;
  const unit = unitOf(result);
  const causeId = isText(result?.cause_event_id) ? result.cause_event_id : null;
  const idsOf = (step) =>
    listOf(step.kind === "joint" ? step.event_ids : [step.event_id]).filter(
      isText,
    );
  const causeIndex =
    causeId === null
      ? -1
      : steps.findIndex(
          (step) => step.kind === "step" && idsOf(step)[0] === causeId,
        );
  // The headline counts the cause's points, or every part's without one;
  // changes that landed together get no points in it.
  const joint = steps.some((step) => step.kind === "joint");
  let explained = null;
  if (causeIndex !== -1) explained = steps[causeIndex].d;
  else if (!joint) explained = steps.reduce((sum, step) => sum + step.d, 0);
  const digits = waterfallDigits(delta, explained);
  const total = roundLikeHeadline(delta, digits);
  const shown = roundParts(
    [...steps.map((step) => step.d), restD],
    causeIndex,
    total,
    digits,
  );
  const parts = steps.map((step, i) => {
    const together = step.kind === "joint";
    const ids = idsOf(step);
    return {
      key: `${step.kind}-${i}`,
      kind: step.kind,
      label: isText(step.label) ? step.label : "This change",
      d: step.d,
      shown: shown[i],
      eventIds: ids,
      lanes: lanesOf(together ? step.sources : [step.source]),
      cause: i === causeIndex,
      head: false,
    };
  });
  const head =
    parts.find((part) => part.cause) ??
    parts.find((part) => part.kind === "joint") ??
    parts[0];
  head.head = true;
  const beforeShown = Number(before.toFixed(digits)) + 0;
  const afterShown = Number((beforeShown + total).toFixed(digits)) + 0;
  const columns = [
    {
      key: "before",
      kind: "anchor",
      label: "Before",
      value: before,
      shown: beforeShown,
    },
    ...parts,
  ];
  const rest = shown[steps.length];
  if (rest !== 0) {
    columns.push({
      key: "rest",
      kind: "rest",
      label: "Not explained",
      d: restD,
      shown: rest,
      leads: leadsOf(restRow?.leads),
    });
  }
  columns.push({
    key: "after",
    kind: "anchor",
    label: "After",
    value: after,
    shown: afterShown,
  });
  // The parts are written with the most decimals any of them needs, so
  // they read alike ("−10.45" beside "+0.60"), and whole parts stay whole.
  const partDecimals = Math.max(
    ...shown.map((value) => decimalsUsed(value, digits)),
  );
  return { columns, delta, total, digits, partDecimals, unit };
}

// The cause's points in the last part of a saved headline ("30.2" in
// "Prompt v2.4 · 30.2 of 31 points"): the number that part starts with,
// after any "$", just before " of " or " ms of ".
const HEADLINE_POINTS = /^(\D*)(\d[\d,]*(?:\.\d+)?)(?=(?: ms)? of )/;
const HEADLINE_SEPARATOR = " · ";

/**
 * The saved headline with the cause's points written as the waterfall's
 * bar and the cause row write them (`formatPartSize` at the model's
 * `partDecimals`), so the three read the same string: "10.40 of 9.75
 * points" beside "−10.40", not "10.4". Only that number changes; any "$"
 * in front of it, the total and the words stay as saved. The headline is
 * kept as saved with no cause in the waterfall, or when its number is not
 * the cause's points (more than about 1% off).
 */
export function causeHeadline(headline, model) {
  if (!isText(headline)) return headline;
  const cause = listOf(model?.columns).find((column) => column?.cause);
  if (!cause || !isNumber(cause.d) || !isNumber(cause.shown)) return headline;
  const cut = headline.lastIndexOf(HEADLINE_SEPARATOR);
  const head =
    cut === -1 ? "" : headline.slice(0, cut + HEADLINE_SEPARATOR.length);
  const tail = headline.slice(head.length);
  const match = tail.match(HEADLINE_POINTS);
  if (!match) return headline;
  const [whole, before, written] = match;
  const saved = Number(written.replace(/,/g, ""));
  const point = written.indexOf(".");
  const decimals = point === -1 ? 0 : written.length - point - 1;
  const size = Math.abs(cause.d);
  const slack = Math.max(size * 0.01, 0.5 * 10 ** -decimals) + 1e-9;
  if (!Number.isFinite(saved) || Math.abs(saved - size) > slack) {
    return headline;
  }
  const points = formatPartSize(cause.shown, model.partDecimals);
  return `${head}${before}${points}${tail.slice(whole.length)}`;
}

const DIFF_OPS = { "+": "add", "-": "del", " ": "same" };

function unifiedLines(text) {
  const all = text.split(/\r?\n/);
  // File headers come before the first hunk; a removed line can start
  // with "--", so only those are left out.
  const hunk = all.findIndex((line) => line.startsWith("@@"));
  const body = hunk === -1 ? all : all.slice(hunk);
  return body
    .filter((line) => line && !line.startsWith("@@"))
    .map((line) => ({ op: line[0], text: line.slice(1) }));
}

/**
 * A prompt change's old → new diff as lines `{ op: "add" | "del" | "same",
 * text }`, or [] when there is none to show. Each saved change has a `diff`,
 * null until a collector saves one. Two shapes are read: a list of
 * `{ op, text }` with op "+", "-" or " " (also under `lines`), and unified
 * diff text, without its file and hunk headers. A diff with no added or
 * removed line shows nothing.
 */
export function promptDiffLines(diff) {
  let lines = [];
  if (typeof diff === "string") lines = unifiedLines(diff);
  else {
    const rows = Array.isArray(diff) ? diff : listOf(diff?.lines);
    lines = rows
      .filter((row) => isRow(row) && typeof row.text === "string")
      .map((row) => ({ op: row.op, text: row.text }));
  }
  const shown = lines
    .filter((line) => DIFF_OPS[line.op])
    .map((line) => ({ op: DIFF_OPS[line.op], text: line.text }));
  return shown.some((line) => line.op !== "same") ? shown : [];
}

/**
 * The cause rows under the waterfall, one per measured part in its order:
 * `{ key, kind, label, lanes, eventId, at, shown, cause, comparison,
 * diff }`. Changes that landed together share one row, with no event,
 * comparison or diff of their own.
 */
export function causeRows(result, model = waterfallModel(result)) {
  if (!model) return [];
  return model.columns
    .filter((column) => STEP_KINDS.includes(column.kind))
    .map((column) => {
      const single = column.kind === "step";
      const eventId = single ? (column.eventIds[0] ?? null) : null;
      const event = eventById(result, eventId);
      return {
        key: column.key,
        kind: column.kind,
        label: column.label,
        lanes: column.lanes,
        eventId,
        at: event?.at ?? null,
        shown: column.shown,
        cause: column.cause,
        comparison: comparisonFor(result, eventId),
        diff:
          single && event?.kind === "prompt"
            ? promptDiffLines(event.diff)
            : [],
      };
    });
}

/**
 * A change's tooltip in a row: the source it came from, then when it
 * landed, e.g. "Prompts · Nov 24, 22:10 UTC". "" with neither.
 */
export function sourceTip(lanes, at) {
  const names = listOf(lanes)
    .map((lane) => LANE_LABEL[lane] ?? "")
    .filter(Boolean)
    .join(" + ");
  return [names, formatWhen(at)].filter(Boolean).join(" · ");
}

/**
 * The changes checked and ruled out, one per lane as the strip shows them:
 * `{ lane, eventId, label, at, comparison }`. The comparison, when the run
 * kept one, is the proof: both groups on the same days. The snapshot keeps
 * one row per lane, not a role per change, so a second change ruled out in
 * the same lane is not listed.
 */
export function ruledOutRows(result, sources = stripSources(result)) {
  return sources
    .filter((source) => source.state === STATE.NOT_IT && source.eventId)
    .map((source) => {
      const event = eventById(result, source.eventId);
      return {
        lane: source.lane,
        eventId: source.eventId,
        label: isText(event?.label)
          ? event.label
          : source.word || LANE_LABEL[source.lane],
        at: event?.at ?? null,
        comparison: comparisonFor(result, source.eventId),
      };
    });
}

const ATTRIBUTE_PREFIX = "attr:";
const SERVICE_NAME = "service_name";

/**
 * The span attributes a change in each lane is itself a value of, as the
 * backend lists them: splitting by one would only draw the change again.
 */
export const OWN_ATTRIBUTES = {
  prompt: [
    "gen_ai.prompt.template.name",
    "gen_ai.prompt.template.version",
    "gen_ai.prompt.template.label",
  ],
  model: [
    "llm.model_name",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "llm.request.model",
  ],
};

const WHERE_ROWS = 4;
// Why a split has no rows, when the page says so. A split that does not
// apply (nothing moved, a metric that cannot be split) shows nothing.
const SPLIT_REASONS = {
  unavailable: "Could not be read for this window",
  too_many_segments: "Too many values to split by",
};

/** The segment key in words: "service", or the attribute's own name. */
export function segmentWord(key) {
  if (key === SERVICE_NAME) return "service";
  if (isText(key) && key.startsWith(ATTRIBUTE_PREFIX)) {
    return key.slice(ATTRIBUTE_PREFIX.length);
  }
  return "";
}

/**
 * Where in the traffic the change sits, from the saved split
 * (`result.decompose`): `{ title, by, answer, rows, even, unit }`, or null
 * with nothing to show: no split saved, one that does not apply, or a split
 * by the leading change's own attribute, which the fork chart already
 * draws. A split that could not be read keeps its title, with the reason as
 * the answer and no rows. The rows are the values the split shows, at most
 * four (the backend's Other row is left out): `{ key, label, before, after,
 * change, changeText, n, range, worst }`. Numbers keep the split's own
 * rounding (`digits`, `delta_display`); only an uneven split has a worst
 * row, read from the row's own flag.
 */
export function whereModel(result) {
  const saved = result?.decompose;
  if (!isRow(saved)) return null;
  const key = isText(saved.segment_key) ? saved.segment_key : null;
  const lead = eventById(result, leadEventId(result));
  const own = (OWN_ATTRIBUTES[lead?.kind] ?? []).map(
    (name) => ATTRIBUTE_PREFIX + name,
  );
  if (key && own.includes(key)) return null;
  const split = isRow(saved.split) ? saved.split : null;
  const unit = isText(split?.unit) ? split.unit : unitOf(result);
  const delta = isNumber(split?.delta) ? split.delta : changeOf(result)?.delta;
  const title =
    !isNumber(delta) || delta === 0
      ? "Where it changed"
      : delta < 0
        ? "Where it dropped"
        : "Where it rose";
  const by = segmentWord(key);
  const segments = listOf(split?.segments).filter(
    (row) => isRow(row) && row.kind !== "other",
  );
  if (!segments.length) {
    const reason = SPLIT_REASONS[saved.reason];
    return reason
      ? { title, by, answer: reason, rows: [], even: null, unit }
      : null;
  }
  const digits = Number.isInteger(split.digits)
    ? split.digits
    : partDigits(delta, unit);
  const even = typeof split.even === "boolean" ? split.even : null;
  const rows = segments.slice(0, WHERE_ROWS).map((row, i) => {
    const before = isNumber(row.r0) ? row.r0 : null;
    const after = isNumber(row.r1) ? row.r1 : null;
    const change = isNumber(row.change) ? row.change : null;
    const named =
      row.kind !== "not_set" && row.key !== null && row.key !== undefined
        ? String(row.key)
        : "";
    let changeText = "–";
    if (change !== null) changeText = formatPart(change, unit, digits);
    else if (after !== null && before === null) changeText = "New";
    else if (before !== null && after === null) changeText = "Gone";
    return {
      key: `${row.kind ?? "value"}-${named || i}`,
      label: named.trim() ? named : "Not set",
      before,
      after,
      change,
      changeText,
      n: isNumber(row.n1) ? row.n1 : null,
      range: isNumber(row.range) ? row.range : null,
      worst: even === false && row.worst === true,
    };
  });
  const overall = formatPart(
    isNumber(split.delta_display) ? split.delta_display : delta,
    unit,
    digits,
  );
  const worst = rows.find((row) => row.worst);
  const across = key === SERVICE_NAME ? "services" : "values";
  let answer = `${overall} overall`;
  if (worst) {
    answer = `${worst.label} ${worst.changeText} · overall ${overall}`;
  } else if (even === true) {
    answer = `Even across ${across} · ${overall} overall`;
  }
  return { title, by, answer, rows, even, unit };
}

// ---------------------------------------------------------------- hand-offs

const toIso = (t) => new Date(t).toISOString();

/**
 * The windows an explanation reads, as ISO pairs: `{ window, before,
 * after }`. `window` is the explanation's own; `before` and `after` are the
 * windows of the same length either side of the onset that the split
 * compares (`before` starts no earlier than the window), null without an
 * onset inside the window. Null without a window.
 */
export function changeWindows(explanation) {
  const start = timeOf(explanation?.request?.window?.start);
  const end = timeOf(explanation?.request?.window?.end);
  if (start === null || end === null || end <= start) return null;
  const window = [toIso(start), toIso(end)];
  const result = explanation?.result;
  const onset = changeOf(result) ? timeOf(result.change.onset.t) : null;
  if (onset === null || onset <= start || onset >= end) {
    return { window, before: null, after: null };
  }
  return {
    window,
    before: [toIso(Math.max(start, onset - (end - onset))), toIso(onset)],
    after: [toIso(onset), toIso(end)],
  };
}

// The lanes whose changes split traces: the version or model each ran.
const SPLIT_LANES = ["prompt", "model"];
const OTHER_SIDE = { prompt: "other versions", model: "other models" };

/**
 * The leading change against the rest, `{ lane, value, label }`, for an
 * answer split by version or model; null when the change leading is not a
 * prompt version or a model.
 */
export function versionSplit(result) {
  const event = eventById(result, leadEventId(result));
  const ref = event?.ref;
  if (!event || !SPLIT_LANES.includes(event.kind)) return null;
  if (ref === null || ref === undefined || String(ref) === "") return null;
  return {
    lane: event.kind,
    value: String(ref),
    label: isText(event.label) ? event.label : String(ref),
  };
}

/** The scope in words: "Whole project · Nov 18 – Dec 1". */
export function scopeText(explanation) {
  return ["Whole project", windowLabel(explanation?.request)]
    .filter(Boolean)
    .join(" · ");
}

// The seed both hand-offs share: the explanation's scope (the whole
// project, its window as a custom range), the windows it compares and the
// split by version.
function scopeSeed(explanation) {
  const windows = changeWindows(explanation);
  const scope = explanation?.request?.scope;
  return {
    unit: "traces",
    filters: Array.isArray(scope?.filters) ? scope.filters : [],
    ...(windows ? { dateOption: "Custom", window: windows.window } : {}),
    label: scopeText(explanation),
    source: "Change explanation",
    windows: windows ? { before: windows.before, after: windows.after } : null,
    split: versionSplit(explanation?.result),
  };
}

/**
 * What the hub's Ask opens with for a question about this change: the
 * scope, the question, the windows and the split. The question carries no
 * answer type: Ask's editor sets it, and it can be changed there before it
 * runs. Ask reads the scope and the question; it does not read `windows`
 * or `split` yet.
 */
export function askSeed(explanation, question) {
  return { ...scopeSeed(explanation), questions: [{ question }] };
}

const onsetDay = (result) =>
  changeOf(result) ? dayOf(result.change.onset.t) : "";

/**
 * Suggested questions, `{ key, question }`: what changed around the day the
 * number started to move. The snapshot saves no check to run on each trace,
 * so nothing more is suggested.
 */
export function askQuestions(explanation) {
  const day = onsetDay(explanation?.result);
  return day ? [{ key: "day", question: `What changed around ${day}?` }] : [];
}

/** The question a report from this change starts with. */
export function reportQuestion(explanation) {
  const result = explanation?.result;
  const split = versionSplit(result);
  if (split) {
    const other = OTHER_SIDE[split.lane];
    return `What do traces with ${split.label} do differently from ${other}?`;
  }
  const day = onsetDay(result);
  if (day) return `What changed around ${day}?`;
  return `What changed in ${metricLabel(explanation) || "this number"}?`;
}

/**
 * What the hub's new report opens with: the scope, a starting question,
 * the windows and the split. The report reads the scope and the question.
 */
export function reportSeed(explanation) {
  return { ...scopeSeed(explanation), question: reportQuestion(explanation) };
}

// ---------------------------------------------------------------- words

/**
 * Words the way the page's word budget counts them: whitespace-separated
 * tokens that hold a letter or a digit.
 */
export function countWords(text) {
  return String(text ?? "")
    .split(/\s+/)
    .filter((token) => /[\p{L}\p{N}]/u.test(token)).length;
}
