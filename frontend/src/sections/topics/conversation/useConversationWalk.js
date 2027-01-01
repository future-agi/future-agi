import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  grouped,
  plain,
  same,
} from "src/sections/projects/TracesDrawer/reader/readerText";
import {
  nameOf,
  outcomeWords,
} from "src/sections/projects/TracesDrawer/reading/readingWords";
import { topicSessionsQuery } from "../explore/api/topicSessionsApi";
import {
  dropAhead,
  readAhead,
  useAheadScope,
  useWordsThere,
} from "./readAhead";

// The list a conversation was opened from: every conversation of the topic
// in the page's time range and filters, newest first, or only those that
// ended one way. The ids say which is next, the rows what each is called. The
// one after the one that is open is read ahead, so that it is there when it is
// asked for; what is no longer wanted is cancelled.

export const WALK_PAGE = 20;
const MOST_IDS = 5000;
const pageOf = (index) => Math.floor(index / WALK_PAGE);

// Which conversations were opened, kept per topic in this browser. Storage
// can be missing or full: then only this visit is remembered.
const OPENED = "insights-opened";
const MOST_OPENED = 2000;
const readOpened = (key) => {
  try {
    const kept = JSON.parse(localStorage.getItem(key) || "[]");
    return new Set(Array.isArray(kept) ? kept : []);
  } catch {
    return new Set();
  }
};

// One for the screen and the list behind it: what is read in the one is opened
// in the other. Kept for as long as somebody shows it.
const shelves = new Map();
function shelfOf(key) {
  if (!shelves.has(key)) {
    shelves.set(key, { opened: readOpened(key), told: new Set() });
  }
  return shelves.get(key);
}

/** The conversations of a topic opened in this browser: `[Set, add]`. */
export function useOpened(topicId) {
  const key = `${OPENED}:${topicId}`;
  const subscribe = useCallback(
    (tell) => {
      shelfOf(key).told.add(tell);
      return () => {
        const { told } = shelfOf(key);
        told.delete(tell);
        if (!told.size) shelves.delete(key);
      };
    },
    [key],
  );
  const opened = useSyncExternalStore(subscribe, () => shelfOf(key).opened);
  const add = useCallback(
    (id) => {
      const shelf = shelfOf(key);
      if (!id || shelf.opened.has(id)) return;
      shelf.opened = new Set(shelf.opened).add(id);
      try {
        const kept = [...shelf.opened].slice(-MOST_OPENED);
        localStorage.setItem(key, JSON.stringify(kept));
      } catch {
        // No storage here.
      }
      shelf.told.forEach((tell) => tell());
    },
    [key],
  );
  return [opened, add];
}

// ---- Which part of the list ----

/** Every conversation, and those that ended badly: the two choices beside the
 * outcomes themselves. */
export const ALL = "";
export const BADLY = "badly";
/** The outcomes one can choose, the worst first. */
export const ENDS = [
  "unresolved",
  "partial",
  "unclear",
  "escalated",
  "resolved",
];

/** The part an address names; every conversation where it names none. */
export const partIn = (value) =>
  value === BADLY || ENDS.includes(value) ? value : ALL;

const partOf = (only) => {
  if (only === ALL) return {};
  return only === BADLY ? { ended_badly: true } : { outcome: only };
};

/** What the chosen part is called after "3 of 21". */
export const whichWords = (only, labels) => {
  if (only === ALL) return "";
  if (only === BADLY) return "that ended badly";
  return outcomeWords(only, labels).toLowerCase();
};

const AWAY = {
  left: "No longer in this topic",
  badly: "Not in the part you chose",
  past: `Not among the newest ${grouped(MOST_IDS)}`,
  range: "Not in this time range",
};
/** Why a conversation has no place in the list, in words (`walk.away`). */
export const awayWords = (away) => AWAY[away] ?? "";

/**
 * The walk through a topic's conversations from the one that is open.
 * `range` is the page's window and filters, `only` the part it goes through
 * (ALL, BADLY or an outcome). Returns the Walk of screenTypes without its
 * `onOpen` and `List`, and what the list itself needs: `ids`, `stand` (the
 * place of the open one, or of the next one where it is not in the list),
 * `checked`, how many of the whole list people checked and found right, and
 * `show(pages)`, which reads the rows of these pages with their words; then
 * `counts` says how many ended each way.
 */
