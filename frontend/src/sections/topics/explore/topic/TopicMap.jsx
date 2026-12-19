import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { paths } from "src/routes/paths";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { errorMessage } from "../api/configApi";
import { useLiveRead } from "../live/liveApi";
import { MapView } from "../ConversationMap";
import { semanticCloud } from "../conversationLayout";
import { panel, titleStyle } from "../TopicAttention";

const DAY = 86400000;
const BUILT_IN = ["want", "short", "feel"];

/** Why the map read failed: the server's words, else that it did not load. */
function mapFailure(error) {
  const said = errorMessage(error, "");
  const reason = said.trim().replace(/[.\s]+$/, "");
  if (reason) return `${reason.charAt(0).toLowerCase()}${reason.slice(1)}.`;
  return "the map data did not load.";
}

/**
 * "Map of this topic", after the topic's conversations: the topic's dots by
 * subtopic, its failing part ringed and named, and up to three nearest
 * topics faded around it. A topic with no dots yet says the map follows
 * once it is sorted; with no map for the project the section is left out.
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
  // The map draws the built-in groupings only.
  const builtIn = BUILT_IN.includes(lens);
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
    builtIn,
  );
  const payload = read.data;
  const model = useMemo(() => semanticCloud(payload, 7), [payload]);
  if (!builtIn) return null;
  // A read that failed says so where the map goes, with why and Refresh.
  if (read.isError)
    return (
      <Stack component="section" aria-label="Map of this topic" spacing={1}>
        <Typography component="h3" sx={{ ...titleStyle, alignSelf: "start" }}>
          Map of this topic
        </Typography>
        <Alert
          severity="warning"
          action={
            <Button
              color="inherit"
              size="small"
              onClick={() => read.refetch()}
            >
              Refresh
            </Button>
          }
        >
          {`The map could not be drawn: ${mapFailure(read.error)}`}
        </Alert>
      </Stack>
    );
  const meta = payload?.meta ?? {};
  // A project with no map (nothing laid out) leaves the section out, and so
  // does a topic the map has no dots for unless it is still being sorted.
  if (!read.isLoading && !["ok", "sorting"].includes(meta.state)) return null;
  const one = meta.unit_label?.one ?? "session";
  const many = meta.unit_label?.many ?? "sessions";
  const spp = meta.sessions_per_point ?? 1;
  let dot = `Each dot is a ${one}`;
  if (spp > 1) dot = `Each dot ≈ ${formatCount(spp)} ${many}`;
  // Drawn when the topic has dots this week (the map's first window).
  const recent = new Set(model.days.slice(-model.window));
  const drawn = model.groups.some(
    (g) =>
      (g.topic.topic_id === topicId || g.topic.id === topicId) &&
      g.points.some((p) => recent.has(p.day)),
  );
  if (!read.isLoading && !drawn && !sorting && meta.state === "ok") return null;
  return (
    <Stack component="section" aria-label="Map of this topic" spacing={1}>
      <Tooltip
        arrow
        describeChild
        placement="top-start"
        title={`${dot}; similar ones sit together. Click a dot to read it.`}
      >
        <Typography
          component="h3"
          sx={{ ...titleStyle, alignSelf: "flex-start" }}
        >
          Map of this topic
        </Typography>
      </Tooltip>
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
          onNavigate={navigate}
          range={{ start, end, filters: range.filters }}
        />
      ) : (
        <Box sx={{ ...panel, px: 2, py: 6, textAlign: "center" }}>
          <Typography variant="s1" color="text.secondary" role="status">
            Map appears when this topic finishes sorting
          </Typography>
        </Box>
      )}
    </Stack>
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
