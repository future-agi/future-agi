import { useState } from "react";
import { boundedReader } from "../boundedReader";
import { useQueries, useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import {
  LANE_LABEL,
  LANE_WORD,
  STATE,
  changeIsWorse,
  changeOf,
  dailyOnset,
  eventById,
  fetchExplanation,
  formatAmount,
  formatPair,
  formatValue,
  formatWhen,
  isThinDay,
  metricLabel,
  originText,
  shouldRetry,
  stateWord,
  stripSources,
  timeOf,
  unitOf,
  untestedChange,
  wholePoints,
  whyKeys,
  windowText,
} from "./whyApi";

// What "What changed" adds to the saved explanations: every change
// event of the last two weeks, the role a saved explanation gave each one,
// and the numbers a card draws from its explanation's snapshot. The list
// row is a summary with no snapshot, so the snapshot of each completed
// explanation is read on its own.
//
// The events path is written out at its apiPath() call: the contract check
// reads only a literal there.

export const ALL_CHANGES_DAYS = 14;
/** Those days, as the page and the counts that open it say them. */
export const LAST_DAYS = `last ${ALL_CHANGES_DAYS} days`;
/** The page's name, wherever something opens it or saves to it. */
export const CHANGES_TITLE = "What changed";
// How long the changes read, their count and a saved snapshot are kept
// before they are read again.
export const CHANGE_COUNT_STALE_MS = 10 * 60 * 1000;
export const NOT_EXPLAINED = "Not explained";
// A change the explanations checked and ruled out, as What changed groups
// and names it.
export const NO_EFFECT_FOUND = "No effect found";

const HOUR_MS = 3600 * 1000;
const DAY_MS = 24 * HOUR_MS;

export const recentChangeKeys = {
  list: (projectId, end) => ["why", "recent-changes", projectId, end],
};

/**
 * The window "All changes" covers: the last ALL_CHANGES_DAYS whole UTC
 * days, today included, from the UTC midnight that starts the first of them
 * to the one that ends today (the events read takes an end up to a day
 * ahead). The days it names are the days it reads, and the read's key holds
 * still within a day. The read itself asks up to readRange's end.
 */
export function allChangesWindow(now = Date.now()) {
  const end = Math.ceil(now / DAY_MS) * DAY_MS;
  const start = end - ALL_CHANGES_DAYS * DAY_MS;
  return {
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
  };
}

// How far past the browser's clock the events read may end: the server
// takes an end up to a day past its own clock, and the hour less leaves
// room for a browser clock that runs ahead of the server's.
const READ_AHEAD_MS = DAY_MS - HOUR_MS;

/**
 * What the events read asks for: `range`, its end no later than a day less
 * an hour after `now`. Just after UTC midnight the window's end is almost a
 * day ahead, past what the server takes from a browser clock a little ahead
 * of its own. No change is later than now, so the read finds the same
 * changes; the window, the days it names and the read's key stay as they
 * are.
 */
export function readRange(range, now = Date.now()) {
  const latest = now + READ_AHEAD_MS;
  const end = timeOf(range?.end);
  if (end === null || end <= latest) return range;
  return { ...range, end: new Date(latest).toISOString() };
}

/**
 * The page's line until its changes are read, or when they can't be: "Last
 * 14 days · Nov 23 – Dec 6". It gives no count, as none is known.
 */
export function daysLine(range) {
  return [`Last ${ALL_CHANGES_DAYS} days`, windowText(range)]
    .filter(Boolean)
    .join(" · ");
}

const hasId = (value) =>
  Boolean(value) &&
  typeof value === "object" &&
  value.id !== undefined &&
  value.id !== null &&
  String(value.id) !== "";

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);
const LAST = Number.MAX_SAFE_INTEGER;

/**
 * The change events in the window, oldest first, or null when a source
 * could not be read (the list would be short). The path is resolved inside
 * the read, so a path missing from the generated contract fails the read
 * instead of the render.
 */
export async function fetchRecentChanges(projectId, range, signal) {
  return (await fetchRecentRead(projectId, range, signal)).events;
}

