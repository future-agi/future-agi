import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import { Box, Skeleton, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useLiveRead } from "../live/liveApi";
import { MapView } from "../ConversationMap";
import { semanticCloud } from "../conversationLayout";
import { panel, titleStyle } from "../TopicAttention";

const DAY = 86400000;

/**
 * "Map of this topic": the topic's dots by subtopic, its failing part
 * ringed and named, and up to three nearest topics faded around it. A
 * topic with no dots yet says the map follows once it is sorted; with no
 * map for the project the section is left out.
 */
export default function TopicMap({
  projectId,
  lens,
  topicId,
  range,
  sorting = false,
}) {
  const navigate = useNavigate();
  const { search } = useLocation();
  // A nearby topic's panel opens that topic's page, in the same scope.
  const openTopic = (topic) => {
    const id = topic.topic_id || topic.id;
    if (!id || id === topicId) return;
    const page = paths.dashboard.insightsHub.topic(projectId, lens, id);
    navigate(`${page}${search}`);
  };
  const end = range.end;
  const start = new Date(Date.parse(end) - 14 * DAY).toISOString();
  const read = useLiveRead(
    "map",
    {
      project_id: projectId,
      lens,
      start,
      end,
      topic_id: topicId,
      filters: range.filters,
      max_points: 3000,
    },
    lens !== "did",
  );
  const payload = read.data;
  const model = useMemo(() => semanticCloud(payload, 7), [payload]);
  if (lens === "did" || read.isError) return null;
  const meta = payload?.meta ?? {};
  // A project with no map (nothing laid out) leaves the section out, and so
  // does a topic the map has no dots for unless it is still being sorted.
  if (!read.isLoading && !["ok", "sorting"].includes(meta.state)) return null;
  const unit = meta.unit_label?.many ?? "sessions";
  const drawn = model.groups.some(
    (g) => g.topic.topic_id === topicId || g.topic.id === topicId,
  );
  if (!read.isLoading && !drawn && !sorting && meta.state === "ok") return null;
  return (
    <Box component="section" aria-label="Map of this topic" sx={{ ...panel }}>
      <Box sx={{ px: 2, pt: 2, pb: 1 }}>
        <Typography component="h3" sx={titleStyle}>
          Map of this topic
        </Typography>
        <Typography variant="s1" color="text.secondary">
          Each dot ≈ {formatCount(meta.sessions_per_point ?? 1)} {unit}. Similar{" "}
          {unit} sit together; the failing part is pulled out.
        </Typography>
      </Box>
      {read.isLoading ? (
        <Skeleton variant="rounded" height={360} aria-label="Loading map" />
      ) : drawn && meta.state === "ok" ? (
        <MapView
          model={model}
          shown={model.groups.map((g) => g.topic)}
          projectId={projectId}
          size="topic"
          topicId={topicId}
          onOpenTopic={openTopic}
        />
      ) : (
        <Typography
          variant="s1"
          color="text.secondary"
          sx={{ px: 2, pb: 2 }}
          role="status"
        >
          Map appears when this topic finishes sorting
        </Typography>
      )}
    </Box>
  );
}

TopicMap.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  topicId: PropTypes.string.isRequired,
  range: PropTypes.object.isRequired,
  // The topic is still being sorted: its map follows.
  sorting: PropTypes.bool,
};
