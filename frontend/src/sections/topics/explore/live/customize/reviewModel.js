// Review new topics: how many wait and how many units they hold, and the
// topics a suggestion can merge into, the suggested one first.

/** `{count, sessions}` of the suggestions waiting. */
export function reviewTotals(items) {
  const list = items ?? [];
  return {
    count: list.length,
    sessions: list.reduce((sum, item) => sum + (item.sessions ?? 0), 0),
  };
}

const isOther = (topic) => /^other$/i.test(String(topic?.name ?? "").trim());

/**
 * The topics a suggestion can merge into, matching `query`: the one the
 * server suggests (from the topics read, else its own name) and every
 * other topic, Other left out.
 */
export function mergeTargets(item, topics, query = "") {
  const needle = query.trim().toLowerCase();
  const matches = (topic) => topic.name.toLowerCase().includes(needle);
  const hint = item?.merge_suggestion;
  const listed = (topics ?? []).filter((t) => t?.id && !isOther(t));
  const found = hint ? listed.find((t) => t.id === hint.topic_id) : null;
  let suggestion = null;
  if (hint) suggestion = found || { id: hint.topic_id, name: hint.name };
  return {
    suggested: suggestion && matches(suggestion) ? suggestion : null,
    others: listed.filter((t) => t.id !== suggestion?.id && matches(t)),
  };
}
