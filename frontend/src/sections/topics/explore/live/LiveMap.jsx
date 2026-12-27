import React, { useEffect, useMemo, useRef } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { useLiveRead } from "./liveApi";
import { mapReadParams } from "./liveModel";
import { MapView } from "../ConversationMap";
import { semanticCloud } from "../conversationLayout";
import { findTopics } from "../topicsSort";

// Why there is no map to draw. A layout is asked for only when the sessions
// carry embeddings, so with none asked for there is nothing to lay out yet
// (`reason: "no_vectors"` says so outright). Refresh can't change that.
// An emerging cluster's suggestion, so Review opens on its card.
const reviewIdOf = (topic) => topic.emerging?.review_id ?? null;

function mapGap(meta) {
  // A grouping still sorting says how far it has got.
  if (meta?.state === "sorting") {
    const pct = Number.isFinite(meta.sorting_pct)
      ? ` · ${Math.round(meta.sorting_pct * 100)}%`
      : "";
    return `Map appears when this grouping finishes sorting${pct}`;
  }
  if (meta?.layout_queued) return "Preparing the conversation map…";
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
  lens: grouping,
  others = "",
  slots,
  onSettings,
  canWrite,
  onNavigate,
  onLens,
  onWhy,
  baseline = null,
  onBaseline,
  onCounts,
}) {
  // Map layout is explicitly limited to the most recent two weeks, even
  // when the table is on a longer window. Label the narrower range.
  const { project_id, end, filters } = scope;
  // The map's grouping: Group by's, or the map-only "What the AI did".
  const lens = grouping ?? scope.lens;
  const period = Math.min(14, Number(days));
  const mapParams = mapReadParams({
    projectId: project_id,
    lens,
    end,
    days,
    filters,
  });
  const { start } = mapParams;
  const read = useLiveRead("map", mapParams);
  const payload = read.data,
    meta = payload?.meta;
  // The week's count and, under filters, how many match, for the hub's
  // status ("758 of 55.3k sessions"); none while the map has no count.
  const all = meta?.state === "ok" ? meta.total : undefined;
  const matched = meta?.state === "ok" ? meta.matched : undefined;
  useEffect(() => {
    if (!onCounts) return;
    onCounts(
      Number.isFinite(all)
        ? { all, matched: Number.isFinite(matched) ? matched : undefined }
        : null,
    );
  }, [all, matched, onCounts]);
  // Each mapped session already carries its own cross-lens assignments.
  // Read only a small map for the behaviour names. Its independent sample
  // must never add, remove, or supply evidence for any of these sessions.
  // On the map of what the AI did, its own groups name them.
  const hasLinks = Boolean(
    !basic &&
      lens !== "did" &&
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
  let behaviours;
  if (lens === "did" && meta?.state === "ok") behaviours = payload.clusters;
  else if (hasLinks && !actions.isError && actions.data?.meta?.state === "ok")
    behaviours = actions.data.clusters;
  const model = useMemo(
    () => semanticCloud(payload, period, basic, behaviours),
    [payload, period, basic, behaviours],
  );
  // Each topic's main measure this week against the last, and whether why
  // it moved can be explained, as the Topics list reads them (the same
  // read, so it is shared), for a group panel. What the AI did has no
  // topics of its own.
  const overview = useLiveRead(
    "overview",
    { ...scope, lens, sort: "sessions", with_why: Boolean(onWhy) },
    !basic && lens !== "did" && Boolean(scope.measure),
  );
  const readings = useMemo(() => {
    const read = overview.data;
    if (!read?.measure) return null;
    const comparison = read.compare?.label ?? null;
    return new Map(
      (read.topics ?? []).map((t) => [
        t.id,
        {
          reading: t.measure,
          measure: read.measure,
          comparison,
          why: t.why ?? null,
        },
      ]),
    );
  }, [overview.data]);
  const shown = useMemo(
    () =>
      findTopics(
        model.groups.map((g) => g.topic),
        query,
      ),
    [model, query],
  );
  // Another grouping keeps the last map on screen while it loads, so its
  // dots can fly to their new groups.
  const drawable = meta?.state === "ok" && model.total > 0;
  const last = useRef(null);
  useEffect(() => {
    if (drawable) last.current = { project_id, lens, model, shown };
  });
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
  const held =
    read.isLoading && last.current?.project_id === project_id
      ? last.current
      : null;
  if (read.isLoading && !held)
    return (
      <Box
        sx={{
          height: 410,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Typography variant="s1" color="text.secondary" role="status">
          Map appears when the map data loads
        </Typography>
      </Box>
    );
  if (read.isError)
    return (
      <Alert severity="warning" action={mapActions(true)}>
        The map could not be drawn.
      </Alert>
    );
  if (!held && (meta?.state !== "ok" || !model.total)) {
    const preparing = meta?.state === "sorting" || meta?.layout_queued;
    return (
      <Alert severity="info" action={mapActions(preparing)}>
        {mapGap(meta)}
      </Alert>
    );
  }
  const drawn = held ?? { model, shown };
  // The page knows which grouping its other views are on; the server's own
  // line can't name it.
  const mapOnly =
    lens === "did" && others
      ? `What the AI did is on the map only. The other views stay on ${others}.`
      : null;
  const caption = held ? null : mapOnly ?? meta?.caption;
  return (
    <Stack gap={1.5}>
      {(caption || meta?.filter_note || held) && (
        <Stack direction="row" alignItems="center" flexWrap="wrap" gap={2}>
          {caption && <Typography variant="s1">{caption}</Typography>}
          {held && (
            <Typography variant="s1" color="text.secondary" role="status">
              {held.lens === lens
                ? "Updating the map…"
                : "Loading the new grouping…"}
            </Typography>
          )}
          {meta?.filter_note && (
            <Box sx={{ typography: "s1", color: "text.secondary" }}>
              {meta.filter_note}
            </Box>
          )}
        </Stack>
      )}
      <MapView
        // A filter only fades dots: the map keeps its view and its labels
        // keep their sides. Another project starts afresh.
        key={project_id}
        model={drawn.model}
        shown={drawn.shown}
        slots={slots}
        projectId={project_id}
        canWrite={canWrite}
        onSettings={onSettings}
        onOpenTopic={(topic) =>
          topic.emerging ? onReview(reviewIdOf(topic)) : onOpen(topic)
        }
        onOpenExample={onExample}
        onNavigate={onNavigate}
        onLens={onLens}
        onWhy={onWhy}
        readings={readings}
        range={{ start: scope.start, end, filters }}
        // The project's recorded releases in the map's days, on its
        // scrubber.
        releasesOf={{ projectId: project_id, start, end }}
        baseline={baseline}
        onBaseline={onBaseline}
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
  // Gets the map's count ({all, matched}), or null while it has none.
  onCounts: PropTypes.func,
  // "did": the map-only What the AI did, picked from Group by on the map.
  lens: PropTypes.string,
  // The grouping of the page's other views, by name.
  others: PropTypes.string,
  // The hub's toolbar row ({lead, end}): the map's controls go there.
  slots: PropTypes.object,
  onSettings: PropTypes.func,
  canWrite: PropTypes.bool,
  // Opens a page: Ask, Reports and Observe from a group or a selection.
  onNavigate: PropTypes.func,
  // Switches Group by ("did" for What the AI did).
  onLens: PropTypes.func,
  // Why a topic is different (shown only where it can answer).
  onWhy: PropTypes.func,
  // The hub's Compare ("release:<id>": the map compares with the week
  // before that release).
  baseline: PropTypes.string,
  // Sets the hub's Compare from the map's own ("release:<id>", or
  // "prev7" for last week).
  onBaseline: PropTypes.func,
};
