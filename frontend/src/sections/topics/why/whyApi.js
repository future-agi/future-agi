import { useEffect, useRef } from "react";
import {
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath, isContractedApiPath } from "src/api/contracts/api-surface";
import {
  INTERACTIVE_REQUEST_TIMEOUT_MS,
  PROPERTY_CATALOG_LEGACY_PAGE_SIZE,
} from "src/config/runtime_limits";
import { errorStatus } from "src/sections/projects/requestErrors";
import { UNTESTED_CHANGE } from "src/sections/topics/explore/measures";
import { paths } from "src/routes/paths";
import { laneDetail } from "./markedDetail";
const WHY_SEED_SOURCE = "Change explanation";

// The saved change explanation the explainer page shows, and the pure
// readers that turn its snapshot into what the page draws. Every field of
// the snapshot may be missing or null (an older or partial run), so each
// reader falls back to an honest empty answer instead of a made-up one.

// ---------------------------------------------------------------- request

export const whyKeys = {
  explanation: (explanationId) => ["why", "explanation", explanationId],
  // A split read is the same read whenever its body is.
  split: (body) => ["why", "split", body],
  // Every list of a project's releases starts with this key.
  projectMarkers: (projectId) => ["why", "markers", projectId],
  markers: (projectId, recent = false, window = null) => [
    "why",
    "markers",
    projectId,
    recent ? "recent" : "all",
    ...(window ? [window.start, window.end] : []),
  ],
  // The changes marked as expected; under the project's markers key, so a
  // new mark refreshes them with its releases.
  expectedMarkers: (projectId, window = null) => [
    "why",
    "markers",
    projectId,
    "expected",
    ...(window ? [window.start, window.end] : []),
  ],
  promptVersion: (versionId) => ["why", "prompt-version", versionId],
  evalMeasures: (projectId) => ["why", "eval-measures", projectId],
  // Every read of a project's changes summary starts with this key.
  changesSummary: (projectId) => ["why", "changes-summary", projectId],
};

// A run still working: the page polls until it completes or fails.
export const OPEN_STATUSES = ["pending", "running"];
export const POLL_MS = 2000;
// A run mostly finishes within a few seconds: its first reads come sooner,
// so the answer shows when it is ready, not up to POLL_MS later.
export const FIRST_POLL_MS = 700;
export const FIRST_POLLS = 8;
// Refusals that a retry does not change.
const FINAL_ERRORS = new Set([400, 401, 402, 403, 404]);

/** Whether a read refused with this HTTP status can work on a retry. */
export const isFinalError = (status) => FINAL_ERRORS.has(status);

// The code a split read answers with when only its eval is gone from the
// project: the project itself is still there to read.
const EVAL_GONE = "eval_not_found";
const ACCESS_REFUSALS = new Set([402, 403, 404]);

/**
 * Whether a read was refused because the project (or Insights) is out of
 * this person's reach: no access, no licence, or no project. An eval that
 * is gone from a readable project is not such a refusal.
 */
export function isAccessRefusal(error) {
  if (!ACCESS_REFUSALS.has(errorStatus(error))) return false;
  const code = error?.response?.data?.code ?? error?.code;
  return code !== EVAL_GONE;
}

/** How often a finished explanation is read while its re-score runs. */
export const RESCORE_POLL_MS = 15000;

/**
 * The read's refetchInterval while the run is still working: every
 * FIRST_POLL_MS for its first FIRST_POLLS reads, then every POLL_MS; not at
 * all once the read has failed (the page then offers a retry instead). A
 * finished explanation whose re-score still runs is read every
 * RESCORE_POLL_MS until the re-score is done.
 */
export const pollInterval = (query) => {
  if (query?.state?.status === "error") return false;
  if (!OPEN_STATUSES.includes(query?.state?.data?.status)) {
    return query?.state?.data?.rescore?.status === "running"
      ? RESCORE_POLL_MS
      : false;
  }
  const reads = query.state.dataUpdateCount;
  return Number.isFinite(reads) && reads <= FIRST_POLLS
    ? FIRST_POLL_MS
    : POLL_MS;
};

/** The read's retry: twice, except for a refusal a retry does not change. */
export const shouldRetry = (count, error) =>
  !FINAL_ERRORS.has(errorStatus(error)) && count < 2;

/**
 * One explanation: `{status, stage, progress, request, result, …}`. The
 * path is resolved here, inside the read, so a path missing from the
 * generated contract fails the read instead of the page's render.
 */
export async function fetchExplanation(explanationId, signal, config = {}) {
  const response = await axios.get(
    apiPath("/tracer/why/explanations/{explanation_id}/", {
      explanation_id: explanationId,
    }),
    { ...config, signal },
  );
  return withRangeThatSays(response?.data?.result ?? null);
}

/**
 * Reads the project's changes summary again (the Reports badge, the Topics
 * pill) once a run this browser saw working completes: a change counts there
 * once an explanation names it. `runs` is one run or a list of them.
 */
export function useCountsAfterRuns(projectId, runs) {
  const queryClient = useQueryClient();
  const working = useRef(new Set());
  useEffect(() => {
    const rows = [runs].flat().filter((run) => run?.id);
    const idsOf = (list) => list.map((run) => String(run.id));
    const done = idsOf(rows.filter((run) => run.status === "completed"));
    const finished = done.some((id) => working.current.has(id));
    working.current = new Set(
      idsOf(rows.filter((run) => OPEN_STATUSES.includes(run.status))),
    );
    if (!finished || !projectId) return;
    queryClient.invalidateQueries({
      queryKey: whyKeys.changesSummary(projectId),
    });
  }, [projectId, runs, queryClient]);
}

export function useWhyExplanation(explanationId, { enabled = true } = {}) {
  const query = useQuery({
    queryKey: whyKeys.explanation(explanationId),
    queryFn: ({ signal }) => fetchExplanation(explanationId, signal),
    enabled: enabled && Boolean(explanationId),
    refetchInterval: pollInterval,
    refetchOnWindowFocus: false,
    retry: shouldRetry,
    // The page says what went wrong itself ("This explanation is not in
    // …", or an error with a retry): no toast on top of it.
    meta: { errorHandled: true },
  });
  useCountsAfterRuns(query.data?.project_id, query.data);
  return query;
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

// A voice project's model lane holds its speech models too, and is named
// for both, as the design names it there.
export const VOICE_MODEL_LABEL = "Models & speech";

/** A lane's name, for a voice project when `voice`. */
export function laneLabelFor(lane, voice = false) {
  if (voice && lane === "model") return VOICE_MODEL_LABEL;
  return LANE_LABEL[lane] ?? "";
}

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

/**
 * The word in front of a state's group of chips. No change has none, and
 * neither has not connected: each of those chips says "Connect" itself.
 */
export const GROUP_LABEL = {
  [STATE.CAUSE]: "Cause",
  [STATE.PARTLY]: "Part cause",
  [STATE.NOT_IT]: "Not it",
  [STATE.AFTER]: "Came after",
  [STATE.NOT_TESTED]: "Not checked",
  [STATE.NO_CHANGE]: null,
  [STATE.NOT_CONNECTED]: null,
};

/** The word a not-connected chip ends with: what clicking it does. */
export const CONNECT_WORD = "Connect";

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

/**
 * A change the run found in the days, which fits by its timing and which no
 * comparison settled: it was looked at, so it never reads "Not checked", the
 * word for a source that could not be read.
 */
export const POSSIBLE = "Possible";
/**
 * The same of a number that did not really change: there is nothing it could
 * be the cause of, only that it was made in these days.
 */
export const IN_THESE_DAYS = "In these days";

/**
 * A state's word; `named` when it is of a change the run names, `unreal` when
 * the run found no real change in the number.
 */
export const stateWord = (state, named = false, unreal = false) => {
  if (!named || state !== STATE.NOT_TESTED) return STATE_WORD[state];
  return unreal ? IN_THESE_DAYS : POSSIBLE;
};

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

// The server ends such a change's words with ", not checked".
const OPEN_TAIL = /, not checked$/;
const openWords = (word, named) => (named ? word.replace(OPEN_TAIL, "") : word);

// A release marker's origin as the server saves it.
const MARKED_RELEASE = "from release markers";
// How a release marker was recorded, as the agent lane saves it.
const SENT_WORDS = { api: "sent from CI", ui: "from marked changes" };

/**
 * Where a change came from, as the page writes it: a release CI sent reads
 * "sent from CI" and one marked by hand "from marked changes", as the
 * design names them; every other origin as saved ("from Prompts", "from
 * span attribute model"). "" without one.
 */
export function originText(event) {
  const origin = isText(event?.origin) ? event.origin : "";
  if (event?.kind === "agent" && origin === MARKED_RELEASE) {
    return SENT_WORDS[event.sent] ?? origin;
  }
  return origin;
}

/**
 * A chip's accessible name: the word it shows first (so a voice command
 * that says it matches), the lane's full name when that is not the same
 * word, then the state, e.g. "KB (Knowledge base), Not connected". A voice
 * project's model lane is named for its speech models too. `named` and
 * `unreal` as stateWord takes them.
 */
export function chipName(
  lane,
  state,
  voice = false,
  named = false,
  unreal = false,
) {
  const word = LANE_WORD[lane] ?? String(lane);
  const label = laneLabelFor(lane, voice) || word;
  const name = label.startsWith(word) ? label : `${word} (${label})`;
  const said = stateWord(state, named, unreal);
  return said ? `${name}, ${said}` : name;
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
 * was not checked, so it never shows as "no change". Each is `unreal` where
 * the run found no real change in the number.
 */
export function stripSources(result) {
  const unreal = result?.verdict?.kind === "noise";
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
    const eventId = isText(row?.event_id) ? row.event_id : null;
    return {
      lane,
      state,
      word: isText(row?.word) ? openWords(row.word, eventId !== null) : "",
      reason: isText(row?.reason) ? row.reason : null,
      origin: isText(row?.origin) ? row.origin : "",
      eventId,
      index,
      ...(unreal && { unreal }),
    };
  }).sort(
    (a, b) =>
      STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state) ||
      // Of the open ones, those with a change found come first.
      (a.state === STATE.NOT_TESTED
        ? Number(a.eventId === null) - Number(b.eventId === null)
        : 0) ||
      a.index - b.index,
  );
}

/**
 * Consecutive chips of one state, each group once with its label: "Possible"
 * for the open ones with a change found ("In these days" where the number did
 * not really change), apart from those that could not be read ("Not checked").
 */
