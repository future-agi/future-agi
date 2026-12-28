import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { useInsightsHub } from "../../insights-hub/hubContext";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import {
  CONFIDENCE,
  CONFIDENCE_WORD,
  NO_LASTING_CHANGE,
  OPEN_STATUSES,
  formatWhen,
  metricLabel,
  questionOf,
  shouldRetry,
  shownConfidence,
  snapshotNotes,
  timeOf,
  useCountsAfterRuns,
  verdictSentence,
} from "./whyApi";
import {
  CHANGES_TITLE,
  LAST_DAYS,
  SAME_MOVE,
  moveDay,
  numberOf,
} from "./whatChanged";
import { rescoredResult } from "./whyRescore";

// A project's saved change explanations: the list read, the start of a new
// one, and the pure readers that sort the list into the page's groups. A
// list row is the server's summary of an explanation (no snapshot), and
// every field of it may be missing or null.
//
// The list and start paths are written out at each apiPath() call: the
// contract check reads only a literal there.

export const whyListKeys = {
  list: (projectId) => ["why", "explanations", projectId],
};

// The list reads again while a run in it is still working.
export const LIST_POLL_MS = 5000;

// The server lists at most this many explanations, newest first, with no
// further pages; a list this long may have left older ones out. Saved
// explanations older than those follow them.
export const LIST_CAP = 50;

/**
 * The list's refetchInterval: every LIST_POLL_MS while a row is still
 * working, and not at all once the read has failed.
 */
export const listPollInterval = (query) => {
  if (query?.state?.status === "error") return false;
  const rows = query?.state?.data;
  return Array.isArray(rows) &&
    rows.some((row) => OPEN_STATUSES.includes(row?.status))
    ? LIST_POLL_MS
    : false;
};

/**
 * A project's explanations, newest first. The path is resolved inside the
 * read, so a path missing from the generated contract fails the read
 * instead of the render.
 */
export async function fetchExplanations(projectId, signal) {
  const response = await axios.get(apiPath("/tracer/why/explanations/"), {
    params: { project_id: projectId },
    signal,
  });
  const rows = response?.data?.result?.explanations;
  return Array.isArray(rows) ? rows : [];
}

export function useWhyExplanations(projectId, { enabled = true } = {}) {
  const query = useQuery({
    queryKey: whyListKeys.list(projectId),
    queryFn: ({ signal }) => fetchExplanations(projectId, signal),
    enabled: enabled && Boolean(projectId),
    refetchInterval: listPollInterval,
    refetchOnWindowFocus: false,
    retry: shouldRetry,
  });
  useCountsAfterRuns(projectId, query.data);
  return query;
}

/** Starts an explanation: `{id, status}`, or null when none came back. */
export async function startExplanation(body) {
  const response = await axios.post(apiPath("/tracer/why/explanations/"), body);
  const created = response?.data?.result;
  return created && created.id ? created : null;
}

/**
 * Whether the change explanations show here: inside the Insights hub, on a
 * project, with the whyExplainer flag on. Observe's copy of Reports never
 * shows them.
 */
export function useWhyInTopics() {
  const { inHub, projectId } = useInsightsHub();
  const flag = useWhyExplainerFlag();
  return {
    on: Boolean(inHub && flag.enabled && projectId),
    projectId: projectId ?? null,
  };
}

// ---------------------------------------------------------------- start

const HOUR_MS = 3600 * 1000;

/** The numbers an explanation can be started on, in the page's words. */
export const START_METRICS = [
  { id: "error_rate", label: "Error rate" },
  { id: "latency_p50", label: "Latency (median)" },
  { id: "latency_p95", label: "Latency (slowest 1 in 20)" },
  { id: "cost", label: "Cost" },
  { id: "span_count", label: "Span count" },
];

/** The windows offered, in days; the server takes at most 42. */
export const START_WINDOWS = [
  { days: 7, label: "Last 7 days" },
  { days: 14, label: "Last 14 days" },
];

export const DEFAULT_WINDOW_DAYS = 14;

/**
 * The window an explanation is started on: `days` whole days before the
 * next full hour, as ISO times `{ start, end }`. The end is exclusive.
 */
