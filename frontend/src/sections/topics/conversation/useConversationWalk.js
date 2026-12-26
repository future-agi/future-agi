import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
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

/** The conversations of a topic opened in this browser: `[Set, add]`. */
export function useOpened(topicId) {
  const key = `${OPENED}:${topicId}`;
  const [opened, setOpened] = useState(() => readOpened(key));
  const add = useCallback(
    (id) =>
      setOpened((was) => {
        if (!id || was.has(id)) return was;
        const next = new Set(was).add(id);
        try {
          const kept = [...next].slice(-MOST_OPENED);
          localStorage.setItem(key, JSON.stringify(kept));
        } catch {
          // No storage here.
        }
        return next;
      }),
    [key],
  );
  return [opened, add];
}

/**
 * The walk through a topic's conversations from the one that is open.
 * `range` is the page's window and filters. Returns `{ids, total, checked,
 * index, rowAt, prevId, nextId, show}`: `checked` is how many of them people
 * checked and found right; `index` is -1 for one that is not in the
 * list and null until the list is known; `rowAt(i)` is its row when it was
 * read; `show(pages)` reads the rows of these pages with their words, for
 * the list itself.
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
  const list = useQuery(
    topicSessionsQuery(projectId, topicId, {
      ...base,
      kind: "ids",
      limit: MOST_IDS,
    }),
  );
  const ids = list.data?.ids;
  const index = useMemo(() => (ids ? ids.indexOf(id) : null), [ids, id]);
  const [listed, show] = useState([]);

  // The rows around the one that is open: their names stand on Prev, Next.
  const near = useMemo(() => {
    if (!ids?.length || index === null) return [];
    const around = index < 0 ? [0] : [index - 1, index, index + 1];
    const inside = around.filter((k) => k >= 0 && k < ids.length);
    return [...new Set(inside.map(pageOf))];
  }, [ids, index]);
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

  const prevId = index > 0 ? ids[index - 1] : null;
  const nextId = index === null ? null : ids[index + 1] ?? null;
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
    total: list.data?.total ?? 0,
    checked: list.data?.checked ?? null,
    index,
    rowAt,
    prevId,
    nextId,
    show,
  };
}
