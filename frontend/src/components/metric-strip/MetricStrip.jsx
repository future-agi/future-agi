import React from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import { STATUS_ROLES } from "src/utils/runStatus";
import { dsRadius, dsTypography } from "src/theme/ds-tokens";

// Adapted from Vel 05a5f9f77a. Actual result measures only, never navigation
// counts or object facts. Missing values are a dash, not a fabricated zero.
const DELTA = {
  better: "status.success.fg",
  worse: "status.danger.fg",
  flat: "text.tertiary",
};

const hintColor = (m) =>
  m.hintRole ? `status.${m.hintRole}.fg` : "text.tertiary";

// One dense cell: label, figure, change and hint on one line, for a strip that sits
// above a list and shouldn't push it down.
function DenseCell({ m }) {
  return (
    <Tooltip
      title={m.tooltip || ""}
      disableHoverListener={!m.tooltip}
      placement="top-start"
      arrow
    >
      <Box
        sx={{ display: "flex", alignItems: "baseline", gap: 1, minWidth: 0 }}
      >
        <Typography
          noWrap
          sx={{ typography: "s1", color: "text.tertiary", flexShrink: 0 }}
        >
          {m.label}
        </Typography>
        <Typography
          sx={{
            typography: "subtitle1",
            fontWeight: "fontWeightSemiBold",
            color: "text.primary",
            fontVariantNumeric: "tabular-nums",
            flexShrink: 0,
          }}
        >
          {m.value ?? "—"}
        </Typography>
        {m.change != null && (
          <Typography
            sx={{
              typography: "s1",
              fontWeight: "fontWeightMedium",
              flexShrink: 0,
              color: DELTA[m.trend] || "text.tertiary",
            }}
          >
            {m.change}
          </Typography>
        )}
        {m.hint && (
          <Typography
            noWrap
            sx={{ typography: "s1", color: hintColor(m), minWidth: 0 }}
          >
            {m.hint}
          </Typography>
        )}
      </Box>
    </Tooltip>
  );
}
DenseCell.propTypes = { m: PropTypes.object.isRequired };

// With `wrap` the strip goes two to a row on small screens and keeps each
// line to one line, ending in an ellipsis.
export default function MetricStrip({
  items,
  wrap = false,
  dense = false,
  sx,
}) {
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
            px: dense ? 1.5 : 2,
            py: dense ? 1 : 1.5,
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
          {dense ? (
            <DenseCell m={item} />
          ) : (
            <>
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
                    fontSize: 12,
                    lineHeight: "16px",
                    color: "text.tertiary",
                  }}
                >
                  {item.label}
                </Typography>
              </Tooltip>
              <Typography
                component="dd"
                noWrap={wrap}
                sx={{
                  ...dsTypography.metric_lg,
                  fontSize: 20,
                  lineHeight: "28px",
                  fontWeight: 600,
                  m: 0,
                  mt: 0.5,
                  color: "text.primary",
                  fontVariantNumeric: "tabular-nums",
                  overflowWrap: "anywhere",
                }}
              >
                {item.value ?? "—"}
              </Typography>
              {item.change != null && (
                <Typography
                  sx={{
                    ...dsTypography.caption,
                    fontSize: 12,
                    fontWeight: 500,
                    color: DELTA[item.trend] || "text.tertiary",
                  }}
                >
                  {item.change}
                  {item.trend ? ` (${item.trend})` : ""}
                </Typography>
              )}
              {item.hint && (
                <Typography
                  noWrap={wrap}
                  sx={{
                    ...dsTypography.caption,
                    fontSize: 12,
                    lineHeight: "16px",
                    color: item.hintRole
                      ? `status.${item.hintRole}.fg`
                      : "text.tertiary",
                  }}
                >
                  {item.hint}
                </Typography>
              )}
            </>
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
    }),
  ).isRequired,
  wrap: PropTypes.bool,
  // One line per cell (label, figure, change, hint).
  dense: PropTypes.bool,
  sx: PropTypes.object,
};
