import PropTypes from "prop-types";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { Box, ButtonBase, Tooltip, Typography } from "@mui/material";
import { OVERVIEW_COPY } from "./overview.constants";

// A group heading: 13/500 sentence case.
export function GroupHeading({ children }) {
  return (
    <Typography
      sx={{
        typography: "s3",
        fontWeight: 500,
        color: "text.secondary",
        mb: 1,
      }}
    >
      {children}
    </Typography>
  );
}
GroupHeading.propTypes = { children: PropTypes.node };

// A single read-only fact in the strip under the title: a muted label over a
// value. Verbatim from the designer's OverviewPanel Fact.
export function Fact({ label, value, color, tooltip, mono = false }) {
  const valueNode = (
    <Typography
      noWrap
      tabIndex={tooltip ? 0 : undefined}
      sx={{
        typography: "s1",
        fontWeight: "fontWeightMedium",
        color: color || "text.primary",
        ...(mono && {
          fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
        }),
      }}
    >
      {value}
    </Typography>
  );
  return (
    <Box sx={{ minWidth: 0 }}>
      <OverflowTooltip title={label}>
        <Typography noWrap sx={{ typography: "s3", color: "text.subtitle" }}>
          {label}
        </Typography>
      </OverflowTooltip>
      {tooltip ? (
        <Tooltip arrow title={tooltip}>
          {valueNode}
        </Tooltip>
      ) : (
        <OverflowTooltip title={value}>{valueNode}</OverflowTooltip>
      )}
    </Box>
  );
}
Fact.propTypes = {
  label: PropTypes.string,
  value: PropTypes.node,
  color: PropTypes.string,
  tooltip: PropTypes.node,
  mono: PropTypes.bool,
};

// "+N more" that opens the rest in place, then "Show fewer" to close it again.
export function MoreToggle({ open, count, onToggle, sx }) {
  return (
    <ButtonBase
      aria-expanded={open}
      onClick={onToggle}
      sx={{
        font: "inherit",
        verticalAlign: "baseline",
        color: "text.secondary",
        textDecoration: "underline",
        textDecorationStyle: "dotted",
        borderRadius: 0.5,
        "&:hover": { color: "text.primary" },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "primary.main",
          outlineOffset: 2,
        },
        ...sx,
      }}
    >
      {open ? OVERVIEW_COPY.showFewer : OVERVIEW_COPY.moreNames(count)}
    </ButtonBase>
  );
}
MoreToggle.propTypes = {
  open: PropTypes.bool.isRequired,
  count: PropTypes.number.isRequired,
  onToggle: PropTypes.func.isRequired,
  sx: PropTypes.object,
};
