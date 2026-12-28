import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { liveTopicHref } from "../explore/live/liveModel";
import {
  CHANGES_TITLE,
  CHANGE_COUNT_STALE_MS,
  allChangesWindow,
  laneWords,
  partialParts,
  readRange,
} from "./whatChanged";
import { CONFIDENCE_WORD, formatWhen, whyKeys } from "./whyApi";
import { useWhyExplainerFlag } from "./whyExplainerFlag";

// The small ways into an explanation from the screens that show a number
// moving: the "See why this changed" tooltip a change chip gets, the cause
// a hero card names, and the "N changes" pill beside Topics' live status.
// Every one reads the same lookup ref the server attaches to a topic
// (`{ explanation_id, cause, confidence, clickable, fits }`), so each says
// what the explanation it opens says.

const isText = (value) => typeof value === "string" && value.trim() !== "";
// A saved explanation that named no cause, as its page says it.
const NOT_SURE = "Not sure yet";

/**
 * Whether a ref leads somewhere: an explanation is saved for the move, or a
 * change fits it by timing (the click then starts one).
 */
export function refOpens(ref) {
  return isText(ref?.explanation_id) || ref?.clickable === true;
}

/**
 * Whether the saved explanation a ref opens found no move: its page asks "Did
 * it change?" and answers "Normal ups and downs" or "Too few to tell", so
 * nothing that leads to it may promise a why.
 */
export function foundNoMove(ref) {
  return isText(ref?.explanation_id) && ref.direction === null;
}

// Which changes a count by timing leaves out: the parts of a lane left
// unchecked and the lanes that could not be read ("prompt and speech changes
// not checked"), by number past two ("changes from 6 sources not checked").
function leftOut(ref) {
  const names = [...laneWords(ref.unread), ...partialParts(ref)];
  if (names.length === 0) return "";
  const named =
    names.length > 2
      ? `changes from ${names.length} sources`
      : `${names.join(" and ").toLowerCase()} changes`;
  return `${named} not checked`;
}

/**
 * The cause and how sure, as the explainer says them: "Prompt v2.4 ·
 * Likely". Without a cause, how many changes fit by timing ("2 changes fit
 * by timing"), and which changes that count leaves out ("· speech changes
 * not checked"); "" with neither.
 */
export function refLine(ref) {
  if (!ref || typeof ref !== "object") return "";
  const cause = isText(ref.cause) ? ref.cause.trim() : "";
  const sure = CONFIDENCE_WORD[ref.confidence] ?? "";
  if (cause) {
    return [cause, sure && !cause.includes(sure) ? sure : ""]
      .filter(Boolean)
      .join(" · ");
  }
  const fits = Number(ref.fits);
  if (Number.isFinite(fits) && fits > 0) {
    return [
      `${fits} change${fits === 1 ? "" : "s"} fit by timing`,
      leftOut(ref),
    ]
      .filter(Boolean)
      .join(" · ");
  }
  // A saved explanation that named no cause says so, as its page does.
  return isText(ref.explanation_id) ? NOT_SURE : "";
}

/**
 * A change chip's tooltip once it opens the explainer: "See why this
 * changed: Prompt v2.4 · Likely", or for a run that found no move "Did this
 * change? Normal ups and downs".
 */
export function seeWhyTip(ref) {
  const line = refLine(ref);
  if (line && foundNoMove(ref)) return `Did this change? ${line}`;
  return line ? `See why this changed: ${line}` : "See why this changed";
}

/**
 * The hero card's Why button tooltip, as the design words it: "Likely
 * cause: Prompt v2.4 · Likely" for a single cause found with some
 * confidence, the confidence word always last (the design's hero adds it
 * after the cause, "Very likely" and "Likely" alike); the ref's line
 * otherwise; "" with nothing to say.
 */
export function causeTip(ref) {
  const line = refLine(ref);
  if (!line) return "";
  const sure = CONFIDENCE_WORD[ref?.confidence];
  const single =
    isText(ref?.cause) &&
    (ref.confidence === "very_likely" || ref.confidence === "likely");
  if (!single) return line;
  return `Likely cause: ${ref.cause.trim()}${sure ? ` · ${sure}` : ""}`;
}

/** The hero's Why button with filters on, as the design names it. */
export const UNFILTERED_WHY = "Why (unfiltered)";

/**
 * Its tooltip: the cause as the explanation names it, then that it opens
 * the explanation for every session, without the filters: "Without the
 * filter: Likely cause: Prompt v2.4 · Likely. Opens the explanation for
 * all sessions. Your filters are not applied there."
 */
