import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { useInsightsHub } from "../hubContext";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import {
  CONFIDENCE,
  CONFIDENCE_WORD,
  OPEN_STATUSES,
  questionOf,
  shouldRetry,
  shownConfidence,
  snapshotNotes,
} from "./whyApi";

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
// further pages; a list this long may have left older ones out.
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
  return useQuery({
    queryKey: whyListKeys.list(projectId),
    queryFn: ({ signal }) => fetchExplanations(projectId, signal),
    enabled: enabled && Boolean(projectId),
    refetchInterval: listPollInterval,
    refetchOnWindowFocus: false,
    retry: shouldRetry,
  });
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
export function useWhyInHub() {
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
 * The body that starts an explanation: the metric over the whole days
 * before the next full hour, read by the hour. The window's end is
 * exclusive.
 */
export function startBody({ projectId, metricId, days, now = Date.now() }) {
  const end = Math.ceil(now / HOUR_MS) * HOUR_MS;
  const start = end - days * 24 * HOUR_MS;
  return {
    project_id: projectId,
    metric: { type: "system_metric", id: metricId },
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
    bucket: "hour",
  };
}

// ---------------------------------------------------------------- groups

export const GROUP = Object.freeze({
  MOVED: "moved",
  NO_EFFECT: "no_effect",
  NOISE: "noise",
  UNFINISHED: "unfinished",
});

export const GROUP_ORDER = [
  GROUP.MOVED,
  GROUP.NO_EFFECT,
  GROUP.NOISE,
  GROUP.UNFINISHED,
];

export const GROUP_TITLE = {
  [GROUP.MOVED]: "Moved your numbers",
  [GROUP.NO_EFFECT]: "Changed, no effect",
  [GROUP.NOISE]: "Not a real change",
  [GROUP.UNFINISHED]: "In progress or failed",
};

const hasId = (row) =>
  Boolean(row) &&
  typeof row === "object" &&
  row.id !== undefined &&
  row.id !== null &&
  String(row.id) !== "";

/**
 * The list's rows by group, each in the list's order (newest first):
 * - "Not a real change": completed, with normal ups and downs;
 * - "Moved your numbers": every other completed one, also one whose cause
 *   was not found (the number still moved);
 * - "In progress or failed": still working, or failed;
 * - "Changed, no effect" holds changes that moved nothing. The list holds
 *   explanations, not changes, so nothing is put there.
 * Rows without an id are left out.
 */
export function groupExplanations(rows) {
  const groups = {
    [GROUP.MOVED]: [],
    [GROUP.NO_EFFECT]: [],
    [GROUP.NOISE]: [],
    [GROUP.UNFINISHED]: [],
  };
  (Array.isArray(rows) ? rows : []).filter(hasId).forEach((row) => {
    if (row.status !== "completed") groups[GROUP.UNFINISHED].push(row);
    else if (row.family === "noise") groups[GROUP.NOISE].push(row);
    else groups[GROUP.MOVED].push(row);
  });
  return groups;
}

/** The family as the hero's eyebrow says it; noise is its own group. */
export const FAMILY_WORD = {
  agent: "Your agent changed",
  users: "Your users changed",
  measurement: "How it's measured changed",
};

/** A row's eyebrow: what kind of change it found, or "". */
export const familyWord = (row) => FAMILY_WORD[row?.family] ?? "";

const isText = (value) => typeof value === "string" && value.trim() !== "";
const oneLine = (value) => value.replace(/\s+/g, " ").trim();
const saysAlready = (headline, word) =>
  isText(headline) &&
  oneLine(headline).toLowerCase().startsWith(word.toLowerCase());

/**
 * A row's answer line: the server's headline, at most ten words, e.g.
 * "Prompt v2.4 · 30 of 31 points". A noise row's "Not a real change" is
 * its group's title, so it is left out there. "" with none.
 */
export function rowLine(row) {
  if (!isText(row?.headline)) return "";
  const headline = oneLine(row.headline);
  if (row.family === "noise" && headline === GROUP_TITLE[GROUP.NOISE]) {
    return "";
  }
  return headline;
}

/**
 * How sure, for the row's chip: only below "Very likely", and not when
 * the headline already says it ("Can't separate yet: 2 changes…"). Null
 * with nothing to add.
 */
export function rowChip(row) {
  const word = CONFIDENCE_WORD[row?.confidence];
  if (!word || row.confidence === CONFIDENCE.VERY_LIKELY) return null;
  return saysAlready(row.headline, word) ? null : word;
}

/**
 * Whether the change has held since it was saved, as a row says it:
 * "Recovered on Dec 3", or "Still true". Null when not known, and for a
 * noise row, where there was no change to hold.
 */
export function truthNote(row) {
  const recovered = snapshotNotes(row).find((n) => n.key === "recovered");
  if (recovered) return recovered;
  if (row?.truth_status === "still_true" && row.family !== "noise") {
    return {
      key: "still_true",
      text: "Still true",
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

// ---------------------------------------------------------------- share

const hasSnapshot = (result) =>
  Boolean(result) &&
  typeof result === "object" &&
  Object.keys(result).length > 0;

/**
 * The three lines Share copies: the question, the headline with how sure,
 * and the link. Only the question, the templated headline and the
 * confidence go in: no verdict sentence, example, behaviour or other text
 * that can quote a session.
 */
export function shareLines(explanation, link) {
  const result = explanation?.result;
  // With the snapshot at hand, what the page shows: its headline, and its
  // own cap on how sure it says it is. Else the list row's summary.
  const snapshot = hasSnapshot(result);
  const headline = snapshot ? result.verdict?.headline : explanation?.headline;
  const confidence = snapshot
    ? shownConfidence(result)
    : explanation?.confidence;
  const word = CONFIDENCE_WORD[confidence] ?? "";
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