// The parts of a lane the events read can leave unchecked when their read
// was too big, and how the page names each one.
export const PARTIAL_WORDS = { speech: "Speech" };

/**
 * The parts of a lane an events read answered without (its `unchecked`),
 * as the page names them: ["Speech"]. Unknown parts are left out.
 */
export function partialParts(result) {
  const partial = result?.unchecked;
  if (!Array.isArray(partial)) return [];
  return partial
    .filter((part) => Object.hasOwn(PARTIAL_WORDS, part))
    .map((part) => PARTIAL_WORDS[part]);
}

/**
 * The note for a read that left parts unchecked: "Speech changes not
 * checked: too much data". Null when every part was checked.
 */
export function partialNote(parts) {
  if (!Array.isArray(parts) || parts.length === 0) return null;
  const named = parts.join(" and ");
  return `${named} changes not checked: too much data`;
}

/** Lanes as the page names them: ["Prompt", "Tool"]. */
export function laneWords(lanes) {
  return (Array.isArray(lanes) ? lanes : [])
    .map((lane) => LANE_WORD[lane])
    .filter(Boolean);
}

/**
 * The note for two weeks whose changes could not all be read, naming the
 * lanes not read: "Prompt changes of the last 14 days could not be read";
 * "Changes of …" when the whole read failed.
 */
export function unreadNote(unread) {
  const named = (Array.isArray(unread) ? unread : []).join(" and ");
  const what = named ? `${named} changes` : "Changes";
  return `${what} of the last ${ALL_CHANGES_DAYS} days could not be read`;
}

/**
 * `{ events, partial, unread }`: the change events as fetchRecentChanges
 * reads them, the parts of a lane the read left unchecked (partialParts)
 * and the lanes it could not read (laneWords).
 */
export async function fetchRecentRead(projectId, range, signal) {
  const response = await axios.get(apiPath("/tracer/why/events/"), {
    params: { project_id: projectId, start: range.start, end: range.end },
    signal,
  });
  const result = response?.data?.result;
  const partial = partialParts(result);
  const failed = (Array.isArray(result?.sources) ? result.sources : []).filter(
    (source) => source?.state === "unavailable",
  );
  const unread = laneWords(failed.map((source) => source.source));
  if (failed.length > 0) return { events: null, partial, unread };
  const events = result?.events;
  // An answer with no list says nothing about the week: not known, not none.
  if (!Array.isArray(events)) return { events: null, partial, unread };
  return {
    events: events
      .filter(hasId)
      .sort((a, b) => (timeOf(a.at) ?? LAST) - (timeOf(b.at) ?? LAST)),
    partial,
    unread,
  };
}

/**
 * `{ events, range, loading }`: the last two weeks' changes, or null
 * events when they are not to be shown (not read, still reading, the read
 * failed, or a source could not be read). Null events once the read is done
 * mean whether there were changes is not known: `short` is then true, and
 * `unread` names the lanes that could not be read (laneWords), [] when the
 * whole read failed. `loading` is true while they are being read, so a
 * count of them is not given early. `partial` names the parts of a lane the
 * read left unchecked (partialParts), [] when none or not read.
 */
export function useRecentChanges(projectId, { enabled = true } = {}) {
  const on = enabled && Boolean(projectId);
  const range = allChangesWindow();
  const query = useQuery({
    queryKey: recentChangeKeys.list(projectId, range.end),
    queryFn: ({ signal }) =>
      fetchRecentRead(projectId, readRange(range), signal),
    enabled: on,
    staleTime: CHANGE_COUNT_STALE_MS,
    refetchOnWindowFocus: false,
    // The changes add to the page: a failed read leaves them out rather
    // than trying again.
    retry: false,
    // The page leaves the changes out itself: no toast.
    meta: { errorHandled: true },
  });
  const done = on && query.status === "success";
  const events = done ? query.data?.events : null;
  const partial = done ? query.data?.partial : null;
  const unread = done ? query.data?.unread : null;
  const loading = on && query.status === "pending";
  return {
    events: Array.isArray(events) ? events : null,
    partial: Array.isArray(partial) ? partial : [],
    unread: Array.isArray(unread) ? unread : [],
    short: on && !loading && !Array.isArray(events),
    range,
    loading,
  };
}