export function groupSources(sources) {
  const groups = [];
  sources.forEach((source) => {
    const possible =
      source.state === STATE.NOT_TESTED && isText(source.eventId);
    const label = possible
      ? stateWord(source.state, true, source.unreal)
      : GROUP_LABEL[source.state];
    const last = groups[groups.length - 1];
    if (last && last.state === source.state && last.label === label)
      last.sources.push(source);
    else groups.push({ state: source.state, label, sources: [source] });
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

// The check the server names when it re-scores old sessions instead.
const RESCORED_CHECK = "Re-scored old sessions";
// The check the server names first for normal ups and downs.
const OUTSIDE_RANGE_CHECK = "Outside the normal range";
// Its name in the ⓘ when the number stayed inside (the design's words).
const INSIDE_RANGE_CHECK = "Inside normal range";

// A check's name in the ⓘ, which no first-time reader can take for a
// control: "Timing fits", "Same-day check", "Re-scored old sessions",
// "Replay agrees" or "Replay not run".
function checkName(check) {
  if (check.id === "timing") {
    if (check.label !== OUTSIDE_RANGE_CHECK) return "Timing fits";
    // A number that stayed inside its range is named by where it is, as
    // the design's checkLabel does, so the row never reads "Outside the
    // normal range · It stays within its normal range".
    return check.state === "pass" ? OUTSIDE_RANGE_CHECK : INSIDE_RANGE_CHECK;
  }
  if (check.id === "same_days") {
    return check.label === RESCORED_CHECK ? RESCORED_CHECK : "Same-day check";
  }
  if (check.id === "replay") {
    if (check.state === "pass") return "Replay agrees";
    if (check.state === "fail") return "Replay disagrees";
    return "Replay not run";
  }
  return isText(check.label) ? check.label : "";
}

/**
 * The check rows the headline's ⓘ lists, each with its mark: `[{ id,
 * label, state, text }]`, `state` "pass", "fail" or "not_run" (an empty
 * circle). Checks that could not apply or are not available are left out,
 * and so is the timing row for normal ups and downs, which have no start.
 */
export function howChecks(result) {
  const kind = result?.verdict?.kind;
  const mix = mixCheck(result);
  const rows = shownChecks(result)
    // Normal ups and downs have no start: their first check is whether the
    // number left its normal range, as the design's row, not timing.
    .filter(
      (check) =>
        !(
          kind === "noise" &&
          check.id === "timing" &&
          check.label !== OUTSIDE_RANGE_CHECK
        ),
    )
    // A new kind of request's split stands in for the same-days check.
    .filter((check) => !(mix && check.id === "same_days"))
    .map((check) => ({
      id: check.id,
      label: checkName(check),
      state: ["pass", "fail"].includes(check.state) ? check.state : "not_run",
      text: isText(check.text) ? heldCheckText(check.text, result) : "",
    }));
  if (!mix) return rows;
  const at = rows.findIndex((row) => row.id === "timing") + 1;
  return [...rows.slice(0, at), mix, ...rows.slice(at)];
}

// The server writes a noise check's normal range as two bare numbers
// ("-20.34 to 22.69"), from the band before it is held to what the unit
// can read.
// A comma inside a number only ever groups three digits, so a comma after
// the range ("5,207, but…") is not taken into it.
const BARE_NUMBER = String.raw`[-−]?\d+(?:,\d{3})*(?:\.\d+)?`;
const BARE_RANGE = new RegExp(`${BARE_NUMBER} to ${BARE_NUMBER}`);

// A normal-ups-and-downs check's text with its range as the tile and the
// band read it: held to what the unit can read and in the unit ("$0–
// $22.69", "85%–87%"), never a negative cost or count. Any other text is
// kept as the server wrote it.
function heldCheckText(text, result) {
  const band = result?.change?.normal_band;
  if (result?.verdict?.kind !== "noise") return text;
  if (!isNumber(band?.lo) || !isNumber(band?.hi) || !BARE_RANGE.test(text)) {
    return text;
  }
  const unit = unitOf(result);
  const held = heldRange(band.lo, band.hi, unit, seriesValues(result));
  return text.replace(BARE_RANGE, rangeText(held.lo, held.hi, unit));
}

// The check of a number over every topic that moved with who was asking,
// as the design's "New vs same requests" row: the part new kinds of
// request carry and the part the topics already asked carry, from the
// split the run kept ("New topics −2.5, the same topics −1.9"). Null on any
// other verdict.
function mixCheck(result) {
  const mix = mixOf(result);
  if (!mix) return null;
  const unit = unitOf(result);
  const digits = partDigits(mix.new_part + mix.same_part, unit);
  const part = (value) => formatPart(value, unit, digits);
  return {
    id: "same_days",
    label: "New vs same requests",
    state: "pass",
    text: `New topics ${part(mix.new_part)}, the same topics ${part(mix.same_part)}.`,
  };
}

/**
 * The ⓘ's last line: how much the run read. "7 sources checked · 11
 * changes in 14 days · 3 near when it started." Sources are the lanes that
 * were connected; the changes are the snapshot's, over the request's
 * window; those near the start fit by timing. Normal ups and downs have no
 * start, so they leave that out. "" when the snapshot has no lanes.
 */
export function checkedFooter(explanation) {
  const result = explanation?.result;
  if (!Array.isArray(result?.sources) || !result.sources.length) return "";
  const isRead = (source) => source.state !== STATE.NOT_CONNECTED;
  const read = stripSources(result).filter(isRead).length;
  const events = Array.isArray(result?.events) ? result.events.length : 0;
  const range = explanation?.request?.window ?? {};
  // The days the chart draws: the UTC days from its first point to its
  // last, both counted (a window can start before the number has any, and
  // end on a day still filling). With no point, the window's days.
  const times = listOf(result?.series?.points)
    .map((point) => timeOf(point?.t))
    .filter((t) => t !== null)
    .sort((a, b) => a - b);
  const dayMs = 24 * HOUR_MS;
  const start = timeOf(range.start);
  const end = timeOf(range.end);
  let days = null;
  if (times.length) {
    days = Math.floor(times.at(-1) / dayMs) - Math.floor(times[0] / dayMs) + 1;
  } else if (start !== null && end !== null && end > start) {
    days = Math.round((end - start) / dayMs);
  }
  const plural = (n) => (n === 1 ? "" : "s");
  const span = days ? ` in ${days} day${plural(days)}` : "";
  const parts = [
    `${read} source${plural(read)} checked`,
    `${events} change${plural(events)}${span}`,
  ];
  if (result?.verdict?.kind !== "noise" && changeOf(result)) {
    const near = timingFits(result, range.bucket).length;
    parts.push(`${near} near when it started`);
  }
  return `${parts.join(" · ")}.`;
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
 * What the sessions that had a change are called: its label, or for a model
 * that took another's place, which is named by both ("gpt-4o → gpt-5.1"),
 * the new model alone ("openai/gpt-5.1"). "" with no name.
 */
export function groupNameOf(event) {
  const replaced = isText(event?.diff?.replaces) && isText(event?.ref);
  const name = replaced ? event.ref : event?.label;
  return isText(name) ? name.trim() : "";
}

/**
 * The same-days comparison for a change, when both sides carry a value:
 * `{ withValue, withoutValue, withCi, withoutCi, withN, withoutN, effect,
 * reweighted, balanced }`. `effect` is the gap inside each day and
 * `reweighted` the gap inside each day and mix of what else the traces ran.
 * `balanced` is false when the two groups ran on different mixes (the
 * ranges then describe the reweighted gap), true when they are alike, and
 * null when that was not checked or the groups are too small to tell.
 */
export function comparisonFor(result, eventId) {
  const cmp = eventId ? result?.comparisons?.[eventId] : null;
  const got = cmp?.with;
  const other = cmp?.without;
  if (!isNumber(got?.value) || !isNumber(other?.value)) return null;
  const balanced = cmp.balance?.balanced;
  return {
    withValue: got.value,
    withoutValue: other.value,
    withCi: isNumber(got.ci) ? got.ci : null,
    withoutCi: isNumber(other.ci) ? other.ci : null,
    withN: isNumber(got.n) ? got.n : null,
    withoutN: isNumber(other.n) ? other.n : null,
    effect: isNumber(cmp.effect) ? cmp.effect : null,
    reweighted: isNumber(cmp.reweighted_effect) ? cmp.reweighted_effect : null,
    balanced: typeof balanced === "boolean" ? balanced : null,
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

// `fixed` keeps the trailing zeros, so numbers read at the same decimals.
function trim(value, digits, fixed = false) {
  return Number(value.toFixed(digits)).toLocaleString("en-US", {
    minimumFractionDigits: fixed ? digits : 0,
    maximumFractionDigits: digits,
  });
}

// The decimals a value is written with in its unit.
function unitDigits(value, unit) {
  if (unit === "ms") return 0;
  if (unit === "USD") return Math.abs(value) >= 1 ? 2 : 3;
  return Math.abs(value) < 10 ? 1 : 0;
}

// `value` in its unit, its size written by `write`. A negative value takes
// a true minus sign ("−4,668", "−$20.34"), never a hyphen, in every unit.
function inUnit(value, unit, write) {
  const size = write(Math.abs(value));
  // A value that rounds to zero is written without a sign.
  const sign = value < 0 && /[1-9]/.test(size) ? "−" : "";
  if (unit === "%") return `${sign}${size}%`;
  if (unit === "ms") return `${sign}${size} ms`;
  if (unit === "USD") return `${sign}$${size}`;
  return `${sign}${size}`;
}

// What a number can be, by its unit; "score" is the user sentiment, 1 to 5.
// A unit that is not listed can go below zero.
const UNIT_LIMITS = {
  "%": [0, 100],
  ms: [0, Infinity],
  USD: [0, Infinity],
  spans: [0, Infinity],
  count: [0, Infinity],
  score: [1, 5],
};

/** The values of the result's own line. */
const seriesValues = (result) =>
  listOf(result?.series?.points).map((point) => point?.value);

/**
 * A normal range `{ lo, hi }` held to what the unit can read: never below
 * zero, and a rate never above 100. The range is the mean ± 2 sd of the
 * days before, so a small, noisy number reaches past them; explanations
 * saved before the server held it still carry such a range. The number's
 * own `values` past a limit move it (an eval's score can be below 0% or
 * above 100%).
 */
export function heldRange(lo, hi, unit, values = []) {
  const limits = UNIT_LIMITS[unit];
  if (!limits) return { lo, hi };
  const seen = values.filter(isNumber);
  return {
    lo: isNumber(lo) ? Math.max(lo, Math.min(limits[0], ...seen)) : lo,
    hi: isNumber(hi) ? Math.min(hi, Math.max(limits[1], ...seen)) : hi,
  };
}

// A rate's normal range this wide, in points of 100, holds nearly any value
// (the server's WIDE_RANGE).
const WIDE_RANGE = 75;
const NO_RANGE = { lo: null, hi: null, method: "none" };

/**
 * An explanation as the pages read it: one saved with a rate's normal range
 * that says nothing ("3.6% to 100%") reads as the server saves such a run
 * now, with no range, no chance of noise worked out from it, and `wide` for
 * why there is none. Any other is returned as it is.
 */
export function withRangeThatSays(explanation) {
  const result = explanation?.result;
  const band = result?.change?.normal_band;
  if (unitOf(result) !== "%" || !isNumber(band?.lo) || !isNumber(band?.hi)) {
    return explanation;
  }
  const { lo, hi } = heldRange(band.lo, band.hi, "%");
  if (hi - lo < WIDE_RANGE) return explanation;
  const change = { ...result.change, normal_band: NO_RANGE, wide: true };
  const read = { ...result, change };
  if (result.verdict?.kind === "noise") {
    read.odds = null;
    read.verdict = {
      ...result.verdict,
      headline: NOISE_HEADLINE,
      sentence:
        "It swings too widely to have a normal range, and no lasting change stands out.",
    };
  }
  return { ...explanation, result: read };
}

// A rate read from fewer rows than this says little: one session is 0% or
// 100% (the server's FEW_ROWS).
export const FEW_ROWS = 5;

/**
 * Whether a point of a daily rate was read from too few rows to be drawn as
 * that day's level. Any other unit's day is what it is, however few.
 */
export const isThinDay = (point, unit) =>
  unit === "%" && isNumber(point?.n) && point.n < FEW_ROWS;

/**
 * A range in the unit: "85%–87%", or "−4 to 5" when it starts below zero,
 * so a minus sign beside a dash never reads as one range.
 */
export function rangeText(lo, hi, unit) {
  const joint = isNumber(lo) && lo < 0 ? " to " : "–";
  return `${formatValue(lo, unit)}${joint}${formatValue(hi, unit)}`;
}

/**
 * A value in the metric's unit: "61%", "1,240 ms", "$0.042", "120", at the
 * unit's own decimals or at `digits` decimals when given.
 */
export function formatValue(value, unit, digits = null) {
  if (!isNumber(value)) return "–";
  // Past the decimals a number can be written to, it is written as stored.
  if (digits > 20) return inUnit(value, unit, (n) => String(n));
  const places = digits ?? unitDigits(value, unit);
  return inUnit(value, unit, (n) => trim(n, places));
}

// Two measurements closer than this share of the larger one are the same
// value: the gap is float noise, not a change.
const SAME_SHARE = 1e-9;

/** Whether two measurements are the same value, read from the numbers. */
export const sameValue = (a, b) =>
  Math.abs(a - b) <= SAME_SHARE * Math.max(Math.abs(a), Math.abs(b));

// The fewest decimals that show a number's first digit: 0 for 31, 2 for
// 0.04, 6 for 0.000002.
const leadDigits = (value) =>
  value === 0 ? 0 : Math.max(0, -Math.floor(Math.log10(Math.abs(value))));

/**
 * Two levels of one measure, `[beforeText, afterText]`, written together at
 * one number of decimals: the unit's own, or more when a level that is not 0
 * would read as 0 or the gap between them would not show. So $0.000049 and
 * $0.000051 read "$0.000049" and "$0.000051", never "$0" and "$0.0001", and
 * the two read alike only when they are the same value.
 */
export function formatPair(before, after, unit) {
  if (!isNumber(before) || !isNumber(after) || sameValue(before, after)) {
    return [formatValue(before, unit), formatValue(after, unit)];
  }
  let digits = Math.max(
    unitDigits(before, unit),
    unitDigits(after, unit),
    leadDigits(before),
    leadDigits(after),
    leadDigits(after - before),
  );
  // Rounding can still meet at a boundary; one more decimal parts them.
  while (
    digits <= 20 &&
    formatValue(before, unit, digits) === formatValue(after, unit, digits)
  ) {
    digits += 1;
  }
  return [formatValue(before, unit, digits), formatValue(after, unit, digits)];
}

/**
 * The title's change chip: an arrow and the size, "↓31" for a rate (its
 * points are what the chip beside "61%" means), "↑880 ms" or "↑$0.015"
 * in any other unit.
 */
export function deltaChip(delta, unit) {
  if (!isNumber(delta)) return "–";
  const arrow = delta < 0 ? "↓" : "↑";
  if (unit === "%") {
    const size = Math.abs(delta);
    return `${arrow}${trim(size, size < 10 ? 1 : 0)}`;
  }
  return `${arrow}${formatAmount(delta, unit)}`;
}

// A rate that moved this many points or more, between levels of at least
// this much, is written in whole points everywhere on its page: the
// design's one rounding rule per story (its whole-point stories).
const WHOLE_POINTS = 10;

/**
 * A rate's change in whole points, as its page writes it: the two levels'
 * whole percents apart, so "92%" to "61%" is 31 points, not the 31.5
 * between 92.1% and 60.6%. The title's chip, a card's, the waterfall's ends
 * and parts and "overall" then all add up. Null for any other unit, a move
 * under 10 points, or a level under 10%, which is written with a tenth.
 */
export function wholePoints(before, after, unit) {
  if (unit !== "%" || !isNumber(before) || !isNumber(after)) return null;
  if (Math.abs(after - before) < WHOLE_POINTS) return null;
  if (Math.min(Math.abs(before), Math.abs(after)) < WHOLE_POINTS) return null;
  return Math.round(after) - Math.round(before);
}

/**
 * A rate's change as its two levels are written: in whole points where
 * `wholePoints` is, else to the tenth. 75.16% to 70.03% reads "75.2%" and
 * "70.0%", so its change is 5.2 points, not the 5.1 between the two. Null for
 * any other unit, and where a tenth can't show the two levels: they are the
 * same at it, or one that is not 0 reads 0.
 */
export function writtenPoints(before, after, unit) {
  const whole = wholePoints(before, after, unit);
  if (whole !== null) return whole;
  if (unit !== "%" || !isNumber(before) || !isNumber(after)) return null;
  const [was, now] = [before, after].map((level) => Number(level.toFixed(1)));
  if ((before && !was) || (after && !now)) return null;
  return Number((now - was).toFixed(1)) || null;
}

/**
 * The two levels of a change, `[beforeText, afterText]`, as `writtenPoints`
 * reads them: a rate that moved less than whole points tell has a tenth on
 * both, "75.2%" and "70.0%", or on none, "92%" and "85%". Any other two are
 * written as `formatPair` writes them, also a rate a tenth can't show.
 */
export function changePair(before, after, unit) {
  const pair = formatPair(before, after, unit);
  if (wholePoints(before, after, unit) !== null) return pair;
  if (writtenPoints(before, after, unit) === null) return pair;
  const tenths = [before, after].map((level) => level.toFixed(1));
  if (tenths.every((text) => text.endsWith(".0"))) return pair;
  return tenths.map((text) => inUnit(Number(text), unit, () => text));
}

/** The chip beside a change's level (`deltaChip`), by its written points. */
export function changeChip({ before, after, delta }, unit) {
  const points = writtenPoints(before, after, unit);
  if (points === null) return deltaChip(delta, unit);
  return `${points < 0 ? "↓" : "↑"}${trim(Math.abs(points), 1)}`;
}

// A split's own reading of a change within this many points of the title's
// is the same change, read again over the same days.
const SAME_CHANGE_POINTS = 1;

/** A change without its sign: "31 points", "120 ms", "$0.015". */
export function formatAmount(amount, unit) {
  if (!isNumber(amount)) return "–";
  const size = Math.abs(amount);
  if (unit === "%") return `${trim(size, size < 10 ? 1 : 0)} points`;
  // A change too small for the unit's decimals still shows its first digit.
  const digits = Math.max(unitDigits(size, unit), leadDigits(size));
  return formatValue(size, unit, digits);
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

/**
 * Whether the run holds two stretches of a topic's days against each other,
 * as its page does ("vs the previous 7 days"): each level then counts its
 * sessions (`n`), and the change's time is only where the later one starts.
 */
export function comparesStretches(result) {
  return isNumber(result?.change?.segments?.[0]?.n);
}

/**
 * The levels of two stretches of a topic's days whose gap is no real change,
 * `{ before, after, delta }` as changeOf writes one: the page still shows
 * them, in grey. Null for a real change, two groups, or a level not read.
 */
export function chanceChangeOf(result) {
  if (!comparesStretches(result) || !result.change.is_noise) return null;
  const [was, now] = result.change.segments;
  if (isText(was.group) || !isNumber(was.mean) || !isNumber(now?.mean)) {
    return null;
  }
  return { before: was.mean, after: now.mean, delta: now.mean - was.mean };
}

/**
 * Whether nothing tested the change against chance: money, time or a score
 * over two stretches of a topic's days, which is explained for its size
 * alone. Its numbers take no colour, as on the topic's page.
 */
export function untestedChange(result) {
  if (!comparesStretches(result) || unitOf(result) === "%") return false;
  return !isText(result.change.segments[0].group) && changeOf(result) !== null;
}

const HOUR_MS = 60 * 60 * 1000;
// How long after the onset the backend compares the two groups.
export const COMPARE_AFTER_MS = 7 * 24 * HOUR_MS;
// The backend keeps a change only once it reaches this share of an hour.
const MIN_SHARE = 0.05;
// The rollout is reached at the first hour this close to its peak share.
const REACHED = 0.9;

/**
 * The rollout band from the change's hourly ramp, or null: from its first
 * hour to the first hour at or near its peak share, labelled with the peak.
 * The ramp runs to the window's end with 0 for hours without the change, so
 * a rolled-back change ends at 0; the peak is read up to `until` only.
 */
export function rolloutOf(ramp, until) {
  const hours = (Array.isArray(ramp) ? ramp : [])
    .map((r) => ({ t: timeOf(r?.t), share: r?.share }))
    .filter((r) => r.t !== null && isNumber(r.share))
    .sort((a, b) => a.t - b.t);
  const compared = hours.filter((r) => r.t <= until);
  if (!compared.length) return null;
  const peak = Math.max(...compared.map((r) => r.share));
  if (peak < MIN_SHARE) return null;
  const reached = compared.find((r) => r.share >= peak * REACHED);
  const from = compared[0].t;
  // A change at its peak in its first hour still gets that hour's width.
  const to = Math.max(reached.t, from + HOUR_MS);
  return { from, to, share: settledShare(compared) ?? peak };
}

// The hours of a UTC day a settled share is read from.
const SETTLED_MIN_HOURS = 12;

// Where the rollout settled: the mean share of the last UTC day with
// SETTLED_MIN_HOURS hours or more, as the readout's day-by-day share reads
// it (one busy hour's 91% is not where a rollout settled at 87%). Null
// without such a day, or one under MIN_SHARE (a change rolled back), whose
// label keeps the peak it reached.
function settledShare(hours) {
  const days = new Map();
  hours.forEach(({ t, share }) => {
    const day = Math.floor(t / (24 * HOUR_MS));
    days.set(day, [...(days.get(day) ?? []), share]);
  });
  const full = [...days.entries()]
    .filter(([, shares]) => shares.length >= SETTLED_MIN_HOURS)
    .sort(([a], [b]) => b - a);
  if (!full.length) return null;
  const [, shares] = full[0];
  const mean = shares.reduce((sum, s) => sum + s, 0) / shares.length;
  return mean >= MIN_SHARE ? mean : null;
}

/**
 * A change's rollout over the days the run compared, `{ from, to, share }`,
 * or null without an onset, a series point or a real share. The waterfall
 * reads the share over the whole comparison; with `until`, the peak is read
 * only up to that time, so a chart that ends there labels a share it shows.
 */
export function rolloutFor(result, eventId, until = Infinity) {
  const event = eventById(result, eventId);
  if (!event || !changeOf(result)) return null;
  const onset = timeOf(result.change.onset.t);
  const points = Array.isArray(result?.series?.points)
    ? result.series.points
    : [];
  const plotted = points.some(
    (point) => isNumber(point?.value) && timeOf(point?.t) !== null,
  );
  if (onset === null || !plotted) return null;
  return rolloutOf(event.ramp, Math.min(until, onset + COMPARE_AFTER_MS));
}

/** "84% rolled out". */
export const rolloutText = (share) => `${Math.round(share * 100)}% rolled out`;

/**
 * How far a change had rolled out over the compared days, for the
 * waterfall's note: its rollout's peak share, or, for a change whose lane
 * kept no rollout (a prompt version read from live spans), the share of
 * the compared sessions that had it. Null with neither, or under MIN_SHARE.
 */
export function rolloutShare(result, eventId) {
  const ramp = rolloutFor(result, eventId)?.share;
  if (isNumber(ramp)) return ramp;
  const share = eventId ? result?.comparisons?.[eventId]?.share : null;
  return isNumber(share) && share >= MIN_SHARE && share <= 1 ? share : null;
}

const DAY_MS = 24 * HOUR_MS;
// The dose chart needs this many days of the rollout, each at a different
// share, to draw a line.
export const DOSE_MIN_DAYS = 3;
// Daily shares closer than this count as the same share.
const DOSE_SHARE_STEP = 0.05;

// How many different shares `xs` holds: from the lowest up, a share counts
// once it is a step above the last one counted.
function shareLevels(xs) {
  let levels = 0;
  let last = -Infinity;
  [...xs]
    .sort((a, b) => a - b)
    .forEach((x) => {
      // The small allowance keeps float noise from hiding a full step.
      if (x - last < DOSE_SHARE_STEP - 1e-9) return;
      levels += 1;
      last = x;
    });
  return levels;
}

const utcDay = (t) => Math.floor(t / DAY_MS) * DAY_MS;
const hourOf = (t) => Math.floor(t / HOUR_MS) * HOUR_MS;

// How a day's value comes from its hourly points, by what the metric counts:
// a total per bucket (cost, span count) as its mean per hour, the basis the
// waterfall reads it on; a percentile only from a single point, since
// hourly percentiles do not average into a daily one; any other rate as the
// mean weighted by the points' counts.
const PER_BUCKET_TOTALS = new Set(["cost", "span_count"]);
const PERCENTILES = new Set(["latency_p50", "latency_p95"]);

function dayValue(list, metric) {
  if (!list.length) return null;
  const system = metric?.type === "system_metric";
  if (system && PERCENTILES.has(metric.id)) {
    return list.length === 1 ? list[0].value : null;
  }
  const weighted =
    !(system && PER_BUCKET_TOTALS.has(metric.id)) &&
    list.every((p) => isNumber(p.n) && p.n > 0);
  const weight = (p) => (weighted ? p.n : 1);
  const total = list.reduce((sum, p) => sum + weight(p), 0);
  return list.reduce((sum, p) => sum + p.value * weight(p), 0) / total;
}

// The series' bucket: the request's, or for an older request, hourly when
// two points are less than a day apart.
function bucketOf(request, times) {
  const asked = request?.window?.bucket;
  if (asked === "hour" || asked === "day") return asked;
  const sorted = [...times].sort((a, b) => a - b);
  return sorted.some((t, i) => i > 0 && t - sorted[i - 1] < DAY_MS)
    ? "hour"
    : "day";
}

/**
 * The days the dose chart can place, oldest first: `[{ t, x, y, gradual }]`.
 * `x` is the day's mean hourly rollout and `y` the metric over the same
 * hours. The ramp has a row for each hour the change's lane saw traffic from
 * the change's first hour on; an hour before that, inside the window the run
 * read, ran without the change (0). An hour after it with no row had no
 * traffic and an hour outside that window is not known: neither is counted.
 * With hourly points a day reads the hours whose share is known; a daily
 * point holds its whole UTC day, so it is placed only when the whole day
 * lies inside that window. `gradual` is a day that ran most of its hours at
 * a share between none and all of the traffic.
 */
function doseDays(result, event, request) {
  const ramp = new Map();
  listOf(event?.ramp).forEach((row) => {
    const t = timeOf(row?.t);
    if (t === null || !isNumber(row?.share)) return;
    ramp.set(hourOf(t), Math.min(1, Math.max(0, row.share)));
  });
  if (!ramp.size) return [];
  const first = Math.min(...ramp.keys());
  // Where shares are known: the request's window and the span the lanes
  // were read over, when the snapshot keeps it.
  const edges = [request?.window, result?.events_window].map((range) => ({
    start: timeOf(range?.start),
    end: timeOf(range?.end),
  }));
  const from = Math.max(...edges.map((edge) => edge.start ?? -Infinity));
  const to = Math.min(...edges.map((edge) => edge.end ?? Infinity));
  const shareAt = (hour) => {
    if (hour < from || hour + HOUR_MS > to) return null;
    if (ramp.has(hour)) return ramp.get(hour);
    return hour < first ? 0 : null;
  };
  const points = result?.series?.points;
  const times = listOf(points)
    .map((point) => timeOf(point?.t))
    .filter((t) => t !== null);
  const hourly = bucketOf(request, times) === "hour";
  // The shares known for a point at `t`: its own hour's, or for a daily
  // point each known hour of a day that lies wholly inside the window.
  const sharesOf = (t) => {
    if (hourly) {
      const share = shareAt(hourOf(t));
      return share === null ? [] : [share];
    }
    const start = utcDay(t);
    if (start < from || start + DAY_MS > to) return [];
    const shares = [];
    for (let hour = start; hour < start + DAY_MS; hour += HOUR_MS) {
      const share = shareAt(hour);
      if (share !== null) shares.push(share);
    }
    return shares;
  };
  const days = new Map();
  listOf(points).forEach((point) => {
    const t = timeOf(point?.t);
    if (t === null || !isNumber(point?.value)) return;
    const shares = sharesOf(t);
    if (!shares.length) return;
    const day = utcDay(t);
    const entry = days.get(day) ?? { shares: [], values: [] };
    entry.shares.push(...shares);
    entry.values.push({ value: point.value, n: point.n });
    days.set(day, entry);
  });
  const placed = [];
  days.forEach(({ shares, values }, day) => {
    const y = dayValue(values, request?.metric);
    if (y === null) return;
    const x = shares.reduce((sum, share) => sum + share, 0) / shares.length;
    const between = shares.filter(
      (share) => share >= MIN_SHARE && share <= 1 - MIN_SHARE,
    ).length;
    placed.push({ t: day, x, y, gradual: between * 2 > shares.length });
  });
  return placed.sort((p, q) => p.t - q.t);
}

/**
 * The dose chart's dots, oldest first: `[{ t, x, y }]`, the days of
 * doseDays the change ran on (days at 0, as after a rollback, are left out).
 * None at all unless one of them ran mostly part of the way rolled out: a
 * change switched on at once, or on and then off, has no such day.
 */
function dosePoints(result, event, request) {
  const ran = doseDays(result, event, request).filter((day) => day.x > 0);
  if (!ran.some((day) => day.gradual)) return [];
  return ran.map(({ t, x, y }) => ({ t, x, y }));
}

/**
 * The least-squares line through `{ x, y }` points: `{ a, b }`, y = a + b·x.
 * A slope within the float error of its own sum is 0: three days at 0, 30
 * and 0 on shares evenly apart have no slope, whatever the sum's last bit.
 */
export function fitLine(points) {
  const n = points.length;
  const mx = points.reduce((sum, p) => sum + p.x, 0) / n;
  const my = points.reduce((sum, p) => sum + p.y, 0) / n;
  const sxx = points.reduce((sum, p) => sum + (p.x - mx) ** 2, 0);
  const terms = points.map((p) => (p.x - mx) * (p.y - my));
  const sxy = terms.reduce((sum, term) => sum + term, 0);
  const error = 1e-9 * terms.reduce((sum, term) => sum + Math.abs(term), 0);
  const b = sxx > 0 && Math.abs(sxy) > error ? sxy / sxx : 0;
  return { a: my - b * mx, b };
}

// The dose chart says the number follows the rollout only when the fitted
// line holds at least this share of the days' spread (its R²).
const FOLLOWS_FIT = 0.8;

/** The share of the points' spread the line y = a + b·x holds (R²). */
export function fitShare(points, a, b) {
  if (points.length < 2) return 0;
  const mean = points.reduce((sum, p) => sum + p.y, 0) / points.length;
  const total = points.reduce((sum, p) => sum + (p.y - mean) ** 2, 0);
  if (!(total > 0)) return 0;
  const left = points.reduce((sum, p) => sum + (p.y - (a + b * p.x)) ** 2, 0);
  return 1 - left / total;
}

const TICK_STEPS = [1, 2, 2.5, 5, 10, 20, 25, 50, 100];

/**
 * Three evenly spaced round ticks that cover `lo`–`hi`: `[t0, t1, t2]`, with
 * the smallest round step that reaches.
 */
export function niceTicks(lo, hi) {
  const raw = (hi - lo) / 2 || Math.abs(hi) || 1;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const steps = TICK_STEPS.map((k) => k * mag).filter((k) => k >= raw);
  const step =
    steps.find((k) => Math.floor(lo / k) * k + 2 * k >= hi - 1e-9) ??
    steps[steps.length - 1];
  const first = Math.floor(lo / step) * step;
  // `toPrecision` drops float noise; `+ 0` turns a negative zero into zero.
  const tick = (i) => Number((first + i * step).toPrecision(12)) + 0;
  return [tick(0), tick(1), tick(2)];
}

// The most decimals a small slope is written with.
const SLOPE_MAX_DIGITS = 12;

/**
 * Whether the metric followed the change's rollout, day by day: `{ title,
 * slopeText, sign, points, a, b, minX, maxX, bracket, unit }`, or null with
 * no dots (see dosePoints: `x` is a day's mean hourly rollout, not its share
 * of the requests, and `y` the metric over the same hours; `request` gives
 * the bucket, window and metric) or fewer than three at different shares.
 * The line is the least-squares fit, y = a + b·x; `sign` is its own way, never
 * rounded, the title names the fitted line, and a small slope keeps the
 * digits that show it in `slopeText`. `bracket` is the
 * waterfall's "not explained" part, `{ from, to, text }` from Before, drawn
 * beside the line's start: the part that would be left at full rollout. It
 * is null when the waterfall has none or the change is not the cause.
 */
export function doseModel(
  result,
  eventId,
  model = waterfallModel(result),
  request = null,
) {
  const event = eventById(result, eventId);
  const points = dosePoints(result, event, request);
  const xs = points.map((p) => p.x);
  if (shareLevels(xs) < DOSE_MIN_DAYS) return null;
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const fit = fitLine(points);
  // The line runs between the same-days check's two levels where the run
  // kept them, as the design draws it (from the runs without the change to
  // the runs with it), so its ends and slope say what the check above says;
  // else it is the least-squares line through the days.
  const levels = comparedLevels(result, eventId);
  const { a, b } = levels
    ? { a: levels.without, b: levels.with - levels.without }
    : fit;
  const unit = unitOf(result);
  const perTen = b / 10;
  const digits = partDigits(perTen, unit);
  const sign = Math.sign(perTen) + 0;
  const part = formatPart(
    perTen,
    unit,
    sign === 0
      ? digits
      : Math.max(digits, Math.min(leadDigits(perTen), SLOPE_MAX_DIGITS)),
  );
  const amount = unit === "%" ? `${part} points` : part;
  // The design's words, "Drop follows rollout", only where the days sit
  // close to the line drawn; else the line is named for what it is: a fit
  // through the days, or the line between the check's two levels.
  const follows = sign !== 0 && fitShare(points, a, b) >= FOLLOWS_FIT;
  const line = levels ? "Line" : "Fitted line";
  let title = `Flat ${line.toLowerCase()}`;
  if (sign < 0) title = follows ? "Drop follows rollout" : `${line} falls`;
  else if (sign > 0) {
    title = follows ? "Rise follows rollout" : `${line} rises`;
  }
  // The change by its short name, as the design writes it: "v2.4".
  const name = groupNameOf(event).replace(/^Prompt\s+/i, "");
  const before = model?.columns?.find((column) => column.key === "before");
  const rest = model?.columns?.find((column) => column.kind === "rest");
  const own = model?.columns?.find(
    (column) => column.kind === "step" && column.eventIds?.[0] === eventId,
  );
  const bracket =
    before && rest && own?.cause
      ? {
          from: before.shown,
          to: before.shown + rest.shown,
          text: formatPart(rest.shown, model.unit, model.digits),
        }
      : null;
  return {
    title,
    slopeText: name
      ? `Each 10% on ${name} · ${amount}`
      : `Each 10% more · ${amount}`,
    sign,
    points,
    a,
    b,
    minX,
    maxX,
    bracket,
    unit,
    fromCheck: Boolean(levels),
    ends: sign === 0 ? null : doseEnds(name, a, a + b, unit),
  };
}

/**
 * The same-days check's two levels for a change, `{ with, without }`, as
 * the check's sentence writes them ("With it 51% vs without 92%"); null
 * where the run kept no comparison with both.
 */
function comparedLevels(result, eventId) {
  const cmp = result?.comparisons?.[eventId];
  const got = cmp?.with?.value;
  const other = cmp?.without?.value;
  return isNumber(got) && isNumber(other)
    ? { with: got, without: other }
    : null;
}

// Units the dose axis writes as a word, once, on its top tick: the line's
// end labels leave them out, as the ticks do.
const WORD_UNITS = new Set(["ms", "spans", "count", "score"]);

/**
 * The fitted line's two ends as the design labels them, within the card's
 * word cap: at 0% the level of the runs on other versions ("Others 91%"),
 * at 100% everything on the change ("All on v2.4 55%"). A fit that runs
 * past what the metric can be reads at the edge it can reach: 0, or 100 for
 * a percentage. A flat line has no ends to name.
 */
function doseEnds(name, start, end, unit) {
  const possible = (value) =>
    unit === "%" ? Math.min(100, Math.max(0, value)) : Math.max(0, value);
  const write = (value) =>
    formatValue(possible(value), WORD_UNITS.has(unit) ? "" : unit);
  return {
    start: `Others ${write(start)}`,
    end: `All on ${name || "it"} ${write(end)}`,
  };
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
  if (
    metric?.type === "topic_measure" &&
    typeof metric.higher_is_better === "boolean"
  )
    return metric.higher_is_better ? delta < 0 : delta > 0;
  if (metric?.type === "eval_metric") return delta < 0;
  if (WORSE_WHEN_UP.has(metric?.id)) return delta > 0;
  return null;
}

// "PASS_FAIL" as the server saves an eval's output type; older spellings
// ("Pass/Fail", "pass_fail") read the same.
const isPassFail = (output) =>
  isText(output) &&
  output.toUpperCase().replace(/[\s/-]+/g, "_") === "PASS_FAIL";

/**
 * Which way is worse, for choosing the page's action: as changeIsWorse,
 * except that an eval is known to be worse when it falls only for a pass
 * rate whose verdict is not reversed. A score can be better high or low,
 * and the snapshot does not say which, so its direction is null; so is a
 * reversed eval's.
 */
export function actionWorse(request, delta) {
  const metric = request?.metric;
  if (
    metric?.type === "eval_metric" &&
    (!isPassFail(metric.output) || metric.reverse_output)
  ) {
    return null;
  }
  return changeIsWorse(request, delta);
}

// System metrics whose saved label is a word the page does not show ("p95").
const METRIC_LABEL = {
  latency_p50: "latency (typical)",
  latency_p95: "latency (slowest 1 in 20)",
};

// A topic's own measure, the one Topics names by the topic alone, and its
// name as the Topics pages write it.
const TOPIC_OWN_MEASURE = "resolution_rate";
const TOPIC_OWN_WORD = "Resolution rate";

// Scope's "All topics": a topic measure read over every topic of its lens,
// a lens and no topic (and no saved report).
export const ALL_TOPICS = "All topics";

/** Whether a metric is a topic measure over every topic of its lens. */
export function isAllTopicsMetric(metric) {
  return (
    metric?.type === "topic_measure" &&
    !isText(metric.topic_id) &&
    !isText(metric.run_id) &&
    isText(metric.lens)
  );
}

/**
 * A topic's measure by its own name, e.g. "Escalation rate": as the request
 * keeps it, or for a request that does not, the topic's own measure as
 * Topics names it. "" for any other number, or a measure nothing names.
 */
export function topicMeasureName(request) {
  const metric = request?.metric;
  if (metric?.type !== "topic_measure") return "";
  if (isText(metric.measure_label)) return metric.measure_label.trim();
  return metric.id === TOPIC_OWN_MEASURE ? TOPIC_OWN_WORD : "";
}

// A system metric that is a total for each bucket of its series is named
// with what each total is for, or its amounts are of nobody knows what.
const TOTAL_LABEL = { cost: "cost", span_count: "span count" };

/**
 * The measure in the page's words: the request's label, or the
 * explanation's, with the system metrics the page names itself mapped to
 * that name ("cost per hour" on an hourly series). A topic's own measure is
 * named by its topic, as Topics names it ("Why did Refund status drop?"):
 * the page, its card and what Share copies ask the same question. Another
 * measure of a topic keeps its saved label, the topic and the measure
 * ("Refund status · Escalation rate"), so two measures of one topic read
 * apart. "" with none of these.
 */
export function metricLabel(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "system_metric" && METRIC_LABEL[metric.id]) {
    return METRIC_LABEL[metric.id];
  }
  const { bucket } = explanation?.request?.window ?? explanation?.window ?? {};
  if (metric?.type === "system_metric" && TOTAL_LABEL[metric.id]) {
    const total = TOTAL_LABEL[metric.id];
    return ["hour", "day"].includes(bucket) ? `${total} per ${bucket}` : total;
  }
  // A measure over every topic is named by the measure alone, as the
  // design asks it ("Why did Resolution rate drop?").
  if (isAllTopicsMetric(metric) && topicMeasureName({ metric })) {
    return topicMeasureName({ metric });
  }
  const topic =
    metric?.type === "topic_measure" && isText(metric.name)
      ? metric.name.trim()
      : "";
  if (topic && metric.id === TOPIC_OWN_MEASURE) return topic;
  if (isText(explanation?.request?.label)) return explanation.request.label;
  if (isText(explanation?.label)) return explanation.label;
  // No saved label: the topic and its measure, as the label is written.
  const measure = topic ? topicMeasureName({ metric }) : "";
  return measure ? `${topic} · ${measure}` : topic;
}

// A group comparison: the number on one group of sessions against another
// over the same days ("Spanish vs English"), instead of the days after a
// change against the days before. The request keeps `compare: { mode:
// "groups" }` and its `split`, `{ key, a, b }`: an attribute and two of its
// values, `a` the group asked about and `b` the one it is held against. The
// change reads `b`'s level as `before` and `a`'s as `after`. The design
// writes such a comparison with "vs".
export const COMPARE_GROUPS = "groups";

/**
 * The two groups of a group comparison, `{ a, b, key }`: the group asked
 * about ("Spanish"), the group it is held against ("English") and the
 * attribute they differ by ("attr:language"); null for any other
 * explanation.
 */
export function compareGroups(explanation) {
  const request = explanation?.request;
  const split = request?.split;
  if (request?.compare?.mode !== COMPARE_GROUPS || !isRow(split)) return null;
  const a = textOf(split.a);
  const b = textOf(split.b);
  return a && b ? { a, b, key: textOf(split.key) } : null;
}

/**
 * A group comparison's two groups as its result reads them, `{ a, b }`,
 * each `{ value, level, n }`: group `a` the one asked about, `b` the one it
 * is held against. Null for any other result. Its onset is only where the
 * window's points start, not a time anything changed.
 */
export function resultGroups(result) {
  const found = result?.change?.groups;
  return isRow(found) && isRow(found.a) && isRow(found.b) ? found : null;
}

/**
 * When the number started to move: the onset's time, or null with none or
 * for a group comparison (resultGroups), which compares groups over the
 * same days and has no time anything changed.
 */
export function onsetTime(result) {
  if (resultGroups(result)) return null;
  return timeOf(result?.change?.onset?.t);
}

/**
 * Whether Compare can ask `explanation`'s number as two groups: a system
 * metric, split by a span attribute, or a live topic's measure, split by a
 * session attribute. An eval, an Ask answer and a saved report cannot be.
 */
export function canCompareGroups(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "system_metric") return true;
  return metric?.type === "topic_measure" && !isText(metric.run_id);
}

/**
 * The split key an attribute typed into Compare names: "language" is the
 * attribute "attr:language"; "attr:language" and "service_name" stay as
 * typed. "" for nothing typed.
 */
export function groupKey(text) {
  const key = textOf(text);
  if (!key || key === "service_name" || key.startsWith("attr:")) return key;
  return `attr:${key}`;
}

/**
 * `body`, a request that asks a question again (Compare's "When it
 * started"), as a group comparison of `a` against `b`, two values of the
 * attribute `key` ("attr:language"). A scope's filters stay, except one on
 * the same key; a release, a split day and a topic's live filters go, as
 * the server refuses them with groups. Null without two different groups.
 */
export function groupsRequest(body, { key, a, b } = {}) {
  const [one, other] = [textOf(a), textOf(b)];
  if (!body || !textOf(key) || !one || !other) return null;
  if (one.toLowerCase() === other.toLowerCase()) return null;
  const asked = {
    ...body,
    compare: COMPARE_GROUPS,
    split: { key: textOf(key), a: one, b: other },
  };
  delete asked.marker_id;
  delete asked.split_at;
  delete asked.topic_filters;
  delete asked.filters_from;
  const filters = listOf(body.scope?.filters).filter(
    (item) => isRow(item) && item.key !== asked.split.key,
  );
  if (filters.length) asked.scope = { filters };
  else delete asked.scope;
  return asked;
}

/**
 * The two sides of a group comparison as the design writes them, each
 * group with the days both were read over: `{ before, after }`, e.g.
 * "English sessions, Nov 25 – Dec 1" and "Spanish sessions, Nov 25 –
 * Dec 1". A topic's groups are sessions; any other number's are named
 * alone. Null for any other explanation.
 */
export function groupSides(explanation) {
  const groups = compareGroups(explanation);
  if (!groups) return null;
  const metric = explanation?.request?.metric ?? explanation?.metric;
  const unit = metric?.type === "topic_measure" ? " sessions" : "";
  const days = windowLabel(explanation?.request);
  const side = (name) => `${name}${unit}${days ? `, ${days}` : ""}`;
  return { before: side(groups.b), after: side(groups.a) };
}

/**
 * The page title: the question, with the level before and after when
 * something moved, e.g. "Why did error rate rise from 2.1% to 35%?". A
 * group comparison asks about the gap: "Why is Refund status lower on
 * Spanish than on English?".
 */
export function questionOf(explanation) {
  const result = explanation?.result;
  const change = changeOf(result);
  const groups = compareGroups(explanation);
  if (groups && change) {
    const label = metricLabel(explanation) || "this number";
    const side = change.delta < 0 ? "lower" : "higher";
    return `Why is ${label} ${side} on ${groups.a} than on ${groups.b}?`;
  }
  if (groups && result?.change) {
    // Read, and no real gap between them.
    const label = metricLabel(explanation) || "this number";
    return `Is ${label} different on ${groups.a} and ${groups.b}?`;
  }
  if (!change) return shortQuestionOf(explanation);
  const label = metricLabel(explanation) || "this number";
  const unit = unitOf(result);
  const verb = change.delta < 0 ? "drop" : "rise";
  const [before, after] = changePair(change.before, change.after, unit);
  return `Why did ${label} ${verb} from ${before} to ${after}?`;
}

/**
 * The question without its levels, as a hand-off names the explanation it
 * came from: "Why did error rate rise?", "Did error rate change?" when
 * nothing moved, or "Why did error rate change?" before it was read.
 */
export function shortQuestionOf(explanation) {
  const label = metricLabel(explanation) || "this number";
  const result = explanation?.result;
  const change = changeOf(result);
  const groups = compareGroups(explanation);
  if (groups && change) {
    return `Why is ${label} ${change.delta < 0 ? "lower" : "higher"} on ${groups.a}?`;
  }
  // No real gap: the question names both groups, as one alone would not
  // say what it was held against.
  if (groups && result?.change) {
    return `Is ${label} different on ${groups.a} and ${groups.b}?`;
  }
  if (change) return `Why did ${label} ${change.delta < 0 ? "drop" : "rise"}?`;
  // The change point ran and found nothing that moved.
  if (result?.change) return `Did ${label} change?`;
  return `Why did ${label} change?`;
}

/**
 * "Nov 18 – Dec 1" from the explanation's window, or "". The window's end
 * is exclusive, so its last day is the day of the moment before it.
 */
export function windowLabel(request) {
  return windowText(request?.window);
}

const dayOfTime = (t) => formatWhen(new Date(t).toISOString()).split(",")[0];

/**
 * The days from one time to another, both included: "Nov 25–Dec 1",
 * "Nov 18–24" within one month, or "Nov 24" within one day. "" when either
 * is missing or they are out of order.
 */
export function dayRange(first, last) {
  if (!isNumber(first) || !isNumber(last) || last < first) return "";
  const from = dayOfTime(first);
  const to = dayOfTime(last);
  if (from === to) return from;
  const [toMonth, toDay] = to.split(" ");
  return `${from}–${from.split(" ")[0] === toMonth ? toDay : to}`;
}

/**
 * The days on either side of the change, the same two stretches the before
 * and after levels are read from: `{ before, after, from }`, e.g.
 * "Nov 18–24", "Nov 25–Dec 1" and when it changed. The after days start
 * on the first whole day from the after side's first point on, unless that
 * leaves none. A comparison around a release starts them on the day of
 * that first point, the first whole bucket after the release: by the hour
 * the release's own day, by the day the day after it (the day the release
 * landed in holds both sides and is left out). A stretch's end is its last
 * point; the window's end is exclusive. Null when nothing moved or the
 * snapshot holds no times for them. A daily chart draws the change on the
 * first of these after days (dailyOnset).
 */
export function changeDayWindows(explanation) {
  const result = explanation?.result;
  if (!changeOf(result)) return null;
  if (compareGroups(explanation)) {
    // Two groups read over the same days: both sides are the window, and
    // nothing changed at a time.
    const days = windowLabel(explanation?.request);
    return days ? { before: days, after: days, from: "" } : null;
  }
  return daysOfSides(explanation);
}

function daysOfSides(explanation) {
  const result = explanation.result;
  const segments = Array.isArray(result.change.segments)
    ? result.change.segments
    : [];
  const [beforeSide, afterSide] = segments;
  const windowEnd = timeOf(explanation?.request?.window?.end);
  let afterLast = timeOf(afterSide?.end);
  if (afterLast !== null && windowEnd !== null) {
    afterLast = Math.min(afterLast, windowEnd - 1);
  }
  const afterStart = timeOf(afterSide?.start);
  let afterFirst = afterStart;
  if (afterStart !== null && !comparedRelease(explanation)) {
    const nextDay = Math.ceil(afterStart / DAY_MS) * DAY_MS;
    if (afterLast !== null && nextDay <= afterLast) afterFirst = nextDay;
  }
  const before = dayRange(timeOf(beforeSide?.start), timeOf(beforeSide?.end));
  const after = dayRange(afterFirst, afterLast);
  if (!before || !after) return null;
  // A release can land between two points: the onset is its own time.
  const from =
    formatWhen(result.change.onset?.t) || formatWhen(afterSide.start);
  return { before, after, from };
}

/**
 * Where a daily chart draws the change, in ms: the UTC midnight its after
 * days start at, so the line's step, the levels and the day Compare names
 * ("When it started: Nov 25") meet. That is the day of the after side's
 * first point, as changeDayWindows reads it: the run's own split, a
 * comparison around a release included. A snapshot that does not say
 * where its after side starts is drawn on the midnight nearest the onset,
 * so a day goes with the side it mostly holds: a change late on Nov 24
 * shows from Nov 25, one early on Nov 25 from Nov 25 too. Null when
 * nothing moved or the onset has no time.
 */
export function dailyOnset(result) {
  if (!changeOf(result)) return null;
  const found = timeOf(result.change.onset.t);
  if (found === null) return null;
  const afterSide = Array.isArray(result.change.segments)
    ? result.change.segments[1]
    : null;
  const start = timeOf(afterSide?.start);
  if (start === null) return Math.round(found / DAY_MS) * DAY_MS;
  const day = Math.floor(start / DAY_MS) * DAY_MS;
  if (day === start) return start;
  // As changeDayWindows: the next midnight, unless no point is left after
  // it, then the first point's own day.
  const last = timeOf(afterSide?.end);
  return last !== null && day + DAY_MS > last ? day : day + DAY_MS;
}

/**
 * The delta badge's hover text: the level before and after, then the two
 * stretches, e.g. "92% → 61% · Before Nov 18–24 · After Nov 25–Dec 1".
 * "" when nothing moved and no two stretches were read.
 */
export function deltaTip(explanation) {
  const result = explanation?.result;
  const chance = chanceChangeOf(result);
  const change = changeOf(result) ?? chance;
  if (!change) return "";
  const unit = unitOf(result);
  const sides = groupSides(explanation);
  if (sides) {
    // The group held against, then the group asked about, same days, as
    // the design writes it: "90% vs 55% · English sessions, Dec 6 – 19 vs
    // Spanish sessions, Dec 6 – 19".
    const pair = changePair(change.before, change.after, unit).join(" vs ");
    return `${pair} · ${sides.before} vs ${sides.after}`;
  }
  const levels = changePair(change.before, change.after, unit).join(" → ");
  const windows = chance
    ? daysOfSides(explanation)
    : changeDayWindows(explanation);
  return [
    levels,
    windows && `Before ${windows.before} · After ${windows.after}`,
    untestedChange(result) && UNTESTED_CHANGE,
  ]
    .filter(Boolean)
    .join(" · ");
}

// ---------------------------------------------------------------- headline

/** The eyebrow over the headline, by the snapshot's family. */
export const FAMILY_WORD = {
  agent: "Your agent changed",
  users: "Your users changed",
  measurement: "How it's measured changed",
  noise: "Normal ups and downs",
};

/** The family's eyebrow, or "" for a snapshot with no family. */
export const familyWord = (result) => FAMILY_WORD[result?.family] ?? "";

// The numbers the server ends a cause or part-cause headline with.
const POINTS_TAIL = /^(.+?) · ([\d.,]+) of ([\d.,]+) points$/;
// What a group comparison's headline can rule out before its cause.
const RULED_OUT_LEAD = /^Not the prompt\. /;
// "mix": a new kind of request carried most of a number over every topic.
const SHARE_VERDICTS = new Set(["cause", "partial", "mix"]);
const toNumber = (text) => Number(String(text).replace(/,/g, ""));

// The server's headline for normal ups and downs, which the page words as
// the design does.
const NOISE_HEADLINE = "Not a real change";
const INSIDE_RANGE = "Inside the normal range";
/** Normal ups and downs of a rate too wide-ranging to have a range. */
export const NO_LASTING_CHANGE = "No lasting change";
const NOT_SURE = "Not sure yet";
// A change new kinds of requests caused, as the headline names it.
const NEW_REQUEST = "New request: ";

// A change fits by timing when it lands at most this long before the onset
// (the backend's FIT_BEFORE), or inside the onset's own bucket.
const FIT_BEFORE_MS = 3 * 24 * HOUR_MS;

/**
 * The changes in the snapshot that fit by timing: those that landed at most
 * three days before the onset, or inside the onset's own hour (or day, for
 * a daily `bucket`), as the run reads them.
 */
export function timingFits(result, bucket = null) {
  const onset = timeOf(result?.change?.onset?.t);
  if (onset === null) return [];
  const step = bucket === "day" ? 24 * HOUR_MS : HOUR_MS;
  const end = Math.floor(onset / step) * step + step;
  const events = Array.isArray(result?.events) ? result.events : [];
  return events.filter((event) => {
    const at = timeOf(event?.at);
    return at !== null && at >= onset - FIT_BEFORE_MS && at < end;
  });
}

// The whole change for changes that landed together: "−31 points" for a
// rate, else as a share of the level before ("+22%").
function togetherAmount(result) {
  const change = changeOf(result);
  if (!change) return "";
  const unit = unitOf(result);
  if (unit === "%") {
    const sign = change.delta < 0 ? "−" : "+";
    const points = writtenPoints(change.before, change.after, unit);
    return `${sign}${formatAmount(points ?? change.delta, unit)}`;
  }
  if (!isNumber(change.before) || change.before === 0) return "";
  return formatPercentChange(change.delta / Math.abs(change.before));
}

// The headline of a verdict that names no single cause, as the design
// words it, or null to keep the server's.
function designHeadline(result, text, bucket) {
  const kind = result?.verdict?.kind;
  // Only a run that read a normal range can say the number sits inside it.
  const band = result?.change?.normal_band;
  if (
    kind === "noise" &&
    text === NOISE_HEADLINE &&
    isNumber(band?.lo) &&
    isNumber(band?.hi)
  ) {
    return INSIDE_RANGE;
  }
  if (kind === "noise" && text === NOISE_HEADLINE && result?.change?.wide) {
    return NO_LASTING_CHANGE;
  }
  if ((kind === "unknown" || kind === "timing") && text === NOT_SURE) {
    // Between two stretches of days a change anywhere in them can count, so
    // those just before the later one say nothing; the sentence has the rest.
    if (comparesStretches(result)) return null;
    // Changes that fit by timing only: no same-days comparison read them.
    const unread = (event) => !comparisonFor(result, event?.id);
    const n = timingFits(result, bucket).filter(unread).length;
    if (!n) return null;
    return `${NOT_SURE} · ${n} change${n === 1 ? " fits" : "s fit"} by timing`;
  }
  if (kind === "overlap") {
    const steps = Array.isArray(result?.waterfall) ? result.waterfall : [];
    const joint = steps.find((step) => step?.kind === "joint");
    const amount = togetherAmount(result);
    if (!isText(joint?.label) || !amount) return null;
    return `${joint.label.trim()} · ${amount} together`;
  }
  return null;
}

/**
 * The headline as the page shows it: `{ text, points }`. A cause or part
 * causes read as their share of the change, "Prompt v2.4 · explains 97%",
 * and their points ("30 of 31 points") move to the ⓘ; one new kinds of
 * requests caused starts "New request: ". Normal ups and downs read
 * "Inside the normal range", or "No lasting change" with no range that says
 * anything; "Not sure yet" counts the changes that fit by
 * timing ("Not sure yet · 2 changes fit by timing"); changes that landed
 * together are named with the change they made together ("Prompt v5.1 +
 * Long-run routing · +22% together"). Any other headline shows as the
 * server wrote it, and a missing one as "No verdict" (a completed snapshot
 * is final, so it is not "yet"). `bucket` is the request's ("hour" or
 * "day"), for which changes fit by timing.
 */
export function headlineOf(result, bucket = null) {
  const verdict = result?.verdict;
  if (!isText(verdict?.headline)) return { text: "No verdict", points: null };
  const text = verdict.headline.trim();
  const worded = designHeadline(result, text, bucket);
  if (worded) return { text: worded, points: null };
  const match = SHARE_VERDICTS.has(verdict.kind)
    ? POINTS_TAIL.exec(text)
    : null;
  if (!match) return { text, points: null };
  const part = Math.abs(toNumber(match[2]));
  const whole = Math.abs(toNumber(match[3]));
  if (!isNumber(part) || !isNumber(whole) || whole === 0) {
    return { text, points: null };
  }
  const share = Math.min(100, Math.round((part / whole) * 100));
  const prefix = result?.family === "users" ? NEW_REQUEST : "";
  return {
    text: `${prefix}${match[1]} · explains ${share}%`,
    points: `${match[2]} of ${match[3]} points`,
  };
}

/**
 * The change a cause or part-cause verdict names, in the strip's words:
 * `{ role, name }`, e.g. "Cause" and "Prompt v2.4" from the headline
 * "Prompt v2.4 · 31 of 31 points", or else the name of the change that
 * leads. A new kind of request is named as the headline names it, "New
 * request: Cancel subscription", since the card's eyebrow only says "Your
 * users changed". Null for any other verdict, or with no name to give.
 */
export function verdictCause(result) {
  const verdict = result?.verdict;
  if (!SHARE_VERDICTS.has(verdict?.kind)) return null;
  const match = isText(verdict.headline)
    ? POINTS_TAIL.exec(verdict.headline.trim())
    : null;
  const lead = eventById(result, leadEventId(result));
  const name = match ? match[1] : lead?.label;
  if (!isText(name)) return null;
  // A new kind of request that carried most of the number is its cause, as
  // the design's card says.
  const state = verdict.kind === "partial" ? STATE.PARTLY : STATE.CAUSE;
  // A group comparison's headline can open with what it rules out ("Not
  // the prompt. Spanish on Model m-new"); the cause is what follows.
  const named = name.trim().replace(RULED_OUT_LEAD, "");
  const prefix =
    result?.family === "users" && !named.startsWith(NEW_REQUEST)
      ? NEW_REQUEST
      : "";
  return { role: GROUP_LABEL[state], name: `${prefix}${named}` };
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
      tip: "When these numbers are from",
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

// Each tile's ⓘ names the method the run used, then what the number means.
// The same-days pair test: the gap between sessions with and without the
// change on the same days, against both groups' 95% ranges.
const PAIR_TIP =
  "Pair test: sessions with and without the change on the same days. How often chance alone would make a gap this big.";
const PAIR_RANGE_TIP =
  "From both groups' 95% ranges: where the real gap most likely sits, 95 times in 100.";
// Normal ups and downs: the last point against the normal range.
const BAND_ODDS_TIP =
  "Day-to-day wobble: how far the last point sits from the middle of its normal range, and how often ordinary days land that far.";
const BAND_TIP = {
  same_weekday_4w:
    "Day-to-day wobble: the same weekday and hour over the 4 weeks before, ± 2 standard deviations.",
  before_change:
    "Day-to-day wobble: every point before it, ± 2 standard deviations.",
};
const BAND_TIP_ANY = "Where this number sits on ordinary days.";
// Changes that landed together have no groups to pair, so the move itself
// is tested against the ups and downs before it.
const STEP_TIP =
  "Step test: the move against the day-to-day wobble before it. How often normal ups and downs alone would make a step this big.";
// A re-scored eval: the same runs scored by both versions, so the runs that
// flipped are tested (whyRescore.signOdds names how many each way).
const SIGN_RANGE_TIP =
  "Share of re-scored runs that got worse, 95% range: where the real share most likely sits, 95 times in 100.";

/**
 * The two "how sure" tiles from `result.odds`: the chance of noise, and the
 * likely range of the gap (or, with no change, the normal range). Each
 * tile's tooltip names the method behind it: the pair test on the same
 * days, the step test against the wobble before, the sign test on the runs
 * a re-scored eval flipped, or the normal range. No odds, no tiles: nothing
 * is shown that the run did not measure.
 */
export function oddsTiles(result) {
  const odds = result?.odds;
  if (!odds || typeof odds !== "object") return [];
  const unit = unitOf(result);
  const band = isNumber(odds.lo) && isNumber(odds.hi);
  const sign = odds.method === "sign";
  const tiles = [];
  if (isText(odds.bucket)) {
    // Changes that landed together have no pair: the step itself is tested.
    let tooltip = PAIR_TIP;
    if (band) tooltip = BAND_ODDS_TIP;
    else if (sign && isText(odds.tip)) tooltip = odds.tip;
    else if (result?.verdict?.kind === "overlap") tooltip = STEP_TIP;
    tiles.push({
      key: "noise",
      value: odds.bucket,
      label: "Chance of noise",
      tooltip,
    });
  }
  if (isNumber(odds.range)) {
    tiles.push({
      key: "range",
      value: `±${formatAmount(odds.range, unit)}`,
      label: "Likely range",
      tooltip: sign ? SIGN_RANGE_TIP : PAIR_RANGE_TIP,
    });
  } else if (band) {
    const method = result?.change?.normal_band?.method;
    const { lo, hi } = heldRange(
      odds.lo,
      odds.hi,
      unit,
      seriesValues(result),
    );
    tiles.push({
      key: "range",
      value: rangeText(lo, hi, unit),
      label: "Normal range",
      tooltip: BAND_TIP[method] ?? BAND_TIP_ANY,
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

/**
 * A level in its unit at `digits` decimals: "92.4%", "1,240 ms". With `fixed`
 * its trailing zeros stay: "70.0%".
 */
export function formatLevel(value, unit, digits, fixed = false) {
  if (!isNumber(value)) return "–";
  const rounded = Number(value.toFixed(digits));
  const sign = rounded < 0 ? "−" : "";
  const size = trim(Math.abs(rounded), digits, fixed);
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
// The decimals a rate's waterfall is written with, as its title writes a
// move under 10 points.
const RATE_DECIMALS = 1;

/**
 * The decimals a rate split by kind of request writes its levels with, so
 * the what-if ("Same requests 73.2%") reads as its waterfall does ("75.2%
 * → 70.1%"): one, or none when the rate moved 10 points or more and the
 * page writes whole points. A change a tenth can't show (0.04% to 0.31%)
 * takes the waterfall's own decimals. Null for any other unit, which keeps
 * its own.
 */
export function mixLevelDigits(result) {
  if (unitOf(result) !== "%") return null;
  const change = changeOf(result);
  if (!change) return RATE_DECIMALS;
  const { before, after, delta } = change;
  if (wholePoints(before, after, "%") !== null) return 0;
  if (writtenPoints(before, after, "%") !== null) return RATE_DECIMALS;
  return waterfallModel(result)?.digits ?? waterfallDigits(delta, null);
}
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
 * partDecimals, fixedLevels, unit, written }`, or null with no measured part
 * (a verdict on timing alone, or nothing that moved) or no Before. The
 * columns are Before, one per measured part (changes that landed together
 * share one), what is not explained, and After: `{ key, kind, label,
 * value | d, shown, eventIds, lanes, cause, head, rollout, leads }`.
 * `rollout` is the cause's peak share as the fork chart reads it, null on
 * every other column.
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
 * when it rounds to nothing. A rate is written as the title writes it
 * instead (`written`), in whole points or in tenths (`writtenPoints`): its
 * ends are the title's levels, `total` is their gap and every part shares
 * the rounding. `head` marks the one column that carries colour: the
 * cause, else the changes that landed together, else the largest part.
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
  // A rate reads as its title does, its ends the levels the title writes:
  // in whole points when it moved 10 or more ("92% → −30 → −1 → 61%"), else
  // in the title's tenths ("75.2% −3.0 −2.2 +0.1 70.1%" beside "↓5.1").
  const points = writtenPoints(before, after, unit);
  let digits = waterfallDigits(delta, explained);
  if (points !== null) {
    digits = wholePoints(before, after, unit) !== null ? 0 : RATE_DECIMALS;
  }
  const total = points ?? roundLikeHeadline(delta, digits);
  // There every part, the cause too, shares the rounding, so a cause of
  // −31.5 in a 31-point change reads −31, not −32 beside a "+1" not
  // explained; the headline's points follow the bar (causeHeadline).
  const shown = roundParts(
    [...steps.map((step) => step.d), restD],
    points === null ? causeIndex : -1,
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
      rollout: i === causeIndex ? rolloutShare(result, causeId) : null,
      // A topic's own saved explanation of the same number, when it has one.
      explanationId: isText(step.explanation_id) ? step.explanation_id : null,
    };
  });
  const head =
    parts.find((part) => part.cause) ??
    parts.find((part) => part.kind === "joint") ??
    parts[0];
  head.head = true;
  const beforeShown = Number(before.toFixed(digits)) + 0;
  const afterShown = Number((beforeShown + total).toFixed(digits)) + 0;
  // A group comparison names its ends by the groups ("English",
  // "Spanish"), as the design's waterfall does, never Before and After.
  const endLabel = (row, fallback) =>
    isText(row?.group) && isText(row?.label) ? row.label.trim() : fallback;
  const lastAnchor = anchors.length > 1 ? anchors[anchors.length - 1] : null;
  const columns = [
    {
      key: "before",
      kind: "anchor",
      label: endLabel(anchors[0], "Before"),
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
      // A split by kind of request names its rest "Other topics".
      label: isText(restRow?.label) ? restRow.label : "Not explained",
      d: restD,
      shown: rest,
      leads: leadsOf(restRow?.leads),
    });
  }
  columns.push({
    key: "after",
    kind: "anchor",
    label: endLabel(lastAnchor, "After"),
    value: after,
    shown: afterShown,
  });
  // The parts are written with the most decimals any of them needs, so
  // they read alike ("−10.45" beside "+0.60"), and whole parts stay whole.
  const partDecimals = Math.max(
    ...shown.map((value) => decimalsUsed(value, digits)),
  );
  return {
    columns,
    delta,
    total,
    digits,
    partDecimals,
    // In tenths both levels keep theirs, "75.2%" beside "70.0%", unless
    // neither has one: "92%" beside "85%" (`changePair`).
    fixedLevels:
      points !== null &&
      !(Number.isInteger(beforeShown) && Number.isInteger(afterShown)),
    unit,
    written: points !== null,
  };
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
 * points" beside "−10.40", not "10.4". Only that number changes, and of a
 * rate the total, to the change its title writes; any "$" in front of it
 * and the words stay as saved. The headline is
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
  let rest = tail.slice(whole.length);
  // The change it is out of is a rate's as the title and the waterfall
  // write it: "30 of 31 points", not "30 of 31.5", and "4.0 of 5.2 points".
  if (model.written && isNumber(model.total)) {
    rest = rest.replace(
      /^( of )[\d.,]+/,
      `$1${formatPartSize(model.total, model.partDecimals)}`,
    );
  }
  return `${head}${before}${points}${rest}`;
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
  const shown = bySentences(
    lines
      .filter((line) => DIFF_OPS[line.op])
      .map((line) => ({ op: DIFF_OPS[line.op], text: line.text })),
  );
  return shown.some((line) => line.op !== "same") ? shown : [];
}

// Where one sentence ends and the next starts, inside a line.
const SENTENCE_GAP = /(?<=[.!?])\s+/;

// A removed paragraph and the added one that replaced it, as sentences: the
// sentences both keep at either end plain, only those that changed removed
// and added. Null when either is one sentence, or they share none.
function sentenceDiff(removed, added) {
  const old = removed.trim().split(SENTENCE_GAP);
  const now = added.trim().split(SENTENCE_GAP);
  if (old.length < 2 || now.length < 2) return null;
  let head = 0;
  while (head < old.length && head < now.length && old[head] === now[head]) {
    head += 1;
  }
  let tail = 0;
  while (
    tail < old.length - head &&
    tail < now.length - head &&
    old[old.length - 1 - tail] === now[now.length - 1 - tail]
  ) {
    tail += 1;
  }
  const gone = old.slice(head, old.length - tail);
  const came = now.slice(head, now.length - tail);
  if (head + tail === 0 || (!gone.length && !came.length)) return null;
  const as = (op) => (text) => ({ op, text });
  return [
    ...old.slice(0, head).map(as("same")),
    ...gone.map(as("del")),
    ...came.map(as("add")),
    ...old.slice(old.length - tail).map(as("same")),
  ];
}

// A diff whose change is one long paragraph out and one in (a prompt saved
// as one line) is read by sentence, so the reader sees the sentences that
// changed instead of finding them by eye in two whole paragraphs.
function bySentences(lines) {
  const out = [];
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const next = lines[i + 1];
    const lone =
      line.op === "del" &&
      next?.op === "add" &&
      lines[i - 1]?.op !== "del" &&
      lines[i + 2]?.op !== "add";
    const split = lone ? sentenceDiff(line.text, next.text) : null;
    if (split) {
      out.push(...split);
      i += 1;
    } else {
      out.push(line);
    }
  }
  return out;
}

const textOf = (value) => (isText(value) ? value.trim() : "");
// A prompt version as Prompts names it: "v2", "v2.4", or a bare "2.4".
const VERSION = /^v?\d+(\.\d+)*$/i;
const versionText = (value) => (/^\d/.test(value) ? `v${value}` : value);

// The template and version a prompt change's label names: "support-main
// v2.4", or a label moved to a version, "production → v2.4". Other labels
// name neither.
function labelParts(label) {
  const text = textOf(label);
  if (text.includes(" removed from ")) return {};
  const moved = text.split(" → ");
  if (moved.length === 2 && VERSION.test(moved[1].trim())) {
    return { label: moved[0].trim(), version: moved[1].trim() };
  }
  const cut = text.lastIndexOf(" ");
  const version = cut > 0 ? text.slice(cut + 1) : "";
  if (!VERSION.test(version)) return {};
  return { template: text.slice(0, cut), version };
}

// The names a saved diff carries: the old and new versions in a unified
// diff's file headers, or `template`, `label`, `from` and `to` beside its
// `lines`.
function diffNames(diff) {
  if (typeof diff === "string") {
    const lines = diff.split(/\r?\n/);
    const hunk = lines.findIndex((line) => line.startsWith("@@"));
    const head = hunk === -1 ? [] : lines.slice(0, hunk);
    const named = (mark) => {
      const line = head.find((row) => row.startsWith(mark));
      const value = line ? line.slice(mark.length).trim() : "";
      return VERSION.test(value) ? value : "";
    };
    return { from: named("--- "), to: named("+++ ") };
  }
  if (!isRow(diff) || Array.isArray(diff)) return {};
  return {
    template: textOf(diff.template),
    label: textOf(diff.label),
    from: textOf(diff.from),
    to: textOf(diff.to),
  };
}

/**
 * The header over a prompt change's diff, "support-main · refund flow
 * (v2.3 → v2.4)", from the names the change and its saved diff carry. Only
 * the parts known are written, and the old version only beside the new one;
 * "" when the change names none. `restore` (the explanation's live
 * prompt_restore, for this same version) fills in the template's name in
 * Prompts and the version before it, "support-agent system prompt (v2.3 →
 * v2.4)", where the change and its diff do not name them.
 */
export function promptDiffTitle(event, restore = null) {
  if (event?.kind !== "prompt") return "";
  const named = labelParts(event.label);
  const saved = diffNames(event.diff);
  const live =
    isRow(restore) &&
    isText(restore.template_name) &&
    String(restore.cause?.id ?? "") === String(event.ref ?? "")
      ? restore
      : null;
  const to = saved.to || named.version || textOf(live?.cause?.version) || "";
  const from = saved.from || textOf(live?.restore?.version);
  const template =
    saved.template || textOf(live?.template_name) || named.template;
  const names = [template, saved.label || named.label]
    .filter(Boolean)
    .join(" · ");
  let versions = to ? versionText(to) : "";
  if (to && from) {
    versions = `${versionText(from)} → ${versionText(to)}`;
  }
  if (!names) return versions;
  return versions ? `${names} (${versions})` : names;
}

/**
 * What a change altered, as diff lines (promptDiffLines): a prompt
 * version's text, or an eval version's rubric, judge model and pass
 * threshold (`diff.rubric`, saved by the eval lane). [] for anything else.
 */
export function changeDiffLines(event) {
  if (event?.kind === "prompt") return promptDiffLines(event.diff);
  if (event?.kind === "eval") return promptDiffLines(event.diff?.rubric);
  return [];
}

/**
 * The header over an eval change's rubric diff: "Rubric (v3 → v4)", with
 * the versions when the change names both, else "Rubric".
 */
export function evalDiffTitle(event) {
  const diff = event?.diff;
  const from = Number(diff?.old_version);
  const to = Number(diff?.version);
  if (Number.isInteger(from) && Number.isInteger(to) && from > 0 && to > 0) {
    return `Rubric (v${from} → v${to})`;
  }
  return "Rubric";
}

/**
 * "What changed in the eval", for a change in how the number is measured
 * that the eval itself caused, when the waterfall has no row for it (an
 * eval change named by timing holds no measured part): `{ eventId, lines,
 * title }`, or null when the change saved no rubric diff or a cause row
 * already shows it.
 */
export function evalChangeModel(result, model = waterfallModel(result)) {
  if (result?.family !== "measurement") return null;
  const eventId = result?.cause_event_id;
  const event = eventById(result, eventId);
  if (event?.kind !== "eval") return null;
  const lines = changeDiffLines(event);
  if (!lines.length) return null;
  const shown = (model?.columns ?? []).some(
    (column) =>
      column.kind === "step" && (column.eventIds ?? []).includes(eventId),
  );
  if (shown) return null;
  return { eventId, lines, title: evalDiffTitle(event) };
}

// How far a measure moved with a change, in one number: points for a rate
// ("+3.1 points"), else the share it moved by ("+12%", "−4%"), each with
// the decimals its first digit needs. A measure that read 0 without the
// change moved by its amount ("+$0.004").
function movedText(without, withValue, unit) {
  const gap = withValue - without;
  const sign = gap < 0 ? "−" : "+";
  const write = (size) =>
    trim(size, Math.max(size < 10 ? 1 : 0, leadDigits(size)));
  if (unit === "%") {
    const text = write(Math.abs(gap));
    return `${sign}${text} ${text === "1" ? "point" : "points"}`;
  }
  if (without === 0) return `${sign}${formatAmount(gap, unit)}`;
  return `${sign}${write(Math.abs(gap / without) * 100)}%`;
}

/**
 * The other measures the run compared for a change on the same days:
 * `{ key, label, withoutText, withText, deltaText, same }`, each side in
 * its own unit and the change between them ("no change" when `same`).
 * `same` is from the numbers: two different values are written with
 * enough decimals to tell them apart. A measure with a side missing is
 * left out.
 */
export function alsoMovedOf(result, eventId) {
  const rows = eventId ? result?.comparisons?.[eventId]?.also_moved : null;
  return [
    ...ownMeasuresMoved(rows),
    ...topicsMoved(eventId ? result?.comparisons?.[eventId]?.elsewhere : null),
  ];
}

// A move in another topic under this many points reads as no change, as
// Restore's list of other topics rounds it.
const TOPIC_SAME_POINTS = 0.5;

// The other topics whose sessions ran the change (the comparison's
// `elsewhere`): the same measure there without it and with it on the same
// days, as the design's chips read "Track an order: no change". A topic
// with a side missing is left out.
function topicsMoved(rows) {
  return listOf(rows)
    .filter(
      (row) =>
        isRow(row) &&
        isText(row.name) &&
        isNumber(row.with) &&
        isNumber(row.without),
    )
    .map((row, i) => {
      const same = Math.abs(row.with - row.without) < TOPIC_SAME_POINTS;
      const [withoutText, withText] = formatPair(row.without, row.with, "%");
      return {
        key: `topic-${textOf(row.topic_id) || i}`,
        label: row.name.trim(),
        withoutText,
        withText,
        deltaText: same ? "no change" : movedText(row.without, row.with, "%"),
        same,
      };
    });
}

// The other measures the run compared on this topic or project.
function ownMeasuresMoved(rows) {
  return listOf(rows)
    .filter(
      (row) =>
        isRow(row) &&
        isText(row.label) &&
        isNumber(row.with) &&
        isNumber(row.without),
    )
    .map((row, i) => {
      const unit = textOf(row.unit);
      // Read from the numbers, however small: a fourfold change below a
      // millionth of a dollar is still a change, and float noise is not.
      const same = sameValue(row.with, row.without);
      const [withoutText, withText] = formatPair(row.without, row.with, unit);
      return {
        key: `${textOf(row.metric) || "measure"}-${i}`,
        label: row.label.trim(),
        withoutText,
        withText,
        deltaText: same ? "no change" : movedText(row.without, row.with, unit),
        same,
      };
    });
}

// The side of a comparison without the change, named for its lane as the
// design names it in the grid and the fork chart: a prompt version's are
// the earlier versions, a release's the releases before it, as its bars'
// tooltip and the tool proof (HELD_BY) name them.
const OTHER_GROUP = {
  prompt: "Earlier versions",
  model: "Other models",
  agent: "Earlier releases",
};
// A grid splits by the lane the change is not on: its by-lane → the
// change's lane.
const GRID_OTHER_LANE = { prompt: "model", model: "prompt" };
// How the compare stage writes the traces whose level of a lane it could not
// read: a version or model the spans did not record, not one that was absent.
const NOT_SET_LEVEL = "(not set)";
const NO_LEVEL = { prompt: "Prompt not recorded", model: "Model not recorded" };
// The grid shows two levels of the other lane, as the compare stage keeps.
const GRID_LEVELS = 2;
// A prompt label moved onto a version: it shares the version's ref, but its
// label names the move, not the version.
const LABEL_MOVE_PREFIX = "prompt:label-";

// A level of the lane a grid splits by, in the page's words: a model as it
// ran ("openai/gpt-5.1-mini"); a set of prompt versions by the names of the
// changes the run saw for them, else by a short id.
function levelName(result, lane, level) {
  if (level === NOT_SET_LEVEL) return NO_LEVEL[lane] ?? "Not set";
  if (lane !== "prompt") return level;
  const names = new Map(
    listOf(result?.events)
      .filter(
        (event) =>
          isRow(event) &&
          event.kind === "prompt" &&
          !textOf(event.id).startsWith(LABEL_MOVE_PREFIX) &&
          isText(event.label) &&
          event.ref !== null &&
          event.ref !== undefined,
      )
      .map((event) => [String(event.ref), event.label.trim()]),
  );
  return level
    .split(",")
    .map((id) => id.trim())
    .filter(Boolean)
    .map((id) => names.get(id) ?? `Version ${id.slice(0, 8)}`)
    .join(" + ");
}

function gridCell(cell) {
  if (!isRow(cell) || !isNumber(cell.value)) return null;
  return {
    value: cell.value,
    n: isNumber(cell.n) ? cell.n : null,
    ci: isNumber(cell.ci) ? cell.ci : null,
  };
}

/**
 * Both groups of a change by the largest levels of the other lane, on the
 * same days: `{ by, withName, withoutName, rows: [{ key, name, cells }] }`
 * with `cells` the with group, then the without group, each `{ value, n,
 * ci }` or null where it had too few traces. null when the run kept no
 * grid, or no cell has a value.
 */
export function interactionGridOf(result, eventId) {
  const grid = eventId
    ? result?.comparisons?.[eventId]?.interaction_grid
    : null;
  // The change's own lane.
  const lane = Object.hasOwn(GRID_OTHER_LANE, grid?.by ?? "")
    ? GRID_OTHER_LANE[grid.by]
    : null;
  if (!lane) return null;
  const rows = listOf(grid.columns)
    .filter((column) => isRow(column) && isText(column.level))
    .slice(0, GRID_LEVELS)
    .map((column, i) => ({
      key: `${i}-${column.level}`,
      name: levelName(result, grid.by, column.level),
      cells: [gridCell(column.with), gridCell(column.without)],
    }));
  if (!rows.some((row) => row.cells.some(Boolean))) return null;
  const event = eventById(result, eventId);
  return {
    by: grid.by,
    withName: groupNameOf(event) || LANE_WORD[lane],
    withoutName: OTHER_GROUP[lane],
    rows,
  };
}

/**
 * Which side of a measure is worse: true when a lower value is, false when
 * a higher one is, null when neither is.
 */
export function lowerIsWorse(request) {
  return changeIsWorse(request, -1);
}

// Cells closer than this read alike, so none is marked: three points of a
// rate, else this share of the largest value.
const GRID_STEP_POINTS = 3;
const GRID_STEP_SHARE = 0.05;
// The cells in this part of the spread nearest the worse side are marked.
const GRID_WORSE_PART = 0.34;

/**
 * A tone per grid cell, in the rows' order: "worse" for a cell near the
 * worse side of the spread, when the cells differ by more than a small step
 * and the measure has a worse side; "plain" for the other cells with a
 * value; "empty" for a cell with too few traces.
 */
export function gridTones(rows, unit, lowerWorse) {
  const values = listOf(rows)
    .flatMap((row) => listOf(row?.cells))
    .filter(Boolean)
    .map((cell) => cell.value);
  const low = Math.min(...values);
  const high = Math.max(...values);
  const spread = high - low;
  const step =
    unit === "%"
      ? GRID_STEP_POINTS
      : GRID_STEP_SHARE * Math.max(Math.abs(low), Math.abs(high));
  const marks = typeof lowerWorse === "boolean" && spread > step;
  const worse = (value) =>
    lowerWorse
      ? value <= low + spread * GRID_WORSE_PART
      : value >= high - spread * GRID_WORSE_PART;
  return listOf(rows).map((row) =>
    listOf(row?.cells).map((cell) => {
      if (!cell) return "empty";
      return marks && worse(cell.value) ? "worse" : "plain";
    }),
  );
}

// A grid's two axes in words: the lane a change is on.
const AXIS_WORD = { prompt: "prompt version", model: "model" };

const cellValue = (cell) =>
  isRow(cell) && isNumber(cell.value) ? cell.value : null;

// The mean size of the gaps between the pairs that both have a value; null
// with none.
function meanGap(pairs) {
  const gaps = pairs
    .filter(([a, b]) => a !== null && b !== null)
    .map(([a, b]) => Math.abs(a - b));
  return gaps.length
    ? gaps.reduce((sum, gap) => sum + gap, 0) / gaps.length
    : null;
}

/**
 * One line under a proof grid saying which axis moves the number: "Moves
 * with the prompt version, not the model" when the change's own groups
 * differ inside each row and the rows read alike, the other way round when
 * the rows differ and the groups do not, "Neither moves it" when nothing
 * differs by more than a small step (as gridTones reads it); "" when both
 * move, or with fewer than two rows to compare.
 */
export function gridNote(grid, unit) {
  const rows = listOf(grid?.rows);
  if (rows.length < 2 || !Object.hasOwn(GRID_OTHER_LANE, grid?.by ?? "")) {
    return "";
  }
  const own = meanGap(
    rows.map((row) => [cellValue(row.cells?.[0]), cellValue(row.cells?.[1])]),
  );
  const across = meanGap(
    [0, 1].map((c) => [
      cellValue(rows[0].cells?.[c]),
      cellValue(rows[1].cells?.[c]),
    ]),
  );
  if (own === null || across === null) return "";
  const values = rows
    .flatMap((row) => listOf(row.cells).map(cellValue))
    .filter((value) => value !== null);
  const step =
    unit === "%"
      ? GRID_STEP_POINTS
      : GRID_STEP_SHARE * Math.max(...values.map(Math.abs));
  const change = AXIS_WORD[GRID_OTHER_LANE[grid.by]];
  const other = AXIS_WORD[grid.by];
  if (own >= step && own >= 2 * across) {
    return `Moves with the ${change}, not the ${other}`;
  }
  if (across >= step && across >= 2 * own) {
    return `Moves with the ${other}, not the ${change}`;
  }
  if (own < step && across < step) return "Neither moves it";
  return "";
}

/**
 * Whether a proof grid is a whole proof by itself, so the bars beside it
 * would only repeat it: two rows or more, each with both groups' value.
 */
export function gridIsWhole(grid) {
  const rows = listOf(grid?.rows);
  return rows.length >= 2 && rows.every(bothSides);
}

const bothSides = (row) =>
  listOf(row?.cells).filter((cell) => cellValue(cell) !== null).length === 2;

/**
 * The decimals every cell of a grid is written with, so "1.0%" sits beside
 * "1.3%" and never "1%": the most any of its values takes in the unit.
 */
export function gridDigits(rows, unit) {
  const values = listOf(rows)
    .flatMap((row) => listOf(row?.cells).map(cellValue))
    .filter((value) => value !== null);
  return values.length
    ? Math.max(...values.map((value) => unitDigits(value, unit)))
    : 0;
}

/** A value in its unit at exactly `digits` decimals, zeros kept: "1.0%". */
export function formatFixed(value, unit, digits) {
  if (!isNumber(value)) return "–";
  return inUnit(value, unit, (n) => trim(n, digits, true));
}

/**
 * The measure a proof grid's title names: a topic's measure ("Resolution
 * rate"), a system metric's or an eval's name; "" when it has none.
 */
export function gridMeasure(explanation) {
  const request = explanation?.request;
  const metric = request?.metric;
  if (metric?.type === "topic_measure") return topicMeasureName(request);
  if (metric?.type === "system_metric" && METRIC_LABEL[metric.id]) {
    return METRIC_LABEL[metric.id];
  }
  return isText(request?.label) ? request.label.trim() : "";
}

/**
 * A measure's two sides, `{ withText, withoutText }`, written together at
 * one number of decimals, so two values that differ never read alike
 * ("$0.0001" beside "$0.0004", not "$0" twice); "–" for a side with none,
 * and a side alone still shows its first digit, never a 0 it is not.
 */
function sideTexts(withValue, withoutValue, unit) {
  if (isNumber(withValue) && isNumber(withoutValue)) {
    const [withoutText, withText] = formatPair(withoutValue, withValue, unit);
    return { withText, withoutText };
  }
  const alone = (value) =>
    isNumber(value)
      ? formatValue(
          value,
          unit,
          Math.max(unitDigits(value, unit), leadDigits(value)),
        )
      : formatValue(value, unit);
  return { withText: alone(withValue), withoutText: alone(withoutValue) };
}

// A side the comparison returned: a value, or null for one it could not
// measure (no root span for a latency). A side it did not return is no side.
const isSide = (value) => value === null || isNumber(value);

// A group of traces ran on one model only when that model holds all of its
// traces; the backend writes each share to four decimals.
const ONE_MODEL_SHARE = 0.9999;

/**
 * The one model a group's distribution (`{ model: share }`) says all of its
 * traces ran on, or null when they ran on more than one, or on a model the
 * spans did not record ("(not set)") or the backend did not list ("(other)").
 */
function oneModel(dist) {
  if (!isRow(dist)) return null;
  const ran = Object.entries(dist).filter(
    ([, share]) => isNumber(share) && share > 0,
  );
  if (ran.length !== 1) return null;
  const [[name, share]] = ran;
  return isText(name) && !name.startsWith("(") && share >= ONE_MODEL_SHARE
    ? name
    : null;
}

/**
 * The table's two column names for a change to the model `name`: a side is
 * named for its model only when every trace of it ran on that one model;
 * otherwise it is the group it is, "With name" or "Without name".
 */
function cohortNames(sides, name) {
  const dists = sides?.by === "model" ? sides : null;
  const without = oneModel(dists?.without_dist);
  return {
    withName: oneModel(dists?.with_dist) ? name : `With ${name}`,
    withoutName: without ?? `Without ${name}`,
  };
}

const capitalise = (text) =>
  text ? `${text[0].toUpperCase()}${text.slice(1)}` : text;

/**
 * The two models on the same days, for a model change: `{ withName,
 * withoutName, rows: [{ key, label, withText, withoutText }] }`, the number
 * explained first (named `label`), then each other measure the run kept,
 * each side in its own unit and "–" where a side is missing. null for a
 * change on another lane, or when the run kept no other measure: the bars
 * already show the number explained.
 */
export function modelTableOf(result, eventId, label = "") {
  const event = eventById(result, eventId);
  if (event?.kind !== "model") return null;
  const cmp = result?.comparisons?.[eventId];
  const measures = listOf(cmp?.also_moved)
    .filter(
      (row) =>
        isRow(row) &&
        isText(row.label) &&
        isSide(row.with) &&
        isSide(row.without),
    )
    .map((row, i) => ({
      key: `${textOf(row.metric) || "measure"}-${i}`,
      label: row.label.trim(),
      ...sideTexts(row.with, row.without, textOf(row.unit)),
    }));
  if (!measures.length) return null;
  // The number explained keeps its row with one side missing, as the others.
  const got = cmp?.with?.value;
  const other = cmp?.without?.value;
  const head =
    isNumber(got) || isNumber(other)
      ? [
          {
            key: "explained",
            label: capitalise(textOf(label)) || "This number",
            ...sideTexts(got, other, unitOf(result)),
          },
        ]
      : [];
  const name = groupNameOf(event) || LANE_WORD.model;
  return {
    ...cohortNames(cmp?.sides, name),
    rows: [...head, ...measures],
  };
}

// A release marker keeps at most this many notes.
const MAX_NOTES = 10;

/** `value` as a link target when it is an http(s) URL, else null. */
export function httpLink(value) {
  if (!isText(value)) return null;
  try {
    const url = new URL(value.trim());
    return url.protocol === "http:" || url.protocol === "https:"
      ? url.href
      : null;
  } catch {
    return null;
  }
}

// The marker metadata a release names its tool list's changes in, each a
// comma-separated list of tool names: `tools_added` and `tools_removed`.
const TOOLS_ADDED = "tools_added";
const TOOLS_REMOVED = "tools_removed";
const TOOL_KEYS = [TOOLS_ADDED, TOOLS_REMOVED];
const MAX_TOOLS = 10;

/**
 * The tools a release added and removed, as its marker's metadata names
 * them (`tools_added`, `tools_removed`: "code_search, web_fetch"): `{ added,
 * removed }`, each at most MAX_TOOLS names, each once. Empty lists for any
 * other change or a release that names none.
 */
export function releaseTools(event) {
  const metadata = event?.kind === "agent" ? event.metadata : null;
  const names = (key) => {
    const value = isRow(metadata) ? metadata[key] : null;
    if (!isText(value)) return [];
    const listed = value.split(",").map((name) => name.trim());
    return [...new Set(listed.filter(Boolean))].slice(0, MAX_TOOLS);
  };
  return { added: names(TOOLS_ADDED), removed: names(TOOLS_REMOVED) };
}

// The marker metadata that only says what the release is, which its row's
// name already says ("Agent 1.9", from "Agent 1.8"): not a note. A marker
// sent by CI may name its `version` too ("v2.4"), which the name holds.
const BOOKKEEPING_KEYS = ["current", "previous", "component", "version"];
// The notes that are prose, listed as their text alone.
const PROSE_KEYS = ["summary", "notes", "description"];

/**
 * A release's notes from its marker's `metadata`, `{ key, name, text,
 * href }`: at most ten string values, each shown as text, its summary and
 * notes first and without a name ("Waits for refund.create before saying
 * done"). What only names the release (its current and previous version
 * and component) is left out. Only the `url` note links, and only to an
 * http(s) address. [] for any other change.
 */
export function releaseNotes(event) {
  const metadata = event?.kind === "agent" ? event.metadata : null;
  if (!isRow(metadata) || Array.isArray(metadata)) return [];
  const prose = (name) => (PROSE_KEYS.includes(name) ? 0 : 1);
  return Object.entries(metadata)
    .filter(
      ([name, value]) =>
        isText(value) &&
        !TOOL_KEYS.includes(name) &&
        !BOOKKEEPING_KEYS.includes(name),
    )
    .sort(([a], [b]) => prose(a) - prose(b))
    .slice(0, MAX_NOTES)
    .map(([name, value]) => ({
      key: name,
      name: PROSE_KEYS.includes(name) ? "" : name,
      text: value.trim(),
      href: name === "url" ? httpLink(value) : null,
    }));
}

// When the first and the last of some changes landed, each as its own line
// dates it (landedAt), `{ at, until }`. Both are null unless every one has a
// time.
function landedSpan(result, eventIds) {
  const times = eventIds.map((id) => {
    const at = landedAt(eventById(result, id));
    return { t: timeOf(at), at };
  });
  if (!times.length || times.some(({ t }) => t === null)) {
    return { at: null, until: null };
  }
  times.sort((a, b) => a.t - b.t);
  return { at: times[0].at, until: times[times.length - 1].at };
}

/**
 * The cause rows under the waterfall, one per measured part in its order:
 * `{ key, kind, label, lanes, eventId, at, until, shown, cause, comparison,
 * diff, diffTitle, alsoMoved, modelTable, notes, dose }`. Changes that
 * landed together share one row, with no event, comparison, diff, notes or
 * dose chart of their own; its `at` is when the first of them landed and
 * `until` when the last did, both null unless every one has a time. A single
 * change has no `until`. `dose` is doseModel's, null for a change without
 * enough rollout. `label` names the number explained in a model change's
 * table; a topic's number is named there by its measure (topicMeasureName),
 * as the table's other measures are, not by its topic.
 */
export function causeRows(
  result,
  model = waterfallModel(result),
  request,
  label = "",
  restore = null,
) {
  if (!model) return [];
  const explained = topicMeasureName(request) || label;
  return model.columns
    .filter((column) => STEP_KINDS.includes(column.kind))
    .map((column) => {
      const single = column.kind === "step";
      const eventId = single ? column.eventIds[0] ?? null : null;
      const event = eventById(result, eventId);
      // The time its chip's title gives it (the release's, when one shipped
      // this version).
      const landed = single
        ? { at: landedAt(event) ?? null, until: null }
        : landedSpan(result, column.eventIds);
      return {
        key: column.key,
        kind: column.kind,
        label: column.label,
        lanes: column.lanes,
        eventId,
        // Every change the row stands for, so a strip chip can find it.
        eventIds: column.eventIds,
        at: landed.at,
        until: landed.until,
        shown: column.shown,
        cause: column.cause,
        comparison: comparisonFor(result, eventId),
        diff: single ? changeDiffLines(event) : [],
        // Whose diff it is: a prompt's text or an eval's rubric.
        diffKind: single && event?.kind === "eval" ? "eval" : "prompt",
        diffTitle:
          single && event?.kind === "eval"
            ? evalDiffTitle(event)
            : single
              ? promptDiffTitle(event, restore)
              : "",
        alsoMoved: alsoMovedOf(result, eventId),
        modelTable: single ? modelTableOf(result, eventId, explained) : null,
        notes: single ? releaseNotes(event) : [],
        tools: single ? releaseTools(event) : { added: [], removed: [] },
        // A gateway's rule or a knowledge-base document, as marked.
        detail: single ? laneDetail(event) : null,
        dose: single ? doseModel(result, eventId, model, request) : null,
        // A new kind of request that caused it: which requests came in.
        shares: single ? mixShares(result, eventId) : [],
        // The part's own explanation (a topic's), to open from its row.
        explanationId: column.explanationId ?? null,
        // Changes that landed together: each one, so their shared row
        // opens to what each changed and when.
        members: single ? [] : jointMembers(result, column.eventIds),
      };
    });
}

// The changes one row of changes that landed together stands for, in the
// order the server named them: `{ id, label, lane, at, detail, notes }`,
// each with its gateway rule or document (laneDetail) and its release
// notes. A change the snapshot does not hold is left out.
function jointMembers(result, eventIds) {
  return listOf(eventIds)
    .map((id) => eventById(result, id))
    .filter((event) => isRow(event) && isText(event.id))
    .map((event) => ({
      id: event.id,
      label: textOf(event.label) || LANE_LABEL[event.kind] || "This change",
      lane: LANES.includes(event.kind) ? event.kind : null,
      at: landedAt(event),
      detail: laneDetail(event),
      notes: releaseNotes(event),
    }));
}

// ---- Different requests: a number over every topic, split by who asked ---

// The split by kind of request the server keeps for a users verdict
// ("mix"): the part new topics carry, the part the topics already asked
// carry, the number had the earlier kinds of requests come in, and each
// topic's share of the sessions on both sides. Null on any other verdict.
function mixOf(result) {
  const mix = result?.decompose?.mix;
  if (result?.verdict?.kind !== "mix" || !isRow(mix)) return null;
  return isNumber(mix.new_part) && isNumber(mix.same_part) ? mix : null;
}

/**
 * The "Different requests" hero, as the design draws it under the chart:
 * `{ parts, counterfactual }`. `parts` are the new kinds of request and the
 * same ones, each `{ key, label, short, value }` ("Different requests came
 * in" / "New requests", "Same requests handled worse" / "Same requests");
 * which way the same requests went is read against `worse`, whether the
 * whole change is for the worse. `counterfactual` is the number had last
 * week's kinds of requests come in, or null. Null on any other verdict.
 */
export function mixModel(result, worse = null) {
  const mix = mixOf(result);
  if (!mix) return null;
  const delta = isNumber(mix.delta) ? mix.delta : mix.new_part + mix.same_part;
  // The same requests went the change's way: worse when it is worse.
  const sameWay = mix.same_part * delta > 0;
  const sameWorse = worse === null ? mix.same_part < 0 : sameWay === worse;
  return {
    parts: [
      {
        key: "new",
        label: "Different requests came in",
        short: "New requests",
        value: mix.new_part,
      },
      {
        key: "same",
        label: `Same requests handled ${sameWorse ? "worse" : "better"}`,
        short: "Same requests",
        value: mix.same_part,
        worse: sameWorse,
      },
    ],
    counterfactual: isNumber(mix.counterfactual) ? mix.counterfactual : null,
  };
}

/**
 * Which requests, in a new kind of request's cause row: each topic's share
 * of the sessions before and after the change, in percent, the largest
 * first, as `{ key, name, before, after, isNew }`. Empty on any other
 * verdict or row.
 */
export function mixShares(result, eventId) {
  const mix = mixOf(result);
  if (!mix || !eventId || eventId !== result?.cause_event_id) return [];
  return listOf(mix.shares)
    .filter(
      (row) =>
        isRow(row) &&
        isText(row.name) &&
        isNumber(row.before) &&
        isNumber(row.after),
    )
    .map((row, index) => ({
      key: String(row.topic_id ?? `${row.name}-${index}`),
      name: row.name,
      before: row.before,
      after: row.after,
      isNew: row.new === true,
    }));
}

// The time of day in a formatWhen string, "22:10".
const clockOf = (value) => formatWhen(value).split(", ")[1]?.split(" ")[0];

/**
 * When some changes landed, from the first to the last: "Nov 24, 22:10 –
 * Nov 26, 09:00 UTC", with the day written once when both are on it, "Nov
 * 24, 22:10 – 23:30 UTC". Just the first when the last reads the same or
 * has no time, and "" when the first has none.
 */
export function formatSpan(at, until) {
  const from = formatWhen(at);
  const to = formatWhen(until);
  if (!from || !to || to === from) return from;
  const start = from.replace(/ UTC$/, "");
  return dayOf(until) === dayOf(at)
    ? `${start} – ${clockOf(until)} UTC`
    : `${start} – ${to}`;
}

/**
 * A change's tooltip in a row: the source it came from, then when it
 * landed, e.g. "Prompts · Nov 24, 22:10 UTC", or for changes that landed
 * together, from the first to the last. "" with neither.
 */
export function sourceTip(lanes, at, until = null) {
  const names = listOf(lanes)
    .map((lane) => LANE_LABEL[lane] ?? "")
    .filter(Boolean)
    .join(" + ");
  return [names, formatSpan(at, until)].filter(Boolean).join(" · ");
}

// Why a change that came after is not the cause: when it landed, against
// when the number started to move, e.g. "Landed Nov 27, after it started
// Nov 24". On the same day the day is written once with both times, "Nov 24
// UTC: started 22:00, landed 23:30". null with neither day known.
function afterReason(result, at) {
  const landed = dayOf(at);
  const start = onsetDay(result);
  if (!landed && !start) return null;
  if (landed && landed === start) {
    const began = clockOf(result.change.onset.t);
    return `${landed} UTC: started ${began}, landed ${clockOf(at)}`;
  }
  const head = landed ? `Landed ${landed}` : "Landed";
  return start
    ? `${head}, after it started ${start}`
    : `${head}, after it started`;
}

// The states listed as checked and not the cause, in the order shown.
const RULED_OUT = [STATE.NOT_IT, STATE.AFTER];

/**
 * The changes checked and not the cause, one per lane as the strip shows
 * them: the changes ruled out ("Not it"), then those that landed after the
 * number started to move ("Came after"). `{ lane, state, eventId, label,
 * at, comparison, grid, reason, notes }`. The comparison, when the run kept
 * one, is the proof: both groups on the same days, and for a change ruled
 * out the grid of both groups by the other lane. A change that came after has
 * its reason, when it landed, and a release's notes; one ruled out has none
 * (null, []). A change that came after is listed by its lane even with no
 * change saved for it: named by the lane, its reason is the strip's word.
 * The snapshot keeps one row per lane, not a role per change, so a second
 * change in the same lane is not listed.
 */
/**
 * The release a change was folded with, as one line under its name:
 * "Released as Prompt v2.4 · Dec 10, 23:59 UTC". The version is saved in
 * Prompts at one time and shipped by a release at another, so the chart
 * and Compare, which name the release, read the same change. "" when no
 * release named it.
 */
export function releasedAs(event) {
  const release = event?.release;
  if (!isRow(release) || !isText(release.label)) return "";
  const when = formatWhen(release.at);
  const name = release.label.trim();
  if (when === formatWhen(landedAt(event)) && name === textOf(event.label)) {
    return "";
  }
  return when ? `Released as ${name} · ${when}` : `Released as ${name}`;
}

// How long before a change's own time the release of the same name may
// land and still be that change: the change's time is the start of the
// bucket it was read in (Dec 13, 00:00 for a release at Dec 12, 23:59).
const RELEASE_BUCKET_MS = 24 * 60 * 60 * 1000;

/**
 * When a change landed, as every title on the page writes it: the release
 * of the same name when it shipped it within the bucket before the
 * change's own time (a version read by the hour or day starts its bucket
 * after the release), else the change's time. So a chip, its row and the
 * markers give the change one time.
 */
export function landedAt(event) {
  const at = event?.at ?? null;
  const release = event?.release;
  if (!isRow(release) || !isText(release.label)) return at;
  const own = timeOf(at);
  const shipped = timeOf(release.at);
  if (own === null || shipped === null) return at;
  const same = release.label.trim() === textOf(event.label);
  const gap = own - shipped;
  return same && gap >= 0 && gap <= RELEASE_BUCKET_MS ? release.at : at;
}

// A version's own name at the end of a prompt change's label: "v2.4" from
// "Prompt v2.4" or "support-agent system prompt v2.4".
const VERSION_TAIL = /(?:^|\s)(v?\d+(?:\.\d+)*[a-z]?)$/i;
// The longest release name a paired bar's label holds as it is.
const RELEASE_SHORT_CHARS = 12;

/**
 * The paired bars' short names in a row that already names the change: a
 * prompt version's own version ("v2.4") beside "Earlier" (the template's
 * other versions), a model by its own name ("claude-haiku-5-5", without its
 * provider) beside "Other models", a release by its name ("Agent 1.9", or
 * its version alone when the name is long) beside "Earlier", as the design
 * names the bars; else "With" and "Without".
 */
export function compactNames(lane, label) {
  const text = String(label ?? "").trim();
  const version = lane === "prompt" ? VERSION_TAIL.exec(text) : null;
  if (version) return { with: version[1], without: "Earlier" };
  const model = lane === "model" ? text.split("/").pop().trim() : "";
  if (model) return { with: model, without: OTHER_GROUP.model };
  if (lane === "agent" && text) {
    const tail = VERSION_TAIL.exec(text);
    const name = text.length > RELEASE_SHORT_CHARS && tail ? tail[1] : text;
    return { with: name, without: "Earlier" };
  }
  return { with: "With", without: "Without" };
}

/**
 * Why a compared change is not it, from its same-days comparison: "On the
 * same days: 0.8% with it, 1.2% for earlier versions. It does not show the
 * rise." null without a comparison that has both groups.
 */
export function notItReason(result, eventId, lane) {
  const cmp = comparisonFor(result, eventId);
  if (!cmp || !isNumber(cmp.withValue) || !isNumber(cmp.withoutValue)) {
    return null;
  }
  const unit = unitOf(result);
  // One rule for a rate, as the design writes it: whole percent, so the
  // two sides read alike on every page ("75% with it, 74% ..."). A small
  // rate, both sides under 10%, keeps one decimal, as its grid and bars
  // write it: "1.0% with it, 1.3%", not "1% with it, 1%".
  const small = Math.max(cmp.withoutValue, cmp.withValue) < 10;
  const [withoutText, withText] =
    unit === "%"
      ? [cmp.withoutValue, cmp.withValue].map((v) =>
          inUnit(v, unit, (n) => trim(n, small ? 1 : 0, small)),
        )
      : formatPair(cmp.withoutValue, cmp.withValue, unit);
  const others = (OTHER_GROUP[lane] ?? "The rest").toLowerCase();
  const sides = [
    `On the same days: ${withText} with it,`,
    `${withoutText} for ${others}.`,
  ].join(" ");
  const delta = changeOf(result)?.delta;
  if (!isNumber(delta) || delta === 0) return sides;
  return `${sides} It does not show the ${delta < 0 ? "drop" : "rise"}.`;
}

export function ruledOutRows(result, sources = stripSources(result)) {
  return RULED_OUT.flatMap((state) =>
    sources
      .filter(
        (source) =>
          source.state === state && (source.eventId || state === STATE.AFTER),
      )
      .map((source) => {
        const event = eventById(result, source.eventId);
        const after = state === STATE.AFTER;
        // The time its chip and its dot give it (landedAt), unless that
        // puts one the run found came after before the onset: its reason
        // then keeps the time the run read it at.
        const landed = landedAt(event);
        const onset = timeOf(result?.change?.onset?.t);
        const shipped = timeOf(landed);
        const early =
          after && onset !== null && shipped !== null && shipped < onset;
        const read = event?.at ?? null;
        const at = early ? read : landed;
        // The strip's word for one that came after ends "after it started",
        // which its reason already says.
        const word = after ? "" : source.word;
        let reason = null;
        if (after) {
          reason = event
            ? afterReason(result, at)
            : source.word || afterReason(result, at);
        } else if (source.lane === "tool") {
          // A tool change ruled out says why: the sessions that held.
          reason = source.reason ?? null;
        } else {
          // One that both of two compared stretches ran says so: its groups
          // do differ on the same days.
          reason =
            source.reason ?? notItReason(result, source.eventId, source.lane);
        }
        return {
          lane: source.lane,
          state,
          eventId: source.eventId,
          label: isText(event?.label)
            ? event.label
            : word || LANE_LABEL[source.lane],
          at,
          comparison: comparisonFor(result, source.eventId),
          grid: after ? null : interactionGridOf(result, source.eventId),
          reason,
          // A release's notes and the tools it added or removed, as its
          // own row would show them.
          notes: after || source.lane === "agent" ? releaseNotes(event) : [],
          tools: releaseTools(event),
        };
      }),
  );
}

// An hour with fewer calls of a tool than this says too little about it;
// the tool lane leaves such hours out the same way.
const TOOL_MIN_CALLS = 5;
const TOOL_TITLE = {
  // The design's caption, word for word.
  latency: "Tool speed, slowest 1 in 20 replies",
  errors: "Tool calls that failed",
};
// The held line's words after its level, the design's for a slower tool:
// "Held at 91% while the tool was slower".
const TOOL_HELD_WHILE = {
  latency: "while the tool was slower",
  errors: "while tool errors rose",
};
// The group without the leading change, named for its lane as the design
// and the run's own reason name it ("Earlier versions held at 91%").
const HELD_BY = { prompt: "Earlier versions", model: "Other models" };

// A tool's latency: "640 ms", or from a second up "3.1 s".
function toolMs(ms) {
  return Math.round(ms) >= 1000
    ? `${trim(ms / 1000, 1)} s`
    : `${trim(ms, 0)} ms`;
}

// Whether the run ruled this tool change out because the sessions without
// the leading change held: its lane row then carries the reason.
function heldRow(result, eventId) {
  return listOf(result?.sources).find(
    (row) =>
      isRow(row) &&
      row.source === "tool" &&
      row.event_id === eventId &&
      row.state === STATE.NOT_IT &&
      isText(row.reason),
  );
}

// Points `{ x, y }`, oldest first, make a line from two distinct hours up.
const drawable = (points) =>
  points.length > 1 && points[points.length - 1].x > points[0].x;

/**
 * The hours the sessions without the leading change were observed in, as
 * its comparison saved them (`without.series`), `{ x, y }` oldest first; []
 * when it saved fewer than two to draw.
 */
function controlPoints(result, leadId) {
  const series = leadId ? result?.comparisons?.[leadId]?.without?.series : null;
  const points = listOf(series)
    .filter(
      (point) =>
        isRow(point) &&
        isNumber(point.value) &&
        isNumber(point.n) &&
        point.n > 0,
    )
    .map((point) => ({ x: timeOf(point.t), y: point.value }))
    .filter((point) => point.x !== null)
    .sort((a, b) => a.x - b.x);
  return drawable(points) ? points : [];
}

/**
 * The proof for a tool change, from the hours its event keeps (`diff`):
 * `{ metric, title, points, at, change, held }`. `points` are `{ x, y }`
 * per hour with enough calls, the slowest 1 in 20 in ms or the share of
 * calls that failed, and [] with fewer than two hours to draw; `change` is
 * "3.1 s, was 1.2 s" ("" when a side is missing). `held`, `{ label, text,
 * points, range }`, is set only when the run ruled the change out because
 * the sessions without the leading change held: `text` gives the level the
 * run saved for them after the step (its reason when it saved none),
 * `points` their observed hours ([] when the run kept none) and `range` the
 * size of the change explained. With the explained `measure` ("Resolution
 * rate"), `held.caption` names it after the group ("Earlier versions,
 * resolution rate") and `held.reason` is the design's sentence: "Earlier
 * versions held at 91% while the tool was slower, so the slower tool is not
 * what dropped resolution rate." null for any other change, or with neither
 * hours to draw nor a before and after.
 */
export function toolProofOf(result, eventId, measure = "") {
  const event = eventById(result, eventId);
  const diff = event?.kind === "tool" ? event.diff : null;
  if (!isRow(diff) || typeof TOOL_TITLE[diff.metric] !== "string") {
    return null;
  }
  const latency = diff.metric === "latency";
  const readHour = (hour) => {
    if (!isRow(hour) || !isNumber(hour.n) || hour.n < TOOL_MIN_CALLS) {
      return null;
    }
    const x = timeOf(hour.t);
    const y = latency
      ? hour.p95_ms
      : isNumber(hour.errors)
        ? hour.errors / hour.n
        : null;
    return x !== null && isNumber(y) ? { x, y } : null;
  };
  const points = listOf(diff.series)
    .map(readHour)
    .filter(Boolean)
    .sort((a, b) => a.x - b.x);
  const sideOf = (side) => {
    const value = latency ? side?.p95_ms : side?.error_rate;
    return isNumber(value) ? value : null;
  };
  const write = (value) =>
    latency ? toolMs(value) : formatValue(value * 100, "%");
  const before = sideOf(diff.before);
  const after = sideOf(diff.after);
  const change =
    before !== null && after !== null
      ? `${write(after)}, was ${write(before)}`
      : "";
  // A measured before and after stands without a line to draw.
  const drawn = drawable(points);
  if (!drawn && !change) return null;
  let held = null;
  const row = heldRow(result, eventId);
  if (row) {
    const leadId = leadEventId(result);
    const label = HELD_BY[eventById(result, leadId)?.kind];
    if (typeof label === "string") {
      // The level the run saved for them after the step, not their average
      // over the whole window; an older run saved only its reason.
      const value = isNumber(row.held_value)
        ? formatValue(row.held_value, unitOf(result))
        : null;
      const delta = changeOf(result)?.delta;
      const named = isText(measure) ? measure.trim().toLowerCase() : "";
      const moved = isNumber(delta) && delta < 0 ? "dropped" : "raised";
      const culprit = latency ? "the slower tool" : "the tool's errors";
      held = {
        label,
        caption: named ? `${label}, ${named}` : label,
        reason:
          value && named
            ? `${label} held at ${value} ${TOOL_HELD_WHILE[diff.metric]}, ` +
              `so ${culprit} ${latency ? "is" : "are"} not what ${moved} ` +
              `${named}.`
            : null,
        text: value
          ? `Held at ${value} ${TOOL_HELD_WHILE[diff.metric]}`
          : row.reason.trim(),
        points: controlPoints(result, leadId),
        // Their line is drawn against the size of the change explained, so
        // the small shift that still counts as holding is drawn small.
        range: isNumber(delta) ? Math.abs(delta) : null,
      };
    }
  }
  return {
    metric: diff.metric,
    title: TOOL_TITLE[diff.metric],
    points: drawn ? points : [],
    at: timeOf(event.at),
    change,
    held,
  };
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
  // A release is a value of the service version its sessions ran.
  agent: ["service_version", "service.version"],
};

const WHERE_ROWS = 4;
// Why a split has no rows, when the page says so. A split that does not
// apply (nothing moved, a metric that cannot be split) shows nothing.
const SPLIT_REASONS = {
  unavailable: "Could not be read for this window",
  too_many_segments: "Too many values to split by",
  no_segments: "No values to split by in these windows",
};

// A rate read from fewer than FEW_ROWS on a side: its change says nothing.
const TOO_FEW = "Too few";
const isThinRow = (row, unit) =>
  unit === "%" &&
  isNumber(row.n0) &&
  isNumber(row.n1) &&
  Math.min(row.n0, row.n1) < FEW_ROWS;

const EVENNESS = Object.freeze({
  UNEVEN: "uneven",
  EVEN: "even",
  UNCLEAR: "unclear",
});
const NO_GAP = "No clear gap";
// Rows that moved alike: each within this many points of the change typical
// of them all (the server's MIN_POINTS), or for any other number within this
// share of the whole change.
const ALIKE_POINTS = 3;
const ALIKE_SHARE = 0.25;

/**
 * Whether a split's values moved alike. The server's `even` only says that
 * no value stands out from the others by more than chance gives, which of a
 * few sessions each is also true of −30 beside +6: "even" when the rows
 * did move alike, else "unclear"; "uneven" when one stands out, and null
 * when the split does not say.
 */
function splitEvenness(split, unit) {
  if (typeof split?.even !== "boolean") return null;
  if (!split.even) return EVENNESS.UNEVEN;
  const told = listOf(split.segments).filter(
    (row) => isRow(row) && isNumber(row.change) && !isThinRow(row, unit),
  );
  const weight = (row) => (isNumber(row.w1) ? row.w1 : 1);
  const whole = told.reduce((sum, row) => sum + weight(row), 0);
  if (told.length < 2 || !whole) return EVENNESS.UNCLEAR;
  const typical =
    told.reduce((sum, row) => sum + weight(row) * row.change, 0) / whole;
  const most =
    unit === "%" ? ALIKE_POINTS : Math.abs(split.delta ?? 0) * ALIKE_SHARE;
  return told.every((row) => Math.abs(row.change - typical) <= most)
    ? EVENNESS.EVEN
    : EVENNESS.UNCLEAR;
}

/**
 * The days a saved split leaves out of the change the title gives, "Dec 24",
 * or "". Explanations saved before the split read two stretches of days
 * whole left out the day that was still filling.
 */
export function daysLeftOut(result, split) {
  if (!comparesStretches(result)) return "";
  const after = result.change.segments?.[1];
  const rows = listOf(split?.segments).filter((row) => isNumber(row?.n1));
  const counted = rows.reduce((sum, row) => sum + row.n1, 0);
  if (!rows.length || !isNumber(after?.n) || counted >= after.n) return "";
  return daysUnread(result);
}

/** The days of the later stretch after the run's last whole bucket, or "". */
function daysUnread(result) {
  const read = timeOf(result?.series?.as_of);
  const until = timeOf(result.change.segments?.[1]?.end);
  return read === null || until === null ? "" : dayRange(read, until);
}

/**
 * What the chart leaves out of two compared stretches of days, in words, or
 * "": the day that was still filling when they were read, which the change
 * counts whole. An hour still filling is not worth a word.
 */
export function undrawnNote(explanation) {
  const result = explanation?.result;
  if (!comparesStretches(result)) return "";
  const [was, now] = result.change.segments;
  const read = timeOf(result.series?.as_of);
  if (isText(was.group) || read === null || read % DAY_MS !== 0) return "";
  const days = daysUnread(result);
  const drawn = listOf(result.series.points).reduce((sum, p) => sum + p?.n, 0);
  const n = was.n + now?.n - drawn;
  if (!days || !(n > 0)) return "";
  const unit = explanation.request?.metric?.unit;
  const many = isText(unit) ? unit : "sessions";
  const counted = `${n.toLocaleString("en-US")} ${n === 1 ? many.replace(/s$/, "") : many}`;
  return `${days} is not on the chart, as the day was not over. The numbers above count it: ${counted}.`;
}

// Words a key names that are written in capitals: "ide" reads "IDE".
const ACRONYMS = new Set(["ide", "api", "llm", "url", "sdk", "ui"]);

/**
 * The segment key in plain words, as a list of splits names it: "plan
 * tier" for plan_tier, "shop coupon code" for shop.coupon_code, "IDE" for
 * ide; "service" for the service split; an attribute that cannot be written
 * plainly as segmentWord quotes it.
 */
export function segmentName(key) {
  const word = segmentWord(key);
  if (!word || word.startsWith("Attribute ")) return word;
  return word
    .replace(/[_.]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .split(" ")
    .map((part) =>
      ACRONYMS.has(part.toLowerCase()) ? part.toUpperCase() : part,
    )
    .join(" ");
}

/**
 * The segment key's values in words, for "Even across …": "services", an
 * attribute's own name in words and made plural ("channels", "plan tiers",
 * "countries"), or "values" for a name that cannot be written plainly.
 */
export function segmentPlural(key) {
  if (key === SERVICE_NAME) return "services";
  const words = segmentName(key);
  if (!words || words.startsWith("Attribute ")) return "values";
  // "IDEs", never "ides".
  if (ACRONYMS.has(words.split(" ").at(-1).toLowerCase())) return `${words}s`;
  if (/s$/i.test(words)) return words;
  if (/[^aeiou]y$/i.test(words)) return `${words.slice(0, -1)}ies`;
  if (/(x|z|ch|sh)$/i.test(words)) return `${words}es`;
  return `${words}s`;
}

/** The segment key in words: "service", or the attribute's own name. */
export function segmentWord(key) {
  if (key === SERVICE_NAME) return "service";
  if (isText(key) && key.startsWith(ATTRIBUTE_PREFIX)) {
    const name = key.slice(ATTRIBUTE_PREFIX.length);
    // A name that would read as the service split, or as nothing at all
    // (spaces only, or spaces at an end), is quoted, each space shown as ␣.
    const plain = name !== "service" && name.trim() === name && name !== "";
    if (plain) return name;
    return `Attribute ${JSON.stringify(name).replace(/ /g, "␣")}`;
  }
  return "";
}

/**
 * The segment keys the leading change is itself a value of: a split by one
 * would only draw again what the fork chart draws.
 */
export function ownSplitKeys(result) {
  const lead = eventById(result, leadEventId(result));
  return (OWN_ATTRIBUTES[lead?.kind] ?? []).map(
    (name) => ATTRIBUTE_PREFIX + name,
  );
}

/**
 * Where in the traffic the change sits, from the saved split
 * (`result.decompose`), or from `saved` in its shape, `{ segment_key,
 * split, reason }`, for a split picked on the page: `{ title, key, by,
 * answer, rows, even, unit }`, or null with nothing to show: no split, one
 * that does not apply, or a split by the leading change's own attribute,
 * which the fork chart already draws. A split that could not be read keeps
 * its title, with the reason as the answer and no rows. The rows are the
 * values the split shows, at most four, and the rest together ("Other"), so
 * they account for the whole change:
 * `{ key, label, before, after, change, changeText, n, range, worst }`. A
 * rate of a few sessions on a side reads "Too few", not its 0 points.
 * Numbers keep the split's own rounding (`digits`, `delta_display`); only an
 * uneven split has a worst row, read from the row's own flag. The answer
 * says "Even" only of rows that moved alike (splitEvenness).
 */
export function whereModel(result, saved = result?.decompose) {
  if (!isRow(saved)) return null;
  const key = isText(saved.segment_key) ? saved.segment_key : null;
  if (key && ownSplitKeys(result).includes(key)) return null;
  const split = isRow(saved.split) ? saved.split : null;
  const unit = isText(split?.unit) ? split.unit : unitOf(result);
  // A gap that is no real change did not change anywhere: the section says only
  // how it splits, and its rows are shown without a colour.
  const chance = chanceChangeOf(result);
  const delta = isNumber(split?.delta) ? split.delta : changeOf(result)?.delta;
  const by = segmentWord(key);
  let title = "Where it changed";
  if (chance) title = "How it splits";
  else if (isNumber(delta) && delta !== 0)
    title = delta < 0 ? "Where it dropped" : "Where it rose";
  const segments = listOf(split?.segments).filter(
    (row) => isRow(row) && row.kind !== "other",
  );
  // A split needs two rows to compare across (a value beside "Not set"
  // counts): with one, "Even across services" over a single row would say
  // nothing, so the section goes.
  const values = segments.filter((row) => row.kind !== "not_set").length;
  if (!values || segments.length < 2) {
    const reason = values === 0 ? SPLIT_REASONS[saved.reason] : null;
    return reason
      ? {
          title,
          key,
          by,
          answer: reason,
          rows: [],
          even: null,
          unit,
          reason: saved.reason,
        }
      : null;
  }
  const own = Number.isInteger(split.digits)
    ? split.digits
    : partDigits(delta, unit);
  // Money keeps at least the cents the title writes it with ("$0.061
  // ↑$0.011"): a split rounded for a rate would write a $0.011 rise as $0.
  const digits = unit === "USD" ? Math.max(own, partDigits(delta, unit)) : own;
  const even = typeof split.even === "boolean" ? split.even : null;
  const others = listOf(split.segments).filter(
    (row) => isRow(row) && row.kind === "other" && isNumber(row.change),
  );
  const rows = [...segments.slice(0, WHERE_ROWS), ...others].map((row, i) => {
    const before = isNumber(row.r0) ? row.r0 : null;
    const after = isNumber(row.r1) ? row.r1 : null;
    const change = isNumber(row.change) ? row.change : null;
    const named =
      row.kind !== "not_set" && row.key !== null && row.key !== undefined
        ? String(row.key)
        : "";
    let changeText = "–";
    if (change !== null && isThinRow(row, unit)) changeText = TOO_FEW;
    else if (change !== null) changeText = formatPart(change, unit, digits);
    else if (after !== null && before === null) changeText = "New";
    else if (before !== null && after === null) changeText = "Gone";
    let label = named.trim() ? named : "Not set";
    if (row.kind === "other") label = "Other";
    return {
      key: `${row.kind ?? "value"}-${named || i}`,
      label,
      before,
      after,
      change,
      changeText,
      n: isNumber(row.n1) ? row.n1 : null,
      range: isNumber(row.range) ? row.range : null,
      worst: even === false && row.worst === true,
    };
  });
  // "Overall" is the change the title names, written as it writes it: a
  // rate that moved 10 points or more in whole points ("−31", beside "↓31"),
  // not the split's own reading of the same change (−31.41). A split that
  // reads another change (a picked one that rose) keeps its own.
  const headline = changeOf(result) ?? chance;
  const sameChange =
    headline !== null &&
    isNumber(delta) &&
    Math.abs(delta - headline.delta) < SAME_CHANGE_POINTS;
  const points = sameChange
    ? writtenPoints(headline.before, headline.after, unit)
    : null;
  const shown = isNumber(split.delta_display) ? split.delta_display : delta;
  const overall =
    points !== null
      ? formatPart(points, unit, 1)
      : formatPart(unit === "USD" ? delta : shown, unit, digits);
  const worst = rows.find((row) => row.worst);
  const alike = splitEvenness(split, unit);
  let answer = `${overall} overall`;
  if (worst) {
    answer = `${worst.label} ${worst.changeText} · overall ${overall}`;
  } else if (alike !== null && alike !== EVENNESS.UNEVEN) {
    const how = alike === EVENNESS.EVEN ? "Even across" : `${NO_GAP} between`;
    answer = `${how} ${segmentPlural(key)} · ${overall} overall`;
  }
  const without = daysLeftOut(result, split);
  if (without) answer += `, without ${without}`;
  // The other attributes the run scored, which the page can show without a
  // read, and how many of them split evenly.
  const scored = listOf(saved.scored).filter(
    (item) => isRow(item) && isText(item.key) && item.key !== key,
  );
  const splits = isRow(saved.splits) ? saved.splits : {};
  const flat = scored.filter((item) => item.even === true);
  return {
    title,
    key,
    by,
    answer,
    rows,
    even,
    unit,
    grey: chance !== null || untestedChange(result),
    moreEven: flat.length,
    // What can be said of all of them: even, or only that no value stands
    // out from the others by more than chance.
    evenWord: flat.every(
      (item) => splitEvenness(splits[item.key], unit) === EVENNESS.EVEN,
    )
      ? "even"
      : NO_GAP.toLowerCase(),
    // Which they are, in words, as the opened list names them.
    evenSplits: flat.map((item) => segmentName(item.key) || item.key),
    options: [key, ...scored.map((item) => item.key)].filter(
      (option) => option === key || isRow(splits[option]),
    ),
  };
}

/**
 * Another split the run kept for the explanation (`decompose.splits`),
 * picked on the page, as whereModel draws it; null when it kept none for
 * that key.
 */
export function keptWhereModel(result, segmentKey) {
  const saved = result?.decompose;
  const split = isRow(saved?.splits) ? saved.splits[segmentKey] : null;
  if (!isRow(split)) return null;
  return whereModel(result, {
    ...saved,
    segment_key: segmentKey,
    split,
    reason: null,
  });
}

// ---------------------------------------------------------------- cost split

const COST_METRIC = "cost";
const OVERLAP = "overlap";

/** The two factors a change in cost per run splits into, in this order. */
export const COST_FACTORS = [
  { key: "tokens_per_trace", label: "Tokens per run" },
  { key: "cost_per_token", label: "Price per token" },
];

const PER_MILLION = 1e6;

// A topic's cost per session splits into the same two factors, read over
// its own sessions.
const TOPIC_COST = "cost_per_session";

function isCostMetric(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "topic_measure") return metric?.id === TOPIC_COST;
  return metric?.type !== "eval_metric" && metric?.id === COST_METRIC;
}

/** A relative change as a signed percent: "+9%", "−12%", "+0.4%". */
export function formatPercentChange(change) {
  if (!isNumber(change)) return "–";
  const pct = change * 100;
  const digits = Math.abs(pct) < 1 ? 1 : 0;
  const rounded = Number(pct.toFixed(digits));
  // "0%" is no change at all; one under a tenth of a percent keeps its sign.
  if (rounded === 0 && pct !== 0) return `${pct < 0 ? "−" : "+"}<0.1%`;
  const sign = rounded < 0 ? "−" : rounded > 0 ? "+" : "";
  return `${sign}${trim(Math.abs(rounded), digits)}%`;
}

// A price per 1M tokens, always with cents: "$2.50", "$0.075".
function formatPrice(value) {
  const text = Math.abs(value).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.abs(value) < 1 ? 3 : 2,
  });
  return `${value < 0 ? "−" : ""}$${text}`;
}

// A factor's values before and after, for its tooltip: tokens as counts,
// a price per token per million tokens, which a cent rounding would lose.
function factorValues(key, factor) {
  if (!isNumber(factor.before) || !isNumber(factor.after)) return "";
  if (key === "cost_per_token") {
    const before = formatPrice(factor.before * PER_MILLION);
    const after = formatPrice(factor.after * PER_MILLION);
    return `${before} → ${after} per 1M tokens`;
  }
  const before = formatValue(factor.before, "");
  const after = formatValue(factor.after, "");
  return `${before} → ${after} tokens`;
}

// One of what a topic's measure counts: "trace" for a topic of traces,
// else "session".
function topicUnitOne(metric) {
  const unit = isText(metric?.unit) ? metric.unit.trim().toLowerCase() : "";
  return unit === "traces" || unit === "trace" ? "trace" : "session";
}

/**
 * The cost split for changes that landed together on the cost metric, from
 * the saved split's factors (`result.decompose.split.factors`): `{ rows,
 * total, totalText }`, or null for any other verdict or metric, or when
 * either factor is missing (one alone does not multiply into the change).
 * `total` is the whole change in cost per run, `after / before − 1` of the
 * split's own totals, or the factors' product without them. Each row is
 * `{ key, label, lane, change, changeText, width, tip }`, in the factors'
 * order. `lane` is the lane of the one change among those that landed
 * together that can move the factor, as the server named it on the factor
 * (`event_id`, `lane`): a model or gateway change for the price per token,
 * a prompt, release, tool, knowledge base or new kind of request for the
 * tokens a run takes. Null when the server named none. The tooltip says
 * which change it moved with. `width` is its bar's share of the track, by
 * the size of the factor's log ratio, so the factor that moved cost per run
 * more has the longer bar even when the two pull apart. `per` is what the
 * cost is counted per: one of the topic's own unit ("session" or "trace",
 * as the server counts its facts) for a topic, "run" for the project's;
 * the tokens row says it ("Tokens per session").
 */
export function costFactorsModel(explanation) {
  const result = explanation?.result;
  if (result?.verdict?.kind !== OVERLAP || !isCostMetric(explanation)) {
    return null;
  }
  // The whole project's cost keeps its factors as its split; a topic's,
  // beside its split by attribute (`decompose.factors`).
  const saved = result?.decompose;
  let split = isRow(saved?.split) ? saved.split : null;
  if (isRow(saved?.factors)) split = saved.factors;
  const factors = isRow(split?.factors) ? split.factors : null;
  if (!factors) return null;
  const read = COST_FACTORS.map((item) => ({
    ...item,
    factor: factors[item.key],
  }));
  const valid = ({ factor }) =>
    isRow(factor) && isNumber(factor.change) && factor.change > -1;
  if (!read.every(valid)) return null;
  const totals =
    isNumber(split.before) && isNumber(split.after) && split.before > 0;
  const ratio = totals
    ? split.after / split.before
    : read.reduce((product, { factor }) => product * (1 + factor.change), 1);
  const total = ratio - 1;
  if (!isNumber(total)) return null;
  // The factors multiply into the change, so their log ratios add up to its
  // own: bars on that scale show which factor moved it more.
  const sizes = read.map(({ factor }) => Math.abs(Math.log1p(factor.change)));
  const whole = Math.abs(Math.log1p(total));
  const scale = Math.max(isNumber(whole) ? whole : 0, ...sizes) || 1;
  const metric = explanation?.request?.metric ?? explanation?.metric;
  const per = metric?.type === "topic_measure" ? topicUnitOne(metric) : "run";
  const rows = read.map(({ key, label: named, factor }, i) => {
    const label =
      key === "tokens_per_trace" ? named.replace(/run$/, per) : named;
    const event = isText(factor.event_id)
      ? eventById(result, factor.event_id)
      : null;
    const lane =
      LANES.includes(factor.lane) && event?.kind === factor.lane
        ? factor.lane
        : null;
    const moved =
      lane && isText(event?.label) ? `Moved with ${event.label.trim()}` : "";
    const tip = [label, factorValues(key, factor), moved];
    return {
      key,
      label,
      lane,
      change: factor.change,
      changeText: formatPercentChange(factor.change),
      width: (sizes[i] / scale) * 100,
      tip: tip.filter(Boolean).join(" · "),
    };
  });
  return { rows, total, totalText: formatPercentChange(total), per };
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
  // The same days the headline reads its two levels from: the change
  // point's segment before the onset and the one after it (as the server's
  // split reads them), else a before window as long as the after one.
  const segments = listOf(result?.change?.segments);
  const first = segments.find(
    (s) => timeOf(s?.end) !== null && timeOf(s.end) < onset,
  );
  const later = segments.find(
    (s) => timeOf(s?.start) !== null && timeOf(s.start) >= onset,
  );
  const step =
    explanation?.request?.window?.bucket === "day" ? 24 * HOUR_MS : HOUR_MS;
  const from =
    first && timeOf(first.start) !== null
      ? Math.max(start, timeOf(first.start))
      : Math.max(start, onset - (end - onset));
  const to =
    later && timeOf(later.end) !== null
      ? Math.min(end, timeOf(later.end) + step)
      : end;
  return {
    window,
    before: [toIso(from), toIso(onset)],
    after: [toIso(onset), toIso(Math.max(onset, to))],
  };
}

// The lanes whose changes split traces: the version or model each ran.
const SPLIT_LANES = ["prompt", "model"];
const OTHER_SIDE = { prompt: "other versions", model: "other models" };
// The side a prompt version is compared with in a before/after report.
const EARLIER_VERSIONS = "earlier versions";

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
    label: groupNameOf(event) || String(ref),
  };
}

/**
 * The live topic an explanation is about, as Ask's hand-over takes one:
 * `{ lens, topicId, name }`, or null for any other number and for a report
 * sample's topic, which lives in its report run rather than in Topics.
 */
/**
 * Whether the page's last row asks Ask about the change: for a project's
 * number, a live topic's and a number over all topics of a grouping (Ask
 * reads it as the whole project's). Not for a report sample's topic, which
 * lives in its report run that Ask does not read, nor for a topic asked
 * inside filters, which would reach Ask whole, nor for one that is no longer
 * in the project.
 */
export function asksAboutChange(explanation) {
  const metric = explanation?.request?.metric;
  if (metric?.type !== "topic_measure") return true;
  if (explanation.topic_gone) return false;
  if (Number(explanation.request?.scope?.filter_count) > 0) return false;
  return Boolean(explainedTopic(explanation)) || isAllTopicsMetric(metric);
}

export function explainedTopic(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type !== "topic_measure" || isText(metric.run_id)) return null;
  if (!isText(metric.topic_id) || !isText(metric.lens)) return null;
  return {
    lens: metric.lens,
    topicId: metric.topic_id,
    name: isText(metric.name) ? metric.name.trim() : "",
  };
}

/**
 * The scope in words: "Whole project · Nov 18 – Dec 1", or the topic's
 * name in its place for a topic ("Refund status · Nov 18 – Dec 1").
 */
export function scopeText(explanation) {
  const topic = explainedTopic(explanation);
  return [
    topic ? topic.name || "This topic" : "Whole project",
    windowLabel(explanation?.request),
  ]
    .filter(Boolean)
    .join(" · ");
}

// What a hand-over's answers are split by, as Ask's banner says it.
const SPLIT_WORD = { prompt: "prompt version", model: "model" };

// The banner Ask shows over a question handed over from an explanation:
// where it came from, what the answers are split by ("· split by prompt
// version"), and the way back to it. Null without the ids that make the
// link.
function explanationBack(explanation) {
  const id = explanation?.id;
  const key = id === undefined || id === null ? "" : String(id);
  const projectId = explanation?.project_id;
  if (!isText(key) || !isText(projectId)) return null;
  const by = SPLIT_WORD[versionSplit(explanation?.result)?.lane];
  const split = by ? ` · split by ${by}` : "";
  return {
    label: "Back",
    href: paths.dashboard.insightsHub.why(projectId, key),
    from: `From the explanation: ${shortQuestionOf(explanation)}${split}`,
  };
}

// The seed both hand-offs share: the explanation's scope (the whole
// project or its topic, its window as a custom range), the windows it
// compares, the split by version, the page's question without its levels
// and id, so the page it opens can name the explanation, and the way back
// to it. A topic's units are Topics' own (`unit`, sessions unless said).
function scopeSeed(explanation, { unit = "sessions" } = {}) {
  const windows = changeWindows(explanation);
  const scope = explanation?.request?.scope;
  const id = explanation?.id;
  const topic = explainedTopic(explanation);
  const back = explanationBack(explanation);
  return {
    unit: topic ? unit : "traces",
    filters: Array.isArray(scope?.filters) ? scope.filters : [],
    ...(windows ? { dateOption: "Custom", window: windows.window } : {}),
    ...(topic ? { topic } : {}),
    label: scopeText(explanation),
    source: WHY_SEED_SOURCE,
    title: shortQuestionOf(explanation),
    explanationId:
      id === undefined || id === null || id === "" ? null : String(id),
    windows: windows ? { before: windows.before, after: windows.after } : null,
    split: versionSplit(explanation?.result),
    ...(back ? { back } : {}),
  };
}

/**
 * What the hub's Ask opens with for a question about this change: the
 * scope, the question, the windows and the split. The question carries no
 * answer type: Ask's editor sets it, and it can be changed there before it
 * runs. Ask reads the scope and the question; while the explainer flag is
 * on it also splits the run's answers by `split` (or, without one, before
 * and after the onset from `windows`). A suggested question that names its
 * worse answer carries it as `bad`, so the split can show which side reads
 * worse.
 */
export function askSeed(explanation, question, options = {}) {
  const bad = askQuestions(explanation).find(
    (item) => item.question === question,
  )?.bad;
  const seed = scopeSeed(explanation, options);
  // The days a report from this change reads too, from the first day
  // compared before the change to the last after it, so both hand-offs
  // read and name the same days.
  const before = seed.windows?.before;
  const after = seed.windows?.after;
  if (before && after) {
    const days = windowLabel({ window: { start: before[0], end: after[1] } });
    const scope = seed.topic
      ? seed.topic.name || "This topic"
      : "Whole project";
    seed.window = [before[0], after[1]];
    seed.label = [scope, days].filter(Boolean).join(" · ");
  }
  return { ...seed, questions: [{ question }], ...(bad ? { bad } : {}) };
}

const onsetDay = (result) =>
  changeOf(result) ? dayOf(result.change.onset.t) : "";

// Normal ups and downs have no onset: their one suggestion asks about the
// day the page checked, the end of the last stretch it read, as the
// design's generic chip does.
function noiseDay(explanation) {
  const result = explanation?.result;
  if ((result?.family ?? explanation?.family) !== "noise") return "";
  const segments = result?.change?.segments;
  const end = Array.isArray(segments) ? segments.at(-1)?.end : null;
  return isText(end) ? dayOf(end) : "";
}

// Suggestions at most.
const ASK_CHIPS = 3;

// A change's name as a chip writes it, short enough that two chips naming
// it still read apart: a prompt version by its version alone ("Prompt
// v2.4", not "support-agent system prompt v2.4"); any other by its label.
const PROMPT_VERSION = /\s(v[\w.-]+)$/i;
export function askName(event) {
  const name = isText(event?.label) ? event.label.trim() : "";
  const version = event?.kind === "prompt" ? PROMPT_VERSION.exec(name) : null;
  return version ? `Prompt ${version[1]}` : name;
}

// The question the explanation's family asks of each trace first: whether
// it was scored correctly when the way it is measured changed, whether it
// is a new kind of request when the users changed, and otherwise whether
// replies changed after the change that leads. Null with nothing to name.
// `bad` is the worse answer where the question has one: No for the score,
// and Yes for a change in replies when the number got worse.
function familyQuestion(explanation) {
  const result = explanation?.result;
  const family = result?.family ?? explanation?.family;
  if (family === "noise") return null;
  if (family === "measurement") {
    return { key: "score", question: "Was this scored correctly?", bad: "No" };
  }
  if (family === "users") {
    return { key: "requests", question: "Is this a new kind of request?" };
  }
  const name = askName(eventById(result, leadEventId(result)));
  if (!name) return null;
  const worse =
    changeIsWorse(explanation?.request, changeOf(result)?.delta) === true;
  return {
    key: "cause",
    question: `Did replies change after ${name}?`,
    ...(worse ? { bad: "Yes" } : {}),
  };
}

// The named value where it moved most, from "Where it dropped".
function whereQuestion(explanation) {
  const worst = whereModel(explanation?.result)?.rows?.find(
    (row) => row.worst && row.label !== "Not set",
  );
  if (!worst) return null;
  const result = explanation?.result;
  const worse = changeIsWorse(explanation?.request, changeOf(result)?.delta);
  // A service reads by its name ("in checkout"); an attribute's value
  // names its attribute too ("for plan_tier plus"), or it reads as nothing.
  // The attribute keeps its own spelling: one word, within the chip's six.
  const key = result?.decompose?.segment_key;
  const attribute =
    isText(key) && key.startsWith(ATTRIBUTE_PREFIX) ? segmentWord(key) : "";
  const where = attribute
    ? `for ${attribute} ${worst.label}`
    : `in ${worst.label}`;
  return {
    key: "where",
    question:
      worse === true ? `What went wrong ${where}?` : `What changed ${where}?`,
  };
}

// The units with the change that leads that went wrong, as the design's
// second chip asks ("Which v2.4 replies escalated?"): only for a change to
// the agent that made the number worse.
function failuresQuestion(explanation) {
  const result = explanation?.result;
  const family = result?.family ?? explanation?.family;
  if (family && family !== "agent") return null;
  const name = askName(eventById(result, leadEventId(result)));
  const worse =
    changeIsWorse(explanation?.request, changeOf(result)?.delta) === true;
  if (!name || !worse) return null;
  const unit = explainedTopic(explanation) ? "sessions" : "traces";
  return { key: "failures", question: `Which ${name} ${unit} went wrong?` };
}

/**
 * Suggested questions, `{ key, question }`, up to three, written only from
 * what the snapshot saved: the family's question (or the change that
 * leads), the units with that change that went wrong, the value where it
 * moved most, and what changed around the day the number started to move,
 * the first three that apply.
 */
export function askQuestions(explanation) {
  const day = onsetDay(explanation?.result) || noiseDay(explanation);
  return [
    familyQuestion(explanation),
    failuresQuestion(explanation),
    whereQuestion(explanation),
    day ? { key: "day", question: `What changed around ${day}?` } : null,
  ]
    .filter(Boolean)
    .slice(0, ASK_CHIPS);
}

/**
 * The question a report from this change starts with, in the units the
 * report reads (`unit`: "sessions" for a topic's sessions, else "traces").
 */
export function reportQuestion(explanation, unit = "traces") {
  const result = explanation?.result;
  const split = versionSplit(result);
  // A prompt version is compared with the versions before it, as the
  // design asks ("What do v2.4 sessions do differently from earlier
  // versions?"); a model with the models its traffic ran on.
  if (split?.lane === "prompt") {
    return `What do ${split.label} ${unit} do differently from ${EARLIER_VERSIONS}?`;
  }
  if (split) {
    const other = OTHER_SIDE[split.lane];
    return `What do ${unit} with ${split.label} do differently from ${other}?`;
  }
  const day = onsetDay(result);
  if (day) return `What changed around ${day}?`;
  return `What changed in ${metricLabel(explanation) || "this number"}?`;
}

/**
 * The two groups a before/after report compares, `{a, b, split?}` each
 * group `{label, window?}`. Where a prompt version or a model leads, the
 * groups are what each unit ran (`split`, the server puts each unit in its
 * group by its LLM spans): "Prompt v2.4" against "earlier versions", or the
 * model against "other models". Otherwise the days after the change
 * against the days before ("After the change" and "Before the change").
 * Null without both windows.
 */
export function reportGroups(seed) {
  const before = seed?.windows?.before;
  const after = seed?.windows?.after;
  if (!before || !after) return null;
  const split = seed?.split;
  if (split && OTHER_SIDE[split.lane]) {
    return {
      a: { label: split.label },
      b: {
        label: split.lane === "prompt" ? EARLIER_VERSIONS : OTHER_SIDE.model,
      },
      // The days both groups are read over: a topic's sessions are handed
      // over by id, with no days of their own.
      split: {
        lane: split.lane,
        value: split.value,
        window: [before[0], after[1]],
      },
    };
  }
  return {
    a: { label: "After the change", window: after },
    b: { label: "Before the change", window: before },
  };
}

/**
 * What the hub's new report opens with: a starting question, and its
 * scope. With a change inside the window the report compares two groups
 * (`compare`) over the days before and after the change, both read, so
 * its scope runs from the first to the last of them; without an onset it
 * reads the whole window. The windows and the split ride along.
 */
export function reportSeed(explanation, options = {}) {
  const seed = scopeSeed(explanation, options);
  const after = seed.windows?.after ?? null;
  const compare = reportGroups(seed);
  const read = compare ? [seed.windows.before[0], after[1]] : after;
  const days = read
    ? windowLabel({ window: { start: read[0], end: read[1] } })
    : windowLabel(explanation?.request);
  const scope = seed.topic ? seed.topic.name || "This topic" : "Whole project";
  return {
    ...seed,
    ...(read ? { dateOption: "Custom", window: read } : {}),
    ...(compare ? { compare } : {}),
    label: [scope, days].filter(Boolean).join(" · "),
    question: reportQuestion(explanation, seed.unit),
  };
}

// ---------------------------------------------------------------- split picker

/** The split by service, which every project has. */
export const SERVICE_SPLIT = SERVICE_NAME;

/**
 * The body of POST /tracer/why/decompose/ that splits the explanation's
 * change by `segmentKey` over the windows its saved split compares, the
 * same length either side of the onset. The leading change goes with it,
 * so the server refuses a split by its own attribute too. Null without a
 * project, a metric, an onset inside the window or a key, and for cost,
 * which splits into factors, not by key.
 */
export function splitRequest(explanation, projectId, segmentKey) {
  const windows = changeWindows(explanation);
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (!isText(projectId) || !isText(segmentKey) || !windows?.before) {
    return null;
  }
  if (!isText(metric?.type) || !isText(metric?.id)) return null;
  // A topic's measure is not a series the split reads: its saved split is
  // the only one, so "Split by" stays a plain label rather than offer picks
  // the server refuses.
  if (metric.type === "topic_measure") return null;
  // A split reads the whole project: an explanation asked inside filters
  // keeps its saved split only, rather than compare traffic it left out.
  if (listOf(explanation?.request?.scope?.filters).length > 0) {
    return null;
  }
  if (isCostMetric(explanation)) return null;
  const lead = eventById(explanation.result, leadEventId(explanation.result));
  return {
    project_id: projectId,
    metric: { type: metric.type, id: metric.id },
    before: { start: windows.before[0], end: windows.before[1] },
    after: { start: windows.after[0], end: windows.after[1] },
    segment_key: segmentKey,
    ...(LANES.includes(lead?.kind) ? { candidate: { kind: lead.kind } } : {}),
  };
}

/** One split read: its result, in the shape the saved split keeps. */
export async function fetchSplit(body, signal) {
  const response = await axios.post(apiPath("/tracer/why/decompose/"), body, {
    signal,
  });
  return response?.data?.result ?? null;
}

/**
 * The change split by a picked key. Each read is a bounded scan, so a key
 * is read once: no retry, and not again while it is cached. Off without a
 * read to make.
 */
export function useWhySplit(explanation, projectId, segmentKey) {
  const body = splitRequest(explanation, projectId, segmentKey);
  return useQuery({
    queryKey: whyKeys.split(body),
    queryFn: ({ signal }) => fetchSplit(body, signal),
    enabled: Boolean(body),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
    // The section says what failed; the server's own words are not shown.
    meta: { errorHandled: true },
  });
}

/** Where it moved for a picked key, from its read, as `whereModel` reads it. */
export const pickedWhereModel = (result, segmentKey, split) =>
  whereModel(result, { segment_key: segmentKey, split, reason: null });

/** What the section says when a picked split could not be read. */
export function splitErrorText(error) {
  const status = errorStatus(error);
  if (status === 400) return "Can't split by this key";
  if (status === 503) return SPLIT_REASONS.unavailable;
  return "Could not load this split";
}

// Attributes a split cannot use, by the design's rule (attrs.js
// splitReason): an ID holds one value per session or user ("session.id",
// "user.id", "shop.store_id"), a date one per moment ("created_at",
// "shop.account_created"). Read from the name, as the catalog says no more.
const ID_NAME = /(?:^|[._])(?:id|uuid|[a-z0-9]+_id)$/i;
const DATE_NAME =
  /(?:^|[._])(?:[a-z0-9]+_)?(?:created|updated|date|time|timestamp)(?:_at)?$|_at$/i;

/** Whether a split by the attribute `name` can say anything. */
export const splittableName = (name) =>
  !ID_NAME.test(name) && !DATE_NAME.test(name);

/**
 * The keys the picker lists, `{ key, label }`: the service, then each
 * attribute the property catalog names, once each, as `attr:<name>`, by
 * its raw key as tracing names it (the design's attrs.js). IDs and dates
 * are left out: one value per session splits nothing.
 */
export function splitOptions(metrics) {
  const options = [{ key: SERVICE_NAME, label: segmentWord(SERVICE_NAME) }];
  const seen = new Set([SERVICE_NAME]);
  listOf(metrics).forEach((metric) => {
    const name = metric?.name;
    // The split reads an attribute's string values only, so an attribute
    // seen with any other type (or with none named) is not offered. A name
    // of spaces is a name; only an empty one is not.
    const types = metric?.attribute_types;
    if (typeof name !== "string" || name === "") return;
    if (!Array.isArray(types) || types.length !== 1) return;
    if (types[0] !== "string") return;
    if (!splittableName(name)) return;
    const key = ATTRIBUTE_PREFIX + name;
    if (seen.has(key)) return;
    seen.add(key);
    options.push({ key, label: segmentWord(key) });
  });
  return options;
}

/**
 * Whether a menu item's `label` matches what was typed in its menu's search
 * box: every word of `query`, in any order and case. An empty search
 * matches everything.
 */
export function menuMatch(label, query) {
  const words = String(query ?? "")
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean);
  const text = String(label ?? "").toLowerCase();
  return words.every((word) => text.includes(word));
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

// ---------------------------------------------------------------- scope

// ATTRIBUTE_PREFIX is declared with the split readers above.
const SERVICE_KEY = "service_name";

const isScopeKey = (key) =>
  key === SERVICE_KEY ||
  (isText(key) &&
    key.startsWith(ATTRIBUTE_PREFIX) &&
    key.length > ATTRIBUTE_PREFIX.length);

/**
 * The filters a saved explanation was asked inside, `[{ key, op, value }]`,
 * or [] for the whole project. A row the page cannot read is left out.
 */
export function scopeFilters(explanation) {
  const filters = explanation?.request?.scope?.filters;
  if (!Array.isArray(filters)) return [];
  return filters
    .filter(
      (filter) =>
        filter &&
        isScopeKey(filter.key) &&
        filter.op === "eq" &&
        typeof filter.value === "string",
    )
    .map(({ key, op, value }) => ({ key, op, value }));
}

/**
 * A filter in words, e.g. "Language is Spanish" or "Service is checkout".
 * Only the name's first letter is raised; the value is shown as saved.
 */
export function filterText(filter) {
  const name =
    filter.key === SERVICE_KEY
      ? "Service"
      : filter.key.slice(ATTRIBUTE_PREFIX.length);
  return `${name.charAt(0).toUpperCase()}${name.slice(1)} is ${filter.value}`;
}

/**
 * Whether the page was opened from a view with filters on: the link that
 * opened it sets `location.state.filters` to a non-empty list.
 */
export function openedFiltered(locationState) {
  const filters = locationState?.filters;
  return Array.isArray(filters) && filters.length > 0;
}

// ---------------------------------------------------------------- compare

/** The comparison of the days before a release with the days after it. */
export const COMPARE_BEFORE_MARKER = "before_marker";

/** The share of one answer in an Ask run, as the explainer names it. */
export const ASK_ANSWER = "ask_answer";

// The saved comparison around a release, or null.
function comparedRelease(explanation) {
  const compare = explanation?.request?.compare;
  return compare?.mode === COMPARE_BEFORE_MARKER ? compare : null;
}

/**
 * The body that asks the same question as a saved explanation: its
 * project, measure, window and any scope filters. With a release's id it
 * compares the days before that release with the days after it; the server
 * works out both sides from the release's time and takes only the window's
 * length from here. Without one, `compare` and `marker_id` are left out.
 */
export function explanationRequest(explanation, { markerId = null } = {}) {
  const request = explanation?.request ?? {};
  const metric = request.metric ?? explanation?.metric ?? {};
  const window = request.window ?? {};
  const body = {
    project_id: explanation?.project_id ?? null,
    metric:
      metric.type === ASK_ANSWER
        ? {
            type: metric.type,
            task_id: metric.task_id,
            config_id: metric.config_id,
            label: metric.label,
          }
        : { type: metric.type, id: metric.id },
    start: window.start,
    end: window.end,
  };
  if (isText(window.bucket)) body.bucket = window.bucket;
  const filters = scopeFilters(explanation);
  if (filters.length > 0) body.scope = { filters };
  // An Ask answer keeps the step its page found, unless compared around a
  // release instead.
  if (
    metric.type === ASK_ANSWER &&
    isText(request.split_at) &&
    !isText(markerId)
  ) {
    body.split_at = request.split_at;
  }
  if (isText(markerId)) {
    // A comparison's window holds both sides of its release; asked again,
    // each side is as long as one of them.
    const side = comparedRelease(explanation)?.before;
    if (isText(side?.start) && isText(side?.end)) {
      body.start = side.start;
      body.end = side.end;
    }
    body.compare = COMPARE_BEFORE_MARKER;
    body.marker_id = markerId;
  }
  return body;
}

// Compare's "Previous 7 days": the last days of the window against as many
// days before them.
export const PREVIOUS_DAYS = 7;
const PREVIOUS_MS = PREVIOUS_DAYS * 24 * HOUR_MS;

/**
 * A start's body (`body`, the same question with no release) asked as the
 * last PREVIOUS_DAYS days of its window against the PREVIOUS_DAYS before
 * them: the window is the two weeks up to its end, and the change is read
 * across their midpoint (`split_at`), not searched for. Null when the
 * window has no end.
 */
export function previousDaysRequest(body) {
  const raw = timeOf(body?.end);
  if (raw === null) return null;
  // The last whole bucket's end: a day's own midnight, so each side is
  // seven whole days and no day sits on both.
  const end = wholeBucketEnd(raw, body?.bucket);
  return {
    ...body,
    ...(end === raw ? {} : { end: new Date(end).toISOString() }),
    start: new Date(end - 2 * PREVIOUS_MS).toISOString(),
    split_at: new Date(end - PREVIOUS_MS).toISOString(),
  };
}

const DAY_SPAN_MS = 24 * HOUR_MS;

// A side of a split needs this many points to be compared, as the server's
// change test reads it.
const MIN_SIDE_DAYS = 3;

/**
 * The days a custom split can fall on, as a date field takes them
 * ("2026-12-04"): `{ min, max }`, so each side keeps MIN_SIDE_DAYS whole
 * days, as the server needs to compare them; null for an Ask answer or a
 * window too short for that.
 */
export function customDayRange(explanation) {
  const request = explanation?.request ?? {};
  if ((request.metric ?? explanation?.metric)?.type === ASK_ANSWER) {
    return null;
  }
  const start = timeOf(request.window?.start);
  const end = timeOf(request.window?.end);
  if (start === null || end === null) return null;
  const firstDay = Math.ceil(start / DAY_SPAN_MS) * DAY_SPAN_MS;
  const lastDay = Math.floor(end / DAY_SPAN_MS) * DAY_SPAN_MS - DAY_SPAN_MS;
  const first = firstDay + MIN_SIDE_DAYS * DAY_SPAN_MS;
  const last = lastDay - (MIN_SIDE_DAYS - 1) * DAY_SPAN_MS;
  if (last < first) return null;
  const day = (t) => new Date(t).toISOString().slice(0, 10);
  return { min: day(first), max: day(last) };
}

/**
 * The question asked again across a day the user picked ("2026-12-10"):
 * the days before its UTC midnight against the days from it, over the
 * same window. null for a day that does not parse.
 */
export function customDayRequest(body, day) {
  const at = Date.parse(`${day}T00:00:00Z`);
  if (!body || !Number.isFinite(at)) return null;
  return { ...body, split_at: new Date(at).toISOString() };
}

/**
 * The day a custom comparison splits at ("Dec 10"), or "" for any other:
 * a number other than an Ask answer, read across a UTC midnight that is
 * not "Previous 7 days".
 */
export function customSplitDay(explanation) {
  const request = explanation?.request ?? {};
  if ((request.metric ?? explanation?.metric)?.type === ASK_ANSWER) return "";
  if (comparesPreviousDays(explanation) || isText(request.before_end)) {
    return "";
  }
  const split = timeOf(request.split_at);
  if (split === null || split % DAY_SPAN_MS !== 0) return "";
  return dayOfTime(split);
}

// The end of the last whole UTC day (or hour) at or before `t`.
function wholeBucketEnd(t, bucket) {
  const step = bucket === "day" ? 24 * HOUR_MS : HOUR_MS;
  return Math.floor(t / step) * step;
}

/**
 * What a topic's days were set against, as its page names it: "Previous 30
 * days" for as many days before them, "The 7 days before" for a shorter
 * range, "Same day last week" where those days end before the range starts
 * (`before_end`). "" for any other explanation: only a topic's page asks
 * across the time its range begins.
 */
export function comparedDaysLabel(explanation) {
  const request = explanation?.request ?? {};
  if ((request.metric ?? explanation?.metric)?.type !== "topic_measure") {
    return "";
  }
  const start = timeOf(request.window?.start);
  const split = timeOf(request.split_at);
  const end = timeOf(request.window?.end);
  if (start === null || split === null || end === null) return "";
  const until = timeOf(request.before_end);
  if (until !== null && until < split) {
    if (split - start !== PREVIOUS_MS) return dayRange(start, until - 1);
    return until - start > DAY_SPAN_MS
      ? "Same days last week"
      : "Same day last week";
  }
  const days = Math.round((split - start) / DAY_SPAN_MS);
  if (days < 1) return "";
  const noun = days === 1 ? "day" : "days";
  return end - split === split - start
    ? `Previous ${days} ${noun}`
    : `The ${days} ${noun} before`;
}

/**
 * Whether the explanation compares the last PREVIOUS_DAYS days with the
 * days before them, as "Previous 7 days" asks: a number other than an Ask
 * answer read across a time that many days before the window's end.
 */
export function comparesPreviousDays(explanation) {
  const request = explanation?.request ?? {};
  if ((request.metric ?? explanation?.metric)?.type === ASK_ANSWER) {
    return false;
  }
  const split = timeOf(request.split_at);
  const end = timeOf(request.window?.end);
  return split !== null && end !== null && end - split === PREVIOUS_MS;
}

// The last PREVIOUS_DAYS days against the days before them, from the
// explanation's window end: `{ start, split, end }` in ms, the window's end
// held to a whole bucket, as previousDaysRequest asks them; null without
// an end, and for an Ask answer, whose rows hold only its run's own days.
function previousDaysSpan(explanation) {
  const request = explanation?.request ?? {};
  if ((request.metric ?? explanation?.metric)?.type === ASK_ANSWER) {
    return null;
  }
  const raw = timeOf(request.window?.end);
  if (raw === null) return null;
  // Whole days either side, none in both.
  const end = wholeBucketEnd(raw, request.window?.bucket);
  const split = end - PREVIOUS_MS;
  return { start: split - PREVIOUS_MS, split, end };
}

// The series' points with a time and a value, in time order.
function readPoints(explanation) {
  const points = explanation?.result?.series?.points;
  return (Array.isArray(points) ? points : [])
    .map((point) => ({ t: timeOf(point?.t), value: point?.value }))
    .filter((point) => point.t !== null && isNumber(point.value))
    .sort((a, b) => a.t - b.t);
}

// The UTC midnight a time falls on, and the last moment of its day.
const dayStartOf = (t) => Math.floor(t / DAY_SPAN_MS) * DAY_SPAN_MS;
const dayEndOf = (t) => dayStartOf(t) + DAY_SPAN_MS - 1;

/**
 * The days either side for "Previous 7 days", as its menu item and toast
 * name them: `{ before, after }` ("Nov 18–24", "Nov 25–Dec 1"), from the
 * explanation's window end. Each side keeps only the days its series has
 * points on, so a series that starts later than the 14 days names the days
 * it reads ("Before Dec 5–9", not "Dec 3–9"). Null without an end, and for
 * an Ask answer.
 */
export function previousDaysWindows(explanation) {
  const span = previousDaysSpan(explanation);
  if (!span) return null;
  const points = readPoints(explanation);
  const first = points.length ? dayStartOf(points[0].t) : span.start;
  const last = points.length ? dayEndOf(points.at(-1).t) : span.end - 1;
  return {
    before: dayRange(Math.max(span.start, first), span.split - 1),
    after: dayRange(span.split, Math.min(span.end - 1, last)),
  };
}

// The page's address says when the explanation is read over the last 7
// days against the 7 before them (`?compare=previous`).
export const COMPARE_VIEW_PARAM = "compare";
export const PREVIOUS_VIEW = "previous";

/**
 * "Previous 7 days" read on the explanation itself, as the design's
 * Compare does it: the explanation still uses the day the change started,
 * and only the two stretches its numbers are read over move, to the last
 * PREVIOUS_DAYS days against the days before them, from the points it
 * drew. Each side's level is the mean of its points, as the change found
 * reads its own. `{ before, after, delta, windows }`, or null when either
 * side has no point.
 */
export function previousDaysView(explanation) {
  const span = previousDaysSpan(explanation);
  if (!span) return null;
  const points = readPoints(explanation);
  const side = (lo, hi) => points.filter((p) => p.t >= lo && p.t < hi);
  const before = side(span.start, span.split);
  const after = side(span.split, span.end);
  if (!before.length || !after.length) return null;
  const mean = (list) =>
    list.reduce((sum, p) => sum + p.value, 0) / list.length;
  const level = { before: mean(before), after: mean(after) };
  return {
    ...level,
    delta: level.after - level.before,
    windows: previousDaysWindows(explanation),
  };
}

/**
 * Whether "Previous 7 days" is read on this explanation in place: a change
 * found in its series, not one asked around a release or across a day of
 * its own, and with points on both sides.
 */
export function previousDaysInPlace(explanation) {
  if (!changeOf(explanation?.result)) return false;
  const request = explanation?.request ?? {};
  if (request.split_at || comparedRelease(explanation)) return false;
  return previousDaysView(explanation) !== null;
}

/**
 * What the page shows for its address's `compare` value: the last 7 days
 * read in place (previousDaysView) when it asks for them and the
 * explanation can be read that way, else null.
 */
export function shownPreviousDays(explanation, view) {
  if (view !== PREVIOUS_VIEW || !previousDaysInPlace(explanation)) return null;
  return previousDaysView(explanation);
}

/** The release a saved explanation was compared against, or null. */
export function comparedMarkerId(explanation) {
  const compare = comparedRelease(explanation);
  return isText(compare?.marker_id) ? compare.marker_id : null;
}

/**
 * What a comparison around a release was read against, in the words its
 * sources give, e.g. "Before and after v1.4.2, against the same weekday".
 * "" for an explanation that is not one.
 */
export function baselineWord(explanation) {
  const compare = comparedRelease(explanation);
  if (!compare) return "";
  const sources = explanation?.result?.sources;
  const row = Array.isArray(sources)
    ? sources.find((source) => source?.source === "baseline")
    : null;
  if (isText(row?.word)) return row.word;
  return isText(compare.name) ? `Before and after ${compare.name}` : "";
}

// The longest window the server looks for a change in. Two stretches of a
// topic's days set against each other (`split_at`) may reach further.
const SEARCHED_MS = 42 * 24 * HOUR_MS;

// A question over the window it can be asked over: one asked again from a
// month against the month before it, with no split of its own, takes the
// last days the server reads.
function withinReach(body) {
  const start = timeOf(body?.start);
  const end = timeOf(body?.end);
  if (body?.split_at || start === null || end === null) return body;
  if (end - start <= SEARCHED_MS) return body;
  return { ...body, start: new Date(end - SEARCHED_MS).toISOString() };
}

/**
 * Starts an explanation: `{ id, status }`. `config` goes to the request,
 * e.g. `{ upgradeRefusalHandled: true }` from a caller that says a licence
 * refusal itself, so the app does not also say it in a toast.
 */
export async function startExplanation(question, config = null) {
  const path = apiPath("/tracer/why/explanations/");
  const body = withinReach(question);
  const args = config ? [path, body, config] : [path, body];
  const response = await axios.post(...args);
  return response?.data?.result ?? null;
}

// ---------------------------------------------------------------- measures

/** The system metrics an explanation can ask about, in the page's words. */
export const SYSTEM_MEASURES = Object.freeze([
  { type: "system_metric", id: "error_rate", label: "Error rate" },
  { type: "system_metric", id: "latency_p50", label: "Latency (typical)" },
  {
    type: "system_metric",
    id: "latency_p95",
    label: "Latency (slowest 1 in 20)",
  },
  { type: "system_metric", id: "cost", label: "Cost" },
  { type: "system_metric", id: "span_count", label: "Span count" },
]);

/** Whether a saved explanation is about this measure. */
export function isCurrentMeasure(explanation, measure) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  return Boolean(
    metric &&
      measure &&
      metric.type === measure.type &&
      String(metric.id ?? "").toLowerCase() ===
        String(measure.id ?? "").toLowerCase(),
  );
}

/**
 * The body that asks a saved explanation's question about another measure:
 * the same project and windows, also around the same release. An Ask
 * answer's step is that answer's own, so it is left out. Filters are read
 * for system metrics only, so an eval is asked about the whole project.
 */
export function measureRequest(explanation, measure) {
  const body = explanationRequest(explanation, {
    markerId: comparedMarkerId(explanation),
  });
  delete body.split_at;
  if (measure.type !== "system_metric") delete body.scope;
  return { ...body, metric: { type: measure.type, id: measure.id } };
}

// Evals that return choices have no single value to explain.
const CHOICE_OUTPUTS = new Set(["CHOICE", "CHOICES"]);

/** A project's evals from the metrics catalog, as measures. */
export function evalMeasures(rows) {
  return (Array.isArray(rows) ? rows : [])
    .filter(
      (row) =>
        row?.category === "eval_metric" &&
        isText(row.name) &&
        !CHOICE_OUTPUTS.has(
          String(row.output_type ?? row.outputType ?? "").toUpperCase(),
        ),
    )
    .map((row) => {
      const name = row.display_name ?? row.displayName;
      return {
        type: "eval_metric",
        id: row.name,
        label: isText(name) ? name : row.name,
      };
    });
}

/**
 * One page of the project's evals, one per configured eval: `{ measures,
 * listed, hasMore }`. `listed` counts the evals the page held before those
 * that cannot be explained were left out, so a project with no evals reads
 * apart from one whose evals all return choices.
 */
export async function fetchEvalMeasures(projectId, signal, page = 1) {
  const response = await axios.get(apiPath("/tracer/dashboard/metrics/"), {
    params: {
      project_ids: projectId,
      per_eval_config: true,
      category: "eval_metric",
      exclude_custom_attributes: true,
      page,
      page_size: PROPERTY_CATALOG_LEGACY_PAGE_SIZE,
    },
    signal,
    timeout: INTERACTIVE_REQUEST_TIMEOUT_MS,
  });
  const result = response?.data?.result;
  return {
    measures: evalMeasures(result?.metrics),
    listed: listOf(result?.metrics).length,
    hasMore: result?.has_more === true,
  };
}

/**
 * The project's evals a page at a time: the next page is read only when
 * asked for (fetchNextPage), one page per ask.
 */
export function useEvalMeasures(projectId, { enabled = true } = {}) {
  return useInfiniteQuery({
    queryKey: whyKeys.evalMeasures(projectId),
    queryFn: ({ pageParam, signal }) =>
      fetchEvalMeasures(projectId, signal, pageParam),
    initialPageParam: 1,
    getNextPageParam: (last, pages) =>
      last?.hasMore ? pages.length + 1 : undefined,
    enabled: enabled && Boolean(projectId),
    refetchOnWindowFocus: false,
    retry: shouldRetry,
    // The menu says it couldn't load them.
    meta: { errorHandled: true },
  });
}

// ---------------------------------------------------------------- topics

/**
 * The measures a report sample's topic can be explained on: the readings
 * its report keeps for each item, as the server's topic_series lists them.
 */
export const TOPIC_REPORT_MEASURES = Object.freeze([
  "resolution_rate",
  "ended_badly",
  "escalation_rate",
  "unresolved_rate",
  "cost_per_session",
  "sentiment_avg",
  "latency_p50",
  "latency_p95",
  "error_share",
]);

// Measures a topic has no series of its own for: the server refuses them.
const TOPIC_UNEXPLAINED = new Set(["thumbs_down_rate"]);
const TOPIC_ATTRIBUTE_PREFIX = "attr:";

const isTopicMeasure = (item, report) =>
  isText(item?.id) &&
  isText(item.label) &&
  !TOPIC_UNEXPLAINED.has(item.id) &&
  !item.id.startsWith(TOPIC_ATTRIBUTE_PREFIX) &&
  (!report || TOPIC_REPORT_MEASURES.includes(item.id));

// The catalog's group of evals, as the explainer's menu heads it.
const EVALS_GROUP = { id: "evals", label: "Evals" };

/**
 * A lens's measure catalog (`{ default, groups: [{ id, label, items }] }`)
 * as the measures one of its topics can be explained on, in the catalog's
 * order and words: `[{ id, label, group, groupId }]`. The thumbs-down rate
 * and attribute measures are left out, and for a report sample every
 * measure its report does not keep.
 */
export function topicMeasureOptions(catalog, { report = false } = {}) {
  const options = [];
  listOf(catalog?.groups).forEach((group) => {
    const groupId = isText(group?.id) ? group.id : "";
    // The explainer's menu heads its evals "Evals", as the design's does;
    // the catalog's "Your evals" is the Topics measure menu's word.
    const groupLabel =
      groupId === EVALS_GROUP.id
        ? EVALS_GROUP.label
        : isText(group?.label)
          ? group.label
          : "";
    listOf(group?.items).forEach((item) => {
      if (!isTopicMeasure(item, report)) return;
      options.push({
        id: item.id,
        label: item.label,
        group: groupLabel,
        groupId,
      });
    });
  });
  return options;
}

/**
 * The body that asks a topic's explanation again, shaped as Topics starts
 * one: the topic's measure over the saved window and bucket. `measureId`
 * and `topicId` ask about another measure, or another topic of the same
 * lens. Two stretches of days set against each other stay so, with the days
 * between them left out where the page left them out (`split_at`,
 * `before_end`). A comparison around a release keeps that release and asks
 * with one side's length, as explanationRequest does; `markerId` picks a release,
 * and `auto` asks the saved window again with the change found in the
 * series. A live topic asked inside filters keeps them through
 * `filters_from`: the server copies them from this explanation, so their
 * values never reach the page.
 */
export function topicExplanationRequest(
  explanation,
  {
    measureId = null,
    topicId = null,
    markerId = null,
    auto = false,
    allTopics = false,
  } = {},
) {
  const request = explanation?.request ?? {};
  const metric = request.metric ?? explanation?.metric ?? {};
  const window = request.window ?? {};
  // Every topic of the lens is read live: no topic and no saved report.
  const runId = !allTopics && isText(metric.run_id) ? metric.run_id : null;
  const topic = isText(topicId) ? topicId : metric.topic_id;
  const body = {
    project_id: explanation?.project_id ?? null,
    metric: {
      type: "topic_measure",
      id: isText(measureId) ? measureId : metric.id,
      ...(!allTopics && isText(topic) ? { topic_id: topic } : {}),
      lens: metric.lens,
      ...(runId ? { run_id: runId } : {}),
    },
    start: window.start,
    end: window.end,
  };
  if (isText(window.bucket)) body.bucket = window.bucket;
  let release = isText(markerId) ? markerId : comparedMarkerId(explanation);
  if (auto) release = null;
  if (release) {
    const side = comparedRelease(explanation)?.before;
    if (isText(side?.start) && isText(side?.end)) {
      body.start = side.start;
      body.end = side.end;
    }
    body.compare = COMPARE_BEFORE_MARKER;
    body.marker_id = release;
  } else if (
    !runId &&
    Number(request.scope?.filter_count) > 0 &&
    explanation?.id !== undefined &&
    explanation?.id !== null
  ) {
    body.filters_from = String(explanation.id);
  }
  // The days set against each other stay, unless what moved the number is
  // asked instead ("When it started") or a release is.
  if (!release && !auto && !runId && isText(request.split_at)) {
    body.split_at = request.split_at;
    if (isText(request.before_end)) body.before_end = request.before_end;
  }
  return body;
}

/**
 * What a start from this page passes on to the page it opens: where this
 * page was opened from (`from`, with Observe's `sourceProjectId` or the Ask
 * page's `back`) and the filters on there, so its first crumb and
 * "Unfiltered" stay the same; and what the new page is about (`subject`,
 * `{ topic, name, lens }`), which its crumb names while it loads.
 */
export function forwardedState(locationState, subject = null) {
  const state = {};
  if (isText(locationState?.from)) state.from = locationState.from;
  if (isText(locationState?.sourceProjectId)) {
    state.sourceProjectId = locationState.sourceProjectId;
  }
  if (isText(locationState?.back)) state.back = locationState.back;
  if (Array.isArray(locationState?.filters)) {
    state.filters = locationState.filters;
  }
  if (isText(subject?.name)) state.subject = subject;
  return state;
}

// ---------------------------------------------------------------- actions

/** The page's actions, by the id the click event sends. */
export const ACTION = Object.freeze({
  OPEN_PROMPT: "open_prompt",
  RESTORE_PROMPT: "restore_prompt",
  ADD_MARKER: "add_marker",
  REPLAY: "replay",
  MARK_EXPECTED: "mark_expected",
  ALERT: "alert",
  OPEN_TOPIC: "open_topic",
});

// The actions the page can take. The others keep their place for their
// verdicts and show once they are added here.
export const BUILT_ACTIONS = Object.freeze([
  ACTION.OPEN_PROMPT,
  ACTION.RESTORE_PROMPT,
  ACTION.ADD_MARKER,
  ACTION.OPEN_TOPIC,
]);

// Verdicts with no measured cause (besides changes that landed together),
// so the next step is to find one.
const NO_CAUSE_VERDICTS = ["timing", "unknown"];

const REPLAY_ACTION = { id: ACTION.REPLAY, label: "Run replay", tip: "" };
const MARK_EXPECTED_ACTION = {
  id: ACTION.MARK_EXPECTED,
  label: "Mark as expected",
  tip: "",
};
const ALERT_ACTION = { id: ACTION.ALERT, label: "Set alert", tip: "" };

/**
 * "Open Cancel subscription": the new kind of request that leads, opened in
 * Topics, when the change names its topic (the traffic lane keeps its
 * `{ topic_id, lens, name }` as the change's `diff`). Null otherwise.
 */
export function openTopicAction(result, eventId = leadEventId(result)) {
  const event = eventById(result, eventId);
  const diff = event?.diff;
  if (event?.kind !== "traffic") return null;
  if (!isText(diff?.topic_id) || !isText(diff?.lens)) return null;
  const name = isText(diff.name) ? diff.name.trim() : event.label;
  return {
    id: ACTION.OPEN_TOPIC,
    label: isText(name) ? `Open ${name}` : "Open topic",
    tip: "Opens the topic in Topics, where its fix plan is",
    topic: { lens: diff.lens, topicId: diff.topic_id },
  };
}

/**
 * "Open Cancel subscription" when nothing was measured but a new kind of
 * request fits by timing: the server cannot compare one (it has no group
 * of runs without it), so it stays a lead "not checked" in the Kinds of
 * requests row, and its topic is where to look next. Null otherwise.
 */
export function timingTopicAction(result) {
  const rows = Array.isArray(result?.sources) ? result.sources : [];
  // With other changes fitting by timing as well, opening one of them would
  // pick a cause the run did not: the page offers no single action then.
  const open = rows.filter(
    (item) => item?.state === "not_tested" && isText(item?.event_id),
  );
  if (open.length !== 1 || open[0].source !== "traffic") return null;
  return openTopicAction(result, open[0].event_id);
}
// The way to the prompt behind the cause: it opens in Prompts, where its
// earlier versions are. Only a version Prompts knows (the change carries
// its id as `ref`) can be found there. The snapshot does not say which
// version came before it, so the link names none and recommends none; the
// tooltip gives the level the sessions without the change held. Restore
// names one only from the server's live plan (restorePromptAction).
function openPromptAction(result) {
  const event = eventById(result, result?.cause_event_id);
  if (event?.kind !== "prompt" || !isText(event.ref)) return null;
  const without = comparisonFor(result, event.id)?.withoutValue;
  const tip = [
    "Opens the prompt in Prompts",
    isNumber(without)
      ? `without this change: ${formatValue(without, unitOf(result))}`
      : "",
  ]
    .filter(Boolean)
    .join(" · ");
  return {
    id: ACTION.OPEN_PROMPT,
    label: "Open prompt",
    tip,
    versionId: event.ref,
  };
}

const sameId = (a, b) =>
  isText(a) && isText(b) && a.toLowerCase() === b.toLowerCase();

/**
 * Restore the version before the prompt that caused the change: `{ id,
 * label, tip, plan, done }` from the server's live plan (`prompt_restore`:
 * the template, the cause and the newest earlier released version), when
 * the plan is for the cause the snapshot names. `done` once that earlier
 * version is the default again. Null otherwise.
 */
export function restorePromptAction(result, plan) {
  const event = eventById(result, result?.cause_event_id);
  const version = plan?.restore?.version;
  if (
    event?.kind !== "prompt" ||
    !sameId(plan?.cause?.id, event.ref) ||
    !isText(plan?.restore?.id) ||
    !isText(plan?.template_id) ||
    !isText(version)
  ) {
    return null;
  }
  // Where it should land: the level the sessions without the change held
  // on the same days.
  const back = restoredLevel(result);
  return {
    id: ACTION.RESTORE_PROMPT,
    label: `Restore ${version}`,
    tip: [
      `Restore ${version}`,
      back ? `back near ${back}` : "",
      `Makes ${version} the default in Prompts`,
    ]
      .filter(Boolean)
      .join(" · "),
    plan,
    done: plan.restore.is_default === true,
  };
}

// The level the sessions without the cause held on the same days, in the
// number's unit ("91%"), or "" when the snapshot has none.
function restoredLevel(result) {
  const without = comparisonFor(result, result?.cause_event_id)?.withoutValue;
  return isNumber(without) ? formatValue(without, unitOf(result)) : "";
}

// An eval change's label ends with the version it made the default.
const EVAL_VERSION_TAIL = /\s+v\d+$/i;

/**
 * The eval whose scoring can go back to the version before, for a change
 * in how it is measured that the eval itself caused: `{ name, label }`
 * ("Tone", "Tone v4"), or null. Only when the change names the eval and
 * the one version before it, which is what the server reverts to.
 */
export function revertEvalOffer(result) {
  if (result?.family !== "measurement") return null;
  const event = eventById(result, result?.cause_event_id);
  const diff = event?.diff;
  if (
    event?.kind !== "eval" ||
    !isText(diff?.config_id) ||
    !isText(diff?.old_version_id)
  ) {
    return null;
  }
  const label = isText(event.label) ? event.label.trim() : "";
  const name = label.replace(EVAL_VERSION_TAIL, "");
  // The menu names the version it goes back to ("Revert to v3") when the
  // change says which; an older snapshot does not.
  const back = Number(diff.old_version);
  const action =
    Number.isInteger(back) && back > 0 ? `Revert to v${back}` : "Revert eval";
  return { name: name || "the eval", label, action };
}

/**
 * Scoring of the eval behind the explanation goes back to the version
 * before the change, from now on: `{ eval_config_id, version, lands }`.
 */
export async function revertEval(explanationId) {
  const response = await axios.post(
    apiPath("/tracer/why/actions/revert-eval/"),
    { explanation_id: explanationId, confirm: true },
  );
  return response?.data?.result ?? null;
}

// The lanes whose runs a guard can split: the prompt version or the model
// each run used.
const GUARDED_KINDS = ["prompt", "model"];
const UUID_TEXT =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Whether a saved request reads less than the whole project: scope filters
// or one topic. The server saves no runs for those yet.
export function isScopedRequest(request) {
  const scope = request?.scope;
  if (Array.isArray(scope?.filters) && scope.filters.length > 0) return true;
  if (Number(scope?.filter_count) > 0) return true;
  if (request?.metric?.type === "topic_measure") return true;
  const nested = scope?.topic;
  const topic = nested && typeof nested === "object" ? nested : scope;
  return isText(topic?.topic_id);
}

// The releases a topic's sessions keep by name: from a marker or the spans.
const RELEASE_ORIGINS = [
  "from release markers",
  "from span attribute service.version",
];

// Whether a topic's sessions record the change, so a guard can save the
// topic's own failing sessions with it: a prompt version Prompts knows (not
// a label moved onto one), a model, or a named release.
function topicGuardLead(lead) {
  if (lead.kind === "agent") {
    return isText(lead.label) && RELEASE_ORIGINS.includes(lead.origin);
  }
  if (!GUARDED_KINDS.includes(lead.kind) || !isText(lead.ref)) return false;
  if (lead.kind === "model") return true;
  return (
    UUID_TEXT.test(lead.ref.trim()) &&
    !String(lead.id ?? "").startsWith("prompt:label-")
  );
}

/**
 * "Guard next version": the failing runs of the change that leads are saved
 * as a dataset (and a Simulate scenario when the project has an agent), so
 * the next version is tested on them before release. Offered only where the
 * server can save them: a whole-project answer whose leading change is a
 * prompt version Prompts knows, or a model, that ramped up on the spans; or
 * a topic's answer (with no scope filters, not a saved report) whose
 * leading change its sessions record, when the topic's own failing sessions
 * are saved. `{ label, tip, lead }`, or null.
 */
export function guardOffer(explanation) {
  if (explanation?.status !== "completed") return null;
  const request = explanation?.request;
  const result = explanation?.result;
  const lead = eventById(result, leadEventId(result));
  if (!lead) return null;
  if (request?.metric?.type === "topic_measure") {
    const filters = request?.scope?.filters;
    if (Array.isArray(filters) && filters.length > 0) return null;
    if (isText(request?.metric?.run_id) || !topicGuardLead(lead)) return null;
    // Only a change for the worse whose pairs went worse leaves failing
    // sessions to save: a change for the better, or a measure with no
    // failing session (a cost), offers nothing the server could keep.
    const worse = changeIsWorse(request, changeOf(result)?.delta) === true;
    const failed = Number(result?.behaviour?.summary?.flips?.worse);
    if (!worse || !(failed > 0)) return null;
  } else {
    if (isScopedRequest(request) || !GUARDED_KINDS.includes(lead.kind)) {
      return null;
    }
    if (!isText(lead.ref) || !Array.isArray(lead.ramp) || !lead.ramp.length) {
      return null;
    }
    if (lead.kind === "prompt" && !UUID_TEXT.test(lead.ref.trim())) {
      return null;
    }
  }
  const name = isText(lead.label) ? lead.label.trim() : lead.ref;
  return {
    label: "Guard next version",
    tip: `Saves the runs that failed with ${name} as a dataset and a Simulate scenario`,
    lead: name,
  };
}

/**
 * Saves the failing runs of the explanation's leading change:
 * `{ dataset_id, dataset_url, saved, existing, scenario_id, simulate_url }`.
 */
export async function guardNextVersion(explanationId) {
  const response = await axios.post(apiPath("/tracer/why/actions/guard/"), {
    explanation_id: explanationId,
  });
  return response?.data?.result ?? null;
}

const GUARD_NEXT = "The next version is tested on them before release.";

/**
 * What the toast says once the runs are saved, as the design words it, and
 * where its link goes: `{ message, link: { label, to } | null }`. Simulate
 * when a scenario was made, else the dataset.
 */
export function guardSaved(saved) {
  const n = Number(saved?.saved);
  const runs =
    Number.isFinite(n) && n > 0
      ? `${n.toLocaleString()} failing conversation${n === 1 ? "" : "s"}`
      : "the failing conversations";
  const scenario = isText(saved?.simulate_url);
  const where = scenario ? "a dataset and a Simulate scenario" : "a dataset";
  const verb = n === 1 ? "is" : "are";
  // Without a scenario the server fills the dataset's rows after it answers,
  // so the dataset can open empty for a minute or two: the toast says so.
  let message = `Saved ${runs} as ${where}. ${GUARD_NEXT}`;
  if (saved?.existing) {
    message = `Already saved: ${runs} ${verb} in ${where}.`;
  } else if (!scenario) {
    message = `Saving ${runs} as a dataset; its rows fill in over a few minutes. ${GUARD_NEXT}`;
  }
  let link = null;
  if (scenario) link = { label: "Open in Simulate", to: saved.simulate_url };
  else if (isText(saved?.dataset_url)) {
    link = { label: "Open dataset", to: saved.dataset_url };
  }
  return { message, link };
}

/**
 * What restoring the version before the cause should bring the number to,
 * as the design's verdict sentence ends: "Restoring v2.3 should bring it
 * near 91%." Only for a change for the worse whose cause the server's live
 * plan can restore (restorePromptAction), not yet restored, and with the
 * level the sessions without the change held; "" otherwise.
 */
export function restoreLine(explanation) {
  const result = explanation?.result;
  if (actionWorse(explanation?.request, changeOf(result)?.delta) !== true) {
    return "";
  }
  const action = restorePromptAction(result, explanation?.prompt_restore);
  const back = restoredLevel(result);
  if (!action || action.done || !back) return "";
  return `Restoring ${action.plan.restore.version} should bring it near ${back}.`;
}

/**
 * The verdict as one sentence a PM can paste: the server's templated
 * sentence, then restoreLine(). "" with no sentence.
 */
export function verdictSentence(explanation) {
  const sentence = explanation?.result?.verdict?.sentence;
  if (!isText(sentence)) return "";
  return [
    heldSentence(sentence.trim(), explanation.result),
    restoreLine(explanation),
  ]
    .filter(Boolean)
    .join(" ");
}

// A noise verdict's sentence ends on the normal range it read (", −$20.34
// to $22.69."). A snapshot saved before the server held that range to what
// the unit can read keeps it raw: the sentence then ends on the held range,
// as the tile and band beside it read it ("$0–$22.69").
// A comma inside the range only ever groups digits ("−4,668 to 5,207").
const RANGE_TAIL = /, (?:[^,]|,\d)+ to (?:[^,]|,\d)+\.$/;

function heldSentence(sentence, result) {
  const band = result?.change?.normal_band;
  if (
    result?.verdict?.kind !== "noise" ||
    !isNumber(band?.lo) ||
    !isNumber(band?.hi) ||
    !RANGE_TAIL.test(sentence)
  ) {
    return sentence;
  }
  const unit = unitOf(result);
  const held = heldRange(band.lo, band.hi, unit, seriesValues(result));
  if (held.lo === band.lo && held.hi === band.hi) return sentence;
  return sentence.replace(
    RANGE_TAIL,
    `, ${rangeText(held.lo, held.hi, unit)}.`,
  );
}

/**
 * The one primary action that fits the verdict: `{ id, label, tip }`, or
 * null when none does. Normal ups and downs get an alert. Changes that
 * landed together are replayed. Recording a missing release is never the
 * primary: as in the design, it is always in the ⋯ menu instead. A
 * change in how it is measured is marked as expected. Changes that fit
 * only by timing, or none at all, go the way of changes that landed
 * together, except that a new kind of request fitting by timing opens its
 * topic when the number is the whole project's (not `scoped` to a topic or
 * filters). A change for the better is marked as expected; a change in
 * the kinds of requests opens its topic; a prompt that caused a change
 * for the worse is restored to the version before it when `restore` (the
 * server's plan, for those who can change Prompts) names one, else opens
 * in Prompts. Each verdict tries its actions in order and keeps the first
 * in `built`. `worse` is actionWorse(): with no known better side the
 * prompt is not offered.
 */
export function primaryAction(
  result,
  { worse = null, built = BUILT_ACTIONS, restore = null, scoped = false } = {},
) {
  const kind = result?.verdict?.kind;
  if (!isText(kind)) return null;
  const findOne = [REPLAY_ACTION];
  let candidates = [];
  if (kind === "noise") candidates = [ALERT_ACTION];
  else if (kind === "overlap") candidates = findOne;
  else if (result.family === "measurement") {
    candidates = [MARK_EXPECTED_ACTION];
  } else if (NO_CAUSE_VERDICTS.includes(kind)) {
    // A whole-project number only: a topic's own explanation would open
    // another topic as its one button.
    candidates = [scoped ? null : timingTopicAction(result), ...findOne];
  } else if (worse === false) candidates = [MARK_EXPECTED_ACTION];
  else if (result.family === "users") candidates = [openTopicAction(result)];
  else if (kind === "cause" && worse === true) {
    candidates = [
      restorePromptAction(result, restore),
      openPromptAction(result),
    ];
  } else if (kind === "partial") candidates = [REPLAY_ACTION];
  return (
    candidates.find((action) => action && built.includes(action.id)) ?? null
  );
}

/**
 * One prompt version as Prompts reads it (`{ id, template_version,
 * original_template, … }`), for the template the "Open prompt" link opens.
 */
export async function fetchPromptVersion(versionId, signal) {
  const response = await axios.get(
    apiPath(
      "/model-hub/prompt-history-executions/execution-details/{execution_id}/",
      { execution_id: versionId },
    ),
    { signal },
  );
  return response?.data?.result ?? null;
}

export function usePromptVersion(versionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: whyKeys.promptVersion(versionId),
    queryFn: ({ signal }) => fetchPromptVersion(versionId, signal),
    enabled: enabled && isText(versionId),
    refetchOnWindowFocus: false,
    retry: shouldRetry,
  });
}

/** The version's template id, or null when the read has none. */
export function templateIdOf(version) {
  const id = version?.original_template;
  return isText(id) ? id : null;
}

/**
 * Makes a version its template's default in Prompts, by the version's id
 * (Prompts' own Set as default), and returns the version as Prompts reads
 * it. Labels such as Production stay where they are.
 */
export async function setDefaultPromptVersion(templateId, versionId) {
  const response = await axios.post(
    apiPath("/model-hub/prompt-templates/{id}/set_default/", {
      id: templateId,
    }),
    { version_id: versionId },
  );
  return response?.data?.result ?? null;
}

// ---------------------------------------------------------------- ask

// The longest window an explanation reads.
export const MAX_WINDOW_HOURS = 42 * 24;

/**
 * The body that explains a step in an Ask answer's share: the run's own
 * window in whole UTC hours, so asking twice sends the same question. A
 * run longer than the explainer reads keeps the stretch around `at`, the
 * day the share stepped. A question answered fewer than ASK_DAY_BUCKET_BELOW
 * times an hour on average (`rows` over the window) is read by whole UTC
 * days instead: hours of one to three answers make a share that jumps
 * from 0% to 50% and back, and a five-row first hour reads as a "rise".
 */
export const ASK_DAY_BUCKET_BELOW = 3;

export function askExplanationRequest({
  projectId,
  taskId,
  configId,
  answer,
  from,
  to,
  at,
  rows,
}) {
  const hours = Math.max(
    1,
    Math.ceil(to / HOUR_MS) - Math.floor(from / HOUR_MS),
  );
  const daily =
    Number.isFinite(rows) && rows > 0 && rows / hours < ASK_DAY_BUCKET_BELOW;
  // In whole days, the window is still counted in hours below.
  const grain = daily ? DAY_MS / HOUR_MS : 1;
  let start = Math.floor(from / HOUR_MS / grain) * grain;
  let end = Math.ceil(to / HOUR_MS / grain) * grain;
  if (end <= start) end = start + grain;
  if (end - start > MAX_WINDOW_HOURS) {
    const middle = Number.isFinite(at)
      ? Math.floor(at / HOUR_MS)
      : end - MAX_WINDOW_HOURS / 2;
    start = Math.max(
      start,
      Math.min(middle - MAX_WINDOW_HOURS / 2, end - MAX_WINDOW_HOURS),
    );
    start = Math.floor(start / grain) * grain;
    end = start + MAX_WINDOW_HOURS;
  }
  const iso = (hour) => new Date(hour * HOUR_MS).toISOString();
  const body = {
    project_id: projectId,
    metric: {
      type: ASK_ANSWER,
      task_id: taskId,
      config_id: configId,
      label: answer,
    },
    start: iso(start),
    end: iso(end),
    bucket: daily ? "day" : "hour",
  };
  // The explainer reads the change across the step this page found, by the
  // same rule, rather than looking for one of its own.
  if (Number.isFinite(at) && at > start * HOUR_MS && at < end * HOUR_MS) {
    body.split_at = new Date(at).toISOString();
  }
  return body;
}

// ---------------------------------------------------------------- releases

// The Compare list: the newest releases of the last 30 days.
export const RECENT_MARKER_DAYS = 30;
export const MAX_COMPARE_MARKERS = 10;

/**
 * A project's newest release markers, latest first. With `recent`, only
 * the ones the Compare list offers: the 10 newest of the last 30 days. With
 * a `window` (`{ start, end }`, ISO times, the end left out), only those
 * inside it: the server applies it before its limit on how many it lists.
 */
export async function fetchMarkers(
  projectId,
  signal,
  { recent = false, window = null, expected = false } = {},
) {
  const params = { project_id: projectId };
  if (recent) params.recent = 1;
  // The changes marked as expected instead of the releases.
  if (expected) params.kinds = "expected";
  if (window) {
    params.start = window.start;
    params.end = window.end;
  }
  const response = await axios.get(apiPath("/tracer/why/markers/"), {
    params,
    signal,
    // Each reader says a refusal in place (no lines, or the Compare menu's
    // own words), so the app adds no upgrade toast for it.
    upgradeRefusalHandled: true,
  });
  const markers = response?.data?.result?.markers;
  return Array.isArray(markers) ? markers : [];
}

export function useWhyMarkers(
  projectId,
  { enabled = true, recent = false, window = null, expected = false } = {},
) {
  // The list's own name in its key: the releases, the recent ones, or the
  // changes marked as expected.
  const list = expected ? "expected" : recent ? "recent" : "all";
  return useQuery({
    queryKey: expected
      ? whyKeys.expectedMarkers(projectId, window)
      : whyKeys.markers(projectId, recent, window),
    queryFn: ({ signal }) =>
      fetchMarkers(projectId, signal, { recent, window, expected }),
    enabled: enabled && Boolean(projectId),
    // A chart whose window moves keeps the same list's releases while the
    // new window's load, so its lines do not blink out. Never another
    // project's, and never another list's.
    placeholderData: (previous, previousQuery) => {
      const key = previousQuery?.queryKey;
      const sameList =
        Boolean(window) &&
        key?.length > 4 &&
        key[2] === projectId &&
        key[3] === list;
      return sameList ? previous : undefined;
    },
    refetchOnWindowFocus: false,
    retry: shouldRetry,
    // A chart draws no lines and Compare says it couldn't load them: no
    // toast, also for a 404 while the server's switch is off.
    meta: { errorHandled: true },
  });
}

/** The kinds a change can be marked as, in the Mark a change form's order. */
export const MARKER_KIND_TITLE = Object.freeze({
  release: "Release",
  code: "Code revision",
  agent: "Agent version",
  config: "Configuration",
  prompt: "Prompt",
  model: "Model",
  tool: "Tool",
  kb: "Knowledge base",
  gateway: "Gateway",
  eval: "Eval",
  traffic: "Traffic",
  other: "Other",
});

// The kinds that are a deployment of the agent: they are recorded as a
// release and read in the Agent lane.
export const MARKER_DEPLOYMENT_KINDS = Object.freeze([
  "release",
  "code",
  "agent",
  "config",
]);

/**
 * The toast once a change is marked: the lane it shows in, as the Checked
 * strip names it. The saved explanations whose window holds it read their
 * recorded lanes again when it is added (and removed).
 */
export function markerAddedMessage(name, kind, voice = false) {
  const lane = MARKER_DEPLOYMENT_KINDS.includes(kind) ? "agent" : kind;
  const label = laneLabelFor(lane, voice);
  const where = label ? ` to the ${label} lane` : "";
  return `Marker "${name}" added${where}. Explanations re-check it within a minute.`;
}

/**
 * The lane a recorded change shows in, as the Checked strip names it: a
 * deployment of any kind is the Agent lane's. Another kind of change has
 * none ("Other").
 */
export function markerLaneLabel(marker, voice = false) {
  const kind = marker?.kind;
  const lane = MARKER_DEPLOYMENT_KINDS.includes(kind) ? "agent" : kind;
  return laneLabelFor(lane, voice) || MARKER_KIND_TITLE.other;
}

/**
 * Every change a person recorded for the project, of every kind they can
 * record, the newest 100 first (the server's cap), for the Mark a change
 * drawer's list. Signed-in sessions only, as the server reads it.
 */
export async function fetchRecordedChanges(projectId, signal) {
  const response = await axios.get(apiPath("/tracer/why/markers/"), {
    params: { project_id: projectId, kinds: "all" },
    signal,
    upgradeRefusalHandled: true,
  });
  const markers = response?.data?.result?.markers;
  return Array.isArray(markers)
    ? markers.filter((marker) => marker && isText(marker.id))
    : [];
}

export function useRecordedChanges(projectId, { enabled = true } = {}) {
  return useQuery({
    // Under the project's markers, so a change added or removed reads it
    // again with the charts' lists.
    queryKey: [...whyKeys.projectMarkers(projectId), "recorded"],
    queryFn: ({ signal }) => fetchRecordedChanges(projectId, signal),
    enabled: enabled && Boolean(projectId),
    refetchOnWindowFocus: false,
    retry: shouldRetry,
    meta: { errorHandled: true },
  });
}

/**
 * Removes a recorded change. The same name and time can be recorded again
 * afterwards.
 */
export async function deleteMarker(markerId) {
  const response = await axios.delete(
    apiPath("/tracer/why/markers/{marker_id}/", { marker_id: markerId }),
  );
  return response?.data?.result ?? null;
}

/**
 * The releases the Compare list offers: the 10 newest from the last 30
 * days, latest first. A release timed later than now is left out until
 * its time comes.
 */
export function recentMarkers(markers, now = Date.now()) {
  const since = now - RECENT_MARKER_DAYS * DAY_MS;
  return (Array.isArray(markers) ? markers : [])
    .filter((marker) => marker && isText(marker.id) && isText(marker.name))
    .map((marker) => ({ marker, t: timeOf(marker.at) }))
    .filter(({ t }) => t !== null && t >= since && t <= now)
    .sort((a, b) => b.t - a.t)
    .slice(0, MAX_COMPARE_MARKERS)
    .map(({ marker }) => marker);
}

/**
 * Records a release by hand and returns its marker. The same name and time
 * again returns the marker already recorded.
 */
export async function recordMarker({ projectId, name, at, kind, metadata }) {
  const response = await axios.post(apiPath("/tracer/why/markers/"), {
    project_id: projectId,
    name,
    at,
    ...(kind ? { kind } : {}),
    ...(metadata ? { metadata } : {}),
  });
  return response?.data?.result ?? null;
}

// ---------------------------------------------------------------- expected

// A character the marker's name keeps: not a control, format or separator
// character, as the server reads a name.
const PRINTABLE = /[^\p{C}\p{Z}]/u;

/**
 * The change "Mark as expected" marks: the one that leads (the cause, or
 * else the largest measured part), when the snapshot names it with a label
 * that has printable text and a time. Null otherwise.
 */
export function expectedChange(result) {
  const event = eventById(result, leadEventId(result));
  if (!event || !isText(event.label) || !PRINTABLE.test(event.label)) {
    return null;
  }
  return timeOf(event.at) !== null ? event : null;
}

/**
 * Whether the page offers "Mark as expected": for a change in how the
 * number is measured (the eval itself changed) and for a change for the
 * better, when the snapshot names the change.
 */
export function canMarkExpected(result, worse) {
  if (!expectedChange(result)) return false;
  return result?.family === "measurement" || worse === false;
}

// The metrics a change's same-days check reads from the project's traces.
const CHECKABLE_METRICS = ["system_metric", "eval_metric"];
// The lanes a topic's sessions record what they ran on: a prompt version,
// a model, or a release.
const TOPIC_CHECK_LANES = ["prompt", "model", "agent"];
// One change's check over a topic's sessions, offered once the generated
// API contract lists it.
const TOPIC_CHECK_PATH = "/tracer/why/check/";
// The compare stage's reason for a metric it cannot compare on the same days.
const METRIC_NOT_SUPPORTED = "metric_not_supported";

// The run found the metric is not a mean of its traces or sessions, so no
// change on it can be compared.
export function metricNotComparable(explanation) {
  return explanation?.result?.compare_reason === METRIC_NOT_SUPPORTED;
}

// A prompt or model change someone marked by hand, saved as
// "model:marked-<id>:<when>". A release marker is the agent lane's own.
const MARKED_ID = /^[a-z_]+:marked-/;

/**
 * Whether a change is one someone marked by hand rather than one the traces
 * record (a release marker excepted): no session names it, so it cannot be
 * compared on the same days.
 */
export function isMarkedChange(event) {
  return (
    event?.kind !== "agent" && isText(event?.id) && MARKED_ID.test(event.id)
  );
}

/**
 * The body of the request that runs the same-days check for one change the
 * run did not settle ("Check it"). On a topic's measure, the body of POST
 * /tracer/why/check/, `{ explanation_id, event_id }`: the server reads the
 * topic's sessions as the run reads a change, for a prompt version, a model
 * or a release. On a trace metric of the whole project, the body of POST
 * /tracer/why/compare/ for a prompt version or a model, over the days the
 * run compares a change on (from 3 days before it landed to a week after
 * the start, inside the window). Null for anything else: a saved report's
 * sample, a filtered scope, another lane, a change the run cannot split
 * traces by, no start, or a topic's check before the API contract lists its
 * route.
 */
export function checkItRequest(explanation, event) {
  if (metricNotComparable(explanation)) return null;
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "topic_measure") {
    if (!isContractedApiPath(TOPIC_CHECK_PATH)) return null;
    const id = explanation?.id;
    if (id === undefined || id === null || !isText(String(id))) return null;
    if (metric.run_id || !TOPIC_CHECK_LANES.includes(event?.kind)) {
      return null;
    }
    // The sessions record no marked prompt or model, so the server answers
    // that it cannot compare one: the button says so instead.
    if (isMarkedChange(event)) return null;
    return isText(event?.id)
      ? { explanation_id: String(id), event_id: event.id }
      : null;
  }
  const projectId = explanation?.project_id;
  if (projectId === undefined || projectId === null || projectId === "") {
    return null;
  }
  if (!CHECKABLE_METRICS.includes(metric?.type) || !isText(metric?.id)) {
    return null;
  }
  if (listOf(explanation?.request?.scope?.filters).length) return null;
  const ref = event?.ref;
  if (!SPLIT_LANES.includes(event?.kind) || !isText(ref ? String(ref) : "")) {
    return null;
  }
  // The server marks the changes the run can split traces by: not a label
  // moved onto or off a version, and not a speech model.
  if (event.splits_traces !== true) return null;
  const start = timeOf(explanation?.request?.window?.start);
  const end = timeOf(explanation?.request?.window?.end);
  const at = timeOf(event.at);
  const result = explanation?.result;
  const onset = changeOf(result) ? timeOf(result.change.onset.t) : null;
  if ([start, end, at, onset].some((t) => t === null)) return null;
  const from = Math.max(start, at - FIT_BEFORE_MS);
  const to = Math.min(end, onset + COMPARE_AFTER_MS);
  if (to <= from) return null;
  return {
    project_id: String(projectId),
    metric: { type: metric.type, id: metric.id },
    start: toIso(from),
    end: toIso(to),
    candidate: { kind: event.kind, value: String(ref) },
  };
}

/**
 * Runs one change's same-days check (checkItRequest's body); its
 * comparison, or null.
 */
export async function checkSameDays(body) {
  const url = body?.explanation_id
    ? apiPath("/tracer/why/check/")
    : apiPath("/tracer/why/compare/");
  const response = await axios.post(url, body);
  return response?.data?.result ?? null;
}

/**
 * A same-days check's answer in words: "With it 55% vs without 91%, same
 * days, 1,200 vs 310 traces." The groups' values in the explanation's unit,
 * counted in `noun` (a topic counts its sessions).
 */
export function checkItText(found, unit = "", noun = "traces") {
  const got = found?.with;
  const other = found?.without;
  if (!(found?.days > 0) || !isNumber(got?.value) || !isNumber(other?.value)) {
    return `No day had ${noun} with and without it.`;
  }
  const [withoutText, withText] = formatPair(other.value, got.value, unit);
  const count = (n) => (isNumber(n) ? n.toLocaleString("en-US") : "–");
  return `With it ${withText} vs without ${withoutText}, same days, ${count(got.n)} vs ${count(other.n)} ${noun}.`;
}

/**
 * What marking an explanation's change as expected does for its number:
 * `{ everyChart, alerts }`. A topic's measure draws the break on every
 * chart of it (the topic chart and Over time, besides this page) and its
 * drop alert skips the step; an eval's own change is skipped by the eval's
 * monitors on a change. Anything else only notes it on this page's chart.
 */
export function expectedReach(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  const family = explanation?.result?.family ?? explanation?.family;
  const topic = metric?.type === "topic_measure";
  const evalOwn = metric?.type === "eval_metric" && family === "measurement";
  return { everyChart: topic, alerts: topic || evalOwn };
}

/**
 * What Mark as expected's toast says once marked, as the design words it
 * where it holds ('Marked as expected. Every Tone chart now shows a "Tone
 * v4" break, and alerts skip this step.'), and only what it does where not:
 * the alerts' skip for a number whose alerts skip the step, and the
 * chart's note otherwise. `reach` is expectedReach's.
 */
export function markedToast(measure, change, reach = {}) {
  const skip = reach.alerts ? ", and alerts skip this step" : "";
  if (reach.everyChart && isText(measure) && isText(change)) {
    return `Marked as expected. Every ${measure.trim()} chart now shows a "${change.trim()}" break${skip}.`;
  }
  return `Marked as expected. The chart now notes this change as expected${skip}.`;
}

/** Mark as expected's tooltip: what marking does, as `markedToast` says. */
export function markTip(reach = {}) {
  const where = reach.everyChart
    ? "every chart of this number that the change"
    : "the chart that this change";
  const skip = reach.alerts ? ", and alerts skip this step" : "";
  return `Notes on ${where} was expected${skip}.`;
}

/**
 * Marks an explanation's change as expected and returns its marker. The
 * same change again returns the marker already recorded. The path is
 * resolved inside the call, so one missing from the generated contract
 * fails the action, not the page's render.
 */
export async function markExpected(explanationId) {
  const response = await axios.post(
    apiPath("/tracer/why/explanations/{explanation_id}/expected/", {
      explanation_id: explanationId,
    }),
  );
  return response?.data?.result ?? null;
}

// ---------------------------------------------------------------- saved

/**
 * Keeps an explanation in the project's changes, past the newest ones, and
 * returns `{ id, saved_at }`. Saving one already kept returns when it was
 * first saved.
 */
export async function saveExplanation(explanationId) {
  const response = await axios.post(
    apiPath("/tracer/why/explanations/{explanation_id}/saved/", {
      explanation_id: explanationId,
    }),
  );
  return response?.data?.result ?? null;
}

/** Stops keeping an explanation there: `{ id, saved_at: null }`. */
export async function unsaveExplanation(explanationId) {
  const response = await axios.delete(
    apiPath("/tracer/why/explanations/{explanation_id}/saved/", {
      explanation_id: explanationId,
    }),
  );
  return response?.data?.result ?? null;
}

// The deploy commit's committer time in ISO-8601 UTC, for a CI system with
// no pipeline start time. It stays the same across re-runs, but can be days
// old.
export const COMMIT_TIME_SHELL =
  "AT=$(TZ=UTC git show -s --date=format-local:%Y-%m-%dT%H:%M:%SZ --format=%cd HEAD)";
export const COMMIT_TIME_POWERSHELL =
  "$AT = ([datetimeoffset](git show -s --format=%cI HEAD)).UtcDateTime.ToString(\"yyyy-MM-dd'T'HH:mm:ss'Z'\", [Globalization.CultureInfo]::InvariantCulture)";

const MARKERS_PATH = "/tracer/why/markers/";

/**
 * A value as a POSIX shell single-quoted word: the shell reads it as
 * written, with no `$`, backtick or backslash expansion.
 */
export const shellQuote = (value) =>
  `'${String(value).replace(/'/g, "'\\''")}'`;

// The ASCII quote and U+2018, U+2019, U+201A and U+201B.
const PS_QUOTES = new RegExp("['\\u2018\\u2019\\u201A\\u201B]", "g");

/**
 * A value as a PowerShell single-quoted string, read as written.
 * PowerShell also takes the typographic single quotes as quotes, so each
 * of them is doubled too.
 */
export const powerShellQuote = (value) =>
  `'${String(value).replace(PS_QUOTES, "$&$&")}'`;

/**
 * The curl that records a release from CI. The keys stay in the CI's
 * environment: the snippet names the variables, never a key, and hands
 * them to curl on its input rather than as arguments. jq writes the JSON
 * body from VERSION and AT, so any release name is sent as written. With
 * no known API address it names a variable for that too. With a known
 * workspace it names the project's workspace, so a key not bound to one
 * reaches it.
 */
export function markerShellSnippet({ baseUrl, projectId, workspaceId }) {
  const url = baseUrl
    ? shellQuote(`${baseUrl}${MARKERS_PATH}`)
    : `"\${FI_BASE_URL}${MARKERS_PATH}"`;
  return [
    "# Set VERSION to the release's name and AT to when it went out.",
    "# For a rollback, also set KIND_NOTE=rollback.",
    `BODY=$(jq -nc --arg project_id ${shellQuote(projectId)} --arg name "$VERSION" --arg at "$AT" --arg kind_note "\${KIND_NOTE:-}" \\`,
    `  '{project_id: $project_id, name: $name, at: $at} + (if $kind_note == "" then {} else {metadata: {kind_note: $kind_note}} end)')`,
    'printf \'X-Api-Key: %s\\nX-Secret-Key: %s\\n\' "$FI_API_KEY" "$FI_SECRET_KEY" |',
    `  curl -fsS -X POST ${url} \\`,
    "    -H @- \\",
    ...(workspaceId
      ? [`    -H ${shellQuote(`X-Workspace-Id: ${workspaceId}`)} \\`]
      : []),
    "    -H 'Content-Type: application/json' \\",
    '    --data-binary "$BODY"',
  ].join("\n");
}

/**
 * The same call for a Windows runner, in PowerShell. ConvertTo-Json
 * writes the body, and the call does not follow a redirect with the keys.
 */
export function markerPowerShellSnippet({ baseUrl, projectId, workspaceId }) {
  const url = baseUrl
    ? powerShellQuote(`${baseUrl}${MARKERS_PATH}`)
    : `"$env:FI_BASE_URL${MARKERS_PATH}"`;
  return [
    "# Set $VERSION to the release's name and $AT to when it went out.",
    '# For a rollback, also set $KIND_NOTE = "rollback".',
    "$headers = @{",
    '  "X-Api-Key" = $env:FI_API_KEY',
    '  "X-Secret-Key" = $env:FI_SECRET_KEY',
    ...(workspaceId
      ? [`  "X-Workspace-Id" = ${powerShellQuote(workspaceId)}`]
      : []),
    "}",
    `$body = @{ project_id = ${powerShellQuote(projectId)}; name = $VERSION; at = $AT } + $(if ($KIND_NOTE) { @{ metadata = @{ kind_note = $KIND_NOTE } } } else { @{} }) | ConvertTo-Json`,
    `Invoke-RestMethod -Method Post -Uri ${url} -Headers $headers -ContentType "application/json" -Body $body -MaximumRedirection 0 -ErrorAction Stop`,
  ].join("\n");
}
