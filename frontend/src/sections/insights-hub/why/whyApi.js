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

const dayOf = (value) => formatWhen(value).split(",")[0];

/**
 * "Nov 18 – Dec 1" from an explanation's window `{start, end}`, or "". The
 * window's end is exclusive, so its last day is the day of the moment
 * before it.
 */
export function windowText(range) {
  const start = dayOf(range?.start);
  const end = timeOf(range?.end);
  const last = end === null ? "" : dayOf(new Date(end - 1).toISOString());
  return start && last ? `${start} – ${last}` : "";
}

export function unitOf(result) {
  const unit = result?.series?.unit;
  return isText(unit) ? unit : "";
}

function trim(value, digits) {
  return Number(value.toFixed(digits)).toLocaleString("en-US", {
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
