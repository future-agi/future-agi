import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha } from "@mui/material/styles";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams } from "react-router-dom";

import { ConfirmDialog } from "src/components/custom-dialog";
import { useDeploymentsApi } from "./api/DeploymentsApiContext";
import { deploymentKeys, useDeployment, useScope } from "./api/queries";
import DeployIcon from "./components/DeployIcon";
import DeploymentErrorState from "./components/DeploymentErrorState";
import DeploymentsFrame from "./components/DeploymentsFrame";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import { QuietTag } from "./components/StatusChip";
import { canRollBackTo } from "./detail/RevisionsTab";
import {
  DeploymentEnvSecretsPane,
  DeploymentLiveLogs,
  DeploymentOverviewMetrics,
  DeploymentRevisionsPane,
  DeploymentTracesPane,
  TestEndpointDialog,
} from "./detail/DeploymentLiveWorkspace";
import {
  DEPLOYMENT_TABS,
  deploymentPath,
  deploymentsPath,
} from "./lib/links";

const TAB_LABELS = {
  overview: "Overview & Metrics",
  logs: "Live Logs",
  revisions: "Revisions",
  runs: "Traces & Runs",
  settings: "Settings & Scaling",
};

const TAB_ORDER = ["overview", "logs", "revisions", "runs", "settings"];

const BACK = { href: deploymentsPath(), label: "Deployments" };
const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

const pendingTitle = (id) => `Deployment · ${id}`;

function normalizeReplicaCounts(deployment) {
  const rawReplicas = deployment?.replicas;
  if (Array.isArray(rawReplicas)) {
    const total = rawReplicas.length;
    const ready =
      typeof deployment?.readyReplicas === "number"
        ? deployment.readyReplicas
        : rawReplicas.filter((r) => {
            const state = String(r?.state || r?.status || "").toLowerCase();
            return (
              state === "live" ||
              state === "ready" ||
              state === "running" ||
              state === "healthy"
            );
          }).length;
    return { ready, total };
  }
  const total =
    typeof rawReplicas === "number" && Number.isFinite(rawReplicas)
      ? rawReplicas
      : typeof deployment?.readyReplicas === "number" &&
          Number.isFinite(deployment.readyReplicas)
        ? deployment.readyReplicas
        : 0;
  const ready =
    typeof deployment?.readyReplicas === "number" &&
    Number.isFinite(deployment.readyReplicas)
      ? deployment.readyReplicas
      : total;
  return { ready, total };
}