const isCompleted = (data) => data?.status === "completed";

// Keep one cache entry per explanation, but don't let a full weekly list
// issue fifty detail requests at once. Slots are local to the mounted
// list. Refetches and retries use the same queue. A cancelled item never
// gets to the transport, even if the project changed while it waited.
/**
 * `{ byId, list, complete }`: each completed explanation's snapshot as last
 * read, by id and in the list's order; `complete` once every one was read.
 */
export function useSnapshots(rows, { enabled = true } = {}) {
  const [readSnapshot] = useState(() => boundedReader(fetchExplanation));
  const ids = (Array.isArray(rows) ? rows : [])
    .filter((row) => hasId(row) && row.status === "completed")
    .map((row) => String(row.id));
  const results = useQueries({
    queries: ids.map((id) => ({
      queryKey: whyKeys.explanation(id),
      queryFn: ({ signal }) => readSnapshot(id, signal),
      enabled,
      // A completed snapshot is saved once: coming back reads it again only
      // after a while.
      staleTime: CHANGE_COUNT_STALE_MS,
      // The explainer page shares this read and may have kept it from
      // before the run finished: a kept read that is not complete is read
      // again.
      refetchOnMount: (query) =>
        isCompleted(query.state.data) ? true : "always",
      refetchOnWindowFocus: false,
      retry: shouldRetry,
      // A snapshot that cannot be read leaves its card drawn from the
      // summary: no toast.
      meta: { errorHandled: true },
    })),
  });
  const byId = new Map();
  results.forEach((result, index) => {
    // A read that failed, even after one that worked, is not shown: a
    // refused snapshot gives no numbers and names no change.
    if (!result.isError && isCompleted(result.data)) {
      byId.set(ids[index], result.data);
    }
  });
  return {
    byId,
    list: ids.map((id) => byId.get(id)).filter(Boolean),
    // Not every read that ended: a snapshot not read could name any change.
    complete: enabled && ids.every((id) => byId.has(id)),
  };
}

// ---------------------------------------------------------------- roles

const listOf = (value) => (Array.isArray(value) ? value : []);

// An event id ends in the minute the change was seen ("…:20261124T2210");
// the rest names the change itself: a prompt version, a label moved onto
// one, a model. The same change read over another window can be seen at
// another minute and keeps that name; a label moved onto a version has a
// name of its own.
const SEEN_AT = /^(.+:.+):\d{8}T\d{4}$/;

/**
 * The change an event id names, whatever minute it was seen at, e.g.
 * "prompt:3f1c9a52-…" for "prompt:3f1c9a52-…:20261124T2210"; "" when the
 * id does not say.
 */
export function occurrenceOf(id) {
  const match = SEEN_AT.exec(typeof id === "string" ? id : "");
  return match ? match[1] : "";
}

// A change's lane and what it refers to (a prompt version, a model, a
// release). A prompt version and a label moved onto it share it, so it
// tells only that two changes may be one. "" when it refers to nothing.
const refKey = (event) =>
  isText(event?.kind) && isText(event?.ref) ? `${event.kind}|${event.ref}` : "";

/**
 * The role of a change an explanation may have named under another id,
 * where the ids cannot tell whether it is the same change: no word, and
 * never "Not explained".
 */
export const UNKNOWN_ROLE = Object.freeze({
  state: null,
  word: "",
  explanationId: null,
});

// The states that give a change a role: a lane with no change, or not
// connected, says nothing about it.
const ROLE_STATES = new Set([
  STATE.CAUSE,
  STATE.PARTLY,
  STATE.NOT_IT,
  STATE.AFTER,
  STATE.NOT_TESTED,
]);

// The roles from the strongest. "Not it" comes last: a change ruled out for
// one number is still an open lead for another that has not settled it.
const ROLE_ORDER = [
  STATE.CAUSE,
  STATE.PARTLY,
  STATE.NOT_TESTED,
  STATE.AFTER,
  STATE.NOT_IT,
];
const rankOf = (state) => ROLE_ORDER.indexOf(state);
const LEAD_STATES = new Set([STATE.CAUSE, STATE.PARTLY]);

