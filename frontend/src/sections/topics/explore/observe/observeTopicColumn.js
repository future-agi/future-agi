import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { create } from "src/utils/zustand";
import { errorStatus } from "../api/configApi";

// The Topic column of Observe's Sessions and Trace lists: each row's topic
// from Insights › Topics, read with one lookup (POST
// /tracer/topics/assignments/lookup/) for the rows a page holds, never one
// per cell. Cells read the answer from this store; a cell whose row the
// page's lookup missed (the column turned on after the page loaded) asks
// for it, and every such ask in one render goes out as one lookup.

export const TOPIC_COLUMN_ID = "insights_topic";
export const TOPIC_COLUMN_NAME = "Topic";
export const TOPIC_COLUMN_TIP = "New column from Insights › Topics";
// The lookup's own cap on ids per request.
export const LOOKUP_BATCH = 500;
// The lens a row's topic is shown from when no topic filter names one.
export const DEFAULT_LENS = "want";
// Statuses that mean Topics can't answer for this project at all (off,
// not live, no licence): the column then shows nothing rather than errors.
const UNAVAILABLE = new Set([402, 403, 404, 409]);

const keyOf = (projectId, unitId) => `${projectId}:${unitId}`;

export const useTopicLookupStore = create(() => ({
  // `${projectId}:${unitId}` → the unit's entries, [] for none, null when
  // its lookup failed (asked again with the list's next page).
  entries: {},
  // `${projectId}:${unitId}` → true while asked.
  pending: {},
  // projectId → true once Topics refused to answer for it.
  unavailable: {},
  // projectId → how many times somebody moved units between topics, or undid
  // it, here: a list narrowed to a topic holds others then.
  moves: {},
}));

/** Whether a list knows by now that Topics read this unit. */
export const useIsKnownRead = (projectId, unitId) =>
  useTopicLookupStore(
    ({ entries }) => entries[keyOf(projectId, unitId)]?.length > 0,
  );

let queued = new Map();
let flushScheduled = false;

/** The ids of `unitIds` not yet answered or asked for. */
function missing(projectId, unitIds) {
  const { entries, pending, unavailable } = useTopicLookupStore.getState();
  if (unavailable[projectId]) return [];
  const seen = new Set();
  return (unitIds || [])
    .map((id) => (id == null ? "" : String(id).trim()))
    .filter((id) => {
      if (!id || seen.has(id)) return false;
      seen.add(id);
      const key = keyOf(projectId, id);
      // A failed lookup (null) is asked again.
      return entries[key] == null && !pending[key];
    });
}

function markPending(projectId, ids, value) {
  useTopicLookupStore.setState((state) => {
    const pending = { ...state.pending };
    ids.forEach((id) => {
      if (value) pending[keyOf(projectId, id)] = true;
      else delete pending[keyOf(projectId, id)];
    });
    return { pending };
  });
}

async function lookupBatch(projectId, ids) {
  markPending(projectId, ids, true);
  try {
    const response = await axios.post(
      apiPath("/tracer/topics/assignments/lookup/"),
      { project_id: projectId, unit_ids: ids },
    );
    const topics = response?.data?.result?.topics || {};
    useTopicLookupStore.setState((state) => {
      const entries = { ...state.entries };
      ids.forEach((id) => {
        const found = topics[id];
        entries[keyOf(projectId, id)] = Array.isArray(found) ? found : [];
      });
      return { entries };
    });
  } catch (error) {
    if (UNAVAILABLE.has(errorStatus(error))) {
      useTopicLookupStore.setState((state) => ({
        unavailable: { ...state.unavailable, [projectId]: true },
      }));
    } else {
      // Any other failure marks the rows unread (their cells stop waiting);
      // the list's next page asks for them again.
      useTopicLookupStore.setState((state) => {
        const entries = { ...state.entries };
        ids.forEach((id) => {
          entries[keyOf(projectId, id)] = null;
        });
        return { entries };
      });
    }
  } finally {
    markPending(projectId, ids, false);
  }
}

/**
 * Reads the topics of a page's rows: one lookup per 500 ids not yet read.
 * Returns once every lookup it sent has settled.
 */
export function loadTopicsForUnits(projectId, unitIds) {
  if (!projectId) return Promise.resolve();
  const ids = missing(projectId, unitIds);
  const sent = [];
  for (let i = 0; i < ids.length; i += LOOKUP_BATCH) {
    sent.push(lookupBatch(projectId, ids.slice(i, i + LOOKUP_BATCH)));
  }
  return Promise.all(sent).then(() => undefined);
}

/**
 * Reads the topics of these units again, as after a move or its Undo, where
 * somebody asked for them before. What was known stays until the answer is
 * here.
 */
