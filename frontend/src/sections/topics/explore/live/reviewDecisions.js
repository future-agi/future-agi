import { useCallback, useContext, useMemo, useSyncExternalStore } from "react";
import { QueryClientContext } from "@tanstack/react-query";

// Decisions on suggestions (add, merge, ignore, reopen), wherever they are
// made: on the map's own island or in the Review drawer. Each is a mutation
// under this key, so the map can draw a drawer's decision at once, as it
// does its own, instead of waiting for its next read.
export const REVIEW_DECISION_KEY = ["topics", "review-decision"];

const FILTER = { mutationKey: REVIEW_DECISION_KEY, status: "success" };
const NONE = [];
// The decisions' ids as one string: what changes when one lands.
const idsOf = (cache) =>
  cache
    ? cache
        .findAll(FILTER)
        .map((m) => m.mutationId)
        .join(",")
    : "";

/**
 * The latest decision on each island of the map: `decisions` are the
 * mutations' variables ({projectId, itemId, action}) with the new topic's
 * id (`topicId`) for an add, oldest first; `groups` the map's groups, an
 * island's `topic.emerging.review_id` naming its suggestion. Returns the
 * islands ignored or merged (`decided`), merged (`merged`, with the topic
 * each went into in `mergedInto`: island id → topic id), added (island id
 * → topic id) and reopened.
 */
export function reviewDecisions(decisions, groups, projectId) {
  const islands = new Map();
  for (const group of groups ?? []) {
    const id = group.topic?.emerging?.review_id;
    if (group.topic?.kind === "emerging" && id)
      islands.set(String(id), group.topic.id);
  }
  const latest = new Map();
  for (const decision of decisions ?? []) {
    if (!decision || (projectId && decision.projectId !== projectId)) continue;
    const island = islands.get(String(decision.itemId));
    if (island) latest.set(island, decision);
  }
  const decided = new Set();
  const merged = new Set();
  const mergedInto = new Map();
  const added = new Map();
  const reopened = new Set();
  for (const [island, { action, topicId, into }] of latest) {
    if (action === "ignore" || action === "merge") decided.add(island);
    if (action === "merge") merged.add(island);
    if (action === "merge" && into) mergedInto.set(island, String(into));
    if (action === "accept") added.set(island, topicId ?? null);
    if (action === "reopen") reopened.add(island);
  }
  return { decided, merged, mergedInto, added, reopened };
}

/**
 * The islands merged in the Review drawer, drawn as the map's own merges
 * are (SPEC-v9-map §merge: the island's dots take the target's colour and
 * read "Moving into <topic>" until the sort run moves them): one move per
 * island merged into a topic on the map, `{key, ids, into, island}`, its
 * `ids` the island's dots. `groups` are the map's groups before islands
 * are taken out; `own` the moves the map made itself, which win.
 */
export function drawerMoves(groups, mergedInto, own = []) {
  if (!mergedInto?.size) return NONE;
  const mine = new Set(own.map((move) => move.island).filter(Boolean));
  const out = [];
  for (const [island, into] of mergedInto) {
    if (mine.has(island)) continue;
    const source = (groups ?? []).find((g) => g.topic?.id === island);
    const target = (groups ?? []).find(
      (g) => g.topic?.topic_id === into || g.topic?.id === into,
    );
    if (!source || !target) continue;
    out.push({
      key: `move:${island}:${into}`,
      ids: new Set((source.points ?? []).map((p) => p.id)),
      into: { id: into, name: target.topic.name },
      island,
    });
  }
  return out.length ? out : NONE;
}

/**
 * The successful suggestion decisions in this page's query client, oldest
 * first, as reviewDecisions reads them; none without a client.
 */
export function useReviewDecisions() {
  const client = useContext(QueryClientContext);
  const cache = client?.getMutationCache?.();
  const subscribe = useCallback(
    (notify) => (cache ? cache.subscribe(notify) : () => {}),
    [cache],
  );
  const version = useSyncExternalStore(subscribe, () => idsOf(cache));
  return useMemo(() => {
    if (!cache || !version) return NONE;
    return cache.findAll(FILTER).map((m) => ({
      ...(m.state.variables ?? {}),
      topicId: m.state.data?.topic_id ?? null,
    }));
  }, [cache, version]);
}
