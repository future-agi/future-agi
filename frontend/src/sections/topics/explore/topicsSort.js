// Sort and find over one lens's topics, client-side. Most sessions is the
// adapter's own order and the default, so it stays out of the URL (?sort=).

export const TOPIC_SORTS = [
  { id: "sessions", label: "Most sessions" },
  // The two outcome orders mean nothing on a lens with no outcomes.
  { id: "unresolved", label: "Most unresolved", needsOutcomes: true },
  { id: "resolution", label: "Lowest resolution", needsOutcomes: true },
  { id: "name", label: "Name A–Z" },
];

export const DEFAULT_SORT = TOPIC_SORTS[0];

/** The sort with this id; the default for a missing or unknown one. */
export const topicSort = (id) =>
  TOPIC_SORTS.find((s) => s.id === id) ?? DEFAULT_SORT;

const bySessions = (a, b) => b.sessions - a.sessions;
const unresolvedOf = (topic) => topic.outcomes?.unresolved ?? 0;

function byResolution(a, b) {
  const x = a.measure?.value;
  const y = b.measure?.value;
  // A topic with no rate goes after every topic with one.
  if (x == null || y == null) {
    return Number(x == null) - Number(y == null) || bySessions(a, b);
  }
  return x - y || bySessions(a, b);
}

const COMPARE = {
  sessions: bySessions,
  unresolved: (a, b) => unresolvedOf(b) - unresolvedOf(a) || bySessions(a, b),
  resolution: byResolution,
  name: (a, b) =>
    a.name.localeCompare(b.name, undefined, { sensitivity: "base" }) ||
    bySessions(a, b),
};

// The catch-all topic ("Other", any case) is not a kind of request, so it
// stays last in every order, as the server lists it.
const OTHER_NAME = "other";
const isOther = (topic) =>
  (topic?.name ?? "").trim().toLowerCase() === OTHER_NAME;

/** A sorted copy; the overview's own list is left as it is. */
export function sortTopics(topics, sortId) {
  const compare = COMPARE[topicSort(sortId).id];
  return [...topics].sort(
    (a, b) => Number(isOther(a)) - Number(isOther(b)) || compare(a, b),
  );
}

// The Find text keeps what was typed; matching ignores case and outer spaces.
export const topicQuery = (q) => (q ?? "").trim().toLowerCase();

/** The topics whose name contains the query; all of them for none. */
export function findTopics(topics, q) {
  const needle = topicQuery(q);
  if (!needle) return topics;
  return topics.filter((t) => t.name.toLowerCase().includes(needle));
}

export const sessionsOf = (topics) =>
  topics.reduce((sum, t) => sum + (t.sessions || 0), 0);
