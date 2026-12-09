import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

/**
 * Future AGI Instrument Panel status strip for Deployments:
 * hairline-bounded operational telemetry showing live fleet, active eval-gated canaries,
 * AI Gateway 0% BYOK budget notch bar, and multi-framework zero-lock-in coverage.
 */
export default function DeployInstrumentStrip({ deployments = [] }) {
  const liveCount = deployments.filter(
    (d) => d.status === "live" && !d.stopped,
  ).length;
  const buildingCount = deployments.filter((d) =>
    ["building", "deploying", "queued"].includes(d.status),
  ).length;
  const stoppedCount = deployments.filter(
    (d) => d.stopped || d.status === "stopped",
  ).length;
  const activeCanaries = deployments.filter(
    (d) => d?.canary && d.canary.status === "active",
  ).length;
  const totalReqPerMin = deployments.reduce((acc, d) => {
    const rpm = Number(d?.metrics?.reqPerMin);
    return Number.isFinite(rpm) && rpm > 0 ? acc + rpm : acc;
  }, 0);
  const trafficSummary =
    totalReqPerMin > 0
      ? `${totalReqPerMin.toLocaleString()} req/min · 0% BYOK markup`
      : "— · 0% BYOK markup";

  return (
    <Box
      data-testid="deploy-instrument-strip"
      sx={{
        mb: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: "repeat(4, minmax(0, 1fr))",
        },
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          px: 2,
          py: 1.25,
          borderRight: "1px solid",
          borderBottom: { xs: "1px solid", md: "none" },
          borderColor: "divider",
        }}
      >
        <Typography typography="s3" color="text.secondary">
          Serving agents
        </Typography>
        <Typography
          typography="s1"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums", mt: 0.5 }}
        >
          {liveCount} live · {buildingCount} rolling · {stoppedCount} stopped
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          Max 250 replicas · SIGTERM graceful drain
        </Typography>
      </Box>

      <Box
        sx={{
          px: 2,
          py: 1.25,
          borderRight: { md: "1px solid" },
          borderBottom: { xs: "1px solid", md: "none" },
          borderColor: "divider",
        }}
      >
        <Typography typography="s3" color="text.secondary">
          Eval-gated canaries
        </Typography>
        <Typography
          typography="s1"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums", mt: 0.5 }}
        >
          {activeCanaries > 0
            ? `${activeCanaries} active ${activeCanaries === 1 ? "canary" : "canaries"}`
            : "No active canaries"}
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          Progressive 1→5→25→50→100% traffic split
        </Typography>
      </Box>

      <Box
        sx={{
          px: 2,
          py: 1.25,
          borderRight: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography typography="s3" color="text.secondary">
          AI Gateway & storage
        </Typography>
        <Typography
          typography="s1"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums", mt: 0.5 }}
        >
          {trafficSummary}
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          Managed Memory · Postgres · Redis · S3
        </Typography>
      </Box>

      <Box sx={{ px: 2, py: 1.25 }}>
        <Typography typography="s3" color="text.secondary">
          Universal framework runtime
        </Typography>
        <Typography typography="s1" fontWeight={600} sx={{ mt: 0.5 }}>
          13 frameworks · Zero lock-in
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          Auto-exposed /studio/v1 · /mcp · /a2a
        </Typography>
      </Box>
    </Box>
  );
}

DeployInstrumentStrip.propTypes = {
  deployments: PropTypes.array,
};
