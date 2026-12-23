import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { useNavigate, useParams } from "react-router-dom";

import { statusColors } from "src/utils/runStatus";
import { useDeploymentsApi } from "./api/DeploymentsApiContext";
import { useDeployment, useDeploymentHealth } from "./api/queries";
import AccessTokenNotice from "./components/AccessTokenNotice";
import DeployIcon from "./components/DeployIcon";
import DeploymentErrorState from "./components/DeploymentErrorState";
import DeploymentsFrame from "./components/DeploymentsFrame";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import StatePanel from "./components/StatePanel";
import { QuietTag } from "./components/StatusChip";
import { RedeployDialog, RollbackDialog } from "./detail/actions";
import HoldNotice from "./detail/manage/HoldNotice";
import ManageMenu from "./detail/manage/ManageMenu";
import { canRollBackTo } from "./detail/RevisionsTab";
import {
  DeploymentEnvSecretsPane,
  DeploymentLiveLogs,
  DeploymentOverviewMetrics,
  DeploymentRevisionsPane,
  DeploymentTracesPane,
  TestEndpointDialog,
} from "./detail/DeploymentLiveWorkspace";
import SettingsTab from "./detail/SettingsTab";
import { forgetAccessToken } from "./lib/accessTokens";
import {
  MISSING_ENDPOINT_URL_COPY,
  deriveDeploymentStatus,
  formatReplicaSummary,
} from "./lib/deploymentStatus";
import { isBusy } from "./lib/format";
import { holdOf } from "./lib/holdState";
import {
  DEPLOYMENT_TABS,
  deploymentPath,
  deploymentsPath,
} from "./lib/links";
import { isDeploymentGone } from "./lib/queryState";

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

function DetailBody({ id, tab }) {
  const navigate = useNavigate();
  const api = useDeploymentsApi();
  const query = useDeployment(id);
  const deployment = query.data;
  const healthQuery = useDeploymentHealth(
    id,
    Boolean(
      deployment?.id &&
        deployment?.liveRevision &&
        !holdOf(deployment) &&
        typeof api?.health === "function",
    ),
  );
  const current = DEPLOYMENT_TABS.includes(tab) ? tab : "overview";

  const [testOpen, setTestOpen] = useState(false);
  const [redeployOpen, setRedeployOpen] = useState(false);
  const [rollbackOpen, setRollbackOpen] = useState(false);
  const [copiedUrl, setCopiedUrl] = useState(false);

  const leave = () => navigate(deploymentsPath());

  // Somebody else deleted it while this page was open.
  const gone = Boolean(deployment) && isDeploymentGone(query.error);
  useEffect(() => {
    if (gone) forgetAccessToken(id);
  }, [gone, id]);

  if (gone) {
    return (
      <DeploymentsFrame
        title={deployment.name}
        documentTitle={`${deployment.name} · Deployments`}
        back={BACK}
        testId="omega-tab-deployment-detail"
      >
        <StatePanel
          testId="deployment-gone"
          icon="trash"
          title={`${deployment.name} is deleted`}
          description="It is gone with its revisions, settings and stored runs. Programs that call it get an error."
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={leave}
            >
              All deployments
            </Button>
          }
        />
      </DeploymentsFrame>
    );
  }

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

  const healthProbe = healthQuery.data ?? null;
  const statusInfo = deriveDeploymentStatus(deployment, healthProbe);
  const { endpointUrl, canTest } = statusInfo;
  const replicaSummary = formatReplicaSummary(statusInfo.replicas);

  const copyUrl = () => {
    if (!endpointUrl) return;
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(endpointUrl).catch(() => {});
    }
    setCopiedUrl(true);
    setTimeout(() => setCopiedUrl(false), 1600);
  };

  const canRedeploy =
    Number.isSafeInteger(deployment.liveRevision) &&
    deployment.liveRevision >= 1 &&
    !holdOf(deployment) &&
    !isBusy(deployment.status);

  const previousRevision =
    (deployment.revisions || []).find(
      (r) => canRollBackTo(deployment, r) && r.revision < deployment.liveRevision,
    ) ?? null;

  const liveRevisionRecord =
    (deployment.revisions || []).find(
      (r) => r.revision === deployment.liveRevision,
    ) ?? null;

  const panels = {
    overview: (
      <DeploymentOverviewMetrics
        deployment={deployment}
        healthProbe={healthProbe}
      />
    ),
    logs: <DeploymentLiveLogs deployment={deployment} />,
    revisions: <DeploymentRevisionsPane deployment={deployment} />,
    runs: <DeploymentTracesPane deployment={deployment} />,
    settings: (
      <>
        <DeploymentEnvSecretsPane deployment={deployment} />
        <SettingsTab deployment={deployment} onDeleted={leave} />
      </>
    ),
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
            data-status-role={statusInfo.role}
            data-health-state={statusInfo.health.state}
            label={statusInfo.label}
            icon={
              <Box
                component="span"
                sx={(theme) => ({
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  ml: 1,
                  bgcolor: statusColors(theme, statusInfo.role).solid,
                })}
              />
            }
            sx={(theme) => {
              const colors = statusColors(theme, statusInfo.role);
              return {
                bgcolor: colors.bg,
                color: colors.fg,
                border: "1px solid",
                borderColor: colors.border,
              };
            }}
          />
          {deployment.region ? <QuietTag>{deployment.region}</QuietTag> : null}
          <QuietTag testId="deployment-replicas">{replicaSummary}</QuietTag>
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
              {endpointUrl || MISSING_ENDPOINT_URL_COPY}
            </Typography>
            <Button
              size="small"
              variant="text"
              disabled={!endpointUrl}
              onClick={copyUrl}
              sx={{ minWidth: 0, py: 0, px: 0.5 }}
              data-testid="deployment-copy-url"
            >
              {copiedUrl ? "Copied" : "Copy"}
            </Button>
          </Box>
        </>
      }
      action={
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canTest}
            onClick={() => setTestOpen(true)}
            startIcon={<DeployIcon name="rocket" size={15} />}
            data-testid="deployment-test-endpoint-btn"
          >
            Test Endpoint
          </Button>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canRedeploy}
            onClick={() => setRedeployOpen(true)}
            data-testid="deployment-redeploy-btn"
          >
            Redeploy
          </Button>
          {previousRevision && (
            <Button
              size="small"
              variant="outlined"
              color="warning"
              onClick={() => setRollbackOpen(true)}
              data-testid="deployment-rollback-btn"
            >
              Rollback
            </Button>
          )}
          <ManageMenu deployment={deployment} onDeleted={leave} />
        </Box>
      }
    >
      <HoldNotice deployment={deployment} onDeleted={leave} />
      <Box sx={{ mb: 2, "&:empty": { display: "none" } }}>
        <AccessTokenNotice id={deployment.id} />
      </Box>
      <Box sx={{ borderBottom: "1px solid", borderColor: "divider", mb: 2 }}>
        <Tabs
          sx={{ boxShadow: "none" }}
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
        healthProbe={healthProbe}
      />

      {redeployOpen && (
        <RedeployDialog
          deployment={deployment}
          onClose={() => setRedeployOpen(false)}
        />
      )}

      {rollbackOpen && previousRevision && (
        <RollbackDialog
          deployment={deployment}
          target={previousRevision}
          liveRevisionRecord={liveRevisionRecord}
          onClose={() => setRollbackOpen(false)}
        />
      )}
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