export function startWindow({ days, now = Date.now() }) {
  const end = Math.ceil(now / HOUR_MS) * HOUR_MS;
  const start = end - days * 24 * HOUR_MS;
  return {
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
  };
}

/**
 * The body that starts an explanation: the metric over the whole days
 * before the next full hour, read by the hour. The window's end is
 * exclusive.
 */
export function startBody({ projectId, metricId, days, now = Date.now() }) {
  const { start, end } = startWindow({ days, now });
  return {
    project_id: projectId,
    metric: { type: "system_metric", id: metricId },
    start,
    end,
    bucket: "hour",
  };
}

/**
 * What a list row or an explanation is about, for the crumb of the page
 * it opens while that page loads: `{ topic, name, lens }`. A topic's
 * explanation is named by its topic, any other by its number, as its card
 * names it ("Error rate"). Null when neither is known.
 */
export function subjectHint(row) {
  const metric = row?.request?.metric ?? row?.metric;
  if (metric?.type === "topic_measure") {
    if (!isText(metric.name)) return null;
    return {
      topic: true,
      name: metric.name.trim(),
      lens: isText(metric.lens) ? metric.lens : null,
    };
  }
  const label = metricLabel(row).trim();
  if (!label) return null;
  return {
    topic: false,
    name: `${label.charAt(0).toUpperCase()}${label.slice(1)}`,
    lens: null,
  };
}

// ---------------------------------------------------------------- groups

export const GROUP = Object.freeze({
  MOVED: "moved",
  NO_EFFECT: "no_effect",
  UNEXPLAINED: "unexplained",
  NOISE: "noise",
  TOO_FEW: "too_few",
  UNFINISHED: "unfinished",
  HISTORY: "history",
});

// The changes in "No effect found" were checked against a number that
// moved and ruled out; those in "Not tied to a number" no explanation names
// as moving one: it came after, was not checked, or nobody asked yet.
export const GROUP_ORDER = [
  GROUP.MOVED,
  GROUP.NO_EFFECT,
  GROUP.UNEXPLAINED,
  GROUP.NOISE,
  GROUP.TOO_FEW,
  GROUP.UNFINISHED,
  GROUP.HISTORY,
];

export const GROUP_TITLE = {
  [GROUP.MOVED]: "Moved your numbers",
  [GROUP.NO_EFFECT]: "No effect found",
  [GROUP.UNEXPLAINED]: "Not tied to a number",
  [GROUP.NOISE]: "Not a real change",
  [GROUP.TOO_FEW]: "Not enough data",
  [GROUP.UNFINISHED]: "In progress or failed",
  [GROUP.HISTORY]: "Saved history",
};

/** A group title's tooltip, where the design gives one. */
export const GROUP_TIP = {
  [GROUP.UNEXPLAINED]: "Changes no explanation names as moving a number",
  [GROUP.NOISE]: "Moves inside the normal range",
  [GROUP.TOO_FEW]: "Finished with too few readings to say if the number moved",
};

/** The empty list's title when the days it covers had no change. */
export const NO_CHANGES = `No changes found in the ${LAST_DAYS}`;

/** Where changes come from, under "No changes found", as the design says. */
export const CHANGES_COME_FROM =
  "Changes come from Prompts, span attributes and markers you send from CI.";

/** "No changes found in Support bot in the last 14 days", or without a name. */
export function noChangesTitle(projectName) {
  const name = typeof projectName === "string" ? projectName.trim() : "";
  return name ? `No changes found in ${name} in the ${LAST_DAYS}` : NO_CHANGES;
}

// The headline the server gives a noise verdict; the noise group's title
// says it already, no other group's does.
export const NOISE_HEADLINE = "Not a real change";

const hasId = (row) =>
  Boolean(row) &&
  typeof row === "object" &&
  row.id !== undefined &&
  row.id !== null &&
  String(row.id) !== "";

/**
 * When a completed explanation's number moved: the onset its snapshot
 * found, else the end of the days it read. Null when neither is known.
 */
