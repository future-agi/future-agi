import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";

// Direction and severity are separate. A lower latency is good, a lower
// span count is neutral. Only the change gets a colour.
export default function WhyDelta({ change, worse = null }) {
  const tone =
    worse === true
      ? { bgcolor: "status.danger.bg", color: "status.danger.fg" }
      : worse === false
        ? { bgcolor: "status.success.bg", color: "status.success.fg" }
        : { bgcolor: "background.muted", color: "text.secondary" };
  return (
    <Box
      component="span"
      sx={{
        ...tone,
        px: 0.75,
        borderRadius: "4px",
        display: "inline-block",
        fontVariantNumeric: "tabular-nums",
        whiteSpace: "nowrap",
        fontWeight: 500,
        lineHeight: "18px",
      }}
    >
      {change}
    </Box>
  );
}

WhyDelta.propTypes = {
  change: PropTypes.string.isRequired,
  worse: PropTypes.bool,
};
