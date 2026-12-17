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
const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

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

/**
 * The address of the topic's sessions: `{projectId, unit, lens, topicId,
 * name, back}`. `name` is what the chip says before the list answers;
 * `back` is the topic page's own address (a path in this app), for "Back
 * to topic". Null when the topic id can't be sent.
 */
export function topicSessionsLink({
  projectId,
  unit = "sessions",
  lens,
  topicId,
  name,
  back,
}) {
  const param = topicParam(lens, topicId);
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
  const at = raw.lastIndexOf(":");
  if (at <= 0) return null;
  const lens = raw.slice(0, at);
  const topicId = raw.slice(at + 1);
  const param = topicParam(lens, topicId);
  if (!param) return null;
  const back = params.get(TOPIC_BACK_PARAM) || "";
  return {
    param,
    lens,
    topicId,
    name: String(params.get(TOPIC_NAME_PARAM) || "").slice(0, NAME_CHARS),
    back:
      back.startsWith("/dashboard/") && !back.startsWith("//") ? back : null,
  };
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
