import React from "react";
import PropTypes from "prop-types";
import SideDrawer from "src/components/side-drawer";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import useVerdicts from "src/sections/projects/TracesDrawer/reading/useVerdicts";
import ConversationReader from "../../conversation/ConversationReader";
import { useTranscript } from "../api/topicSessionsApi";

// A dot read in full over the map, with its group's panel left open behind:
// the same reader as on the topic page, in one column. The dots have no
// order, so there is no next one here. A dot with a topic offers that
// topic's page.

const READER_WIDTH = 480;

export default function MapTranscript({
  projectId,
  lens,
  point,
  group,
  meta,
  onClose,
  onOpenTopic,
}) {
  const query = useTranscript(projectId, point.id, lens);
  const one = meta.unit_label?.one ?? "session";
  // A conversation with no stored transcript is a 404: nothing to retry.
  const gone =
    query.isError &&
    Number(query.error?.statusCode ?? query.error?.response?.status) === 404;
  const data = query.isError ? null : query.data;
  const topic = data?.topic ?? null;
  const { verdict } = useVerdicts({
    projectId,
    topicId: topic?.id,
    lens: lens || "want",
    id: point.id,
    data,
    at: query.dataUpdatedAt,
    can: useCanStartRuns(),
  });
  let status = "loading";
  if (gone) status = "gone";
  else if (query.isError) status = "failed";
  else if (data) status = "ready";
  // An answer with nothing in it is one that is gone too.
  else if (!query.isLoading) status = "gone";
  const actions =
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
    <SideDrawer
      open
      onClose={onClose}
      PaperProps={{
        "aria-labelledby": "reader-title",
        "aria-describedby": "reader-why reader-state",
        sx: { p: 0 },
      }}
    >
      <ConversationReader
        id={String(point.id)}
        status={status}
        data={data}
        verdict={verdict}
        message={query.error?.message}
        one={one}
        labels={meta.outcome_labels}
        topicName={topic?.name || group.topic.name}
        size={READER_WIDTH}
        actions={actions}
        more={[]}
        onRetry={() => query.refetch()}
        onClose={onClose}
      />
    </SideDrawer>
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