// A run's measure, as the same number's runs share it: its kind, id,
// topic and lens (and a saved report's run).
const METRIC_KEYS = ["type", "id", "topic_id", "lens", "run_id"];

/** Which number a run explained: its measure, scope and filters. */
export function numberOf(row, snapshot = null) {
  const metric = snapshot?.request?.metric ?? row?.metric ?? {};
  const request = snapshot?.request ?? {};
  return JSON.stringify([
    METRIC_KEYS.map((key) => metric?.[key] ?? null),
    request.scope ?? null,
    request.topic_filters ?? null,
  ]);
}

/**
 * Runs of one number whose onsets are this many days apart, or fewer, read
 * the same move (one found the drop at Dec 13, another at Dec 14), as the
 * server's changes summary counts them.
 */
export const SAME_MOVE = 1;

/**
 * The day, as a whole number of days since 1970, of the UTC midnight
 * nearest a move's time: a run around a release shipped at 23:59 and one
 * that found the break at the next midnight read the same day. Null with
 * no time.
 */
export function moveDay(at) {
  return at === null ? null : Math.round(at / DAY_MS);
}

// The move a run read: its number and the day it started, by the onset found
// or the end of the days read. A run that does not say either is on its own.
function moveOf(explanation) {
  const at =
    timeOf(explanation.result?.change?.onset?.t) ??
    timeOf(explanation.request?.window?.end);
  return {
    number: explanation.request?.metric ? numberOf(null, explanation) : null,
    day: moveDay(at),
  };
}

const sameMove = (a, b) =>
  a.number !== null &&
  a.number === b.number &&
  a.day !== null &&
  b.day !== null &&
  Math.abs(a.day - b.day) <= SAME_MOVE;

// The waterfall's measured parts: one change, or changes that landed
// together.
const PART_KINDS = new Set(["step", "joint"]);

// A release saved beside the prompt version or model it names, by a
// snapshot from before the explainer folded releases: a release marker with
// the change's words for a name, landed at most a day from it. The
// explainer's page reads it as that change (ChangeMarkers), and so does
// this page.
const RELEASE_ORIGIN = "from release markers";
const NAMED_KINDS = new Set(["prompt", "model"]);
const wordsOf = (text) => text.trim().split(/\s+/).join(" ").toLowerCase();

function savedBeside(result, change) {
  const at = timeOf(change?.at);
  if (!NAMED_KINDS.has(change?.kind) || !isText(change.label) || at === null) {
    return [];
  }
  const label = wordsOf(change.label);
  return listOf(result?.events).filter((event) => {
    const when = timeOf(event?.at);
    return (
      event?.kind === "agent" &&
      event.origin === RELEASE_ORIGIN &&
      isText(event.id) &&
      event.id !== change.id &&
      isText(event.label) &&
      wordsOf(event.label) === label &&
      when !== null &&
      Math.abs(when - at) <= DAY_MS
    );
  });
}

/**
 * Every change a snapshot names, `[{ id, state, lane }]`: its Checked strip,
 * which keeps one change a lane, its cause, and each measured part of its
 * waterfall, so a second change in one lane is named as well. A release the
 * explainer folded into a named prompt version or model (kept under that
 * change's `release`) is that change: the events read lists it on its own
 * when it finds no change to fold it into, so it is named with the change's
 * role, in the change's `lane`. So is a release an older snapshot saved
 * beside the change it names (savedBeside). `lane` is null for the rest.
 */
