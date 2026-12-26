import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { Link as RouterLink } from "react-router-dom";

import Section from "src/components/section";
import { paths } from "src/routes/paths";
import { OMEGA_PRODUCT, PRODUCT_STATUS } from "src/sections/omega/shell/rollout";
import { useOmegaProductStatus } from "src/sections/omega/shell/useOmegaProducts";

import { useDeploymentHealth } from "../api/queries";
import AccessTokenNotice from "../components/AccessTokenNotice";
import CopyField from "../components/CopyField";
import DeployIcon from "../components/DeployIcon";
import ObserveCard from "../components/ObserveCard";
import OpenInStudio from "../components/OpenInStudio";
import { HealthChip, StatusChip } from "../components/StatusChip";
import {
  absoluteTime,
  actionLabel,
  isBusy,
  liveRevisionOf,
  relativeTime,
  shortDigest,
} from "../lib/format";
import {
  HOST_ONLY_STATUS,
  hostOnlyNote,
  isHostOnly,
  opensStudioPage,
} from "../lib/reach";
import { isStopped, stoppedLine } from "./actions/actionCopy";
import CanaryDeckBar from "./CanaryDeckBar";
import LivePlaygroundPanel from "./LivePlaygroundPanel";

export function Card({ title, action, children, testId }) {
  return (
    <Section
      variant="panel"
      title={title}
      actions={action}
      data-testid={testId}
    >
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.25,
          minWidth: 0,
        }}
      >
        {children}
      </Box>
    </Section>
  );
}

Card.propTypes = {
  title: PropTypes.node,
  action: PropTypes.node,
  children: PropTypes.node,
  testId: PropTypes.string,
};

export function Fact({ label, children }) {
  return (
    <Box
      sx={{
        display: "flex",
        justifyContent: "space-between",
        gap: 2,
        minWidth: 0,
      }}
    >
      <Typography typography="s2" color="text.secondary" sx={{ flexShrink: 0 }}>
        {label}
      </Typography>
      <Typography
        component="div"
        typography="s2"
        color="text.primary"
        sx={{ textAlign: "right", minWidth: 0, overflowWrap: "anywhere" }}
      >
        {children}
      </Typography>
    </Box>
  );
}

Fact.propTypes = { label: PropTypes.node, children: PropTypes.node };

function formatLatencyMs(value) {
  if (!Number.isFinite(value)) return "—";
  if (value >= 1000) return `${(value / 1000).toFixed(2)} s`;
  return `${Math.round(value)} ms`;
}

function formatErrorRate(value) {
  if (!Number.isFinite(value)) return "—";
  const pct = value > 1 ? value : value * 100;
  return `${pct.toFixed(1)}%`;
}

function HealthCard({ deployment }) {
  const health = useDeploymentHealth(
    deployment.id,
    Boolean(deployment.liveRevision),
  );
  const probe = health.data?.health ?? deployment.health;
  const restarts =
    probe?.restarts ??
    probe?.restartCount ??
    probe?.restart_count ??
    deployment.restarts ??
    null;
  const p95LatencyMs =
    probe?.p95LatencyMs ??
    probe?.p95_latency_ms ??
    probe?.latencyP95Ms ??
    deployment.p95LatencyMs ??
    null;
  const errorRate =
    probe?.errorRate ??
    probe?.error_rate ??
    deployment.errorRate ??
    null;
  return (
    <Card
      title="Health"
      testId="health-card"
      action={
        deployment.liveRevision ? (
          <Button
            size="small"
            color="inherit"
            onClick={() => health.refetch()}
            disabled={health.isFetching}
            startIcon={<DeployIcon name="refresh" size={14} />}
          >
            Check
          </Button>
        ) : null
      }
    >
      {probe ? (
        <>
          <Box>
            <HealthChip status={probe.status} />
          </Box>
          <Fact label="Endpoint">
            GET /health{probe.httpStatus ? ` → ${probe.httpStatus}` : ""}
          </Fact>
          {probe.revision && (
            <Fact label="Answered as">Revision {probe.revision}</Fact>
          )}
          <Fact label="Checked">{relativeTime(probe.checkedAt)}</Fact>
          <Fact label="Restarts">
            <Box component="span" data-testid="health-restarts">
              {Number.isFinite(restarts) ? String(restarts) : "—"}
            </Box>
          </Fact>
          <Fact label="p95 latency">
            <Box component="span" data-testid="health-p95-latency">
              {formatLatencyMs(p95LatencyMs)}
            </Box>
          </Fact>
          <Fact label="Error rate">
            <Box component="span" data-testid="health-error-rate">
              {formatErrorRate(errorRate)}
            </Box>
          </Fact>
        </>
      ) : (
        <Typography typography="s2" color="text.secondary">
          Nothing is serving yet, so there is nothing to check.
        </Typography>
      )}
    </Card>
  );
}

