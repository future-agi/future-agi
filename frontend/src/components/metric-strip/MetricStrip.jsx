import React from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import { STATUS_ROLES } from "src/utils/runStatus";
import { dsRadius, dsTypography } from "src/theme/ds-tokens";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useStockDensity } from "src/theme/stock-density";

// Adapted from Vel 05a5f9f77a. Actual result measures only, never navigation
// counts or object facts. Missing values are a dash, not a fabricated zero.
const DELTA = {
  better: "status.success.fg",
  worse: "status.danger.fg",
  flat: "text.tertiary",
};

// With `wrap` the strip goes two to a row on small screens and keeps each
// line to one line, ending in an ellipsis.
// "sm" is the History tab's lighter strip: 11px labels and hints, 15px figures.
const TEXT = {
  md: {
    label: { fontSize: 11 },
    value: { fontSize: 18, lineHeight: "25px" },
    hint: {},
  },
  sm: {
    label: { fontSize: 10, fontWeight: 500 },
    value: { fontSize: 14, lineHeight: "20px" },
    hint: { fontSize: 10, mt: 0.25 },
  },
};

const TEXT_STOCK = {
  md: {
    label: { fontSize: 12 },
    value: { fontSize: 20, lineHeight: "28px" },
    hint: {},
  },
  sm: {
    label: { fontSize: 11, fontWeight: 500 },
    value: { fontSize: 15, lineHeight: "22px" },
    hint: { fontSize: 11, mt: 0.25 },
  },
};

export default function MetricStrip({ items, wrap = false, size = "md", sx }) {
  const stock = useStockDensity();
  const palette = stock ? TEXT_STOCK : TEXT;
  const text = palette[size] || palette.md;
  if (!items.length) return null;
  return (
    <Box
      component="dl"
      sx={{
        display: "grid",
        gridTemplateColumns: wrap
          ? {
              xs: "repeat(2, minmax(0, 1fr))",
              md: `repeat(${items.length}, minmax(0, 1fr))`,
            }
          : { xs: "1fr", sm: `repeat(${items.length}, minmax(0, 1fr))` },
        m: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.lg}px`,
        // The 1px gaps show the divider colour, so the lines hold in both layouts.
        ...(wrap && { gap: "1px", bgcolor: "divider", overflow: "hidden" }),
        ...sx,
      }}
    >
      {items.map((item, index) => (
        <Box
          key={
            item.key || (typeof item.label === "string" ? item.label : index)
          }
          data-testid={item.testId}
          role={item.onClick ? "button" : undefined}
          tabIndex={item.onClick ? 0 : undefined}
          onClick={item.onClick}
          onKeyDown={
            item.onClick
              ? (event) => {
                  if (
                    event.target === event.currentTarget &&
                    ["Enter", " "].includes(event.key)
                  ) {
                    event.preventDefault();
                    item.onClick(event);
                  }
                }
              : undefined
          }
          sx={{
            ...(item.onClick && {
              cursor: "pointer",
              "&:hover": { bgcolor: "action.hover" },
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "primary.main",
                outlineOffset: -2,
              },
            }),
            px: 2,
            py: 1.5,
            minWidth: 0,
            ...(wrap
              ? { bgcolor: "background.default" }
              : {
                  // Widths only: a `1px solid` shorthand inside a breakpoint
                  // resets the colour to the text colour.
                  "&:not(:first-of-type)": {
                    borderStyle: "solid",
                    borderColor: "divider",
                    borderWidth: { xs: "1px 0 0", sm: "0 0 0 1px" },
                  },
                }),
          }}
        >
          <Tooltip
            title={item.tooltip || ""}
            disableHoverListener={!item.tooltip}
            placement="top-start"
            arrow
          >
            <Typography
              component="dt"
              noWrap={wrap}
              sx={{
                ...dsTypography.caption,
                fontSize: stock ? 12 : 11,
                lineHeight: stock ? "16px" : "14px",
                color: "text.tertiary",
                ...text.label,
              }}
            >
              {item.label}
            </Typography>
          </Tooltip>
          <OverflowTooltip title={item.value}>
            <Typography
              component="dd"
              noWrap={wrap}
              sx={{
                ...dsTypography.metric_lg,
                fontWeight: 600,
                ...text.value,
                ...(item.mono && {
                  fontFamily: "ui-monospace, Menlo, monospace",
                }),
                m: 0,
                mt: 0.5,
                color: "text.primary",
                fontVariantNumeric: "tabular-nums",
                overflowWrap: "anywhere",
              }}
            >
              {item.value ?? "—"}
            </Typography>
          </OverflowTooltip>
          {item.change != null && (
            <Typography
              sx={{
                ...dsTypography.caption,
                fontSize: stock ? 12 : 11,
                fontWeight: 500,
                color: DELTA[item.trend] || "text.tertiary",
              }}
            >
              {item.change}
              {item.trend ? ` (${item.trend})` : ""}
            </Typography>
          )}
          {item.hint && (
            <OverflowTooltip title={item.hint}>
              <Typography
                noWrap={wrap}
                sx={{
                  ...dsTypography.caption,
                  fontSize: stock ? 12 : 11,
                  lineHeight: stock ? "16px" : "14px",
                  color: item.hintRole
                    ? `status.${item.hintRole}.fg`
                    : "text.tertiary",
                  ...text.hint,
                }}
              >
                {item.hint}
              </Typography>
            </OverflowTooltip>
          )}
        </Box>
      ))}
    </Box>
  );
}
MetricStrip.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string,
      testId: PropTypes.string,
      label: PropTypes.node.isRequired,
      value: PropTypes.node,
      change: PropTypes.node,
      trend: PropTypes.oneOf(["better", "worse", "flat"]),
      hint: PropTypes.node,
      hintRole: PropTypes.oneOf(STATUS_ROLES),
      onClick: PropTypes.func,
      tooltip: PropTypes.node,
      // Show the figure in mono, e.g. a version label.
      mono: PropTypes.bool,
    }),
  ).isRequired,
  wrap: PropTypes.bool,
  size: PropTypes.oneOf(["md", "sm"]),
  sx: PropTypes.object,
};
