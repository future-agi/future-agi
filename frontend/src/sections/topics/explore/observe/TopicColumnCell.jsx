import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Chip, Skeleton, Tooltip, Typography } from "@mui/material";
import { liveTopicHref } from "../live/liveModel";
import {
  pickTopicEntry,
  requestTopic,
  topicUnitIdOf,
  useTopicLookupStore,
} from "./observeTopicColumn";

// One row's cell in the Topic column: its topic as a chip that opens the
// topic, "Other" for a row in no named topic, and a dash for a row Topics
// has not sorted. The chip carries data-topic-chip, so the list's row click
// (which opens the drawer) leaves it alone: AG Grid's own click listener
// runs before React's.

const chipSx = {
  maxWidth: "100%",
  bgcolor: "background.neutral",
  "& .MuiChip-label": {
    px: 0.75,
    overflow: "hidden",
    textOverflow: "ellipsis",
  },
};

export default function TopicColumnCell({
  data,
  projectId,
  list,
  unit,
  filterLens,
}) {
  const unitId = topicUnitIdOf(data, { list, unit });
  const key = `${projectId}:${unitId}`;
  const entries = useTopicLookupStore((state) => state.entries[key]);
  const known = entries !== undefined;
  useEffect(() => {
    if (unitId && !known) requestTopic(projectId, unitId);
  }, [projectId, unitId, known]);
  if (!data) return null;
  if (unitId && !known)
    return (
      <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
        <Skeleton variant="rounded" width={88} height={20} />
      </Box>
    );
  const entry = unitId ? pickTopicEntry(entries, filterLens) : null;
  let content;
  if (entries === null) {
    content = (
      <Tooltip title="Its topic couldn't be read" arrow describeChild>
        <Typography variant="s1" color="text.disabled">
          —
        </Typography>
      </Tooltip>
    );
  } else if (!entry) {
    content = (
      <Tooltip title="Topics hasn't sorted this one yet" arrow describeChild>
        <Typography variant="s1" color="text.disabled">
          —
        </Typography>
      </Tooltip>
    );
  } else if (!entry.topic_id) {
    content = (
      <Tooltip title="In no named topic" arrow describeChild>
        <Chip size="small" label={entry.name || "Other"} sx={chipSx} />
      </Tooltip>
    );
  } else {
    content = (
      <Tooltip title={`Open the topic ${entry.name}`} arrow describeChild>
        <Chip
          size="small"
          clickable
          component={RouterLink}
          to={liveTopicHref(projectId, entry.lens, entry.topic_id)}
          data-topic-chip="topic"
          label={entry.name}
          sx={chipSx}
        />
      </Tooltip>
    );
  }
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        height: "100%",
        minWidth: 0,
      }}
    >
      {content}
    </Box>
  );
}

TopicColumnCell.propTypes = {
  // The list's row (AG Grid's params.data).
  data: PropTypes.object,
  projectId: PropTypes.string.isRequired,
  // "sessions" or "traces": which list the cell sits in.
  list: PropTypes.oneOf(["sessions", "traces"]).isRequired,
  // What Topics counts for the project: "sessions" or "traces".
  unit: PropTypes.oneOf(["sessions", "traces"]),
  // The lens of the list's topic filter, when one is on.
  filterLens: PropTypes.string,
};
