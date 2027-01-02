import React from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import { dsRadius } from "src/theme/ds-tokens";

// The run's figures with each label, figure and change on one line, so the strip sits
// above the tabs without pushing them down.
export default function RlMetricLine({ items }) {
  return (
    <Box
      component="dl"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "1fr",
          sm: `repeat(${items.length}, minmax(0, 1fr))`,
        },
        m: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.lg}px`,
      }}
    >
      {items.map((item) => (
        <Box
          key={item.label}
          sx={{
            display: "flex",
            alignItems: "baseline",
            gap: 1,
            minWidth: 0,
            px: 1.5,
            py: 1,
            "&:not(:first-of-type)": {
              borderStyle: "solid",
              borderColor: "divider",
              borderWidth: { xs: "1px 0 0", sm: "0 0 0 1px" },
            },
          }}
        >
          <Typography
            component="dt"
            noWrap
            sx={{ typography: "s1", color: "text.tertiary", flexShrink: 0 }}
          >
            {item.tip ? (
              <Tooltip arrow title={item.tip}>
                <Box component="span">{item.label}</Box>
              </Tooltip>
            ) : (
              item.label
            )}
          </Typography>
          <Typography
            component="dd"
            sx={{
              m: 0,
              typography: "subtitle1",
              fontWeight: "fontWeightSemiBold",
              color: "text.primary",
              fontVariantNumeric: "tabular-nums",
              flexShrink: 0,
            }}
          >
            {item.value ?? "—"}
          </Typography>
          {item.change && (
            <Typography
              sx={{
                typography: "s1",
                fontWeight: "fontWeightMedium",
                color: "text.tertiary",
                flexShrink: 0,
              }}
            >
              {item.change}
            </Typography>
          )}
        </Box>
      ))}
    </Box>
  );
}
RlMetricLine.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      // What the figure counts, on the label's hover.
      tip: PropTypes.string,
      value: PropTypes.node,
      change: PropTypes.node,
    }),
  ).isRequired,
};