function namedChanges(result) {
  const named = [];
  stripSources(result).forEach((source) => {
    if (source.eventId && ROLE_STATES.has(source.state)) {
      named.push({ id: source.eventId, state: source.state, lane: null });
    }
  });
  if (isText(result?.cause_event_id)) {
    named.push({ id: result.cause_event_id, state: STATE.CAUSE, lane: null });
  }
  listOf(result?.waterfall).forEach((part) => {
    if (!PART_KINDS.has(part?.kind) || !isNumber(part.d)) return;
    const ids =
      part.kind === "joint" ? listOf(part.event_ids) : [part.event_id];
    ids.filter(isText).forEach((id) => {
      named.push({ id, state: STATE.PARTLY, lane: null });
    });
  });
  const folded = [];
  named.forEach(({ id, state }) => {
    const change = eventById(result, id);
    if (!change) return;
    const lane = isText(change.kind) ? change.kind : null;
    const release = change.release;
    if (isText(release?.id) && release.id !== id) {
      folded.push({ id: release.id, state, lane });
    }
    savedBeside(result, change).forEach((saved) => {
      folded.push({ id: saved.id, state, lane });
    });
  });
  return [...named, ...folded];
}

// What `roleOf` reads beside the roles by id: who named each change, and
// over which days, for the same change read over another window.
const MATCHES = new WeakMap();

const stronger = (a, b) =>
  rankOf(a.role.state) - rankOf(b.role.state) || a.order - b.order;

/**
 * The role of a change several runs name (`[{ role, order, shown, number,
 * day }]`), or null when what they said of it stands no longer. A run that
 * names it as a cause or a part stands when its card shows ("Moved your
 * numbers" keeps the run that named a cause), and never when the page shows
 * another run for the same move. Otherwise the newest run of each move says
 * what was found of it, so a number asked about again takes back what an
 * earlier run said of the same move. Of what is left, the strongest, then
 * the newest: ruled out only when nothing else is left.
 */
function decided(named) {
  const isLead = ({ role }) => LEAD_STATES.has(role.state);
  const leads = named.filter((one) => one.shown && isLead(one));
  const said = leads.length
    ? leads
    : named.filter(
        (one) =>
          !isLead(one) &&
          !named.some(
            (newer) => newer.order < one.order && sameMove(newer, one),
          ),
      );
  return said.length ? [...said].sort(stronger)[0].role : null;
}

/**
 * The role each named change plays, from every snapshot given, newest
 * first. Keyed by the change's id: `{ state, word, explanationId }`, with
 * `lane` for a release named as the change it was folded into. Where
 * more than one explanation names a change, `decided` says which stands.
 * `hidden` holds the ids of the runs whose move the page shows by another
 * run's card (hiddenRuns).
 */
export function eventRoles(snapshots, hidden = null) {
  const ids = new Map();
  const occurrences = new Map();
  const refs = new Map();
  const add = (index, key, entry) => {
    if (key) index.set(key, [...(index.get(key) ?? []), entry]);
  };
  listOf(snapshots).forEach((explanation, position) => {
    if (!hasId(explanation)) return;
    const result = explanation.result;
    const said = {
      order: position,
      shown: !hidden?.has(String(explanation.id)),
      ...moveOf(explanation),
    };
    const from = timeOf(explanation.request?.window?.start);
    const to = timeOf(explanation.request?.window?.end);
    namedChanges(result).forEach(({ id, state, lane }) => {
      const role = {
        state,
        word: stateWord(state, true, result?.verdict?.kind === "noise"),
        explanationId: String(explanation.id),
        // A folded release shows in the lane of the change it is.
        ...(lane ? { lane } : {}),
      };
      add(ids, id, { role, ...said });
      // Matched by what it names only over the days the explanation read.
      if (from === null || to === null) return;
      const occurrence = occurrenceOf(id);
      add(occurrences, occurrence, { role, from, to, ...said });
      add(refs, refKey(eventById(result, id)), { occurrence, from, to });
    });
  });
  const roles = new Map(
    [...ids]
      .map(([id, named]) => [id, decided(named)])
      .filter(([, role]) => role !== null),
  );
  MATCHES.set(roles, { ids, occurrences, refs });
  return roles;
}

/**
 * The role a saved explanation gave this change, or null when none named
 * it. The same change read over another window has another id: it is found
 * by the change its id names, from the first instant of a window it falls
 * in up to, not at, that window's end. The runs that named its own id and
 * these are read together (`decided`). A change an explanation may have
 * named, its lane and ref seen over that window, but whose ids cannot tell,
 * gets UNKNOWN_ROLE.
 */