function movedAt(row, snapshot) {
  const onset = timeOf(snapshot?.result?.change?.onset?.t);
  if (onset !== null) return onset;
  return timeOf(snapshot?.request?.window?.end ?? row?.window?.end);
}

const isFiniteNumber = (value) =>
  typeof value === "number" && Number.isFinite(value);

// The strip's states that name a change as what moved the number.
const NAMING_STATES = new Set(["cause", "partly"]);

/**
 * Whether a snapshot read a number moving: a change with a size and the
 * level before it, not normal ups and downs, or a change it named as the
 * cause or a part of one. A run that found no readings, too few to
 * compare, or no span inside its filters read none.
 */
export function readMove(snapshot) {
  const result = snapshot?.result;
  const change = result?.change;
  if (change && !change.is_noise) {
    if (
      isFiniteNumber(change.onset?.delta) &&
      isFiniteNumber(change.segments?.[0]?.mean)
    ) {
      return true;
    }
  }
  // A run that named a cause, or a part of one, found a number that moved.
  if (isText(result?.cause_event_id)) return true;
  return (Array.isArray(result?.sources) ? result.sources : []).some((row) =>
    NAMING_STATES.has(row?.state),
  );
}

/**
 * The list's rows by group, each in the list's order (newest first):
 * - "Saved history": completed, with its number moving before `since` (the
 *   start of the days the page covers), by the onset of its snapshot in
 *   `snapshots` (by id) when read, else the end of its window;
 * - "Not a real change": completed in those days, with no real change;
 * - "Moved your numbers": every other completed one, also one whose cause
 *   was not found (the number still moved), once its snapshot is read only
 *   when it read a number moving (readMove);
 * - "Not enough data": completed with no number read to explain ("Too few to
 *   tell", "No topic readings"), which has none to show among the moves;
 * - "In progress or failed": still working, or failed;
 * - "Not tied to a number" holds the changes no explanation names as moving
 *   one. The list holds explanations, not changes, so nothing is put there:
 *   the page fills it from the change events.
 * Rows without an id are left out. "Moved your numbers" holds one card a
 * move (numberKey): runs of the same measure and scope whose onsets are a
 * day apart or less, or that name the same cause, show once, the one saved
 * to the project's changes if any, else one that named a cause, else the
 * newest.
 * The size of that group is the server's changes summary's `moved`.
 */
export function groupExplanations(rows, since = null, snapshots = null) {
  const from = timeOf(since);
  const groups = Object.fromEntries(GROUP_ORDER.map((group) => [group, []]));
  const moved = [];
  (Array.isArray(rows) ? rows : []).filter(hasId).forEach((row) => {
    if (row.status !== "completed") {
      groups[GROUP.UNFINISHED].push(row);
      return;
    }
    const snapshot = snapshots?.get?.(String(row.id));
    const at = movedAt(row, snapshot);
    if (from !== null && at !== null && at < from) {
      groups[GROUP.HISTORY].push(row);
    } else if (row.family === "noise") {
      groups[GROUP.NOISE].push(row);
    } else if (snapshot && !readMove(snapshot)) {
      groups[GROUP.TOO_FEW].push(row);
    } else {
      moved.push(moveRun(row, snapshot, at));
    }
  });
  groups[GROUP.NOISE] = oneNoiseCard(groups[GROUP.NOISE], snapshots);
  const shown = shownRows(moved);
  groups[GROUP.MOVED] = moved
    .map(({ row }) => row)
    .filter((row) => shown.has(row));
  return groups;
}

/**
 * The ids of the runs whose move is shown by another run's card
 * (groupExplanations): what one of them named as moving the number stands no
 * longer, as the page shows a newer answer, or the saved one, for that move
 * (eventRoles). The runs of a move from before `since` are read alike. The
 * server's changes summary leaves out the same runs (`_behind`).
 */
