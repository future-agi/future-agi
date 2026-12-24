import { create } from "src/utils/zustand";
import { readTopicFilter } from "./topicSessionsLink";

// What the Sessions and Trace lists' server says about the topic they are
// filtered to (metadata.topic_filter: its name, how many match, their
// share, whether it is still sorting), for the "Topic is <name>" bar above
// the list. Each list writes its own entry from its first page.

export const useTopicFilterMeta = create(() => ({
  sessions: null,
  traces: null,
}));

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

/**
 * The topic filter's meta from a list response, kept only in the shape
 * the bar reads; null for anything else.
 */
export function topicFilterMeta(metadata) {
  const meta = metadata?.topic_filter;
  if (!meta || typeof meta !== "object") return null;
  return {
    topicId: String(meta.topic_id ?? ""),
    lens: String(meta.lens ?? ""),
    name: typeof meta.name === "string" ? meta.name : "",
    matched: isNumber(meta.matched) ? meta.matched : null,
    share: isNumber(meta.share) ? meta.share : null,
    total: isNumber(meta.total_sorted) ? meta.total_sorted : null,
    truncated: meta.truncated === true,
    // How many of the topic's newest units the list holds when it has more
    // (Trace holds fewer than Sessions' 10,000).
    cap: isNumber(meta.cap) && meta.cap > 0 ? meta.cap : null,
    sorting: Boolean(meta.sorting),
    units:
      meta.unit_label && typeof meta.unit_label.many === "string"
        ? meta.unit_label.many
        : null,
    // The rows the list holds for the topic: fewer than `matched` when some
    // of its sessions have no traces in the list's time range. Unknown when
    // the list only knows a lower bound.
    listed:
      isNumber(metadata?.total_rows) &&
      metadata?.total_rows_is_lower_bound !== true
        ? metadata.total_rows
        : null,
    // Where the list knows only a lower bound (Trace's "≥26 rows"): at
    // least this many rows.
    listedAtLeast:
      isNumber(metadata?.total_rows) &&
      metadata?.total_rows_is_lower_bound === true
        ? metadata.total_rows
        : null,
  };
}

/**
 * The list metadata of a voice project's call list page (list_voice_calls,
 * its Trace tab), which sends its count and metadata beside its calls
 * rather than in a result; null without a topic.
 */
export function callPageMetadata(page) {
  if (!page?.metadata?.topic_filter) return null;
  return {
    ...page.metadata,
    total_rows: page.count,
    total_rows_is_lower_bound: page.count_is_lower_bound !== false,
  };
}

/** Records a list's topic meta ("sessions" or "traces"). */
export function setTopicFilterMeta(list, metadata) {
  useTopicFilterMeta.setState({ [list]: topicFilterMeta(metadata) });
}

/**
 * Whether a list opened on a topic is still waiting for it to sort: the
 * address names a topic, its meta says sorting and the list holds no row
 * yet. The bar's "Sorting into <topic>…" then stands in place of the
 * list's chart and grid (tabs.js pendingState).
 */
export function topicFilterPending(meta, search) {
  if (!readTopicFilter(search) || !meta?.sorting) return false;
  return !(meta.listed > 0 || meta.listedAtLeast > 0);
}

/** `topicFilterPending` for a list ("sessions" or "traces"), live. */
export function useTopicFilterPending(list, search) {
  const meta = useTopicFilterMeta((state) => state[list]);
  return topicFilterPending(meta, search);
}

/** The list request's `topic` parameter from an address, or null. */
export const topicParamOf = (search) => readTopicFilter(search)?.param ?? null;