export function roleOf(roles, event) {
  if (!roles || !hasId(event)) return null;
  const id = String(event.id);
  const own = roles.get(id) ?? null;
  const matches = MATCHES.get(roles);
  const at = timeOf(event.at);
  if (!matches || at === null) return own;
  const inside = ({ from, to }) => at >= from && at < to;
  const occurrence = occurrenceOf(id);
  const named = [
    ...listOf(matches.ids.get(id)),
    ...listOf(matches.occurrences.get(occurrence)).filter(inside),
  ];
  if (named.length) return decided(named);
  const unsure = listOf(matches.refs.get(refKey(event))).some(
    (named) => inside(named) && (!named.occurrence || !occurrence),
  );
  return unsure ? UNKNOWN_ROLE : null;
}

/**
 * The changes from `since` on ruled out ("Not it") by the newest explanation
 * of every move that names them: checked against a number that moved, and
 * found to have no effect on it. A change one of those names as a cause, a
 * part, or anything else keeps that role instead, an open lead among them.
 */
export function noEffectChanges(events, roles, since) {
  const from = timeOf(since);
  return listOf(events).filter((event) => {
    if (!hasId(event) || roleOf(roles, event)?.state !== STATE.NOT_IT) {
      return false;
    }
    const at = timeOf(event.at);
    return at !== null && (from === null || at >= from);
  });
}

/**
 * How many of the changes a saved explanation names as a cause or a part
 * of one, or null until every snapshot was read (one not read could name
 * any of them). Of several runs of one move only the one its card shows
 * counts (eventRoles). The server's changes summary counts the same ones
 * for the Reports badge and the Topics pill (`_changes_that_moved`).
 */
export function movedCount(events, roles, settled) {
  if (!settled) return null;
  return listOf(events).filter((event) => {
    const state = roleOf(roles, event)?.state;
    return state === STATE.CAUSE || state === STATE.PARTLY;
  }).length;
}

/**
 * The count line's parts: `{ count, tail }`, "11 changes" (the button that
 * opens every change) and " · Nov 18 – Dec 1 · 3 moved a number", the
 * same fourteen days All changes lists. `tail` says how many of them moved a
 * number (movedCount), as the Reports badge does, only once that is known.
 */
export function changesLine(events, range, moved) {
  const n = listOf(events).length;
  const parts = [
    windowText(range),
    Number.isFinite(moved) ? `${moved} moved a number` : "",
  ].filter(Boolean);
  return {
    count: `${n} change${n === 1 ? "" : "s"}`,
    tail: parts.length ? ` · ${parts.join(" · ")}` : "",
  };
}

/**
 * What a change is, for a list row with nothing on the page to open: its
 * name, when it landed, its lane and where it was read, as the design's
 * toast says it ("Shipping FAQ · Dec 3, 09:00 UTC · Knowledge base · from
 * marked changes"). Takes a row (`{ label, when, laneLabel, origin }`).
 */
export function changeDetails(change) {
  return [change?.label, change?.when, change?.laneLabel, change?.origin]
    .filter(isText)
    .join(" · ");
}

// What a saved explanation finds of a change that its own card, or the No
// effect found group, then shows.
const SHOWN_STATES = new Set([STATE.CAUSE, STATE.PARTLY, STATE.NOT_IT]);

/**
 * The changes from `since` on that no saved explanation ties to a number:
 * none names it, or those that do found that it came after the number moved,
 * or did not check it. With the changes the cards name and the ones ruled
 * out, they are every change the page counts, but for one that may be a
 * card's own under another id (UNKNOWN_ROLE).
 */
export function looseChanges(events, roles, since) {
  const from = timeOf(since);
  return listOf(events).filter((event) => {
    if (!hasId(event)) return false;
    const role = roleOf(roles, event);
    if (role === UNKNOWN_ROLE || SHOWN_STATES.has(role?.state)) return false;
    const at = timeOf(event.at);
    return at !== null && (from === null || at >= from);
  });
}

const dayOf = (value) => formatWhen(value).split(",")[0];

