import { Box, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import type { NamedSuiteRowSummary } from "src/api/simulate-environments/namedSuites";

export interface SuiteChipProps {
  readonly suite: NamedSuiteRowSummary;
  readonly showVersionTooltip?: boolean;
}

export default function SuiteChip({
  suite,
  showVersionTooltip = false,
}: SuiteChipProps) {
  const chip = (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        height: 22,
        px: 0.75,
        borderRadius: "6px",
        border: "1px solid",
        borderColor: suite.behind_latest ? "status.warning.border" : "divider",
        bgcolor: suite.behind_latest ? "status.warning.bg" : "background.paper",
        typography: "s3",
        color: suite.behind_latest ? "status.warning.fg" : "text.primary",
        maxWidth: "100%",
      }}
    >
      <Iconify
        icon="solar:folder-linear"
        width={12}
        sx={{
          color: suite.behind_latest ? "status.warning.fg" : "text.secondary",
          flexShrink: 0,
        }}
      />
      <Typography
        component="span"
        noWrap
        sx={{ typography: "s3", color: "inherit" }}
      >
        {suite.name}
      </Typography>
    </Box>
  );

  if (!showVersionTooltip) {
    return chip;
  }

  const tooltipTitle = suite.behind_latest
    ? suite.name + " · v" + String(suite.version) + " · newer revision available"
    : suite.name + " · v" + String(suite.version);

  return (
    <Tooltip arrow describeChild title={tooltipTitle}>
      {chip}
    </Tooltip>
  );
}