export function unfilteredTip(ref, units = "sessions") {
  const cause = causeTip(ref);
  return [cause ? `Without the filter: ${cause}.` : "", unfilteredNote(units)]
    .filter(Boolean)
    .join(" ");
}

// The explanation page's "Unfiltered" chip, opened from a filtered view.
const UNFILTERED_CHIP_TIP = "Uses all sessions. Your filter is not applied.";

/**
 * The "Unfiltered" chip's tooltip, naming the Topics filters the page was
 * opened from, as the design writes it: "Your Topics filter (Status is
 * ERROR) stays on in Topics. This explanation uses every session in the
 * scope." Without their words, the plain note.
 */
export function unfilteredChipTip(words) {
  const named = (Array.isArray(words) ? words : [])
    .filter(isText)
    .map((word) => word.trim());
  if (!named.length) return UNFILTERED_CHIP_TIP;
  const one = named.length === 1;
  return (
    `Your Topics ${one ? "filter" : "filters"} (${named.join(", ")}) ` +
    `${one ? "stays" : "stay"} on in Topics. ` +
    "This explanation uses every session in the scope."
  );
}

// "Opens the explanation for all sessions. Your filters are not applied
// there."
function unfilteredNote(units) {
  const many = isText(units) ? units.trim().toLowerCase() : "sessions";
  return `Opens the explanation for all ${many}. Your filters are not applied there.`;
}

/**
 * A change chip's tooltip with filters on. A saved explanation opens as it
 * was worked out, on every unit, and says so, as the design's chips do:
 * "See why this changed: Prompt v2.4 · Likely. Opens the explanation for
 * all sessions. Your filters are not applied there." Without one, the
 * chip explains the filtered units: "Explain this change for the filtered
 * sessions".
 */
export function filteredWhyTip(ref, units = "sessions") {
  if (isText(ref?.explanation_id)) {
    return `${seeWhyTip(ref)}. ${unfilteredNote(units)}`;
  }
  const many = isText(units) ? units.trim().toLowerCase() : "sessions";
  return `Explain this change for the filtered ${many}`;
}

/**
 * The page a change lives on, past Prompts, as a chip's "Open in …": an
 * eval's in Evals, a new kind of request's topic in Topics (the traffic
 * lane keeps the topic in the change's `diff`), a gateway change in
 * Gateway. `[to, words]`, or null for a change no page of ours holds.
 */
export function openInPage(event, projectId) {
  if (event?.kind === "eval") return [paths.dashboard.evals, "Open in Evals"];
  const diff = event?.diff;
  if (
    event?.kind === "traffic" &&
    isText(projectId) &&
    isText(diff?.topic_id) &&
    isText(diff?.lens)
  ) {
    return [
      liveTopicHref(projectId, diff.lens, diff.topic_id),
      "Open in Topics",
    ];
  }
  if (event?.kind === "gateway") {
    return [paths.dashboard.gateway.root, "Open in Gateway"];
  }
  // A model or tool change is read from the project's spans, which Tracing
  // lists.
  if (
    (event?.kind === "model" || event?.kind === "tool") &&
    isText(projectId)
  ) {
    return [
      `${paths.dashboard.observe}/${projectId}/llm-tracing`,
      "Open in Tracing",
    ];
  }
  return null;
}

/**
 * Where a lane with no data source is connected, for a not-connected
 * chip's "Connect" link: `[path, words]`, or null for the agent lane, which
 * connects by marking a release, and for a lane with no page. Prompts,
 * evals, the knowledge base and the gateway connect on their own pages; a
 * model or tool is read from the spans Tracing lists; new kinds of request
 * come from Topics.
 */
export function connectPage(lane, projectId) {
  const project = isText(projectId) ? projectId : null;
  switch (lane) {
    case "prompt":
      return [paths.dashboard.workbench, "Connect in Prompts"];
    case "eval":
      return [paths.dashboard.evals, "Connect in Evals"];
    case "kb":
      return [paths.dashboard.knowledge_base, "Connect in Knowledge base"];
    case "gateway":
      return [paths.dashboard.gateway.root, "Connect in Gateway"];
    case "model":
    case "tool":
      return project
        ? [
            `${paths.dashboard.observe}/${project}/llm-tracing`,
            "Connect in Tracing",
          ]
        : null;
    case "traffic":
      return project
        ? [paths.dashboard.insightsHub.overview(project), "Connect in Topics"]
        : null;
    default:
      return null;
  }
}

// ---------------------------------------------------------------- eval

