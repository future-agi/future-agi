import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { Link as RouterLink } from "react-router-dom";

import Section from "src/components/section";

import { useDeploymentMetrics, useRecentRuns } from "../api/queries";
import CallExample from "../components/CallExample";
import ObserveCard from "../components/ObserveCard";
import {
  deriveDeploymentStatus,
  formatReplicaSummary,
} from "../lib/deploymentStatus";
import { absoluteTime } from "../lib/format";
import { deploymentPath } from "../lib/links";
import { formatErrors, formatLatency, formatRuns } from "../lib/runMetrics";
import { readScaleContract } from "../lib/scalingTracing";
import LastFailure from "./LastFailure";

const CALLS_NOT_COUNTED = "public_endpoint_off";

/** The last hour of calls as tiles; none when this server cannot count them. */
function callTiles(requests) {
  if (!Number.isFinite(requests?.calls)) return [];
  const failed =
    (requests.client4xx || 0) + (requests.server5xx || 0) + (requests.cut || 0);
  return [
    {
      label: "Calls (last hour)",
      value: formatRuns(requests.calls),
      sub:
        requests.calls === 0
          ? "None in the last hour"
          : "At its public address",
    },
    {
      label: "Response time (p50 / p95)",
      value: requests.calls
        ? `${formatLatency(requests.p50Ms)} / ${formatLatency(requests.p95Ms)}`
        : "—",
      sub: "Last hour",
    },
    {
      label: "Failed calls (last hour)",
      value: requests.calls ? formatErrors(failed, requests.errorRate) : "—",
      sub: "Error code or cut off",
    },
  ];
}

/**
 * The runs of the last hour that failed; no tile when this server does not
 * count runs. The answer to such a call has no error code, so it is not one of
 * the failed calls.
 */
function failedRunsTile(usage) {
  const { total, failed, coveredFrom } = usage?.runs ?? {};
  if (!Number.isFinite(total) || !Number.isFinite(failed)) return [];
  const newestOnly = Date.parse(coveredFrom) > Date.parse(usage.from);
  return [
    {
      label: "Failed runs (last hour)",
      value: total ? formatErrors(failed, failed / total) : "—",
      sub: total
        ? `Of ${newestOnly ? "the newest " : ""}${formatRuns(total)} ${total === 1 ? "run" : "runs"}`
        : "No runs in the last hour",
    },
  ];
}

/** One row of tiles, or two of three. */
const tileColumns = (count) => (count > 5 ? 3 : count);

function Tiles({ tiles }) {
  return (
    <Box
      data-testid="deployment-metrics-grid"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: `repeat(${tileColumns(tiles.length)}, minmax(0, 1fr))`,
        },
        gap: 1.5,
      }}
    >
      {tiles.map((tile) => (
        <Box
          key={tile.label}
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
          }}
        >
          <Typography typography="s3" color="text.secondary" fontWeight={500}>
            {tile.label}
          </Typography>
          <Typography
            typography="m2"
            fontWeight={600}
            sx={{ mt: 0.5, fontVariantNumeric: "tabular-nums" }}
          >
            {tile.value}
          </Typography>
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{ mt: 0.25 }}
            noWrap
          >
            {tile.sub}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

Tiles.propTypes = { tiles: PropTypes.array.isRequired };

/**
 * Restarts of the live revision that the server counted. It sends none when
 * there were none, but also after a full restart, so no count claims nothing.
 */
function restartText(metrics) {
  const count = metrics?.restarts?.count;
  if (!(count > 0)) return "";
  return count === 1 ? "Restarted once" : `Restarted ${count} times`;
}

function replicaNote(replicas, metrics) {
  if (replicas.asleep) return "Starts on the next call";
  return replicas.silent
    ? "No answer to the health check"
    : restartText(metrics);
}

/** The replica limits the server holds for this deployment, and nothing it does not. */
function scaleText({ min, max }) {
  const noun = max === 1 ? "replica" : "replicas";
  return min === max ? `${max} ${noun}.` : `${min} to ${max} ${noun}.`;
}

function ScalingCard({ deployment }) {
  const scale = readScaleContract(deployment);
  if (!scale) return null;
  return (
    <Section
      variant="panel"
      title="Scaling"
      data-testid="deployment-overview-scaling-card"
      actions={
        <Button
          component={RouterLink}
          to={deploymentPath(deployment.id, "settings")}
          size="small"
          variant="outlined"
          color="inherit"
          data-testid="overview-configure-scaling-btn"
        >
          Change
        </Button>
      }
    >
      <Typography typography="s2" color="text.secondary">
        {scaleText(scale)}
      </Typography>
    </Section>
  );
}

ScalingCard.propTypes = { deployment: PropTypes.object.isRequired };

/**
 * The Overview tab. Every figure is one the server reported for this
 * deployment; what it does not report has no tile.
 */
export default function DeploymentOverview({
  deployment,
  healthProbe = null,
  children,
}) {
  const status = deriveDeploymentStatus(deployment, healthProbe);
  const { servingRevision: live, replicas, isLive, isWaiting } = status;
  // One that is down has counted calls too, and the failed ones matter then.
  const metrics = useDeploymentMetrics(deployment.id, isLive || isWaiting);
  const recentRuns = useRecentRuns(deployment.id, isLive || isWaiting);
  const requests = metrics.data?.requests;
  const liveRecord = (deployment.revisions || []).find(
    (item) => item.revision === live,
  );

  const tiles = [
    {
      label: "Live revision",
      value: isLive ? String(live) : "None",
      sub: !isLive
        ? status.label
        : liveRecord?.liveAt
          ? `Since ${absoluteTime(liveRecord.liveAt)}`
          : "Serving",
    },
    ...(isLive && replicas.known
      ? [
          {
            label: "Replicas",
            value: formatReplicaSummary(replicas),
            sub: replicaNote(replicas, metrics.data),
          },
        ]
      : []),
    ...callTiles(requests),
    ...failedRunsTile(recentRuns.data),
  ];

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
      <LastFailure deployment={deployment} healthProbe={healthProbe} />
      <Tiles tiles={tiles} />
      {requests?.available === false &&
        requests.reason === CALLS_NOT_COUNTED && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="calls-not-counted"
          >
            Calls, response times and errors are counted at a public address.
            This server has none set up for deployments.
          </Typography>
        )}
      <CallExample deployment={deployment} />
      <ScalingCard deployment={deployment} />
      <ObserveCard deployment={deployment} />
      {children}
    </Box>
  );
}

DeploymentOverview.propTypes = {
  deployment: PropTypes.object.isRequired,
  healthProbe: PropTypes.object,
  children: PropTypes.node,
};
