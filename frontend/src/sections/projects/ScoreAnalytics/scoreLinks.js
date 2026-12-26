import { startOfDay } from "date-fns";
import { formatDate } from "src/utils/report-utils";
import { OBSERVE_LINK_FILTER_PARAM } from "../LLMTracing/common";
import { SCORE_FILTER_TYPE } from "../LLMTracing/scoreFilter";

// Where a number on the Annotation scores page leads: the Trace list, the
// Spans view or the Sessions list, filtered to the scores it counted.

const DAY_MS = 24 * 3600 * 1000;
// The lists' own date range is when a trace began, and it was scored later,
// sometimes much later. The server says when the first of the scored traces
// began; where it cannot, a year reaches back far enough and is a range the
// lists offer themselves. The filter carries when the score was given.
const TRACE_LOOKBACK_DAYS = 365;

/** The dates a list needs to hold what was scored between two instants: from
 * the day the first scored trace began. */
const listDates = (to, itemsFrom, scoredFrom) => {
  const from = itemsFrom
    ? startOfDay(new Date(itemsFrom)).getTime()
    : Math.min(
        scoredFrom ? new Date(scoredFrom).getTime() : to,
        to - TRACE_LOOKBACK_DAYS * DAY_MS,
      );
  return JSON.stringify({
    // The list reads whole seconds: a trace of the last one counts.
    dateFilter: [
      formatDate(new Date(Math.min(from, to))),
      formatDate(new Date(to + 1000)),
    ],
    dateOption: "Custom",
  });
};

/** What was scored, in the order it is named. `source` is the score's
 * source_type, `noun` the word for one. */
export const ITEM_KINDS = [
  { key: "traces", source: "trace", noun: "trace" },
  { key: "spans", source: "observation_span", noun: "span" },
  { key: "sessions", source: "trace_session", noun: "session" },
];

const countText = (count, kind) =>
  `${count.toLocaleString()} ${kind.noun}${count === 1 ? "" : "s"}`;

const atLeast = (value) => ({
  filter_type: "number",
  filter_op: "greater_than_or_equal",
  filter_value: value,
});
const below = (value) => ({
  filter_type: "number",
  filter_op: "less_than",
  filter_value: value,
});

/** The answers a bar counts, as the server counted them. */
export function barAnswer(type, { value, lower, upper, isLast = false }) {
  if (type === "text")
    return [{ filter_type: "text", filter_op: "equals", filter_value: value }];
  if (type === "thumbs_up_down")
    return [
      { filter_type: "thumbs", filter_op: "equals", filter_value: value },
    ];
  if (type === "star") return [atLeast(lower - 0.5), below(lower + 0.5)];
  if (value != null)
    return [
      { filter_type: "categorical", filter_op: "equals", filter_value: value },
    ];
  return [
    atLeast(lower),
    // The last bar holds the largest answer too.
    isLast
      ? { ...below(upper), filter_op: "less_than_or_equal" }
      : below(upper),
  ];
}

const ANSWER_TYPES = {
  star: "number",
  numeric: "number",
  thumbs_up_down: "thumbs",
  categorical: "categorical",
  text: "text",
};
/** Any answer that can be read as one of the score's kind: the page counts no
 * other, and a list without this would hold them. */
const anyAnswer = (type) => [
  { filter_type: ANSWER_TYPES[type], filter_op: "is_not_null" },
];

/** One score filter as the lists read it. `given` narrows the page's own
 * range and source: { from, to, source, person, answer }. Its name is what the
 * list's chip shows: with `count`, how many the page counted, "36 traces with
 * Helpful by Ben Ortiz". */
export function scoreFilterItem(label, kind, given, count) {
  const name = given.person?.name
    ? `${label.name} by ${given.person.name}`
    : label.name;
  const value = {
    source_type: kind.source,
    answer: given.answer ?? anyAnswer(label.type),
  };
  // As the server wrote them, to the microsecond: a Date holds none, and one
  // score more or less would be listed.
  if (given.from) value.scored_from = given.from;
  if (given.to) value.scored_to = given.to;
  if (given.source) value.score_source = given.source;
  if (given.person !== undefined) value.annotator_id = given.person?.id ?? null;
  return {
    column_id: label.id,
    display_name:
      count == null ? name : `${countText(count, kind)} with ${name}`,
    output_type: label.type,
    filter_config: {
      col_type: "ANNOTATION",
      filter_type: SCORE_FILTER_TYPE,
      filter_op: "equals",
      filter_value: value,
    },
  };
}

