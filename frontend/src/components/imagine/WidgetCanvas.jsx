import React, { useMemo, useCallback } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import WidgetRenderer from "./WidgetRenderer";
import { resolveBindings } from "./resolveBindings";
import useDynamicAnalysis, { runAnalysis } from "./useDynamicAnalysis";
import useImagineStore, { analysisKey } from "./useImagineStore";

const DEFAULT_ROW_HEIGHT = 260;

/**
 * Grid canvas that renders multiple widgets from config.
 * Uses CSS Grid with 12 columns — each widget specifies position.
 *
 * Widgets with `dataBinding` are resolved against the current traceData,
 * making saved views dynamic across traces.
 *
 * `savedViewId` is this canvas's own saved view (null when not saved yet):
 * analysis runs and is cached under it, never under another drawer's view.
 */
export default function WidgetCanvas({
  widgets,
  traceData,
  emptyState,
  traceId,
  projectId,
  savedViewId,
  onSaveView,
  // Rerun drops the shown analysis first, so it is not offered to somebody
  // whose new one the server refuses.
  canRerun = true,
}) {
  // Cache lookup function for dynamic analysis widgets
  const analysisCache = useImagineStore((s) => s.analysisCache);
  const getAnalysisCache = useMemo(
    () =>
      traceId && savedViewId
        ? (widgetId) =>
            analysisCache[analysisKey(savedViewId, traceId, widgetId)]
              ?.content || null
        : null,
    [savedViewId, traceId, analysisCache],
  );

  // What a view that is not saved yet is showing, to match Falcon's summaries.
  const draftSource = useMemo(
    () => (savedViewId ? null : { traceId, projectId }),
    [savedViewId, traceId, projectId],
  );

  // Resolve data bindings — converts dataBinding → config using live trace data
  const resolvedWidgets = useMemo(
    () => resolveBindings(widgets, traceData, getAnalysisCache, draftSource),
    [widgets, traceData, getAnalysisCache, draftSource],
  );

  // Run and poll analysis for this canvas's saved view
  useDynamicAnalysis(resolvedWidgets, traceData, {
    traceId,
    projectId,
    savedViewId,
  });

  // Handler for the "Rerun" button on dynamic widgets
  const handleRunAnalysis = useCallback(
    (widget) => runAnalysis(widget, { traceId, projectId, savedViewId }),
    [traceId, projectId, savedViewId],
  );

  if (!resolvedWidgets?.length) {
    return (
      emptyState || (
        <Box
          sx={{
            height: "100%",
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            justifyContent: "center",
            gap: 1.5,
            color: "text.disabled",
            px: 3,
          }}
        >
          <Iconify
            icon="solar:stars-minimalistic-linear"
            width={43}
            sx={{ opacity: 0.3 }}
          />
          <Typography fontSize={11} fontWeight={500} color="text.secondary">
            Describe what you want to visualize
          </Typography>
          <Typography
            fontSize={11}
            color="text.secondary"
            textAlign="center"
            maxWidth={320}
          >
            AI will analyze your trace data and build interactive
            visualizations
          </Typography>
        </Box>
      )
    );
  }

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(12, 1fr)",
        gridAutoRows: `minmax(${DEFAULT_ROW_HEIGHT}px, auto)`,
        gap: 1.5,
        p: 1.5,
        overflow: "auto",
        height: "100%",
      }}
    >
      {resolvedWidgets.map((widget) => {
        const pos = widget.position || {};
        const colStart = (pos.col ?? 0) + 1;
        const colSpan = pos.colSpan ?? 12;

        return (
          <Box
            key={widget.id}
            sx={{
              gridColumn: `${colStart} / span ${colSpan}`,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.paper",
              overflow: "hidden",
              minHeight: 0,
              display: "flex",
              flexDirection: "column",
              transition: "border-color 150ms",
              "&:hover": {
                borderColor: "border.hover",
              },
            }}
          >
            {/* The widget read a side that holds only a preview; its config
                shows the unavailable value in its place, never the preview. */}
            {widget.contentUnavailable?.length > 0 && (
              <Box sx={{ flexShrink: 0, px: 1.5, pt: 1 }}>
                <ContentUnavailableChip
                  sides={widget.contentUnavailable}
                  previewShown={false}
                />
              </Box>
            )}
            <WidgetRenderer
              widget={widget}
              traceData={traceData}
              onRunAnalysis={
                savedViewId && canRerun ? handleRunAnalysis : undefined
              }
              onSaveView={!savedViewId ? onSaveView : undefined}
            />
          </Box>
        );
      })}
    </Box>
  );
}

WidgetCanvas.propTypes = {
  widgets: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      type: PropTypes.string.isRequired,
    }),
  ),
  traceData: PropTypes.object,
  emptyState: PropTypes.node,
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  savedViewId: PropTypes.string,
  onSaveView: PropTypes.func,
  canRerun: PropTypes.bool,
};
