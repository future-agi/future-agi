import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { isBusy } from "../lib/format";
import { deleteFailureOf } from "../lib/holdState";

function readyReplicasOf(deployment) {
  const ready = Number(
    deployment?.replicas?.ready ??
      deployment?.readyReplicas ??
      deployment?.activeRevision?.readyReplicas,
  );
  return Number.isFinite(ready) && ready > 0 ? ready : 0;
}

function frameworkNames(frameworks) {
  if (!Array.isArray(frameworks)) return [];
  return Array.from(
    new Set(
      frameworks
        .filter((name) => typeof name === "string")
        .map((name) => name.trim())
        .filter(Boolean),
    ),
  );
}

/**
 * Operational telemetry strip for Deployments driven strictly from live
 * deployment records. Hidden when the deployment list is empty. A tile or
 * line shows only what the server reported: no routing strategy without a
 * reported canary split, and no framework tile unless the install reports
 * the frameworks it can deploy (`deployableFrameworks`); a framework on a
 * deployment record is not that fact.
 */
export default function DeployInstrumentStrip({
  deployments = [],
  deployableFrameworks,
}) {
  const list = Array.isArray(deployments) ? deployments.filter(Boolean) : [];
  if (list.length === 0) return null;

  // A delete that stopped half way left it behind: nobody can count on it.
  const kept = list.filter((d) => !deleteFailureOf(d));
  const undeletedCount = list.length - kept.length;
  const liveCount = kept.filter(
    (d) => d.status === "live" && !d.stopped && !d.suspended,
  ).length;
  const buildingCount = kept.filter((d) =>
    ["building", "deploying", "queued"].includes(d.status),
  ).length;
  const stoppedCount = kept.filter(
    (d) => d.stopped || d.status === "stopped",
  ).length;
  const pausedCount = kept.filter(
    (d) => d.suspended && !d.stopped && !isBusy(d.status),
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
    canaryPcts.length > 0
      ? `Canary traffic split: ${canaryPcts.map((pct) => `${pct}%`).join(", ")}`
      : null;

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

  const frameworks = frameworkNames(deployableFrameworks);
  const showFrameworks = frameworks.length > 0;
  const tileCount = showFrameworks ? 4 : 3;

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
          md: `repeat(${tileCount}, minmax(0, 1fr))`,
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
          {pausedCount > 0 && ` · ${pausedCount} paused`}
          {undeletedCount > 0 && ` · ${undeletedCount} not fully deleted`}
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
        {canarySubline && (
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{ mt: 0.25 }}
            data-testid="deploy-instrument-routing"
          >
            {canarySubline}
          </Typography>
        )}
      </Box>

      <Box
        sx={{
          px: 2,
          py: 1.25,
          borderRight: showFrameworks ? "1px solid" : "none",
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

      {showFrameworks && (
        <Box
          sx={{ px: 2, py: 1.25 }}
          data-testid="deploy-instrument-frameworks"
        >
          <Typography typography="s3" color="text.secondary">
            Deployable frameworks
          </Typography>
          <Typography typography="s1" fontWeight={600} sx={{ mt: 0.5 }}>
            {`${frameworks.length} ${frameworks.length === 1 ? "framework" : "frameworks"}`}
          </Typography>
          <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
            {frameworks.join(" · ")}
          </Typography>
        </Box>
      )}
    </Box>
  );
}

DeployInstrumentStrip.propTypes = {
  deployments: PropTypes.array,
  deployableFrameworks: PropTypes.arrayOf(PropTypes.string),
};