// The longest window an explanation reads, as the server takes it.
const MAX_EXPLAIN_MS = 42 * 24 * 3600 * 1000;
// The days before an eval's change its explanation reads, at least.
const EVAL_BEFORE_MS = 7 * 24 * 3600 * 1000;

/**
 * The body that explains an eval's own number over a view's days (its last
 * 42 at most, as the server reads), for "Why did the eval change?", or null
 * without an eval or a window. The eval is named by its id alone, as the
 * Measure menu asks for one: the server names it.
 */
export function evalChangeRequest({
  projectId,
  evalId,
  start,
  end,
  changedAt = null,
}) {
  if (![projectId, evalId, start, end].every(isText)) return null;
  const to = Date.parse(end);
  let from = Date.parse(start);
  if (!Number.isFinite(to) || !Number.isFinite(from) || to <= from) {
    return null;
  }
  // The days before the eval's change are what its step is read against:
  // a week of them at least, so a change two days into the view is not
  // read as inside the normal range.
  const changed = isText(changedAt) ? Date.parse(changedAt) : NaN;
  if (Number.isFinite(changed) && changed < to) {
    from = Math.min(from, changed - EVAL_BEFORE_MS);
  }
  return {
    project_id: projectId,
    metric: { type: "eval_metric", id: evalId },
    start: new Date(Math.max(from, to - MAX_EXPLAIN_MS)).toISOString(),
    end: new Date(to).toISOString(),
    bucket: "day",
  };
}

// The headline of an explanation that found the eval itself changed.
const EVAL_CHANGED = "Eval changed";

/**
 * The saved explanation of an eval's change, for "Why did the eval
 * change?" to open instead of starting another: of a project's
 * explanations (newest first), the newest finished one of this eval's own
 * number that found the eval changed ("Eval changed: Tone v4"). One that
 * read the same eval as inside its normal range does not answer the link.
 * Null with none.
 */
export function savedEvalChange(rows, evalId) {
  const id = evalId === null || evalId === undefined ? "" : String(evalId);
  if (!Array.isArray(rows) || !isText(id)) return null;
  return (
    rows.find(
      (row) =>
        row?.status === "completed" &&
        isText(row?.id) &&
        row?.metric?.type === "eval_metric" &&
        String(row.metric.id) === id &&
        isText(row.headline) &&
        row.headline.startsWith(EVAL_CHANGED),
    ) ?? null
  );
}

// The longest side a comparison around a release reads, as the server
// caps it.
const MAX_SIDE_MS = 21 * 24 * 3600 * 1000;

/**
 * The body that compares a live topic's measure before and after a
 * recorded release (`markerId`), as Compare's "Before <release>" asks it:
 * each side as long as the page's days, 21 at most. Null without a topic,
 * a release or days.
 */
export function releaseCompareRequest({
  projectId,
  topicId,
  lens,
  measure,
  markerId,
  start,
  end,
}) {
  if (![projectId, topicId, lens, measure, markerId].every(isText)) {
    return null;
  }
  const to = Date.parse(end ?? "");
  const from = Date.parse(start ?? "");
  if (!Number.isFinite(to) || !Number.isFinite(from) || to <= from) {
    return null;
  }
  return {
    project_id: projectId,
    metric: { type: "topic_measure", id: measure, topic_id: topicId, lens },
    start: new Date(Math.max(from, to - MAX_SIDE_MS)).toISOString(),
    end: new Date(to).toISOString(),
    bucket: "day",
    compare: "before_marker",
    marker_id: markerId,
  };
}

/** "Tone v4 started Nov 27. See why the eval changed." */
export function evalChangeTip(changed) {
  const day = formatWhen(changed?.at).split(",")[0];
  const name = isText(changed?.label) ? changed.label.trim() : "A new version";
  return `${name} started${day ? ` ${day}` : ""}. See why the eval changed.`;
}

// ---------------------------------------------------------------- pill

export const changesSummaryKeys = {
  summary: (projectId, end, seen = null) => [
    ...whyKeys.changesSummary(projectId),
    end,
    ...(seen ? [seen] : []),
  ],
};

// When this browser last opened a project's What changed, kept
// per project, so the Reports tab's badge counts the changes new since
// then ("3 new"), as the design words it. A browser that never opened it,
// or keeps nothing, counts every change as new.
const SEEN_KEY = (projectId) => `why-changes-seen:${projectId}`;
const SEEN_EVENT = "why-changes-seen";

/** The ISO time this browser last opened the project's changes, or null. */
export function readChangesSeen(projectId) {
  if (!projectId) return null;
  try {
    const t = Date.parse(window.localStorage.getItem(SEEN_KEY(projectId)));
    return Number.isFinite(t) ? new Date(t).toISOString() : null;
  } catch {
    return null;
  }
}

