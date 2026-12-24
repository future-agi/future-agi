import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { deriveDeploymentStatus, lastFailureOf } from "../lib/deploymentStatus";
import { UNDELETED, isBusy } from "../lib/format";
import { mayBeGone } from "../lib/holdState";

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
 * What serves in this workspace, from the deployment records alone. Hidden
 * when the list is empty. The records carry no request counts, so the strip
 * claims none, and no framework tile unless the install reports the
 * frameworks it can deploy (`deployableFrameworks`); a framework on a
 * deployment record is not that fact.
 */
export default function DeployInstrumentStrip({
  deployments = [],
  deployableFrameworks,
}) {
  const list = Array.isArray(deployments) ? deployments.filter(Boolean) : [];
  if (list.length === 0) return null;

  const statuses = list.map((deployment) => deriveDeploymentStatus(deployment));
  const liveCount = statuses.filter((status) => status.isLive).length;
  // One whose revision serves while a change runs counts as live, not twice.
  const buildingCount = list.filter(
    (d, i) => isBusy(d.status) && !statuses[i].isLive && !statuses[i].isStopped,
  ).length;
  const stoppedCount = statuses.filter((status) => status.isStopped).length;
  const failedCount = list.filter(
    (d) => lastFailureOf(d)?.outcome === "failed",
  ).length;
  const pausedCount = list.filter(
    (d, i) => statuses[i].hold === "paused" && !isBusy(d.status),
  ).length;
  const waitingCount = statuses.filter((status) => status.isWaiting).length;
  // One that a new deploy brings back counts as rolling.
  const undeletedCount = list.filter(
    (d, i) =>
      statuses[i].hold === UNDELETED ||
      (!statuses[i].hold && mayBeGone(d) && !isBusy(d.status)),
  ).length;

  const readyReplicas = statuses.reduce(
    (sum, { isLive, replicas }) => sum + (isLive ? replicas.ready || 0 : 0),
    0,
  );
  const deploymentCount = `${list.length} ${list.length === 1 ? "deployment" : "deployments"}`;
  const replicaSummary =
    readyReplicas > 0
      ? `${readyReplicas} ready ${readyReplicas === 1 ? "replica" : "replicas"} across ${deploymentCount}`
      : `${deploymentCount} in workspace`;

  const frameworks = frameworkNames(deployableFrameworks);
  const showFrameworks = frameworks.length > 0;
  const tileCount = showFrameworks ? 3 : 2;

  return (
    <Box
      data-testid="deploy-instrument-strip"
      sx={{
        mb: 2,
        flexShrink: 0,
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
          {pausedCount > 0 ? ` · ${pausedCount} paused` : ""}
          {waitingCount > 0 ? ` · ${waitingCount} waiting to start` : ""}
          {undeletedCount > 0 ? ` · ${undeletedCount} not fully deleted` : ""}
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          {replicaSummary}
        </Typography>
      </Box>

      <Box
        sx={{
          px: 2,
          py: 1.25,
          borderRight: showFrameworks ? { md: "1px solid" } : "none",
          borderBottom: showFrameworks
            ? { xs: "1px solid", md: "none" }
            : "none",
          borderColor: "divider",
        }}
      >
        <Typography typography="s3" color="text.secondary">
          Last change failed
        </Typography>
        <Typography
          typography="s1"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums", mt: 0.5 }}
        >
          {failedCount}
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
          {failedCount > 0 ? "Open one to see the reason" : "Nothing to fix"}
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
