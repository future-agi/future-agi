import { liveTopicHref } from "../live/liveModel";
import {
  TOPIC_BACK_PARAM,
  TOPIC_FILTER_PARAM,
  TOPIC_NAME_PARAM,
  topicParam,
  withoutTopicFilter,
} from "../topicSessionsLink";

// What the Topic column's header menu lists and where its picks lead.

export const HEADER_TIP =
  "New column from Insights › Topics. Click to filter by topic.";

/** The menu's rows for one lens: its topics, most first, matching `words`. */
export function lensMenuTopics(overview, words = "") {
  const query = words.trim().toLowerCase();
  return (overview?.topics ?? [])
    .filter(
      (topic) =>
        topic?.id &&
        topic.name &&
        (!query || topic.name.toLowerCase().includes(query)),
    )
    .sort((a, b) => (b.sessions ?? 0) - (a.sessions ?? 0));
}

/** The address of the list filtered to a topic, keeping its other params. */
export function topicFilterSearch(search, { projectId, lens, topic }) {
  const param = topicParam(lens, topic.id);
  if (!param) return null;
  const params = new URLSearchParams(withoutTopicFilter(search));
  params.set(TOPIC_FILTER_PARAM, param);
  params.set(TOPIC_NAME_PARAM, String(topic.name ?? "").slice(0, 160));
  params.set(TOPIC_BACK_PARAM, liveTopicHref(projectId, lens, topic.id));
  return `?${params}`;
}
