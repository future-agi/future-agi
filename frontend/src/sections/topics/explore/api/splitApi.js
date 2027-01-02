import { useQuery } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import { topicsKeys } from "./topicsKeys";

// M11 · Split by: E14 (each topic split by one property) and E15 (the
// properties that explain most), plus the rules the toolbar, the picker and
// Split view share. The server applies the same eligibility rule
// (services/topics/split.py `eligible`).

export const SPLIT_PATH = "/tracer/topics/split/";
export const SPLIT_SUGGEST_PATH = "/tracer/topics/split/suggest/";
export const BRIDGE_SOURCE = "insights_report";

// D6: Split by on a report sample needs this many sessions.
export const FLOOR_SESSIONS = 100;
// A value is called out only on this many sessions or more.
export const MIN_CELL = 30;
// "Clearly worse": 8 points for rates, 12% for other measures.
export const WORSE_POINTS = 0.08;
export const WORSE_RELATIVE = 0.12;
export const OTHER_VALUE = "__other__";
export const UNSET_VALUE = "__unset__";

export const SYSTEM_DIMS = Object.freeze([
  "model",
  "provider",
  "prompt_version",
  "service_version",
  "environment",
  "user_id",
  "tool_name",
]);

// Keys that hold the same thing under two names: a filter on one narrows
// the other.
export const SPLIT_ALIASES = Object.freeze({
  model: ["provider"],
  provider: ["model"],
  prompt_version: ["llm.prompt_template.version"],
  "llm.prompt_template.version": ["prompt_version"],
});

const ID_KEYS = new Set([
  "trace_id",
  "span_id",
  "session_id",
  "session",
  "session.id",
  "conversation_id",
  "gen_ai.conversation.id",
  "gen_ai.response.id",
  "gen_ai.tool.call.id",
  "call_id",
]);
const ID_RE =
  /(^|[._])(trace|span|session|call|response|tool\.call|conversation)[._]?id$/i;
const LIST_TYPES = new Set(["array", "list", "map", "json", "annotator"]);
const DATE_TYPES = new Set(["date", "datetime"]);
// System fields holding a whole message, typed as strings: free text.
const LONG_TEXT_KEYS = new Set([
  "input",
  "output",
  "first_message",
  "last_message",
]);
const METRIC_TYPES = new Set([
  "number",
  "score",
  "numeric",
  "star",
  "float",
  "integer",
  "int",
]);
const CATEGORIES = new Set(["system", "eval", "annotation", "attribute"]);
const BADGES = {
  system: "System",
  eval: "Eval",
  annotation: "Annotation",
  attribute: "Attribute",
};

export const SPLIT_REASONS = Object.freeze({
  id: "Per-session ID: can’t be split",
  list: "List: can’t be split",
  date: "Date: can’t be split",
  text: "Free text: can’t be split",
  metric: "Metric: can’t be split",
});

const lower = (value) => String(value ?? "").toLowerCase();

// The picker's property ({id, category, type, outputType}) or the E14 shape
// ({key, type: system|eval|annotation|attribute, value_type}), read the same.
function readProperty(property) {
  const picker =
    property.category !== undefined ||
    (property.id !== undefined && property.key === undefined);
  if (picker) {
    return {
      key: String(property.id ?? property.key ?? ""),
      category: lower(property.category || "attribute"),
      valueType: lower(property.type),
      outputType: lower(property.outputType ?? property.output_type),
    };
  }
  const category = CATEGORIES.has(lower(property.type))
    ? lower(property.type)
    : "attribute";
  return {
    key: String(property.key ?? ""),
    category,
    valueType: lower(property.value_type ?? "string"),
    outputType: "",
  };
}

/**
 * Whether a property can split topics: `{eligible, reason}`. Checked in
 * order: per-session IDs, lists (and the Annotator), dates, free text, then
 * metrics (System numbers, eval scores, numeric annotations). Strings,
 * booleans, attribute numbers, eval pass/fail and choices, and categorical
 * or thumbs annotations split.
 */
