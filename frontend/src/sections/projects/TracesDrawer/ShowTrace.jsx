import React from "react";
import PropTypes from "prop-types";
import { Grid, Box } from "@mui/material";
import Conversation from "../SessionsView/Conversation";
import TraceCardRightSection from "../SessionsView/TraceCardRightSection";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";

const ShowTrace = ({
  traceId,
  human,
  ai,
  contentUnavailable,
  systemMetrics,
  evaluationMetrics,
  activeSessionId,
  onTraceClick,
}) => {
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
        {/* The input/output below is only the stored preview */}
        {contentUnavailable?.length > 0 && (
          <Box
            sx={{ position: "absolute", top: 0, left: 0, p: 1, zIndex: 1 }}
          >
            <ContentUnavailableChip sides={contentUnavailable} subject="trace" />
          </Box>
        )}
        <Conversation activeSessionId={activeSessionId} human={human} ai={ai} />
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
            evaluationMetrics={evaluationMetrics}
          />
        </Box>
      </Grid>
    </Grid>
  );
};

ShowTrace.propTypes = {
  traceId: PropTypes.string.isRequired,
  human: PropTypes.string.isRequired,
  ai: PropTypes.string.isRequired,
  contentUnavailable: PropTypes.arrayOf(PropTypes.string),
  systemMetrics: PropTypes.object,
  evaluationMetrics: PropTypes.object,
  activeSessionId: PropTypes.string,
  onTraceClick: PropTypes.func,
};

export default ShowTrace;