/** Notes that the project's changes were seen now (or at `at`, in ms). */
export function markChangesSeen(projectId, at = Date.now()) {
  if (!projectId) return;
  try {
    window.localStorage.setItem(
      SEEN_KEY(projectId),
      new Date(at).toISOString(),
    );
  } catch {
    return;
  }
  window.dispatchEvent(new CustomEvent(SEEN_EVENT, { detail: projectId }));
}

/** readChangesSeen, read again whenever markChangesSeen notes the project. */
export function useChangesSeen(projectId) {
  const [seen, setSeen] = useState(() => readChangesSeen(projectId));
  useEffect(() => {
    setSeen(readChangesSeen(projectId));
    const update = (event) => {
      if (event?.detail === projectId) setSeen(readChangesSeen(projectId));
    };
    window.addEventListener(SEEN_EVENT, update);
    return () => window.removeEventListener(SEEN_EVENT, update);
  }, [projectId]);
  return seen;
}

/**
 * The two weeks' changes as the server counts them: `{ changes, moved,
 * text, tooltip, events }` (GET /tracer/why/changes-summary/), the same
 * fourteen days What changed lists. `changes` are the ones that moved a
 * number, `events` every one detected. The path is resolved inside the read,
 * so a path missing from the generated contract fails the read instead of
 * the render.
 */
export async function fetchChangesSummary(
  projectId,
  range,
  signal,
  seen = null,
) {
  const params = { project_id: projectId, start: range.start, end: range.end };
  // The server counts the changes after it as new since the last visit.
  if (seen) params.seen_at = seen;
  const response = await axios.get(apiPath("/tracer/why/changes-summary/"), {
    params,
    signal,
  });
  return response?.data?.result ?? null;
}

const NO_EVENTS = Object.freeze([]);

/**
 * `{ summary }`: the project's changes summary, or null while it is not to
 * be shown (the explainer off, no licence, no project, still reading, or a
 * failed read: a busy read answers 503 and hides the pill).
 */
export function useChangesSummary(projectId) {
  const flag = useWhyExplainerFlag();
  const licence = useFeatureAllowed(CAPABILITY.INSIGHTS);
  const enabled = Boolean(projectId) && flag.enabled && licence.allowed;
  const range = allChangesWindow();
  const seen = useChangesSeen(projectId);
  const query = useQuery({
    queryKey: changesSummaryKeys.summary(projectId, range.end, seen),
    queryFn: ({ signal }) =>
      fetchChangesSummary(projectId, readRange(range), signal, seen),
    enabled,
    staleTime: CHANGE_COUNT_STALE_MS,
    // Opening the changes asks again under a new key (`seen`): the count
    // stays until the answer comes, for the same project.
    placeholderData: (data, asked) => {
      const own = whyKeys.changesSummary(projectId);
      return own.every((part, i) => asked?.queryKey[i] === part)
        ? data
        : undefined;
    },
    refetchOnWindowFocus: false,
    retry: false,
    // A hint: a failed read hides it, with no toast.
    meta: { errorHandled: true },
  });
  const data = enabled && query.status === "success" ? query.data : null;
  const changes = Number(data?.changes);
  if (!data || !Number.isFinite(changes)) return { summary: null };
  const moved = Number(data.moved);
  // New since this browser last opened the changes; every one counted when
  // it never did, or the server did not say.
  const fresh = Number(data.new_since_last_visit);
  const summary = {
    changes,
    moved: Number.isFinite(moved) ? moved : null,
    fresh: Number.isFinite(fresh) ? Math.min(fresh, changes) : changes,
    seen,
    tooltip: isText(data.tooltip) ? data.tooltip.trim() : "",
    // Every change detected, counted or not, for the charts that mark one
    // (modelSwitches).
    events: Array.isArray(data.events) ? data.events : NO_EVENTS,
  };
  return { summary };
}

/**
 * The badge's and the pill's words: "2 changes", or "" when none moved a
 * number.
 */
export function pillText(summary) {
  const n = summary?.changes;
  if (!Number.isFinite(n) || n <= 0) return "";
  return `${n} change${n === 1 ? "" : "s"}`;
}

/**
 * The pill's tooltip: "2 changes moved a number · 7 detected. Opens What
 * changed." The server's words when it gives them.
 */
export function pillTip(summary) {
  const text = pillText(summary);
  if (!text) return "";
  const head = summary.tooltip || `${text} moved a number`;
  return `${head}. Opens ${CHANGES_TITLE}.`;
}
