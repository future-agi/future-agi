/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useTheme } from "@mui/material/styles";

import { dsRadius, dsSize } from "src/theme/ds-tokens";
import { statusColors } from "src/utils/runStatus";

import { UNDELETED, healthLabel, isBusy, statusLabel } from "../lib/format";
import { HOST_ONLY_STATUS } from "../lib/reach";

const STATUS_ROLE = {
  live: "success",
  failed: "danger",
  queued: "neutral",
  building: "info",
  deploying: "info",
  superseded: "neutral",
  [UNDELETED]: "danger",
};

const HEALTH_ROLE = {
  ok: "success",
  starting: "info",
  draining: "warning",
  unavailable: "danger",
  unreachable: "neutral",
};

export const pill = {
  display: "inline-flex",
  alignItems: "center",
  gap: 0.75,
  height: dsSize.badge.md,
  px: 0.75,
  borderRadius: `${dsRadius.sm}px`,
  border: "1px solid",
  borderColor: "divider",
  typography: "s2",
  fontWeight: 500,
  color: "text.primary",
  whiteSpace: "nowrap",
  bgcolor: "background.muted",
};

function Dot({ tone, pulse }) {
  return (
    <Box
      component="span"
      sx={{
        width: 6,
        height: 6,
        flexShrink: 0,
        borderRadius: "50%",
        bgcolor: tone,
        ...(pulse && {
          "@keyframes deployPulse": {
            "0%, 100%": { opacity: 1 },
            "50%": { opacity: 0.35 },
          },
          animation: "deployPulse 1.4s ease-in-out infinite",
          "@media (prefers-reduced-motion: reduce)": { animation: "none" },
        }),
      }}
    />
  );
}

Dot.propTypes = { tone: PropTypes.string, pulse: PropTypes.bool };

/**
 * Queued, Building, Deploying, Live, Failed or Superseded, with a dot. A live
 * deployment only this host can reach says "Running on this host" instead of
 * "Live" (`hostOnly`, lib/reach.js). A deployment with a `stopped` record
 * says "Stopped" whatever its status, one with a `suspended` record (`paused`)
 * "Paused", or "Updating" while it is being paused or started again (the raw
 * status stays in `data-status`). `label` and `role` replace the status word
 * where it alone would be wrong (listStatusOf). `wrap` breaks a long one into
 * lines where the place is narrow; it is cut off without it.
 */
export function StatusChip({
  status,
  testId = "deployment-status",
  hostOnly,
  stopped,
  paused,
  label: ownLabel,
  role: ownRole,
  wrap,
}) {
  const theme = useTheme();
  const isStopped = Boolean(stopped);
  const isPaused = Boolean(paused) && !isStopped && !isBusy(status);
  const off = isStopped || isPaused;
  const local = hostOnly === true && status === "live" && !off && !ownLabel;
  const label =
    ownLabel ||
    (local ? HOST_ONLY_STATUS : statusLabel(status, { stopped, paused }));
  const role = ownRole || (off ? "neutral" : STATUS_ROLE[status] || "neutral");
  const colors = statusColors(theme, role);
  return (
    <Box
      component="span"
      sx={{
        ...pill,
        bgcolor: colors.bg,
        color: colors.fg,
        borderColor: colors.border,
        maxWidth: "100%",
        overflow: "hidden",
        ...(wrap && {
          height: "auto",
          minHeight: dsSize.badge.md,
          whiteSpace: "normal",
        }),
      }}
      data-testid={testId}
      data-status={status}
      {...(isStopped ? { "data-stopped": "true" } : {})}
      {...(isPaused ? { "data-paused": "true" } : {})}
      {...(local ? { "data-reach": "deployment-host" } : {})}
    >
      <Dot tone={colors.solid} pulse={!off && isBusy(status)} />
      <Box
        component="span"
        title={label}
        sx={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" }}
      >
        {label}
      </Box>
    </Box>
  );
}

StatusChip.propTypes = {
  status: PropTypes.string,
  testId: PropTypes.string,
  hostOnly: PropTypes.bool,
  stopped: PropTypes.object,
  paused: PropTypes.object,
  label: PropTypes.string,
  role: PropTypes.string,
  wrap: PropTypes.bool,
};

export function HealthChip({ status }) {
  const theme = useTheme();
  const role = HEALTH_ROLE[status] || "neutral";
  const colors = statusColors(theme, role);
  return (
    <Box
      component="span"
      sx={{
        ...pill,
        bgcolor: colors.bg,
        color: colors.fg,
        borderColor: colors.border,
      }}
      data-testid="deployment-health"
      data-health={status}
    >
      <Dot tone={colors.solid} />
      {healthLabel(status)}
    </Box>
  );
}

HealthChip.propTypes = { status: PropTypes.string };

/** A muted tag such as "Revision 2" or "Studio off". */
export function QuietTag({ children, testId }) {
  return (
    <Box
      component="span"
      data-testid={testId}
      sx={{
        ...pill,
        color: "text.secondary",
        bgcolor: "background.subtle",
        borderColor: "divider",
      }}
    >
      {children}
    </Box>
  );
}

QuietTag.propTypes = { children: PropTypes.node, testId: PropTypes.string };
