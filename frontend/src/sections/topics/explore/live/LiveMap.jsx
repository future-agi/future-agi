import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import { useLiveRead } from "./liveApi";
import { MapView } from "../ConversationMap";
import { semanticCloud } from "../conversationLayout";
import { findTopics } from "../topicsSort";

// Why there is no map to draw. A layout is asked for only when the sessions
// carry embeddings, so with none asked for there is nothing to lay out yet
// (`reason: "no_vectors"` says so outright). Refresh can't change that.
function mapGap(meta) {
  if (meta?.state === "sorting" || meta?.layout_queued)
    return "Preparing the conversation map…";
  if (meta?.reason === "no_vectors")
    return "No embeddings for these sessions, so the map can't be drawn.";
  if (meta?.state === "no_layout")
    return "No map for these sessions yet. The map is drawn from conversation embeddings, and none have been laid out for this period.";
  return "No mapped examples in this period.";
}

export default function LiveMap({
  scope,
  basic,
  query,
  days,
  onOpen,
  onReview,
  onExample,
  onBack,
}) {
  // Map layout is explicitly limited to the most recent two weeks, even
  // when the table is on a longer window. Label the narrower range.
  const { project_id, lens, end, filters } = scope;
  const period = Math.min(14, Number(days));
  const start = new Date(Date.parse(end) - period * 86400000).toISOString();
  const read = useLiveRead("map", {
    project_id,
    lens,
    start,
    end,
    filters,
    max_points: 6000,
  });
  const payload = read.data,
    meta = payload?.meta;
  // Each mapped session already carries its own cross-lens assignments.
  // Read only a small map for the behaviour names. Its independent sample
  // must never add, remove, or supply evidence for any of these sessions.
  const hasLinks = Boolean(
    !basic &&
      !read.isError &&
      meta?.state === "ok" &&
      payload.points?.some(
        (p) => p.matches !== false && p.links?.did && p.links.did !== "other",
      ),
  );
  const actions = useLiveRead(
    "map",
    { project_id, lens: "did", start, end, filters, max_points: 100 },
    hasLinks,
  );
  const behaviours =
    hasLinks && !actions.isError && actions.data?.meta?.state === "ok"
      ? actions.data.clusters
      : undefined;
  const model = useMemo(
    () => semanticCloud(payload, period, basic, behaviours),
    [payload, period, basic, behaviours],
  );
  const shown = useMemo(
    () =>
      findTopics(
        model.groups.map((g) => g.topic),
        query,
      ),
    [model, query],
  );
  const back = onBack && (
    <Button size="small" color="inherit" onClick={onBack}>
      Back to topics
    </Button>
  );
  const mapActions = (refresh) => (
    <Stack direction="row" alignItems="center" gap={0.5}>
      {refresh && (
        <Button size="small" color="inherit" onClick={() => read.refetch()}>
          Refresh
        </Button>
      )}
      {back}
    </Stack>
  );
  if (read.isLoading)
    return <Skeleton aria-label="Loading map" height={410} variant="rounded" />;
  if (read.isError)
    return (
      <Alert severity="warning" action={mapActions(true)}>
        The map could not load.
      </Alert>
    );
  if (meta?.state !== "ok" || !model.total) {
    const preparing = meta?.state === "sorting" || meta?.layout_queued;
    return (
      <Alert severity="info" action={mapActions(preparing)}>
        {mapGap(meta)}
      </Alert>
    );
  }
  return (
    <Stack gap={1.5}>
      <Stack direction="row" alignItems="center" flexWrap="wrap" gap={2}>
        <Typography variant="s1" color="text.secondary">
          Embedding map · Past {period} {period === 1 ? "day" : "days"}
        </Typography>
        {meta?.caption && <Typography variant="s1">{meta.caption}</Typography>}
        {meta?.filter_note && (
          <Box sx={{ typography: "s1", color: "text.secondary" }}>
            {meta.filter_note}
          </Box>
        )}
        {back && <Box sx={{ ml: "auto" }}>{back}</Box>}
      </Stack>
      <MapView
        key={JSON.stringify([
          project_id,
          lens,
          filters,
          payload.layout_version,
        ])}
        model={model}
        shown={shown}
        onOpenTopic={(topic) => (topic.emerging ? onReview() : onOpen(topic))}
        onOpenExample={onExample}
        // The project's recorded releases in the map's days, on its
        // scrubber.
        releasesOf={{ projectId: project_id, start, end }}
      />
    </Stack>
  );
}
LiveMap.propTypes = {
  basic: PropTypes.bool,
  scope: PropTypes.object.isRequired,
  query: PropTypes.string,
  days: PropTypes.string.isRequired,
  onOpen: PropTypes.func.isRequired,
  onReview: PropTypes.func.isRequired,
  onExample: PropTypes.func.isRequired,
  // Leaves the map for the topic list, as every other Explore view can.
  onBack: PropTypes.func,
};
