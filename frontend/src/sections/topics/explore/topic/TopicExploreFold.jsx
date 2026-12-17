import React, { Suspense, lazy, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Skeleton, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { followIntoView } from "./followIntoView";
import TopicPairGrid from "./TopicPairGrid";

// "› Explore this topic": the Explore views for this topic only, folded to
// one line under the page. Open, it shows what moved this topic (one step
// per sub-topic), one group or two together (two attributes crossed), and
// whether the evals noticed. It opens by itself when an Explore view sent
// someone here; from Evals vs users it scrolls to "Did your evals notice?"
// and outlines it for a moment.

const LiveInsights = lazy(() => import("../live/LiveInsights"));
const OUTLINE_MS = 2400;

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
    <Suspense fallback={<Skeleton variant="rounded" height={200} />}>
      <LiveInsights
        scope={topicScope}
        measure={measure}
        view={name}
        onOpen={onOpenTopic}
      />
    </Suspense>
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
              width={14}
            />
          }
        >
          Explore this topic
        </Button>
      </Box>
      {open && (
        <>
          {view("moved")}
          {axes.length >= 2 && (
            <TopicPairGrid
              scope={scope}
              topicId={topicId}
              axes={axes.slice(0, 2)}
              units={units}
            />
          )}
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
