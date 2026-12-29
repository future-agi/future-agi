import { formatDate } from "src/utils/report-utils";

// The way from a topic into Observe's list of its sessions: "Open all N in
// Sessions →" on the topic page, a sub-topic row, a "Which groups" bar and a
// topic row's ⋯ menu all open the project's Sessions list (the Trace list
// for a project read by traces or calls) filtered to one topic. The topic
// travels as its own `topic=<lens>:<id>` parameter beside the list's
// filters, never inside them: the list's server narrows the rows to the
// topic's sessions and names the topic back (metadata.topic_filter). The
// list shows "Topic is <name> ×" and a way back to the topic page.

export const TOPIC_FILTER_PARAM = "topic";
export const TOPIC_NAME_PARAM = "topicName";
export const TOPIC_BACK_PARAM = "topicBack";
// A name long enough for any topic, short enough for an address.
const NAME_CHARS = 160;
const LENS_CHARS = 64;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The list a project's topics open in: Sessions, or Trace for traces. */
export const topicListName = (unit) =>
  unit === "sessions" ? "Sessions" : "Trace";

/** "<lens>:<topic id>", the list's topic parameter; null for a bad id. */
export function topicParam(lens, topicId) {
  const id = String(topicId ?? "");
  const group = String(lens ?? "");
  if (!UUID.test(id) || !group || group.length > LENS_CHARS) return null;
  return `${group}:${id}`;
}

// A slice of the topic rides after it in the same parameter, as Explore's
// views open one: `;outcome=unresolved` (how it ended), `;signal=reasked`
// (a behaviour users showed), `;attr.prompt_version=v2.4` (one group). The
// list's server keeps the topic's units in the slice and names it back.
const SLICE_SEPARATOR = ";";
const ATTR_PREFIX = "attr.";
// The list takes a topic parameter of at most this many characters.
const PARAM_CHARS = 128;
const SLICE_VALUE_CHARS = 64;
const ATTR_KEY = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
export const SLICE_OUTCOMES = {
  resolved: "Resolved",
  partial: "Partly resolved",
  escalated: "Escalated",
  unresolved: "Unresolved",
  unclear: "Unclear",
};
export const SLICE_SIGNALS = {
  reasked: "Re-asked",
  corrected: "Corrected the agent",
  left_mid: "Left mid-conversation",
  asked_human: "Asked for a human",
};
// `;errors=yes`: the topic's sessions that logged an error, as Close the
// loop's "N with errors" counts them.
const ERRORS_PART = "errors=yes";

const sliceValue = (value) => {
  const text = String(value ?? "").trim();
  return text && text.length <= SLICE_VALUE_CHARS && !text.includes(";")
    ? text
    : null;
};

/** The slice's parts as `key=value` strings, in a fixed order. */
function sliceParts(slice) {
  if (!slice) return [];
  const parts = [];
  if (SLICE_OUTCOMES[slice.outcome]) parts.push(`outcome=${slice.outcome}`);
  if (SLICE_SIGNALS[slice.signal]) parts.push(`signal=${slice.signal}`);
  if (slice.errors === true) parts.push(ERRORS_PART);
  Object.entries(slice.attrs ?? {}).forEach(([key, value]) => {
    const text = sliceValue(value);
    if (ATTR_KEY.test(key) && !key.includes("__") && text)
      parts.push(`${ATTR_PREFIX}${key}=${text}`);
  });
  return parts;
}

/** The topic parameter with its slice; the slice's parts that would make it
 * too long for the list are left out. */
export function topicSliceParam(lens, topicId, slice) {
  const param = topicParam(lens, topicId);
  if (!param) return null;
  return sliceParts(slice).reduce((text, part) => {
    const next = `${text}${SLICE_SEPARATOR}${part}`;
    return next.length <= PARAM_CHARS ? next : text;
  }, param);
}