export function hiddenRuns(rows, since = null, snapshots = null) {
  const from = timeOf(since);
  const moved = [];
  const earlier = [];
  (Array.isArray(rows) ? rows : []).filter(hasId).forEach((row) => {
    if (row.status !== "completed" || row.family === "noise") return;
    const snapshot = snapshots?.get?.(String(row.id));
    if (snapshot && !readMove(snapshot)) return;
    const at = movedAt(row, snapshot);
    const before = from !== null && at !== null && at < from;
    (before ? earlier : moved).push(moveRun(row, snapshot, at));
  });
  return new Set(
    [moved, earlier].flatMap((runs) => {
      const shown = shownRows(runs);
      return runs
        .filter(({ row }) => !shown.has(row))
        .map(({ row }) => String(row.id));
    }),
  );
}

// What a completed run says of the move it read, to put the runs of one move
// on one card (shownRows).
function moveRun(row, snapshot, at) {
  const cause = causeName(snapshot);
  return {
    row,
    key: numberKey(row, snapshot),
    day: moveDay(at),
    cause,
    rank: (row.saved_at ? 2 : 0) + (cause || row.family ? 1 : 0),
  };
}

// One card a move: runs of one number whose onsets are a day apart or less,
// or that name the same change as the cause, read the same move. The rows
// their cards show: of each move the saved run, else one that named a cause
// (a newer "Not sure yet" does not hide it), else the first (newest) one.
function shownRows(runs) {
  const cards = new Map();
  runs.forEach(({ row, key, day, cause, rank }, index) => {
    const held = cards.get(key) ?? [];
    const near = (one) =>
      (cause !== null && one.causes.has(cause)) ||
      (day !== null &&
        [...one.days].some((other) => Math.abs(day - other) <= SAME_MOVE));
    // A run can join two cards (one by its day, one by its cause): they
    // are one move.
    const joined = held.filter(near);
    const card = {
      row,
      rank,
      index,
      days: new Set(day === null ? [] : [day]),
      causes: new Set(cause === null ? [] : [cause]),
    };
    joined.forEach((one) => {
      one.days.forEach((other) => card.days.add(other));
      one.causes.forEach((other) => card.causes.add(other));
      const better =
        one.rank > card.rank ||
        (one.rank === card.rank && one.index < card.index);
      if (better) {
        Object.assign(card, { row: one.row, rank: one.rank, index: one.index });
      }
    });
    cards.set(key, [...held.filter((one) => !joined.includes(one)), card]);
  });
  return new Set(
    [...cards.values()].flatMap((held) => held.map((card) => card.row)),
  );
}

// The change a run named as its cause, by its kind and name ("prompt ·
// Prompt v2.4"): a change's id carries the hour it was read at, so two
// runs that split the days apart name the same change by different ids.
// Null with no cause.
function causeName(snapshot) {
  const result = snapshot?.result;
  const id = result?.cause_event_id;
  if (!isText(id)) return null;
  const events = Array.isArray(result?.events) ? result.events : [];
  const event = events.find((one) => one?.id === id);
  return isText(event?.label) ? `${event.kind} · ${event.label.trim()}` : id;
}

// "Not a real change": runs of one number over days that end within a day
// of each other found the same normal range, and show once, as a move's
// card does: the one saved to the project's changes, else the newest (the
// list's first). The list keeps its order.
function oneNoiseCard(rows, snapshots) {
  const cards = new Map();
  const shown = new Set();
  rows.forEach((row) => {
    const snapshot = snapshots?.get?.(String(row.id));
    const end = timeOf(snapshot?.request?.window?.end ?? row?.window?.end);
    const key = numberOf(row, snapshot);
    const day = moveDay(end);
    if (day === null) {
      shown.add(row);
      return;
    }
    const held = cards.get(key) ?? [];
    const card = held.find((one) =>
      one.days.some((d) => Math.abs(d - day) <= SAME_MOVE),
    );
    if (!card) {
      cards.set(key, [...held, { row, days: [day] }]);
      shown.add(row);
      return;
    }
    if (row.saved_at && !card.row.saved_at) {
      shown.delete(card.row);
      card.row = row;
      shown.add(row);
    }
  });
  return rows.filter((row) => shown.has(row));
}

/**
 * Which number a completed run explained, so runs of the same one share a
 * card when their moves are close (groupExplanations): its measure and
 * its scope and filters (from its snapshot's request, once read). A run
 * with no time known is its own number.
 */
