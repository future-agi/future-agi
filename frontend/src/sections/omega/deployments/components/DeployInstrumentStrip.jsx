import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

function readyReplicasOf(deployment) {
  const ready = Number(
    deployment?.replicas?.ready ??
      deployment?.readyReplicas ??
      deployment?.activeRevision?.readyReplicas,
  );
  return Number.isFinite(ready) && ready > 0 ? ready : 0;
}

function frameworkOf(deployment) {
  const raw =
    deployment?.framework ??
    deployment?.detectedFramework ??
    deployment?.runtime?.framework ??
    deployment?.spec?.framework;
  if (typeof raw !== "string") return "";
  return raw.trim();
}

/**
 * Operational telemetry strip for Deployments driven strictly from live
 * deployment records. Hidden when the deployment list is empty.
 */
export default function DeployInstrumentStrip({ deployments = [] }) {
  const list = Array.isArray(deployments) ? deployments.filter(Boolean) : [];
  if (list.length === 0) return null;

  const liveCount = list.filter(
    (d) => d.status === "live" && !d.stopped,
  ).length;
  const buildingCount = list.filter((d) =>
    ["building", "deploying", "queued"].includes(d.status),
  ).length;
  const stoppedCount = list.filter(
    (d) => d.stopped || d.status === "stopped",
  ).length;

  const totalReadyReplicas = list.reduce(
    (acc, d) => acc + readyReplicasOf(d),
    0,
  );
  const replicaSummary =
    totalReadyReplicas > 0
      ? `${totalReadyReplicas} ready ${totalReadyReplicas === 1 ? "replica" : "replicas"} across ${list.length} ${list.length === 1 ? "deployment" : "deployments"}`
      : `${list.length} ${list.length === 1 ? "deployment" : "deployments"} in workspace`;

  const activeCanaryRows = list.filter(
    (d) => d?.canary && d.canary.status === "active",
  );
  const activeCanaries = activeCanaryRows.length;
  const canaryPcts = activeCanaryRows
    .map((d) => Number(d.canary.trafficPct))
    .filter((pct) => Number.isFinite(pct) && pct > 0);
  const canarySubline =
    activeCanaries > 0 && canaryPcts.length > 0
      ? `Canary traffic split: ${canaryPcts.map((pct) => `${pct}%`).join(", ")}`
      : activeCanaries > 0
        ? "Traffic split active on staged revisions"
        : "Single-revision traffic routing";

  let totalReqPerMin = 0;
  let reportingTrafficCount = 0;
  for (const d of list) {
    const rpm = Number(d?.metrics?.reqPerMin);
    if (Number.isFinite(rpm) && rpm > 0) {
      totalReqPerMin += rpm;
      reportingTrafficCount += 1;
    }
  }
  const trafficSummary =
    totalReqPerMin > 0 ? `${totalReqPerMin.toLocaleString()} req/min` : "—";
  const trafficSubline =
    reportingTrafficCount > 0
      ? `Reported by ${reportingTrafficCount} ${reportingTrafficCount === 1 ? "deployment" : "deployments"}`
      : "No traffic metrics reported";

  const detectedFrameworks = Array.from(
    new Set(list.map(frameworkOf).filter(Boolean)),
  );
  const frameworkSummary =
    detectedFrameworks.length > 0
      ? `${detectedFrameworks.length} ${detectedFrameworks.length === 1 ? "framework" : "frameworks"}`
      : "—";
  const frameworkSubline =
    detectedFrameworks.length > 0
      ? detectedFrameworks.slice(0, 3).join(" · ")
      : "Reported per deployment";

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
          {replicaSummary}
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
          Canaries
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
          {canarySubline}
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
          Request rate
        </Typography>
        <Typography
          typography="s1"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums", mt: 0.5 }}
        >
          {trafficSummary}
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          {trafficSubline}
        </Typography>
      </Box>

      <Box sx={{ px: 2, py: 1.25 }}>
        <Typography typography="s3" color="text.secondary">
          Detected frameworks
        </Typography>
        <Typography typography="s1" fontWeight={600} sx={{ mt: 0.5 }}>
          {frameworkSummary}
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          {frameworkSubline}
        </Typography>
      </Box>
    </Box>
  );
}

DeployInstrumentStrip.propTypes = {
  deployments: PropTypes.array,
};