export function splitEligibility(property) {
  if (!property) return { eligible: false, reason: null };
  const { key, category, valueType, outputType } = readProperty(property);
  if (!key) return { eligible: false, reason: null };
  if (ID_KEYS.has(key.toLowerCase()) || ID_RE.test(key)) {
    return { eligible: false, reason: SPLIT_REASONS.id };
  }
  if (
    LIST_TYPES.has(valueType) ||
    (category === "annotation" && key === "annotator")
  ) {
    return { eligible: false, reason: SPLIT_REASONS.list };
  }
  if (DATE_TYPES.has(valueType)) {
    return { eligible: false, reason: SPLIT_REASONS.date };
  }
  if (
    valueType === "text" ||
    (category === "system" && LONG_TEXT_KEYS.has(key.toLowerCase()))
  ) {
    return { eligible: false, reason: SPLIT_REASONS.text };
  }
  const metric =
    (category === "system" && METRIC_TYPES.has(valueType)) ||
    (category === "eval" &&
      (METRIC_TYPES.has(valueType) || outputType === "score")) ||
    (category === "annotation" &&
      (METRIC_TYPES.has(valueType) ||
        outputType === "numeric" ||
        outputType === "star"));
  if (metric) return { eligible: false, reason: SPLIT_REASONS.metric };
  return { eligible: true, reason: null };
}

/**
 * A picked property as the split URL and E14 carry it: `{key, type,
 * value_type, label}`. The label is the picker's name: the display name for
 * System, Eval and Annotation, the raw key for attributes. null stays null.
 */
export function toSplitProperty(prop) {
  if (!prop) return null;
  const key = prop.id ?? prop.key;
  if (key === undefined || key === null || key === "") return null;
  const picker = prop.category !== undefined || prop.id !== undefined;
  const category = picker
    ? lower(prop.category)
    : CATEGORIES.has(lower(prop.type))
      ? lower(prop.type)
      : "attribute";
  const raw = picker ? lower(prop.type) : lower(prop.value_type);
  let valueType = "string";
  if (raw === "number") valueType = "number";
  else if (raw === "boolean" || raw === "bool") valueType = "bool";
  return {
    key: String(key),
    type: CATEGORIES.has(category) ? category : "attribute",
    value_type: valueType,
    label: String(prop.name ?? prop.label ?? key),
  };
}

/** A suggestion's key as a split; the server re-derives the kind. */
export function propertyFromSuggestion(suggestion) {
  if (!suggestion?.key) return null;
  const key = String(suggestion.key);
  return {
    key,
    type: SYSTEM_DIMS.includes(key) ? "system" : "attribute",
    value_type: "string",
    label: String(suggestion.label || key),
  };
}

/** System | Eval | Annotation | Attribute, for tooltips. */
export function splitBadge(property) {
  if (!property) return BADGES.attribute;
  const category =
    property.category !== undefined ? property.category : property.type;
  return BADGES[lower(category)] ?? BADGES.attribute;
}

/**
 * A text cut in the middle so both ends of a dotted key stay readable:
 * "gen_ai.server.time_to_first_token" → "gen_ai…time_to_first_token".
 */
export function cutMiddle(text, max = 32) {
  const s = String(text ?? "");
  if (s.length <= max) return s;
  const parts = s.split(".");
  const head = parts[0];
  let tail = parts[parts.length - 1];
  if (parts.length > 1 && head.length + tail.length + 1 <= max) {
    for (
      let i = parts.length - 2;
      i > 0 && head.length + tail.length + parts[i].length + 2 <= max;
      i -= 1
    ) {
      tail = `${parts[i]}.${tail}`;
    }
    return `${head}…${tail}`;
  }
  const keep = Math.floor((max - 1) / 2);
  return `${s.slice(0, keep)}…${s.slice(s.length - (max - 1 - keep))}`;
}

/** Whether a hub (wire) filter is on the split key or one of its aliases. */
export function relatedFilter(filter, key) {
  const column = filter?.column_id ?? filter?.columnId ?? filter?.key;
  if (!column || !key) return false;
  return column === key || (SPLIT_ALIASES[key] ?? []).includes(column);
}

const VIEWS_THAT_DRAW_A_SPLIT = new Set(["bars", "explore:hurt"]);

/**
 * The view a new split moves to: Split view replaces the outcome bars, so
 * any view that can't draw a split (Over time, the heatmap, the table, the
 * map and every other Explore view) switches to bars. Who is hit hardest
 * keeps its view and checks only the split attribute. Otherwise undefined.
 */
export function nextViewForSplit(view, split) {
  if (!split) return undefined;
  return VIEWS_THAT_DRAW_A_SPLIT.has(view || "bars") ? undefined : "bars";
}

/** Whether a split view can draw on this view. */
export const splitDrawsOn = (view) =>
  VIEWS_THAT_DRAW_A_SPLIT.has(view || "bars");

function hasRun(body) {
  return body?.source !== BRIDGE_SOURCE || Boolean(body?.run_id);
}