function DetailBody({ id, tab }) {
  const navigate = useNavigate();
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const query = useDeployment(id);
  const deployment = query.data;
  const current = DEPLOYMENT_TABS.includes(tab) ? tab : "overview";

  const [testOpen, setTestOpen] = useState(false);
  const [rollbackConfirmOpen, setRollbackConfirmOpen] = useState(false);
  const [copiedUrl, setCopiedUrl] = useState(false);
  const [actionBusy, setActionBusy] = useState("");
  const [actionNotice, setActionNotice] = useState("");
  const [actionError, setActionError] = useState("");

  if (query.isLoading || !deployment) {
    return (
      <DeploymentsFrame
        title={pendingTitle(id)}
        documentTitle="Deployment · Deployments"
        back={BACK}
        testId="omega-tab-deployment-detail"
      >
        {query.isLoading ? (
          <LoadingRows />
        ) : (
          <DeploymentErrorState
            error={query.error}
            onRetry={() => query.refetch()}
          />
        )}
      </DeploymentsFrame>
    );
  }

  const rawStatus = deployment.status ? String(deployment.status).trim() : "";
  const isLive =
    !deployment.stopped && rawStatus.toLowerCase() === "live";
  const healthSignal = String(
    deployment.health?.status || deployment.healthStatus || "",
  )
    .trim()
    .toLowerCase();
  const statusLabel = !isLive
    ? rawStatus || (deployment.stopped ? "Stopped" : "Unknown")
    : healthSignal === "healthy"
      ? "Live · Healthy"
      : healthSignal === "degraded" || healthSignal === "unhealthy"
        ? `Live · ${healthSignal[0].toUpperCase()}${healthSignal.slice(1)}`
        : "Live";
  const { ready: readyReplicas, total: totalReplicas } =
    normalizeReplicaCounts(deployment);
  const endpointUrl =
    typeof deployment.url === "string" && deployment.url.trim()
      ? deployment.url.trim()
      : "";

  const copyUrl = () => {
    if (!endpointUrl) return;
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(endpointUrl).catch(() => {});
    }
    setCopiedUrl(true);
    setTimeout(() => setCopiedUrl(false), 1600);
  };

  const previousRevision =
    (deployment.revisions || []).find(
      (r) => canRollBackTo(deployment, r) && r.revision < deployment.liveRevision,
    )?.revision ?? null;

  const handleRedeploy = async () => {
    setActionBusy("redeploy");
    setActionNotice("");
    setActionError("");
    try {
      await api.redeployLive(deployment.id, {
        summary: "Manual redeploy triggered from Operations Workspace",
      });
      setActionNotice("Zero-downtime redeploy started.");
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: deploymentKeys.one(scope, deployment.id) }),
        queryClient.invalidateQueries({ queryKey: ["deployment-revisions-live", scope, deployment.id] }),
        queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
      ]);
    } catch (err) {
      setActionError(err?.message || "Failed to trigger redeploy.");
    } finally {
      setActionBusy("");
    }
  };

  const handleRollback = async () => {
    if (!previousRevision) return;
    setRollbackConfirmOpen(false);
    setActionBusy("rollback");
    setActionNotice("");
    setActionError("");
    try {
      await api.rollbackLive(
        deployment.id,
        previousRevision,
        "Quick rollback from top bar",
      );
      setActionNotice(`Rolled back live traffic to ${previousRevision}.`);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: deploymentKeys.one(scope, deployment.id) }),
        queryClient.invalidateQueries({ queryKey: ["deployment-revisions-live", scope, deployment.id] }),
        queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
      ]);
    } catch (err) {
      setActionError(err?.message || "Failed to roll back deployment.");
    } finally {
      setActionBusy("");
    }
  };

  const panels = {
    overview: <DeploymentOverviewMetrics deployment={deployment} />,
    logs: <DeploymentLiveLogs deployment={deployment} />,
    revisions: <DeploymentRevisionsPane deployment={deployment} />,
    runs: <DeploymentTracesPane deployment={deployment} />,
    settings: <DeploymentEnvSecretsPane deployment={deployment} />,
  };

  return (
    <DeploymentsFrame
      testId="omega-tab-deployment-detail"
      title={deployment.name}
      documentTitle={`${deployment.name} · Deployments`}
      back={BACK}
      meta={
        <>
          <Chip
            size="small"
            data-testid="deployment-live-status"
            label={statusLabel}
            icon={
              <Box
                component="span"
                sx={{
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  ml: 1,
                  bgcolor: isLive ? "success.main" : "warning.main",
                }}
              />
            }
            sx={(theme) => ({
              fontWeight: 600,
              bgcolor: alpha(
                isLive ? theme.palette.success.main : theme.palette.warning.main,
                0.12,
              ),
              color: isLive ? "success.main" : "warning.main",
            })}
          />
          <QuietTag>{deployment.region || "us-central1"}</QuietTag>
          <QuietTag testId="deployment-replicas">
            {readyReplicas}/{totalReplicas} ready
          </QuietTag>
          <QuietTag testId="live-revision">
            {deployment.liveRevision || deployment.revision || "—"}
          </QuietTag>
          <Box
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.75,
              px: 1,
              py: 0.25,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Typography
              typography="s3"
              sx={{
                fontFamily: endpointUrl ? MONO : undefined,
                color: endpointUrl ? "text.primary" : "text.secondary",
              }}
              data-testid="deployment-endpoint-url"
            >
              {endpointUrl || "No live endpoint URL yet"}
            </Typography>
            {endpointUrl && (
              <Button
                size="small"
                variant="text"
                onClick={copyUrl}
                sx={{ minWidth: 0, py: 0, px: 0.5 }}
                data-testid="deployment-copy-url"
              >
                {copiedUrl ? "Copied" : "Copy"}
              </Button>
            )}
          </Box>
        </>
      }
      action={
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={() => setTestOpen(true)}
            startIcon={<DeployIcon name="rocket" size={15} />}
            data-testid="deployment-test-endpoint-btn"
          >
            Test Endpoint
          </Button>
          <LoadingButton
            size="small"
            variant="outlined"
            color="inherit"
            loading={actionBusy === "redeploy"}
            disabled={Boolean(actionBusy)}
            onClick={handleRedeploy}
            data-testid="deployment-redeploy-btn"
          >
            Redeploy
          </LoadingButton>
          {previousRevision && (
            <LoadingButton
              size="small"
              variant="outlined"
              color="warning"
              loading={actionBusy === "rollback"}
              disabled={Boolean(actionBusy)}
              onClick={() => setRollbackConfirmOpen(true)}
              data-testid="deployment-rollback-btn"
            >
              Rollback
            </LoadingButton>
          )}
        </Box>
      }
    >
      {actionError && (
        <Alert
          severity="error"
          onClose={() => setActionError("")}
          sx={{ mb: 2 }}
        >
          {actionError}
        </Alert>
      )}
      {actionNotice && (
        <Alert
          severity="success"
          onClose={() => setActionNotice("")}
          sx={{ mb: 2 }}
        >
          {actionNotice}
        </Alert>
      )}
      <Box sx={{ borderBottom: "1px solid", borderColor: "divider", mb: 2 }}>
        <Tabs
          value={current}
          onChange={(_, value) =>
            navigate(deploymentPath(deployment.id, value))
          }
          variant="scrollable"
          scrollButtons={false}
          aria-label="Deployment sections"
        >
          {TAB_ORDER.map((key) => (
            <Tab
              key={key}
              value={key}
              label={TAB_LABELS[key]}
              data-testid={`tab-${key}`}
              disableRipple
            />
          ))}
        </Tabs>
      </Box>
      <Box
        role="tabpanel"
        data-testid={`panel-${current}`}
        sx={{ minWidth: 0 }}
      >
        {panels[current]}
      </Box>

      <TestEndpointDialog
        open={testOpen}
        onClose={() => setTestOpen(false)}
        deployment={deployment}
      />

      <ConfirmDialog
        open={rollbackConfirmOpen}
        onClose={() => setRollbackConfirmOpen(false)}
        title="Roll back deployment"
        content={
          previousRevision
            ? `Roll back live traffic for "${deployment.name}" to revision ${previousRevision}?`
            : ""
        }
        action={
          <Button
            variant="contained"
            color="error"
            onClick={handleRollback}
            data-testid="confirm-rollback-btn"
          >
            Roll back
          </Button>
        }
      />
    </DeploymentsFrame>
  );
}

DetailBody.propTypes = {
  id: PropTypes.string.isRequired,
  tab: PropTypes.string,
};

export default function DeploymentDetailPage() {
  const { id, tab } = useParams();
  return (
    <SessionGate
      fallbackFrame={(node) => (
        <DeploymentsFrame
          title={pendingTitle(id)}
          documentTitle="Deployment · Deployments"
          back={BACK}
          testId="omega-tab-deployment-detail"
        >
          {node}
        </DeploymentsFrame>
      )}
    >
      <DetailBody key={id} id={id} tab={tab} />
    </SessionGate>
  );
}