/** The traces that have one value of an attribute on any of their spans. */
const attributeFilterItem = ({ key, value }) => ({
  column_id: key,
  display_name: key,
  filter_config: {
    col_type: "SPAN_ATTRIBUTE",
    filter_type: "text",
    filter_op: "equals",
    filter_value: value,
  },
});

const PLACES = {
  traces: {
    path: "llm-tracing",
    params: { tab: "traces", selectedTab: "trace" },
    date: "primaryTraceDateFilter",
  },
  spans: {
    path: "llm-tracing",
    params: { tab: "traces", selectedTab: "spans" },
    date: "primarySpanDateFilter",
  },
  sessions: {
    path: "sessions",
    params: { tab: "sessions" },
    date: "sessionDateFilter",
  },
};

/** `given.itemsFrom` is when the first of the scored traces began;
 * `given.attribute` keeps those with one value of an attribute. */
export function itemsHref(
  projectId,
  label,
  kind,
  given,
  now = Date.now(),
  count = undefined,
) {
  const place = PLACES[kind.key];
  const params = new URLSearchParams(place.params);
  const to = Math.min(given.to ? new Date(given.to).getTime() : now, now);
  params.set(place.date, listDates(to, given.itemsFrom, given.from));
  params.set(
    OBSERVE_LINK_FILTER_PARAM,
    JSON.stringify([
      scoreFilterItem(label, kind, given, count),
      ...(given.attribute ? [attributeFilterItem(given.attribute)] : []),
    ]),
  );
  return `/dashboard/observe/${projectId}/${place.path}?${params.toString()}`;
}

/** The lists behind a number: one entry per kind it holds.
 * `counts` is the server's { traces, spans, sessions }. */
export function openLinks(projectId, label, counts, given, now) {
  return ITEM_KINDS.filter((kind) => counts?.[kind.key] > 0).map((kind) => ({
    key: kind.key,
    count: counts[kind.key],
    text: countText(counts[kind.key], kind),
    href: itemsHref(projectId, label, kind, given, now, counts[kind.key]),
  }));
}

/** The Trace list behind a group of traces with one value of an attribute:
 * those that were scored themselves, and those of which a span was. The
 * attribute often stands on another span than the scored one, so a scored
 * span opens as its trace. */
export function groupLinks(projectId, label, counts, given, now) {
  const [traces] = ITEM_KINDS;
  return [
    [counts.traces, traces, ""],
    [counts.of_spans, { ...traces, source: "observation_span" }, " by a span"],
  ]
    .filter(([count]) => count > 0)
    .map(([count, kind, how]) => ({
      key: kind.source,
      count,
      text: `${countText(count, kind)}${how}`,
      href: itemsHref(projectId, label, kind, given, now, count),
    }));
}

/** One trace, span or session of a list, as a page of its own. A session has
 * none: the Trace list opens on its traces. */
export function itemHref(projectId, item, itemsFrom, now = Date.now()) {
  if (item.source_type === "trace_session") {
    if (!item.session_id) return null;
    const params = new URLSearchParams({ tab: "traces", selectedTab: "trace" });
    // A session goes on after it was scored: its later traces belong to it.
    params.set("primaryTraceDateFilter", listDates(now, itemsFrom));
    params.set(
      OBSERVE_LINK_FILTER_PARAM,
      JSON.stringify([
        {
          column_id: "session_id",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: item.session_id,
          },
        },
      ]),
    );
    return `/dashboard/observe/${projectId}/llm-tracing?${params.toString()}`;
  }
  if (!item.trace_id) return null;
  const span =
    item.source_type === "observation_span" && item.span_id
      ? `?span_id=${encodeURIComponent(item.span_id)}`
      : "";
  return `/dashboard/observe/${projectId}/trace/${item.trace_id}${span}`;
}
