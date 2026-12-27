import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { grouped } from "src/sections/projects/TracesDrawer/reader/readerText";
import {
  topicSessionsQuery,
  transcriptQuery,
} from "../explore/api/topicSessionsApi";

// The list a conversation was opened from: every conversation of the topic
// in the page's time range and filters, newest first, or only those that
// ended badly. The ids say which is next, the rows what each is called. The
// neighbours of the one that is open are read ahead, so the next one is there
// when it is asked for; what is no longer wanted is cancelled.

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

// One for the drawer and the list behind it: what is read in the one is opened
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

const AWAY = {
  left: "No longer in this topic",
  badly: "Not one that ended badly",
  past: `Not among the newest ${grouped(MOST_IDS)}`,
  range: "Not in this time range",
};
/** Why a conversation has no place in the list, in words (`walk.away`). */
export const awayWords = (away) => AWAY[away] ?? "";

/**
 * The walk through a topic's conversations from the one that is open.
 * `range` is the page's window and filters, `endedBadly` goes only through
 * those that did. Returns `{ids, total, checked, index, stand, away, rowAt,
 * prevId, nextId, show, counts}`: `checked` is how many of the list people
 * checked and found right; `index` is -1 for one that is not in the list and
 * null until the list is known; `stand` is its place, or that of the next one
 * where it is not in it, and `away` then says why (`awayWords`): "left" when
 * it was in the list before; `rowAt(i)` is a row when it was read;
 * `show(pages)` reads the rows of these pages with their words, for the list
 * itself, and then `counts` says how many there are and how many ended badly.
 */
export default function useConversationWalk({
  projectId,
  topicId,
  range,
  id,
  lens,
  endedBadly = false,
  loaded = false,
}) {
  const client = useQueryClient();
  const base = { ...range, ended_badly: endedBadly };
  const [listed, show] = useState([]);
  // The list offers both choices, each with how many it holds.
  const idsOf = (badly) =>
    topicSessionsQuery(projectId, topicId, {
      ...range,
      ended_badly: badly,
      kind: "ids",
      limit: MOST_IDS,
      enabled: badly === endedBadly || listed.length > 0,
    });
  const every = useQuery(idsOf(false));
  const badly = useQuery(idsOf(true));
  const list = endedBadly ? badly : every;
  const ids = list.data?.ids;
  const everyId = every.data?.ids;
  const index = useMemo(() => (ids ? ids.indexOf(id) : null), [ids, id]);
  // The list each conversation was last seen in: one that was moved out of
  // the topic while it is open keeps its place there.
  const seenIn = useRef(new Map());
  const page1 = JSON.stringify([projectId, topicId, range]);
  useEffect(() => {
    if (ids && index >= 0) {
      seenIn.current.set(id, { ids, badly: endedBadly, page: page1 });
    }
  }, [ids, index, id, endedBadly, page1]);
  // One that has no place in the list, for it did not end badly or is no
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
    const gone = was?.badly === endedBadly || everyId?.includes(id) === false;
    if (was?.page === page1 && gone) return "left";
    if (endedBadly) return "badly";
    return total > ids.length ? "past" : "range";
  }, [ids, everyId, index, id, endedBadly, page1, total]);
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
  read.forEach((one) =>
    one.data?.rows?.forEach((row) => rows.set(row.unit_id, row)),
  );
  const rowAt = (k) => rows.get(ids?.[k]) ?? null;

  const prevId = ids?.[prevAt] ?? null;
  const nextId = ids?.[nextAt] ?? null;
  // Read ahead only once the open one is there, and drop what was read ahead
  // for a place the reader has left.
  const ahead = useRef(new Set());
  useEffect(() => {
    if (!loaded) return;
    const wanted = new Set([nextId, prevId].filter(Boolean));
    ahead.current.forEach((other) => {
      if (wanted.has(other) || other === id) return;
      client.cancelQueries(
        { queryKey: transcriptQuery(projectId, other, lens).queryKey },
        { silent: true },
      );
    });
    wanted.forEach((other) =>
      client.prefetchQuery(transcriptQuery(projectId, other, lens)),
    );
    ahead.current = wanted;
  }, [client, projectId, lens, loaded, id, nextId, prevId]);

  return {
    ids: ids ?? [],
    total,
    checked: list.data?.checked ?? null,
    index,
    stand,
    away,
    rowAt,
    prevId,
    nextId,
    show,
    counts: { every: every.data?.total, badly: badly.data?.total },
  };
}