export function numberKey(row, snapshot = null) {
  const at = movedAt(row, snapshot);
  if (at === null) return JSON.stringify(["run", String(row?.id ?? "")]);
  return numberOf(row, snapshot);
}

/**
 * The family as the hero's eyebrow says it; a noise card's grey eyebrow
 * reads "Normal ups and downs", under the group "Not a real change", as the
 * design has it.
 */
export const FAMILY_WORD = {
  agent: "Your agent changed",
  users: "Your users changed",
  measurement: "How it's measured changed",
  noise: "Normal ups and downs",
};

// A run that named no cause and found no family: what it found is only
// timing, or nothing yet.
const UNSURE_KINDS = new Set(["unknown", "timing"]);
export const UNSURE_WORD = "Not sure yet";

/**
 * A row's eyebrow: what kind of change it found, or "". With no family,
 * a snapshot whose verdict found no cause ("unknown" or only "timing")
 * reads "Not sure yet", as the design's card does.
 */
export const familyWord = (row, snapshot = null) =>
  FAMILY_WORD[row?.family] ??
  (UNSURE_KINDS.has(snapshot?.result?.verdict?.kind) ? UNSURE_WORD : "");

// A noise card's footer: the move stayed inside its normal range.
export const NOISE_LINE = "Inside the normal range";

const isText = (value) => typeof value === "string" && value.trim() !== "";
const oneLine = (value) => value.replace(/\s+/g, " ").trim();
const saysAlready = (headline, word) =>
  isText(headline) &&
  oneLine(headline).toLowerCase().startsWith(word.toLowerCase());

// The most words an answer line holds, counted as the page's word budget
// counts them: tokens with a letter or a digit.
const LINE_WORDS = 10;
const isWord = (token) => /[\p{L}\p{N}]/u.test(token);

// The first `most` words of a one-line text, with no separator ("·")
// left at the end of a cut line.
function firstWords(line, most) {
  const tokens = line.split(" ");
  let words = 0;
  const cut = tokens.findIndex((token) => {
    if (!isWord(token)) return false;
    words += 1;
    return words > most;
  });
  if (cut === -1) return line;
  const kept = tokens.slice(0, cut);
  while (kept.length > 0 && !isWord(kept[kept.length - 1])) kept.pop();
  return kept.join(" ");
}

/**
 * A row's answer line: the server's headline, at most ten words, e.g.
 * "Prompt v2.4 · 30 of 31 points". A noise card's "Not a real change"
 * repeats its group's title, so there its line says what the card found,
 * "Inside the normal range", as the design's grey card does, or, once its
 * snapshot is read and gives no range, "No lasting change". "" with none.
 */
export function rowLine(row, group = null, snapshot = null) {
  const change = snapshot?.result?.change;
  const ranged = !change || isFiniteNumber(change.normal_band?.lo);
  const held = ranged ? NOISE_LINE : NO_LASTING_CHANGE;
  if (!isText(row?.headline)) return group === GROUP.NOISE ? held : "";
  const headline = oneLine(row.headline);
  // Only a card whose number stayed inside its range says so; "Not a
  // lasting change" (its last point outside) keeps its own words.
  if (group === GROUP.NOISE && headline === NOISE_HEADLINE) return held;
  return firstWords(headline, LINE_WORDS);
}

/**
 * How sure, for the row's chip: only below "Very likely", and not when
 * the headline already says it ("Can't separate yet: 2 changes…"). Null
 * with nothing to add.
 */
export function rowChip(row, snapshot = null) {
  // A finished re-score that backs an eval change makes its page say
  // "Likely" (rescoredResult), so its card says the same word, not the
  // saved "Only timing so far".
  const rescored = snapshot?.result ? rescoredResult(snapshot) : null;
  const confidence =
    rescored && rescored !== snapshot.result
      ? rescored.confidence
      : row?.confidence;
  const word = CONFIDENCE_WORD[confidence];
  if (!word || confidence === CONFIDENCE.VERY_LIKELY) return null;
  return saysAlready(row.headline, word) ? null : word;
}

