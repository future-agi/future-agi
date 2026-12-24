import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Tooltip, Typography } from "@mui/material";
import { Link } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useFeatureAllowed, CAPABILITY } from "src/hooks/useCapabilities";
import { LAST_DAYS } from "src/sections/topics/why/whatChanged";
import { useWhyExplainerFlag } from "src/sections/topics/why/whyExplainerFlag";
import { useInsightsHub } from "./hubContext";

// The row's tooltip, as the design's template row has it, over the days the
// list covers.
const TEMPLATE_TIP = `Each number that moved in the ${LAST_DAYS} and what led to it`;

// "Why did a number change?" as one more template row: the same spacing,
// icon size and text as the Reports rail's template rows it sits among. Like
// theirs, its hover reaches 8px past the left edge and ends at the right one.
const ROW_SX = {
  display: "flex",
  alignItems: "center",
  gap: 1.25,
  justifyContent: "flex-start",
  px: 1,
  py: 0.75,
  mx: -1,
  mr: 0,
  borderRadius: 1,
  color: "text.primary",
  textAlign: "left",
  "&:hover": { bgcolor: "action.hover" },
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
  },
};

/**
 * The template row that starts a change explanation. With `heading`, it
 * sits under that heading ("Start from a template"), written as the Reports
 * rail writes its own, for a list where no other template row heads it.
 */
export default function ChangeTemplate({ heading = "" }) {
  const { inHub, hasReports, projectId } = useInsightsHub();
  const flag = useWhyExplainerFlag();
  const permission = useFeatureAllowed(CAPABILITY.INSIGHTS);
  if (
    !inHub ||
    !hasReports ||
    !projectId ||
    !flag.enabled ||
    !permission.allowed
  )
    return null;
  // It opens the explainer list, What changed, as the design's
  // template does; the list's own button explains a new number.
  const row = (
    <Tooltip title={TEMPLATE_TIP} placement="right" describeChild arrow>
      <ButtonBase
        component={Link}
        to={paths.dashboard.insightsHub.whyList(projectId)}
        sx={ROW_SX}
      >
        <Iconify
          icon="solar:graph-up-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography variant="body2">Why did a number change?</Typography>
      </ButtonBase>
    </Tooltip>
  );
  if (!heading) return row;
  return (
    <Box>
      <Typography
        variant="caption"
        component="h2"
        sx={{
          display: "block",
          mb: 0.5,
          fontWeight: "fontWeightMedium",
          color: "text.secondary",
          letterSpacing: "0.02em",
        }}
      >
        {heading}
      </Typography>
      {row}
    </Box>
  );
}

ChangeTemplate.propTypes = {
  /** A heading to put the row under, when nothing else heads it. */
  heading: PropTypes.string,
};