/** Whether an E14 body is complete enough to read. */
export const splitBodyReady = (body) =>
  Boolean(body?.project_id && body?.property?.key && hasRun(body));

/** Whether an E15 body is complete enough to read. */
export const suggestBodyReady = (body) =>
  Boolean(body?.project_id && !body?.property && hasRun(body));

// The path is resolved inside the read, so a path missing from the
// generated contract fails the read instead of the page's render.
async function post(path, body, signal) {
  const response = await axios.post(path, body, { signal });
  return response?.data?.result ?? null;
}

/** E14: each topic split by `body.property`. Off without a property. */
export function useTopicsSplit(body) {
  const projectId = body?.project_id;
  const refetchInterval = useTopicsRefetchInterval(projectId, {
    live: body?.source !== BRIDGE_SOURCE,
  });
  return useQuery({
    queryKey: topicsKeys.split(projectId, body),
    queryFn: ({ signal }) =>
      post(apiPath("/tracer/topics/split/"), body, signal),
    enabled: splitBodyReady(body),
    refetchInterval,
    staleTime: 30_000,
    meta: { errorHandled: true },
  });
}

/**
 * E15: the properties that explain most. Pass null while the picker is
 * closed, so it reads only when the picker opens.
 */
export function useSplitSuggestions(body) {
  const projectId = body?.project_id;
  const refetchInterval = useTopicsRefetchInterval(projectId, {
    live: body?.source !== BRIDGE_SOURCE,
  });
  return useQuery({
    queryKey: topicsKeys.split(projectId, { ...(body ?? {}), kind: "suggest" }),
    queryFn: ({ signal }) =>
      post(apiPath("/tracer/topics/split/suggest/"), body, signal),
    enabled: suggestBodyReady(body),
    refetchInterval,
    staleTime: 5 * 60_000,
    meta: { errorHandled: true },
  });
}

// Built-in measure names, for the picker's "Suggested" tip.
const MEASURE_LABELS = {
  resolution_rate: "Resolution rate",
  ended_badly: "Ended badly",
  escalation_rate: "Escalation rate",
  unresolved_rate: "Unresolved rate",
  error_share: "Error share",
  cost_per_session: "Cost per session",
  latency_p50: "Latency",
  latency_p95: "Latency",
  sentiment_avg: "Sentiment",
  thumbs_down_rate: "Thumbs-down rate",
  signal_reasked: "Asked again",
  signal_corrected: "Corrected the AI",
  signal_left_mid: "Left mid-way",
  signal_asked_human: "Asked for a person",
  frustrated_share: "Frustrated",
  satisfied_share: "Satisfied",
  confused_share: "Confused",
};

/** The measure a lens reads by default. */
export const defaultMeasureFor = (lens) =>
  lens === "short" ? "ended_badly" : "resolution_rate";

/** A measure's label: E07's when known, else the built-in name. */
export function measureLabel(measureId, label) {
  if (label) return label;
  return MEASURE_LABELS[measureId] ?? "Measure";
}

const LOWER_IS_BETTER = new Set([
  "ended_badly",
  "escalation_rate",
  "unresolved_rate",
  "error_share",
  "cost_per_session",
  "latency_p50",
  "latency_p95",
  "thumbs_down_rate",
  "signal_reasked",
  "signal_corrected",
  "signal_left_mid",
  "signal_asked_human",
  "frustrated_share",
  "confused_share",
]);
const MEASURE_UNITS = {
  cost_per_session: "usd",
  latency_p50: "ms",
  latency_p95: "ms",
  sentiment_avg: "score",
};

/**
 * `{id, label, unit, higher_is_better}` for a measure: E07's measure when
 * it is this one, else the built-in table.
 */
export function measureMeta(measureId, fromView) {
  const known = fromView && (!fromView.id || fromView.id === measureId);
  return {
    id: measureId,
    label: measureLabel(measureId, known ? fromView.label : null),
    unit: (known && fromView.unit) || MEASURE_UNITS[measureId] || "pct",
    higher_is_better:
      known && typeof fromView.higher_is_better === "boolean"
        ? fromView.higher_is_better
        : !LOWER_IS_BETTER.has(measureId),
  };
}

/** "Resolution rate" → "resolution"; "Eval · Tone rate" → "tone". */
export function measureWord(label) {
  return String(label || "measure")
    .replace(/^Eval · /, "")
    .replace(/ rate$/i, "")
    .toLowerCase();
}