// The kinds of field a reading keeps among its attributes, which a list can
// narrow a topic's sessions by.
const SLICED_TYPES = new Set(["system", "attribute"]);
const ID_KEY =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * One group of a topic as a slice of its sessions ("Prompt version is
 * v2.4"): a text value of a reading's attribute or System field. A number
 * range, a yes/no, an eval, an annotation, Other or no value is no slice.
 */
export function valueSlice(key, value, type) {
  if (typeof key !== "string" || !key || ID_KEY.test(key)) return null;
  if (type !== undefined && !SLICED_TYPES.has(type)) return null;
  if (typeof value !== "string" || !value || value.startsWith("__"))
    return null;
  if (value === "true" || value === "false") return null;
  return { attrs: { [key]: value } };
}

/** `{outcome, signal, attrs}` of a topic parameter's slice; null with none. */
export function readTopicSlice(raw) {
  const [, ...parts] = String(raw ?? "").split(SLICE_SEPARATOR);
  const slice = {};
  parts.forEach((part) => {
    const at = part.indexOf("=");
    if (at <= 0) return;
    const key = part.slice(0, at).trim();
    const value = sliceValue(part.slice(at + 1));
    if (!value) return;
    if (key === "outcome" && SLICE_OUTCOMES[value]) slice.outcome = value;
    else if (key === "signal" && SLICE_SIGNALS[value]) slice.signal = value;
    else if (`${key}=${value}` === ERRORS_PART) slice.errors = true;
    else if (key.startsWith(ATTR_PREFIX)) {
      const name = key.slice(ATTR_PREFIX.length);
      if (ATTR_KEY.test(name) && !name.includes("__"))
        slice.attrs = { ...slice.attrs, [name]: value };
    }
  });
  return Object.keys(slice).length ? slice : null;
}

/** An attribute's name as a chip says it: "prompt_version" → "Prompt version". */
export function sliceAttrLabel(key) {
  const words = String(key ?? "")
    .split(/[._-]+/)
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return words ? `${words[0].toUpperCase()}${words.slice(1)}` : "";
}

/** The chips a slice reads as, each with the slice left once it is removed. */
export function sliceChips(slice) {
  if (!slice) return [];
  const chips = [];
  if (slice.outcome)
    chips.push({
      key: "outcome",
      label: `Ended as = ${SLICE_OUTCOMES[slice.outcome]}`,
      rest: { ...slice, outcome: undefined },
    });
  if (slice.signal)
    chips.push({
      key: "signal",
      label: `Users did: ${SLICE_SIGNALS[slice.signal]}`,
      rest: { ...slice, signal: undefined },
    });
  if (slice.errors)
    chips.push({
      key: "errors",
      label: "Logged an error",
      rest: { ...slice, errors: undefined },
    });
  Object.entries(slice.attrs ?? {}).forEach(([key, value]) => {
    const attrs = { ...slice.attrs };
    delete attrs[key];
    chips.push({
      key: `attr.${key}`,
      label: `${sliceAttrLabel(key)} is ${value}`,
      rest: { ...slice, attrs },
    });
  });
  return chips;
}

// The lists' own date parameters. Without one a list opens on its Past 7D,
// whatever period the number that was clicked counts.
const SESSION_DATES = "sessionDateFilter";
const TRACE_DATES = "primaryTraceDateFilter";

function listDates(range) {
  const days = [range?.start, range?.end].map((at) => Date.parse(at));
  if (!days.every(Number.isFinite)) return null;
  return JSON.stringify({
    dateFilter: days.map((at) => formatDate(new Date(at))),
    dateOption: "Custom",
  });
}

/**
 * The address of the topic's sessions: `{projectId, unit, lens, topicId,
 * name, back, slice, range}`. `name` is what the chip says before the list
 * answers; `back` is the topic page's own address (a path in this app), for
 * "Back to topic"; `slice` (`{outcome, signal, attrs}`) narrows the list to
 * part of the topic; `range` (`{start, end}`) is the period of the page, so
 * the list holds as many as the page counts. Null when the topic id can't be
 * sent.
 */
export function topicSessionsLink({
  projectId,
  unit = "sessions",
  lens,
  topicId,
  name,
  back,
  slice,
  range,
}) {
  const param = topicSliceParam(lens, topicId, slice);
  if (!projectId || !param) return null;
  const base = `/dashboard/observe/${projectId}`;
  const params = new URLSearchParams();
  let path;
  if (unit === "sessions") {
    path = `${base}/sessions`;
    params.set("tab", "sessions");
  } else {
    path = `${base}/llm-tracing`;
    params.set("tab", "traces");
    params.set("selectedTab", "trace");
  }
  const dates = listDates(range);
  if (dates)
    params.set(unit === "sessions" ? SESSION_DATES : TRACE_DATES, dates);
  params.set(TOPIC_FILTER_PARAM, param);
  const label = String(name ?? "").trim();
  if (label) params.set(TOPIC_NAME_PARAM, label.slice(0, NAME_CHARS));
  if (typeof back === "string" && back.startsWith("/dashboard/"))
    params.set(TOPIC_BACK_PARAM, back);
  return `${path}?${params}`;
}

/**
 * The topic filter an address carries: `{param, lens, topicId, name,
 * back}`, or null without a valid one. The name and the way back are
 * untrusted: the name is only shown as text and the way back must be a
 * path inside the dashboard.
 */
export function readTopicFilter(search) {
  const params = new URLSearchParams(search || "");
  const raw = String(params.get(TOPIC_FILTER_PARAM) || "").trim();
  const head = raw.split(SLICE_SEPARATOR)[0];
  const at = head.lastIndexOf(":");
  if (at <= 0) return null;
  const lens = head.slice(0, at);
  const topicId = head.slice(at + 1);
  const slice = readTopicSlice(raw);
  const param = topicSliceParam(lens, topicId, slice);
  if (!param) return null;
  const back = params.get(TOPIC_BACK_PARAM) || "";
  return {
    param,
    lens,
    topicId,
    ...(slice && { slice }),
    name: String(params.get(TOPIC_NAME_PARAM) || "").slice(0, NAME_CHARS),
    back:
      back.startsWith("/dashboard/") && !back.startsWith("//") ? back : null,
  };
}

/** The address with the topic's slice changed to `slice` (a slice chip's ×
 * leaves the topic and the rest of its slice). */
export function withTopicSlice(search, slice) {
  const params = new URLSearchParams(search || "");
  const filter = readTopicFilter(search);
  if (!filter) return search || "";
  params.set(
    TOPIC_FILTER_PARAM,
    topicSliceParam(filter.lens, filter.topicId, slice),
  );
  return `?${params}`;
}

/** The address without the topic filter, as the chip's × leaves it. */
export function withoutTopicFilter(search) {
  const params = new URLSearchParams(search || "");
  params.delete(TOPIC_FILTER_PARAM);
  params.delete(TOPIC_NAME_PARAM);
  params.delete(TOPIC_BACK_PARAM);
  const text = params.toString();
  return text ? `?${text}` : "";
}
