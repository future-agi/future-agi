import React, { useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import ConversationReader from "../../conversation/ConversationReader";
import { readingQuery } from "../api/topicSessionsApi";
import { unitOf } from "../topic/TopicTranscript";

// A dot read in full beside the map, with its group's panel left open behind:
// the session screen in one column. The dots have no order, so there is no
// next one here, and the dot does not say where its conversation broke, so it
// opens at its beginning. A dot with a topic offers that topic's page.

export default function MapTranscript({
  projectId,
  lens,
  point,
  group,
  meta,
  onClose,
  onOpenTopic,
}) {
  useEffect(preloadReading, []);
  // The screen asks for it as well: here only its topic is looked at.
  const { data } = useQuery({
    ...readingQuery(projectId, point.id, lens),
    enabled: false,
  });
  const topic = data?.topic ?? null;
  const grouped = useMemo(
    () => ({ name: topic?.name || group.topic.name, lens: lens || "want" }),
    [topic?.name, group.topic.name, lens],
  );
  const more =
    topic?.id && onOpenTopic
      ? [
          {
            id: "topic",
            text: `Open ${topic.name || "topic"}`,
            onClick: () => onOpenTopic(topic, point.id),
          },
        ]
      : [];
  return (
    <ConversationReader
      open
      onClose={onClose}
      projectId={projectId}
      unit={unitOf(meta.unit_label?.one)}
      rowData={{ session_id: String(point.id) }}
      topic={grouped}
      labels={meta.outcome_labels}
      // Every dot of the map was read.
      awaitsReading
      more={more}
      width="narrow"
    />
  );
}

MapTranscript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string,
  point: PropTypes.object.isRequired,
  group: PropTypes.object.isRequired,
  meta: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  // Opens the dot's topic page at this conversation; left out where the
  // page is the topic's own.
  onOpenTopic: PropTypes.func,
};
