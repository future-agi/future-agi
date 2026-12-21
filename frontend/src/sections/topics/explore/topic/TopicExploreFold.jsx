import React, { Suspense, lazy, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Skeleton, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import AddToDashboardButton from "src/sections/insights-hub/AddToDashboardButton";
import { useLiveRead } from "../live/liveApi";
import { followIntoView } from "./followIntoView";
import { pairAxes } from "./topicPageModel";
import TopicPairGrid from "./TopicPairGrid";

// The views' names, as Dashboards titles them.
const VIEW_TITLES = {
  moved: "What moved this week",
  evals: "Did your evals notice?",
};

// "› Explore this topic": the Explore views for this topic only, folded to
// one line under the page. Open, it shows what moved this topic (one step
// per sub-topic), one group or two together (two attributes crossed), and
// whether the evals noticed. It opens by itself when an Explore view sent
// someone here; from Evals vs users it scrolls to "Did your evals notice?"
// and outlines it for a moment.

const LiveInsights = lazy(() => import("../live/LiveInsights"));
const OUTLINE_MS = 2400;

// "One group, or two together?": the grid crosses the Which groups cards'
// attributes; with fewer than two, the attributes Split by suggests for this
// topic fill in. Drawn only while the fold is open, so a closed fold reads
// nothing.
function PairGrid({ scope, topicId, measure, axes, units }) {
  const suggested = useLiveRead(
    "suggestions",
    {
      project_id: scope.project_id,
      lens: scope.lens,
      measure: measure.id,
      start: scope.start,
      end: scope.end,
      topic_id: topicId,
    },
    axes.length < 2,
  );
  const gridAxes = pairAxes(
    axes,
    suggested.data?.suggested,
    suggested.data?.attributes,
  );
  if (gridAxes.length < 2) return null;
  return (
    <TopicPairGrid
      scope={scope}
      topicId={topicId}
      axes={gridAxes}
      units={units}
    />
  );
}
PairGrid.propTypes = {
  scope: PropTypes.object.isRequired,
  topicId: PropTypes.string.isRequired,
  measure: PropTypes.object.isRequired,
  axes: PropTypes.array.isRequired,
  units: PropTypes.string,
};

export default function TopicExploreFold({
  scope,
  topicId,
  measure,
  axes = [],
  units = "sessions",
  focus = null,
  onOpenTopic,
}) {
  const [open, setOpen] = useState(Boolean(focus));
  const [outlined, setOutlined] = useState(focus === "evals");
  const evals = useRef(null);
  useEffect(() => {
    if (!open || focus !== "evals") return undefined;
    // The outline runs its time once the page has stopped moving, so it is
    // seen where the card ends up.
    let timer = null;
    const stop = followIntoView(evals.current, () => {
      timer = setTimeout(() => setOutlined(false), OUTLINE_MS);
    });
    return () => {
      stop();
      clearTimeout(timer);
    };
  }, [open, focus]);
  const topicScope = { ...scope, topic_id: topicId };
  const view = (name) => (
    <Stack gap={0.5}>
      {/* explore.js:393-394: each view can be added to a dashboard. */}
      <Stack direction="row" justifyContent="flex-end">
        <AddToDashboardButton
          view={`explore:${name}`}
          projectId={scope.project_id}
          params={{
            lens: scope.lens,
            measure: measure.id,
            topic_id: topicId,
          }}
          title={VIEW_TITLES[name]}
        />
      </Stack>
      <Suspense fallback={<Skeleton variant="rounded" height={200} />}>
        <LiveInsights
          scope={topicScope}
          measure={measure}
          view={name}
          onOpen={onOpenTopic}
        />
      </Suspense>
    </Stack>
  );
  return (
    <Stack gap={2} component="section" aria-label="Explore this topic">
      <Box>
        <Button
          size="small"
          variant="text"
          color="inherit"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          startIcon={
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={13}
            />
          }
        >
          Explore this topic
        </Button>
      </Box>
      {open && (
        <>
          {view("moved")}
          <PairGrid
            scope={scope}
            topicId={topicId}
            measure={measure}
            axes={axes}
            units={units}
          />
          <Box
            ref={evals}
            data-testid="topic-explore-evals"
            data-outlined={outlined ? "true" : undefined}
            sx={{
              scrollMarginTop: 12,
              borderRadius: "8px",
              outline: outlined ? "2px solid" : "none",
              outlineColor: "primary.main",
              outlineOffset: 2,
            }}
          >
            {view("evals")}
          </Box>
        </>
      )}
    </Stack>
  );
}
TopicExploreFold.propTypes = {
  // {project_id, lens, measure, start, end, compare, filters}
  scope: PropTypes.object.isRequired,
  topicId: PropTypes.string.isRequired,
  // The page's measure, as the Explore views read it.
  measure: PropTypes.object.isRequired,
  // The attributes the grid opens on (the Which groups cards').
  axes: PropTypes.array,
  units: PropTypes.string,
  // "explore" opens the fold; "evals" also scrolls to the evals view.
  focus: PropTypes.string,
  onOpenTopic: PropTypes.func.isRequired,
};
