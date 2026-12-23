// Review new topics: how many wait and how many units they hold, the days
// their daily counts cover, and the topics a suggestion can merge into, the
// suggested one first.
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { shortDay } from "../../exploreModel";

const DAY_MS = 86400000;

/**
 * The first and last day a suggestion's daily counts cover ("Dec 4",
 * "Dec 17"), from the day the series ends and how many days it holds; null
 * when the server gave no end.
 */
export function dailySpan(item) {
  const days = item?.daily?.length ?? 0;
  const end = Date.parse(item?.daily_end ?? "");
  if (!days || !Number.isFinite(end)) return null;
  const first = new Date(end - (days - 1) * DAY_MS).toISOString();
  return { first: shortDay(first), last: shortDay(item.daily_end) };
}

/**
 * The days every card's bars share, for one axis above the list: only when
 * the suggestions' series all end on the same day and are as long.
 */
export function sharedSpan(items) {
  const withDays = (items ?? []).filter((item) => item?.daily?.length > 0);
  if (!withDays.length) return null;
  const [lead] = withDays;
  const same = withDays.every(
    (item) =>
      item.daily_end === lead.daily_end &&
      item.daily.length === lead.daily.length,
  );
  return same ? dailySpan(lead) : null;
}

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

/**
 * What merging a suggestion into a topic says: its units, one or many,
 * move there after the next sort run.
 */
export function reviewMergedText(item, topic, units) {
  const n = item?.sessions ?? 0;
  const one = n === 1;
  const word = (one && units?.one) || units?.many;
  const many = `${formatCount(n)} ${word}`;
  return `Merged “${item?.name}” into “${topic?.name}”. Its ${many} ${one ? "moves" : "move"} there after the next sort run, in about 10 minutes.`;
}