export function rereadTopics(projectId, unitIds) {
  const { entries, unavailable } = useTopicLookupStore.getState();
  if (projectId && unitIds?.length) {
    useTopicLookupStore.setState(({ moves }) => ({
      moves: { ...moves, [projectId]: (moves[projectId] ?? 0) + 1 },
    }));
  }
  if (!projectId || unavailable[projectId]) return Promise.resolve();
  const known = [...new Set((unitIds || []).map(String))].filter(
    (id) => entries[keyOf(projectId, id)] !== undefined,
  );
  const sent = [];
  for (let i = 0; i < known.length; i += LOOKUP_BATCH) {
    sent.push(lookupBatch(projectId, known.slice(i, i + LOOKUP_BATCH)));
  }
  return Promise.all(sent).then(() => undefined);
}

function flush() {
  flushScheduled = false;
  const asked = queued;
  queued = new Map();
  asked.forEach((ids, projectId) => {
    loadTopicsForUnits(projectId, [...ids]);
  });
}

/**
 * A cell's ask for its row's topic. Asks from one render are sent together
 * as one lookup (a page of rows mounts its cells at once).
 */
export function requestTopic(projectId, unitId) {
  if (!projectId || !unitId) return;
  if (!missing(projectId, [unitId]).length) return;
  if (!queued.has(projectId)) queued.set(projectId, new Set());
  queued.get(projectId).add(String(unitId));
  if (!flushScheduled) {
    flushScheduled = true;
    setTimeout(flush, 0);
  }
}

/** Forgets every answer: for tests, and after a sign-out. */
export function resetTopicLookups() {
  queued = new Map();
  flushScheduled = false;
  useTopicLookupStore.setState({
    entries: {},
    pending: {},
    unavailable: {},
    moves: {},
  });
}

/**
 * The entry a row's cell shows: the topic in the filter's lens when a
 * topic filter is on (what the row matched), else in "What users want",
 * else the first lens with a topic, else the first entry (Other). Null
 * for a row Topics has not read.
 */
export function pickTopicEntry(entries, lens) {
  const list = Array.isArray(entries) ? entries.filter(Boolean) : [];
  if (!list.length) return null;
  const inLens = (id) => list.find((entry) => entry.lens === id);
  return (
    (lens && inLens(lens)) ||
    inLens(DEFAULT_LENS) ||
    list.find((entry) => entry.topic_id) ||
    list[0]
  );
}

/** The unit id a list's row is looked up by, as Topics counts units. */
export function topicUnitIdOf(row, { list, unit }) {
  if (!row) return null;
  if (list === "sessions") return row.session_id || null;
  // A Trace row on a project whose Topics counts sessions shows its
  // session's topic. Topics knows the session by its id; the row's
  // `session.id` (and any `session_id`) is an attribute with the customer's
  // own name for it.
  if (unit === "sessions") return row.trace_session_id || null;
  return row.trace_id || null;
}

const visibilityKey = (list) => `observe-topic-column:${list}`;

/** Whether the viewer keeps the Topic column on (on unless turned off). */
export function readTopicColumnVisible(list) {
  try {
    return globalThis.localStorage?.getItem(visibilityKey(list)) !== "off";
  } catch {
    return true;
  }
}

/** Remembers the viewer's Topic column choice for the list. */
export function writeTopicColumnVisible(list, visible) {
  try {
    if (visible) globalThis.localStorage?.removeItem(visibilityKey(list));
    else globalThis.localStorage?.setItem(visibilityKey(list), "off");
  } catch {
    /* storage unavailable: the choice lasts for this page only */
  }
}

/**
 * The View columns row for the Topic column, as the column dropdown lists
 * its columns.
 */
export const topicColumnEntry = (visible) => ({
  id: TOPIC_COLUMN_ID,
  name: TOPIC_COLUMN_NAME,
  isVisible: Boolean(visible),
  tip: TOPIC_COLUMN_TIP,
});

/**
 * Splits a View columns change into the Topic column's visibility (or
 * undefined when the change leaves it out) and the rest.
 */
export function splitTopicVisibility(data) {
  if (!data || !Object.hasOwn(data, TOPIC_COLUMN_ID)) {
    return { topic: undefined, rest: data };
  }
  const { [TOPIC_COLUMN_ID]: topic, ...rest } = data;
  return { topic: topic !== false, rest };
}

/** The columns a View columns reorder hands back, without the Topic row. */
export const withoutTopicColumn = (columns) =>
  (columns || []).filter((column) => column?.id !== TOPIC_COLUMN_ID);

/**
 * A hand-off from a list narrowed to a topic carries the topic too
 * (`{lens, topicId, name}`), so Ask reads the topic's rows that the list's
 * filters keep, as the list shows them. `topicFilter` is the list's
 * readTopicFilter answer; `name` the name the list's server gave back.
 */
export function withTopicOfList(seed, topicFilter, name) {
  if (!seed || !topicFilter?.topicId || !topicFilter?.lens) return seed;
  return {
    ...seed,
    topic: {
      lens: topicFilter.lens,
      topicId: topicFilter.topicId,
      name: name || topicFilter.name || "",
    },
  };
}
