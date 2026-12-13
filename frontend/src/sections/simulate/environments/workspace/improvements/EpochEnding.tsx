import type { ReactNode } from "react";
import { Box, Stack, Typography } from "@mui/material";

import StatusBadge from "src/components/status-badge";
import { LogExcerpt } from "src/sections/simulate/components/logs";

interface EpochEndingProps {
  // "Epoch 5 · Stopped": the badge.
  label: string;
  // Red only when a must-pass scenario broke.
  danger?: boolean;
  sentence: ReactNode;
  // "Spent 1,234 credits before it stopped."
  spent?: string;
  // The ending's one primary button, or nothing when there is no way on.
  primary?: ReactNode;
  // Sandbox log for an infrastructure-failed epoch: shows the error excerpt.
  fixLog?: Record<string, unknown> | null;
  onOpenLogs?: () => void;
  diagnosis?: ReactNode;
  children?: ReactNode;
}

// The design's EpochEnding: how an epoch that shipped nothing ended, in one
// layout for every ending. The status word (neutral; red only when a must-pass
// scenario broke), one sentence on what happened, what it spent, and its one
// way on. Anything the ending needs below goes in as children.
export default function EpochEnding({
  label,
  danger = false,
  sentence,
  spent,
  primary,
  fixLog = null,
  onOpenLogs,
  diagnosis,
  children,
}: EpochEndingProps) {
  return (
    <Box
      data-testid="epoch-ending"
      sx={{
        mb: 3,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1.5}
        sx={{ px: 2, py: 1.25 }}
      >
        <Box sx={{ flexShrink: 0, alignSelf: "flex-start", pt: "1px" }}>
          <StatusBadge
            status={danger ? "failed" : "stopped"}
            role={danger ? "danger" : "neutral"}
            variant="badge"
            label={label}
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s1", color: "text.primary" }}>
            {sentence}
          </Typography>
          {spent && (
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
            >
              {spent}
            </Typography>
          )}
        </Box>
        {primary && <Box sx={{ flexShrink: 0 }}>{primary}</Box>}
      </Stack>
      {fixLog && (
        <Box
          sx={{
            px: 2,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <LogExcerpt log={fixLog} onViewAll={onOpenLogs} />
        </Box>
      )}
      {diagnosis && (
        <Box
          sx={{
            px: 2,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {diagnosis}
        </Box>
      )}
      {children && (
        <Box
          sx={{
            px: 2,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {children}
        </Box>
      )}
    </Box>
  );
}