export default function useConversationWalk({
  projectId,
  topicId,
  range,
  id,
  lens,
  only = ALL,
  one = "session",
  labels,
}) {
  const client = useQueryClient();
  const base = { ...range, ...partOf(only) };
  const [listed, show] = useState([]);
  const idsOf = (part, more) =>
    topicSessionsQuery(projectId, topicId, {
      ...range,
      ...partOf(part),
      kind: "ids",
      limit: MOST_IDS,
      ...more,
    });
  const every = useQuery(idsOf(ALL));
  const chosen = useQuery(idsOf(only, { enabled: only !== ALL }));
  const list = only === ALL ? every : chosen;
  // How many ended each way is counted once the list is open.
  const counting = useQuery(
    idsOf(ALL, { limit: 1, outcomes: true, enabled: listed.length > 0 }),
  );
  const ids = list.data?.ids;
  const everyId = every.data?.ids;
  const index = useMemo(() => (ids ? ids.indexOf(id) : null), [ids, id]);
  // The list each conversation was last seen in: one that was moved out of
  // the topic while it is open keeps its place there.
  const seenIn = useRef(new Map());
  const page1 = JSON.stringify([projectId, topicId, range]);
  useEffect(() => {
    if (ids && index >= 0) {
      seenIn.current.set(id, { ids, only, page: page1 });
    }
  }, [ids, index, id, only, page1]);
  // One that has no place in the list, for it did not end that way or is no
  // longer there: the walk goes on with the next one after it.
  const stand = useMemo(() => {
    if (!ids || index >= 0) return index ?? 0;
    const order = [everyId, seenIn.current.get(id)?.ids].find((all) =>
      all?.includes(id),
    );
    if (!order) return 0;
    const after = new Set(order.slice(order.indexOf(id)));
    const next = ids.findIndex((other) => after.has(other));
    return next < 0 ? ids.length : next;
  }, [ids, everyId, index, id]);
  const total = list.data?.total ?? 0;
  const away = useMemo(() => {
    if (!ids || index >= 0) return "";
    const was = seenIn.current.get(id);
    // It was in this very list, or it is no longer in that of all.
    const gone = was?.only === only || everyId?.includes(id) === false;
    if (was?.page === page1 && gone) return "left";
    if (only !== ALL) return "badly";
    return total > ids.length ? "past" : "range";
  }, [ids, everyId, index, id, only, page1, total]);
  const nextAt = index < 0 ? stand : index + 1;
  const prevAt = index < 0 ? stand - 1 : index - 1;

  // The rows around the one that is open: their names stand on Prev, Next.
  const near = useMemo(() => {
    if (!ids?.length || index === null) return [];
    const around = [prevAt, index, nextAt];
    const inside = around.filter((k) => k >= 0 && k < ids.length);
    return [...new Set(inside.map(pageOf))];
  }, [ids, index, prevAt, nextAt]);
  const page = (number, words) =>
    topicSessionsQuery(projectId, topicId, {
      ...base,
      kind: "all",
      page_size: WALK_PAGE,
      offset: number * WALK_PAGE,
      words,
    });
  const read = useQueries({
    queries: [
      ...near.map((number) => page(number, false)),
      ...listed.map((number) => page(number, true)),
    ],
  });
  // A row with its words goes before the same one without.
  const rows = new Map();
  read.forEach((part) =>
    part.data?.rows?.forEach((row) => rows.set(row.unit_id, row)),
  );
  const rowAt = (k) => rows.get(ids?.[k]) ?? null;

  const prevId = ids?.[prevAt] ?? null;
  const nextId = ids?.[nextAt] ?? null;
  // Read ahead only once the words of the open one are there, and drop what was
  // read ahead for a place the reader has left.
  const scope = useAheadScope({ projectId, lens, one });
  const loaded = useWordsThere(scope, id);
  const ahead = useRef(null);
  useEffect(() => {
    if (!loaded) return;
    const other = ahead.current;
    if (other && other !== nextId && other !== id) {
      dropAhead(client, scope, other);
    }
    if (nextId) readAhead(client, scope, nextId);
    ahead.current = nextId;
  }, [client, scope, loaded, id, nextId]);

  // What waits there; where that has the name of this one, what its user asked
  // tells the two apart.
  const title =
    index >= 0 && rowAt(index) ? nameOf(rowAt(index).diagnosis) : "";
  const nameAt = (step) => {
    const row = index === null ? null : rowAt(step < 0 ? prevAt : nextAt);
    if (!row) return "";
    const name = nameOf(row.diagnosis, { ask: row.ask, id: row.unit_id, one });
    return (same(name, title) && plain(row.ask).slice(0, 80)) || name;
  };

  const { outcomes } = counting.data ?? {};
  return {
    ids: ids ?? [],
    total,
    checked: every.data?.checked ?? null,
    index,
    stand,
    away,
    which: whichWords(only, labels),
    rowAt,
    nameAt,
    prevId,
    nextId,
    show,
    counts: {
      every: every.data?.total,
      outcomes: outcomes ?? null,
      badly: outcomes ? outcomes.unresolved + outcomes.escalated : undefined,
    },
  };
}