// The word a change's row takes. A change the explanations ruled out reads
// as its group on this page does ("No effect found"), and only while it is
// in that group, from `since` on: an earlier one names its lane alone, as
// the design's All changes does. Any other keeps its explanation's word.
function roleWord(event, role, settled, since) {
  if (role === null) return settled ? NOT_EXPLAINED : "";
  if (role.state !== STATE.NOT_IT) return role.word;
  const from = timeOf(since);
  const at = timeOf(event?.at);
  return from === null || (at !== null && at >= from) ? NO_EFFECT_FOUND : "";
}

/**
 * One change as the page shows it: `{ id, lane, label, laneLabel, day,
 * origin, role, lead, explanationId }`. `role` is the word the explanation
 * that names it gave it, "Not explained" once every snapshot was read and
 * none names it, else "". A ruled-out change from before `since` (where the
 * No effect found group starts) has no word. A release the explanation
 * folded into a prompt version or model takes that change's lane, as the
 * explanation shows it.
 */
export function changeRow(event, roles, settled, since = null) {
  const id = String(event?.id ?? "");
  const role = roleOf(roles, event);
  const lane = isText(role?.lane)
    ? role.lane
    : isText(event?.kind)
      ? event.kind
      : "";
  const laneLabel = LANE_LABEL[lane] ?? "";
  return {
    id,
    lane,
    label: isText(event?.label) ? event.label : laneLabel || "Change",
    laneLabel,
    day: dayOf(event?.at),
    when: formatWhen(event?.at),
    origin: originText(event),
    role: roleWord(event, role, settled, since),
    lead: role ? [STATE.CAUSE, STATE.PARTLY].includes(role.state) : false,
    explanationId: role ? role.explanationId : null,
  };
}

// ---------------------------------------------------------------- cards

/**
 * A card's title: the number it explains, by the name its page asks about,
 * starting with a capital ("Refund status", "Error rate"); the change
 * itself sits beside it (cardDelta). "This number" with no name.
 */
export function cardTitle(explanation) {
  const label = metricLabel(explanation).trim();
  if (!label) return "This number";
  return `${label.charAt(0).toUpperCase()}${label.slice(1)}`;
}

/**
 * A card's change, once, as numbers: `{ value, change, worse }`, e.g.
 * "61%" and "↓31", from the snapshot; null when nothing moved.
 */
export function cardDelta(explanation) {
  const result = explanation?.result;
  const change = changeOf(result);
  if (!change) return null;
  const unit = unitOf(result);
  // A rate's points as its levels write them, as the explainer's title.
  const points = wholePoints(change.before, change.after, unit);
  const size =
    unit === "%"
      ? formatValue(Math.abs(points ?? change.delta), "")
      : formatAmount(change.delta, unit);
  const request = explanation?.request?.metric
    ? explanation.request
    : { metric: explanation?.metric };
  return {
    value: formatPair(change.before, change.after, unit)[1],
    change: `${change.delta < 0 ? "↓" : "↑"}${size}`,
    worse: untestedChange(result) ? null : changeIsWorse(request, change.delta),
  };
}

// A day bucket starts at UTC midnight.
const startsDay = (t) => t % DAY_MS === 0;

// The closest two points' distance: the series' own step (an hour, a day).
function stepOf(points) {
  let step = Infinity;
  for (let i = 1; i < points.length; i += 1) {
    const gap = points[i].t - points[i - 1].t;
    if (gap > 0 && gap < step) step = gap;
  }
  return step;
}

/**
 * The card's sparkline from the snapshot's series: `{ points, from,
 * onsetX }`, each point `{ x, y }` as a share of the box (y down), in the
 * order the line is drawn. Daily points each hold their whole UTC day: the
 * box runs from the first day's start to the last day's end, and each day
 * is drawn flat from its start to its end, two points a day, so the line
 * steps at the midnight between two days; a whole day with no point between
 * two that have one is two points with a null `y`, a gap, so the line does
 * not slope across it. The onset is drawn on the midnight its after days
 * start at (dailyOnset: where the run's after side starts, the day Compare
 * names), so the step and its mark meet, as on the explainer's chart.
 * Points are daily when each starts a UTC day, as a day bucket's does, and
 * none is less than a day after the one before; an hourly series with a
 * point a day, as a quiet topic's can be, keeps its hours. Other points
 * span the box from the first to the last, one point each. `from` is the
 * index the changed stretch starts at: where the last bucket before the
 * onset ends (the first point when none is, and the first bucket after it
 * when a gap comes between), so the stretch holds the move. `onsetX` is
 * where the onset sits. Both are null when nothing moved, or when no bucket
 * starts at or after the onset (late on the last day): there is no stretch
 * to draw. `onsetX` is also null for an onset before the box. Null with
 * fewer than two points.
 */
