import { useState } from "react";
import { boundedReader } from "../boundedReader";
import { useQueries, useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { CHANGE_COUNT_STALE_MS } from "./useChangeCount";
import {
  LANE_LABEL,
  STATE,
  STATE_ORDER,
  STATE_WORD,
  changeIsWorse,
  changeOf,
  eventById,
  fetchExplanation,
  formatAmount,
  formatPair,
  formatValue,
  formatWhen,
  shouldRetry,
  stripSources,
  timeOf,
  unitOf,
  whyKeys,
  windowText,
} from "./whyApi";

// What "What changed this week" adds to the saved explanations: every change
// event of the last two weeks, the role a saved explanation gave each one,
// and the numbers a card draws from its explanation's snapshot. The list
// row is a summary with no snapshot, so the snapshot of each completed
// explanation is read on its own.
//
// The events path is written out at its apiPath() call: the contract check
// reads only a literal there.

export const ALL_CHANGES_DAYS = 14;
export const NOT_EXPLAINED = "Not explained";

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

const WEEK_WORD = "This week";

/**
 * The page's count line, "This week · 9 changes · Nov 30 – Dec 6", without
 * the count when there is none to show.
 */
export function countLine(count, range) {
  const changes = Number.isFinite(count)
    ? `${count} change${count === 1 ? "" : "s"}`
    : "";
  return [WEEK_WORD, changes, windowText(range)].filter(Boolean).join(" · ");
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
  const response = await axios.get(apiPath("/tracer/why/events/"), {
    params: { project_id: projectId, start: range.start, end: range.end },
    signal,
  });
  const sources = response?.data?.result?.sources;
  if (
    Array.isArray(sources) &&
    sources.some((source) => source?.state === "unavailable")
  ) {
    return null;
  }
  const events = response?.data?.result?.events;
  // An answer with no list says nothing about the week: not known, not none.
  if (!Array.isArray(events)) return null;
  return events
    .filter(hasId)
    .sort((a, b) => (timeOf(a.at) ?? LAST) - (timeOf(b.at) ?? LAST));
}

/**
 * `{ events, range }`: the last two weeks' changes, or null
 * events when they are not to be shown (not read, still reading, the read
 * failed, or a source could not be read). Null events once the read is done
 * mean whether there were changes is not known.
 */
export function useRecentChanges(projectId, { enabled = true } = {}) {
  const on = enabled && Boolean(projectId);
  const range = allChangesWindow();
  const query = useQuery({
    queryKey: recentChangeKeys.list(projectId, range.end),
    queryFn: ({ signal }) =>
      fetchRecentChanges(projectId, readRange(range), signal),
    enabled: on,
    staleTime: CHANGE_COUNT_STALE_MS,
    refetchOnWindowFocus: false,
    // The changes add to the page: a failed read leaves them out rather
    // than trying again.
    retry: false,
    // The page leaves the changes out itself: no toast.
    meta: { errorHandled: true },
  });
  const read = on && query.status === "success" && Array.isArray(query.data);
  return {
    events: read ? query.data : null,
    range,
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

const rankOf = (state) => STATE_ORDER.indexOf(state);

// The waterfall's measured parts: one change, or changes that landed
// together.
const PART_KINDS = new Set(["step", "joint"]);

/**
 * Every change a snapshot names, `[{ id, state }]`: its Checked strip, which
 * keeps one change a lane, its cause, and each measured part of its
 * waterfall, so a second change in one lane is named as well.
 */
function namedChanges(result) {
  const named = [];
  stripSources(result).forEach((source) => {
    if (source.eventId && ROLE_STATES.has(source.state)) {
      named.push({ id: source.eventId, state: source.state });
    }
  });
  if (isText(result?.cause_event_id)) {
    named.push({ id: result.cause_event_id, state: STATE.CAUSE });
  }
  listOf(result?.waterfall).forEach((part) => {
    if (!PART_KINDS.has(part?.kind) || !isNumber(part.d)) return;
    const ids =
      part.kind === "joint" ? listOf(part.event_ids) : [part.event_id];
    ids.filter(isText).forEach((id) => {
      named.push({ id, state: STATE.PARTLY });
    });
  });
  return named;
}

// What `roleOf` reads beside the roles by id: who named each change, and
// over which days, for the same change read over another window.
const MATCHES = new WeakMap();

const stronger = (a, b) =>
  rankOf(a.role.state) - rankOf(b.role.state) || a.order - b.order;

/**
 * The role each named change plays, from every snapshot given, newest
 * first. Keyed by the change's id: `{ state, word, explanationId }`. Where
 * more than one explanation names a change, the strongest role wins (Cause
 * before Part cause before Not it…), then the newest explanation.
 */
export function eventRoles(snapshots) {
  const roles = new Map();
  const occurrences = new Map();
  const refs = new Map();
  const order = new Map();
  const keep = (key, role) => {
    const held = roles.get(key);
    if (held && rankOf(held.state) <= rankOf(role.state)) return;
    roles.set(key, role);
  };
  const add = (index, key, entry) => {
    if (key) index.set(key, [...(index.get(key) ?? []), entry]);
  };
  listOf(snapshots).forEach((explanation, position) => {
    if (!hasId(explanation)) return;
    const result = explanation.result;
    const explanationId = String(explanation.id);
    if (!order.has(explanationId)) order.set(explanationId, position);
    const from = timeOf(explanation.request?.window?.start);
    const to = timeOf(explanation.request?.window?.end);
    namedChanges(result).forEach(({ id, state }) => {
      const role = {
        state,
        word: STATE_WORD[state],
        explanationId: String(explanation.id),
      };
      keep(id, role);
      // Matched by what it names only over the days the explanation read.
      if (from === null || to === null) return;
      const occurrence = occurrenceOf(id);
      add(occurrences, occurrence, { role, from, to, order: position });
      add(refs, refKey(eventById(result, id)), { occurrence, from, to });
    });
  });
  MATCHES.set(roles, { occurrences, refs, order });
  return roles;
}

/**
 * The role a saved explanation gave this change, or null when none named
 * it. The same change read over another window has another id: it is found
 * by the change its id names, from the first instant of a window it falls
 * in up to, not at, that window's end. Its own id's role and these are
 * ranked together: the strongest, then the newest explanation. A change an
 * explanation may have named, its lane and ref seen over that window, but
 * whose ids cannot tell, gets UNKNOWN_ROLE.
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
  const candidates = listOf(matches.occurrences.get(occurrence)).filter(inside);
  if (own) {
    candidates.push({
      role: own,
      order: matches.order.get(own.explanationId) ?? LAST,
    });
  }
  if (candidates.length) return candidates.sort(stronger)[0].role;
  const unsure = listOf(matches.refs.get(refKey(event))).some(
    (named) => inside(named) && (!named.occurrence || !occurrence),
  );
  return unsure ? UNKNOWN_ROLE : null;
}

/** The changes from `since` on that no saved explanation names. */
export function unnamedChanges(events, roles, since) {
  const from = timeOf(since);
  return (Array.isArray(events) ? events : []).filter((event) => {
    if (!hasId(event) || roleOf(roles, event) !== null) return false;
    const at = timeOf(event.at);
    return at !== null && (from === null || at >= from);
  });
}

const dayOf = (value) => formatWhen(value).split(",")[0];

/**
 * One change as the page shows it: `{ id, lane, label, laneLabel, day,
 * origin, role, lead, explanationId }`. `role` is the word the explanation
 * that names it gave it, "Not explained" once every snapshot was read and
 * none names it, else "".
 */
export function changeRow(event, roles, settled) {
  const id = String(event?.id ?? "");
  const lane = isText(event?.kind) ? event.kind : "";
  const role = roleOf(roles, event);
  const laneLabel = LANE_LABEL[lane] ?? "";
  return {
    id,
    lane,
    label: isText(event?.label) ? event.label : laneLabel || "Change",
    laneLabel,
    day: dayOf(event?.at),
    origin: isText(event?.origin) ? event.origin : "",
    role: role !== null ? role.word : settled ? NOT_EXPLAINED : "",
    lead: role ? [STATE.CAUSE, STATE.PARTLY].includes(role.state) : false,
    explanationId: role ? role.explanationId : null,
  };
}

// ---------------------------------------------------------------- cards

/**
 * A card's change, once, as numbers: `{ value, change, worse }`, e.g.
 * "61%" and "↓31", from the snapshot; null when nothing moved.
 */
export function cardDelta(explanation) {
  const result = explanation?.result;
  const change = changeOf(result);
  if (!change) return null;
  const unit = unitOf(result);
  const size =
    unit === "%"
      ? formatValue(Math.abs(change.delta), "")
      : formatAmount(change.delta, unit);
  const request = explanation?.request?.metric
    ? explanation.request
    : { metric: explanation?.metric };
  return {
    value: formatPair(change.before, change.after, unit)[1],
    change: `${change.delta < 0 ? "↓" : "↑"}${size}`,
    worse: changeIsWorse(request, change.delta),
  };
}

// A day bucket starts at UTC midnight.
const startsDay = (t) => t % DAY_MS === 0;

/**
 * The card's sparkline from the snapshot's series: `{ points, from,
 * onsetX }`, each point `{ x, y }` as a share of the box (y down). Daily
 * points each hold their whole UTC day: the box runs from the first day's
 * start to the last day's end and each point sits at its day's middle, so
 * the onset falls inside its own day. Points are daily when each starts a
 * UTC day, as a day bucket's does, and none is less than a day after the
 * one before; an hourly series with a point a day, as a quiet topic's can
 * be, keeps its hours. Other points span the box from the first to the
 * last. `from` is the index the changed stretch starts at: the last point
 * drawn before the onset, so the onset's mark falls inside the stretch (the
 * first point when none is). `onsetX` is where the onset sits. Both are
 * null when nothing moved, or when no point is drawn at or after the onset
 * (late on the last day): there is no stretch to draw. `onsetX` is also
 * null for an onset before the box. Null with fewer than two points.
 */
export function sparkModel(result) {
  const raw = Array.isArray(result?.series?.points) ? result.series.points : [];
  const points = raw
    .map((p) => ({ t: timeOf(p?.t), v: p?.value }))
    .filter((p) => p.t !== null && isNumber(p.v))
    .sort((a, b) => a.t - b.t);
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
  const daily = points.every(
    (p, i) => startsDay(p.t) && (i === 0 || p.t - points[i - 1].t >= DAY_MS),
  );
  // How far into its bucket a point is drawn: a day's at its middle.
  const lead = daily ? DAY_MS / 2 : 0;
  const width = daily ? last - first + DAY_MS : last - first || 1;
  const scaled = points.map((p) => ({
    x: (p.t + lead - first) / width,
    y: 1 - (p.v - lo) / (hi - lo),
  }));
  const onset = changeOf(result) ? timeOf(result.change.onset.t) : null;
  // The first point drawn at or after the onset, by where it is drawn; a
  // change found at a point's own time starts the stretch at the point
  // before it.
  const next =
    onset === null ? -1 : points.findIndex((p) => p.t + lead >= onset);
  const from = next === -1 ? null : Math.max(0, next - 1);
  // A point drawn at or after the onset keeps it inside the box's end.
  const onsetX =
    from !== null && onset >= first ? (onset - first) / width : null;
  return { points: scaled, from, onsetX };
}
