import React from "react";
import PropTypes from "prop-types";
import { Grid, Box } from "@mui/material";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import Conversation from "../SessionsView/Conversation";
import { resolveSessionTurnFields } from "../SessionsView/sessionTurnFields";
import TraceCardRightSection from "../SessionsView/TraceCardRightSection";

const ShowTrace = ({
  traceId,
  human,
  ai,
  systemMetrics,
  evaluationMetrics,
  contentUnavailable,
  activeSessionId,
  onTraceClick,
  turnFields,
}) => {
  // `human` / `ai` are only the stored preview for the listed sides.
  const showUnavailable =
    Array.isArray(contentUnavailable) && contentUnavailable.length > 0;

  return (
    <Grid
      container
      spacing={0}
      onClick={() => onTraceClick?.(traceId)}
      sx={{
        marginTop: "2px",
        border: "1px solid",
        borderRadius: "8px",
        borderColor: "border.default",
        cursor: onTraceClick ? "pointer" : "default",
        minHeight: "440px",
        height: "440px",
        width: "100%",
        minWidth: 0,
        overflow: "hidden",
        ...(onTraceClick && {
          transition: "border-color 0.2s",
          "&:hover": { borderColor: "border.hover" },
        }),
      }}
    >
      {/* Left Section */}
      <Grid
        item
        xs={8}
        sx={{
          height: "440px",
          maxHeight: "440px",
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          minWidth: 0,
          overflow: "hidden",
          borderTopLeftRadius: "8px",
          borderBottomLeftRadius: "8px",
          position: "relative",
          backgroundColor: "background.paper",
          // paddingY: 4,
          borderRight: "1px solid",
          borderColor: "divider",
        }}
      >
        {showUnavailable && (
          <Box
            sx={{
              position: "absolute",
              top: 0,
              left: 0,
              p: 1,
              zIndex: 1,
            }}
          >
            {/* Solid backing: the warning chip tint is translucent in dark
                mode, so scrolled conversation text would show through. */}
            <Box
              sx={{
                display: "inline-flex",
                bgcolor: "background.paper",
                borderRadius: "4px",
              }}
            >
              <ContentUnavailableChip
                sides={contentUnavailable}
                subject="trace"
              />
            </Box>
          </Box>
        )}
        <Conversation
          activeSessionId={activeSessionId}
          human={human}
          ai={ai}
          contentUnavailable={contentUnavailable}
          fields={
            turnFields === undefined
              ? undefined
              : resolveSessionTurnFields(
                  { input: human, output: ai },
                  turnFields,
                )
          }
        />
      </Grid>

      {/* Right Section */}
      <Grid
        item
        xs={4}
        sx={{
          backgroundColor: "background.paper",
          minWidth: 0,
          overflow: "hidden",
        }}
      >
        <Box>
          <TraceCardRightSection
            traceId={traceId}
            systemMetrics={systemMetrics}
            turnFields={turnFields}
            evaluationMetrics={evaluationMetrics}
          />
        </Box>
      </Grid>
    </Grid>
  );
};

ShowTrace.propTypes = {
  traceId: PropTypes.string.isRequired,
  human: PropTypes.any,
  ai: PropTypes.any,
  turnFields: PropTypes.array,
  systemMetrics: PropTypes.object,
  evaluationMetrics: PropTypes.object,
  contentUnavailable: PropTypes.arrayOf(PropTypes.string),
  activeSessionId: PropTypes.string,
  onTraceClick: PropTypes.func,
};

export default ShowTrace;