HealthCard.propTypes = { deployment: PropTypes.object.isRequired };

export default function OverviewTab({ deployment }) {
  const live = liveRevisionOf(deployment);
  const operation = deployment.operation;
  const consoleStatus = useOmegaProductStatus(OMEGA_PRODUCT.CONSOLE);
  const consoleAdmitted = consoleStatus === PRODUCT_STATUS.ADMITTED;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <AccessTokenNotice id={deployment.id} />
      <CanaryDeckBar deployment={deployment} />
      <Card
        title="Endpoint"
        testId="endpoint-card"
        action={
          consoleAdmitted ? (
            <Button
              component={RouterLink}
              to={paths.dashboard.console.root}
              size="small"
              variant="outlined"
              color="inherit"
              startIcon={<DeployIcon name="external" size={14} />}
              data-testid="open-console"
            >
              Open Console
            </Button>
          ) : null
        }
      >
        {deployment.url ? (
          <>
            <CopyField
              value={deployment.url}
              label="deployment URL"
              testId="overview-url"
            />
            <Typography typography="s2" color="text.secondary">
              Serves the project&apos;s Studio API at /studio/v1 and its health
              at /health. Calls need the access token.
            </Typography>
            {isHostOnly(deployment) && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="endpoint-reach"
                data-reach="deployment-host"
              >
                {HOST_ONLY_STATUS}: {hostOnlyNote(deployment)}
              </Typography>
            )}
            {isStopped(deployment) && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="endpoint-stopped"
              >
                Stopped: requests to this URL are refused until it is resumed.
              </Typography>
            )}
            <OpenInStudio deployment={deployment} />
          </>
        ) : (
          <Typography typography="s2" color="text.secondary">
            The URL appears once a revision is live.
          </Typography>
        )}
      </Card>
      <ObserveCard deployment={deployment} />
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "repeat(3, minmax(0, 1fr))" },
          gap: 2,
        }}
      >
        <Card title="Live revision" testId="live-revision-card">
          {live ? (
            <>
              <Fact label="Revision">{live.revision}</Fact>
              <Fact label="Live since">
                {absoluteTime(live.liveAt || live.createdAt)}
              </Fact>
              <Fact label="Bundle">
                {live.bundle.files} files ·{" "}
                <Box component="span" sx={{ fontFamily: "monospace" }}>
                  {shortDigest(live.bundle.sha256)}
                </Box>
              </Fact>
              {(live.studio || opensStudioPage(deployment)) && (
                <Fact label="Studio page">
                  {!live.studio
                    ? "Off"
                    : opensStudioPage(deployment)
                      ? "Served"
                      : "On, but nobody can open it at this address"}
                </Fact>
              )}
            </>
          ) : (
            <Typography typography="s2" color="text.secondary">
              No revision is live.
            </Typography>
          )}
        </Card>
        <HealthCard deployment={deployment} />
        <Card title="Latest operation" testId="operation-card">
          {operation ? (
            <>
              <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                <StatusChip
                  status={operation.status}
                  testId="operation-status"
                />
                <Typography typography="s2" color="text.secondary">
                  {actionLabel(operation.action)} · revision{" "}
                  {operation.revision}
                </Typography>
              </Box>
              {operation.message && (
                <Typography
                  typography="s2"
                  color={
                    operation.status === "failed"
                      ? "error.main"
                      : "text.secondary"
                  }
                >
                  {operation.message}
                </Typography>
              )}
              <Fact label={isBusy(operation.status) ? "Started" : "Finished"}>
                {relativeTime(operation.endedAt || operation.startedAt)}
              </Fact>
              {isStopped(deployment) && deployment.stopped && (
                <>
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    data-testid="operation-stopped-by"
                  >
                    {stoppedLine(deployment.stopped)}
                  </Typography>
                  {deployment.stopped.reason && (
                    <Typography
                      typography="s2"
                      color="text.secondary"
                      data-testid="operation-stopped-reason"
                    >
                      {`Reason: ${deployment.stopped.reason}`}
                    </Typography>
                  )}
                </>
              )}
            </>
          ) : (
            <Typography typography="s2" color="text.secondary">
              No operation yet.
            </Typography>
          )}
        </Card>
      </Box>
      <LivePlaygroundPanel deployment={deployment} />
    </Box>
  );
}

OverviewTab.propTypes = { deployment: PropTypes.object.isRequired };
