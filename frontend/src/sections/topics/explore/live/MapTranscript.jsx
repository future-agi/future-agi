import React, { useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/utils";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import TracesDrawer from "src/sections/projects/TracesDrawer/TracesDrawer";
import { unitOf } from "../../conversation/readAhead";
import { readingQuery, transcriptQuery } from "../api/topicSessionsApi";
import useFocusBack, { focusAgain } from "../useFocusBack";

// A dot read in full beside the map, with its group's panel left open behind:
// the session screen in one column. The dots have no order, so there is no
// next one here, and the dot does not say where its conversation broke, so it
// opens at its beginning. A dot with a topic offers that topic's page.

/** How much of the page's right it covers (TracesDrawer's narrow width). */
export const SCREEN_WIDTH = 480;

export default function MapTranscript({
  projectId,
  lens,
  point,
  group,
  meta,
  onClose,
  onOpenTopic,
  focusMap,
}) {
  useEffect(preloadReading, []);
  const id = String(point.id);
  // The sentence of the panel it was opened from has the focus again; a dot
  // is part of the map, which has it then.
  useFocusBack(id, (from) => focusAgain(from) || focusMap?.());
  const unit = unitOf(meta.unit_label?.one);
  // The screen asks for it: here only its topic is looked at.
  const { data } = useQuery({
    ...(unit === "session" ? readingQuery : transcriptQuery)(
      projectId,
      id,
      lens,
    ),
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
  // A run or a call is one trace, and has that one's address.
  const copyTrace = () => {
    const address = `/dashboard/observe/${projectId}/trace/${id}`;
    copyToClipboard(`${window.location.origin}${address}`);
    enqueueSnackbar("Link copied", { variant: "success" });
  };
  return (
    <TracesDrawer
      open
      // The map has the step in the history for it (MapBack).
      addressed
      onClose={onClose}
      projectId={projectId}
      unit={unit}
      rowData={{ session_id: id }}
      copyLink={unit === "session" ? undefined : copyTrace}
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
  // Gives the map the focus, where what opened it is gone.
  focusMap: PropTypes.func,
};
