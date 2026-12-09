import PropTypes from "prop-types";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { Box, Tooltip, Typography } from "@mui/material";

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
