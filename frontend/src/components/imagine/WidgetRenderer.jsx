import React from "react";
import PropTypes from "prop-types";
import { Box, Button, ButtonBase, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import WIDGET_REGISTRY from "./widgets";

/**
 * Renders a single widget from its config.
 * For dynamicAnalysis widgets (the canvas starts the analysis itself):
 *   - Shows skeleton loader while waiting
 *   - Asks to save the view when it is not saved and has no summary
 *   - Shows "Rerun" button in title bar when content is available
 */
export default function WidgetRenderer({
  widget,
  traceData,
  onRunAnalysis,
  onSaveView,
}) {
  const needsAnalysis = widget._needsAnalysis;
  const needsSave = widget._needsSave;
  const hasDynamicAnalysis = !!widget.dynamicAnalysis;
  const Component = WIDGET_REGISTRY[widget.type];

  if (!Component) {
    return (
      <Box
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          color: "text.disabled",
          gap: 1,
        }}
      >
        <Iconify icon="solar:danger-circle-linear" width={22} />
        <Typography fontSize={11}>
          Unknown widget type: {widget.type}
        </Typography>
      </Box>
    );
  }

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
      }}
    >
      {/* Title bar */}
      {(widget.title || hasDynamicAnalysis) && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            px: 1.5,
            py: 0.75,
            flexShrink: 0,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.primary",
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              flex: 1,
            }}
          >
            {widget.title}
          </Typography>

          {/* Dynamic analysis status in title bar */}
          {hasDynamicAnalysis &&
            (needsAnalysis ? (
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.5,
                  flexShrink: 0,
                }}
              >
                <Box
                  sx={{
                    width: 12,
                    height: 12,
                    borderRadius: "50%",
                    border: "2px solid",
                    borderColor: "primary.main",
                    borderTopColor: "transparent",
                    animation: "spin 0.8s linear infinite",
                    "@keyframes spin": { to: { transform: "rotate(360deg)" } },
                  }}
                />
                <Typography
                  sx={{ fontSize: 11, color: "primary.main", fontWeight: 500 }}
                >
                  Running...
                </Typography>
              </Box>
            ) : onRunAnalysis ? (
              // Rerun only on a saved view: analysis needs one
              <ButtonBase
                onClick={() => onRunAnalysis(widget)}
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.25,
                  px: 0.75,
                  py: 0.25,
                  borderRadius: "4px",
                  fontSize: 11,
                  fontWeight: 500,
                  color: "text.secondary",
                  flexShrink: 0,
                  "&:hover": { bgcolor: "action.hover", color: "primary.main" },
                }}
              >
                <Iconify icon="solar:refresh-linear" width={13} />
                Rerun
              </ButtonBase>
            ) : null)}
        </Box>
      )}

      {/* Content area */}
      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
        {needsAnalysis ? (
          /* Skeleton loader while Falcon is analyzing */
          <Box
            sx={{ p: 1.5, display: "flex", flexDirection: "column", gap: 1 }}
          >
            {[0.92, 1, 0.75, 0.88, 0.6, 0.95, 0.45].map((w, i) => (
              <Box
                key={i}
                sx={{
                  height: i === 0 ? 14 : 10,
                  width: `${w * 100}%`,
                  borderRadius: "4px",
                  bgcolor: "action.hover",
                  animation: "pulse 1.5s ease-in-out infinite",
                  animationDelay: `${i * 0.1}s`,
                  "@keyframes pulse": {
                    "0%, 100%": { opacity: 0.4 },
                    "50%": { opacity: 0.8 },
                  },
                }}
              />
            ))}
            <Typography
              sx={{
                fontSize: 11,
                color: "text.disabled",
                mt: 0.5,
                fontStyle: "italic",
              }}
            >
              Analyzing this trace...
            </Typography>
          </Box>
        ) : needsSave ? (
          <EmptyState
            variant="first-run"
            icon="solar:diskette-linear"
            title="Save this view to run this analysis"
            description="Fresh analysis needs a saved view."
            action={
              onSaveView ? (
                <Button size="small" variant="contained" onClick={onSaveView}>
                  Save view
                </Button>
              ) : undefined
            }
            sx={{ pt: 3, pb: 3 }}
          />
        ) : (
          <Component config={widget.config || {}} traceData={traceData} />
        )}
      </Box>
    </Box>
  );
}

WidgetRenderer.propTypes = {
  widget: PropTypes.shape({
    id: PropTypes.string.isRequired,
    type: PropTypes.string.isRequired,
    title: PropTypes.string,
    config: PropTypes.object,
    _needsAnalysis: PropTypes.bool,
    _needsSave: PropTypes.bool,
    dynamicAnalysis: PropTypes.object,
  }).isRequired,
  traceData: PropTypes.object,
  onRunAnalysis: PropTypes.func,
  onSaveView: PropTypes.func,
};