// A change last seen to hold longer ago than this is not said to hold now:
// the project went quiet, or its explanation is too old to be checked.
const TRUTH_FRESH_MS = 2 * 24 * 60 * 60 * 1000;

/**
 * Whether the change has held since it was saved, as a row says it:
 * "Recovered on Dec 3", or "Still true on Dec 27", the day newer readings
 * last showed it. Null when none did since it was saved or in the last two
 * days, when not known, and for a noise row, where there was no change to
 * hold.
 */
export function truthNote(row, now = Date.now()) {
  const recovered = snapshotNotes(row).find((n) => n.key === "recovered");
  if (recovered) return recovered;
  const checked = timeOf(row?.truth_checked_at);
  const seen =
    checked !== null &&
    checked > (timeOf(row?.snapshot_at) ?? checked) &&
    now - checked <= TRUTH_FRESH_MS;
  if (row?.truth_status === "still_true" && row.family !== "noise" && seen) {
    return {
      key: "still_true",
      text: `Still true on ${formatWhen(row.truth_checked_at).split(",")[0]}`,
      tip: "The number has not gone back since this was saved",
    };
  }
  return null;
}

/** A run's state for the status badge, or null for a completed one. */
export function runBadge(row) {
  if (row?.status === "pending") return { status: "queued", label: "Queued" };
  if (row?.status === "running") return { status: "running", label: "Running" };
  if (row?.status === "failed") return { status: "failed", label: "Failed" };
  return null;
}

// ---------------------------------------------------------------- save

// The Save button's words, as it says them.
export const SAVE_TIP = `Keep in ${CHANGES_TITLE}`;
// Once saved, the tooltip says what a click does now.
export const SAVED_TIP = `Saved in ${CHANGES_TITLE}. Click to remove it.`;
export const VIEWER_CANT_SAVE = "Viewers can read this but can't save it.";

/** The toast once saved: where it went, and when its numbers are from. */
export function savedToast(explanation) {
  const asOf = formatWhen(explanation?.snapshot_at);
  return asOf
    ? `Saved to ${CHANGES_TITLE}. Numbers as of ${asOf}.`
    : `Saved to ${CHANGES_TITLE}.`;
}

// ---------------------------------------------------------------- share

const hasSnapshot = (result) =>
  Boolean(result) &&
  typeof result === "object" &&
  Object.keys(result).length > 0;

/**
 * The three lines Share copies: the question, the verdict with how sure,
 * and the link. The verdict is the server's templated sentence (changes,
 * times and the measure, never session text), then what restoring the
 * version before the cause should bring it to, then how sure: "Prompt v2.4
 * caused almost all of the drop: … Restoring v2.3 should bring it near
 * 91%. Likely." Without a sentence it is the templated headline with how
 * sure. No example, behaviour, check or other text that can quote a
 * session goes in.
 */
export function shareLines(explanation, link) {
  const result = explanation?.result;
  // With the snapshot at hand, what the page shows: its sentence or
  // headline, and its own cap on how sure it says it is. Else the list
  // row's summary.
  const snapshot = hasSnapshot(result);
  const headline = snapshot ? result.verdict?.headline : explanation?.headline;
  // A finished re-score that backs an eval change says "Likely" on the
  // page (rescoredResult); Share copies the word the page shows.
  const confidence = snapshot
    ? shownConfidence(rescoredResult(explanation) ?? result)
    : explanation?.confidence;
  const word = CONFIDENCE_WORD[confidence] ?? "";
  const sentence = snapshot ? verdictSentence(explanation) : "";
  if (sentence) {
    const sure = word && !saysAlready(sentence, word) ? ` ${word}.` : "";
    return [
      questionOf(explanation),
      `${oneLine(sentence)}${sure}`,
      String(link ?? ""),
    ];
  }
  const verdict = [
    isText(headline) ? oneLine(headline) : "No verdict",
    // "Can't separate yet: 2 changes landed together" says it already.
    word && !saysAlready(headline, word) ? word : "",
  ]
    .filter(Boolean)
    .join(" · ");
  return [questionOf(explanation), verdict, String(link ?? "")];
}

export const shareText = (explanation, link) =>
  shareLines(explanation, link).join("\n");