export function sparkModel(result) {
  const raw = Array.isArray(result?.series?.points) ? result.series.points : [];
  const unit = unitOf(result);
  const all = raw
    .map((p) => ({ t: timeOf(p?.t), v: p?.value, thin: isThinDay(p, unit) }))
    .filter((p) => p.t !== null && isNumber(p.v))
    .sort((a, b) => a.t - b.t);
  const daily = all.every(
    (p, i) => startsDay(p.t) && (i === 0 || p.t - all[i - 1].t >= DAY_MS),
  );
  // A rate's day of a few sessions is a gap, not a swing to 0% or 100%,
  // unless hardly any other day is left to draw.
  const settled = daily ? all.filter((p) => !p.thin) : all;
  const points = settled.length < 2 ? all : settled;
  if (points.length < 2) return null;
  let lo = points[0].v;
  let hi = lo;
  for (const point of points) {
    lo = Math.min(lo, point.v);
    hi = Math.max(hi, point.v);
  }
  if (hi - lo < 1e-9) {
    lo -= 1;
    hi += 1;
  }
  const first = points[0].t;
  const last = points[points.length - 1].t;
  const width = daily ? last - first + DAY_MS : last - first || 1;
  const xOf = (t) => (t - first) / width;
  const yOf = (p) => 1 - (p.v - lo) / (hi - lo);
  // Where each point's own vertices start in the line as drawn.
  const starts = [];
  const scaled = [];
  // Points that are not days are missing between two more than two of the
  // series' own steps apart: the line breaks there, as a missing day does,
  // rather than drawing a slope across the gap.
  const step = daily ? DAY_MS : stepOf(points);
  points.forEach((p, index) => {
    if (!daily && index > 0 && p.t - points[index - 1].t > 2 * step) {
      scaled.push({ x: xOf((points[index - 1].t + p.t) / 2), y: null });
    }
    if (daily && index > 0) {
      // Each whole day with no point since the last one's end: a gap.
      const previousEnd = points[index - 1].t + DAY_MS;
      for (let day = previousEnd; day + DAY_MS <= p.t; day += DAY_MS) {
        scaled.push(
          { x: xOf(day), y: null },
          { x: xOf(day + DAY_MS), y: null },
        );
      }
    }
    starts.push(scaled.length);
    // A day flat from its start to its end; any other point where it is.
    scaled.push({ x: xOf(p.t), y: yOf(p) });
    if (daily) scaled.push({ x: xOf(p.t + DAY_MS), y: yOf(p) });
  });
  const found = changeOf(result) ? timeOf(result.change.onset.t) : null;
  const onset = daily && found !== null ? dailyOnset(result) : found;
  // The first bucket at or after the onset; a change found at a bucket's
  // own time starts the stretch where the bucket before it ends, unless a
  // gap comes between them.
  const next = onset === null ? -1 : points.findIndex((p) => p.t >= onset);
  const before = next > 0 ? scaled[starts[next] - 1] : null;
  // Points that are not days: when the last one before the onset is more
  // than two of the series' own steps before it, data is missing between,
  // and the stretch starts at the first point after the onset, not back
  // across the gap.
  const gapBefore =
    !daily && next > 0 && onset - points[next - 1].t > 2 * stepOf(points);
  const from =
    next === -1
      ? null
      : next === 0
        ? 0
        : before.y === null || gapBefore
          ? starts[next]
          : starts[next] - 1;
  // A bucket at or after the onset keeps it inside the box's end.
  const onsetX = from !== null && found >= first ? xOf(onset) : null;
  return { points: scaled, from, onsetX };
}
