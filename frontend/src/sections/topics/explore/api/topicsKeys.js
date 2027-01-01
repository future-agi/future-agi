// React Query keys for every Topics read (M03). Every key starts with
// ["topics", <project id>], so one call refreshes a project's Topics after an
// edit, a setting or a new grouping. The All projects reads sit under
// ["topics", "org", …] and refresh with any project.

const ROOT = "topics";
const ORG = "org";

const keyed =
  (name) =>
  (pid, ...args) => [ROOT, pid, name, ...args];

export const topicsKeys = Object.freeze({
  all: Object.freeze([ROOT]),
  config: (pid) => [ROOT, pid, "config"],
  overview: (pid, lens, params) => [ROOT, pid, "overview", lens, params],
  measures: keyed("measures"),
  changes: keyed("changes"),
  topic: keyed("topic"),
  sessions: keyed("sessions"),
  transcript: keyed("transcript"),
  verdicts: keyed("verdicts"),
  split: keyed("split"),
  explore: keyed("explore"),
  cross: keyed("cross"),
  map: keyed("map"),
  mapExplain: keyed("mapExplain"),
  review: keyed("review"),
  edits: keyed("edits"),
  pricing: keyed("pricing"),
  alerts: (pid, topicId) => [ROOT, pid, "alerts", topicId ?? "all"],
  lookup: (pid, ids) => [
    ROOT,
    pid,
    "lookup",
    [...(ids ?? [])].map(String).sort(),
  ],
  org: (params) => [ROOT, ORG, params],
});

/** Whether a query key belongs to the project's Topics (or All projects). */
export const isTopicsKeyOf = (queryKey, pid) =>
  Array.isArray(queryKey) &&
  queryKey[0] === ROOT &&
  (queryKey[1] === pid || queryKey[1] === ORG);

/**
 * Refreshes every Topics read of the project, plus the All projects reads.
 * Other projects' Topics stay cached.
 */
export function invalidateTopics(queryClient, pid) {
  return queryClient.invalidateQueries({
    predicate: (query) => isTopicsKeyOf(query.queryKey, pid),
  });
}

/**
 * Refreshes cached Topics/Hub pricing reads across projects (for example
 * after saving or deleting a provider key that changes BYOK vs managed Ask
 * pricing).
 */
export function invalidateTopicsPricing(queryClient) {
  return queryClient.invalidateQueries({
    predicate: (query) =>
      Array.isArray(query.queryKey) &&
      query.queryKey[0] === ROOT &&
      query.queryKey[2] === "pricing",
  });
}
