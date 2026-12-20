import { Box } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";

// Below sm the date button group wraps inside the screen width, so every
// range (up to 12M) can be tapped and reached with Tab. This is what the
// alert details page always did; the Create Alerts drawer now does it too.
// Pass wrapOnPhone={false} to keep one row that scrolls sideways instead.
// Pass touchTargets to make every wrapped phone range a whole 44px target
// (the Create Alerts wizard). From sm up the strip adds no styles.
export default function AlertDateRangeStrip({
  children,
  wrapOnPhone = true,
  touchTargets = false,
}) {
  return (
    <Box
      sx={(theme) => ({
        [theme.breakpoints.down("sm")]: { overflowX: "auto", maxWidth: "100%" },
      })}
    >
      <Box
        sx={(theme) => ({
          [theme.breakpoints.down("sm")]: {
            width: "max-content",
            "& .MuiButtonGroup-root": {
              // 2px outline + 2px offset, inside both the tracing controls'
              // overflow box and this strip's scroll box.
              p: "4px",
              ...(wrapOnPhone && { flexWrap: "wrap", gap: 0.5 }),
            },
            ...(wrapOnPhone && {
              maxWidth: "100%",
              // Once wrapped, each button needs its own complete outline.
              "&& .MuiButtonGroup-root > .MuiButtonGroup-grouped": {
                flex: "0 0 auto",
                maxWidth: "100%",
                whiteSpace: "normal",
                borderRadius: 1,
                borderColor: "divider",
                margin: 0,
                ...(touchTargets && { minHeight: 44, minWidth: 44 }),
              },
            }),
          },
        })}
      >
        {children}
      </Box>
    </Box>
  );
}

AlertDateRangeStrip.propTypes = {
  children: PropTypes.node,
  wrapOnPhone: PropTypes.bool,
  touchTargets: PropTypes.bool,
};
