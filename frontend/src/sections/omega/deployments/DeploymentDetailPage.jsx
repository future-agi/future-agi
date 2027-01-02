import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { useNavigate, useParams } from "react-router-dom";

import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared";
import { statusColors } from "src/utils/runStatus";
import { copyText } from "../code/clipboard";
import { useCanManageDeployments } from "../code/manageRole";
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
import DeploymentOverview from "./detail/DeploymentOverview";
import LogsTab from "./detail/LogsTab";
import HoldNotice from "./detail/manage/HoldNotice";
import ManageMenu from "./detail/manage/ManageMenu";
import RevisionsTab, { canRollBackTo } from "./detail/RevisionsTab";
import { TestAgentDialog, TestAgentPanel } from "./detail/TestAgent";
import { useTestRun } from "./detail/useTestRun";
import {
  DeploymentEnvSecretsPane,
  DeploymentTracesPane,
} from "./detail/DeploymentLiveWorkspace";
import SettingsTab from "./detail/SettingsTab";
import { forgetAccessToken } from "./lib/accessTokens";
import {
  MISSING_ENDPOINT_URL_COPY,
  NO_ENDPOINT_URL_NOW_COPY,
  deriveDeploymentStatus,
  formatReplicaSummary,
} from "./lib/deploymentStatus";
import { UNDELETED, isBusy } from "./lib/format";
import { holdOf, mayBeGone } from "./lib/holdState";
import { DEPLOYMENT_TABS, deploymentPath, deploymentsPath } from "./lib/links";
import { isDeploymentGone } from "./lib/queryState";

const TAB_LABELS = {
  overview: "Overview & Metrics",
  logs: "Logs",
  revisions: "Revisions",
  runs: "Traces & Runs",
  settings: "Settings & Scaling",
};

const TAB_ORDER = ["overview", "logs", "revisions", "runs", "settings"];

const BACK = { href: deploymentsPath(), label: "Deployments" };
const COPY_URL_FAILED = "Couldn't copy. Select the address and copy it.";
const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

const pendingTitle = (id) => `Deployment · ${id}`;

/** What a health answer is for: after another change, or once a replica woke, the page asks again. */
function healthPhaseOf(deployment) {
  const { liveRevision, operation, status, replicas } = deployment ?? {};
  const states = Array.isArray(replicas) ? replicas.map((r) => r?.state) : [];
  return [liveRevision, operation?.seq, status, ...states].join(":");
}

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
    healthPhaseOf(deployment),
  );
  const current = DEPLOYMENT_TABS.includes(tab) ? tab : "overview";
  // One for the window and the panel: closing either forgets nothing.
  const testRun = useTestRun(id, deployment?.test);
  const canManage = useCanManageDeployments();

  const [testOpen, setTestOpen] = useState(false);
  const [redeployOpen, setRedeployOpen] = useState(false);
  // The revision that was offered when the question was opened: a switch
  // under way must not turn it into a question about the one before.
  const [rollbackTarget, setRollbackTarget] = useState(null);
  // null, "copied" or "failed": what really happened to the last copy.
  const [urlCopy, setUrlCopy] = useState(null);

  const leave = () => navigate(deploymentsPath());

  // Somebody else deleted it while this page was open, or this person may no
  // longer see it: the server answers both the same.
  const gone = Boolean(deployment) && isDeploymentGone(query.error);
  useEffect(() => {
    if (gone) forgetAccessToken(id);
  }, [gone, id]);

  if (gone) {
    const wasDeleted = holdOf(deployment)?.kind === "deleting";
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
          title={
            wasDeleted
              ? `${deployment.name} is deleted`
              : `${deployment.name} is no longer available`
          }
          description={
            wasDeleted
              ? "It is gone with its revisions, settings and stored runs. Programs that call it get an error."
              : "It was deleted, or your access to it changed. Ask an owner or admin of the organization."
          }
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
  const { endpointUrl, canTest, servingRevision } = statusInfo;
  // Only a server that can pass a test call on says so (`test.available`).
  // One that may still be running stays in sight, also when no other can start.
  const offersTest = deployment.test?.available === true || testRun.isOpen;
  const replicaSummary = formatReplicaSummary(statusInfo.replicas);
  const servedBefore =
    statusInfo.isWaiting ||
    (deployment.revisions || []).some(({ liveAt }) => Boolean(liveAt));

  const copyUrl = async () => {
    const copied = await copyText(endpointUrl);
    setUrlCopy(copied ? "copied" : "failed");
    if (copied) setTimeout(() => setUrlCopy(null), 1600);
  };

  const canRedeploy =
    Number.isSafeInteger(deployment.liveRevision) &&
    deployment.liveRevision >= 1 &&
    // For the server that is a restart, which one that is down after a failed
    // delete can still try.
    [undefined, UNDELETED].includes(holdOf(deployment)?.kind) &&
    !isBusy(deployment.status);

  const previousRevision =
    (deployment.revisions || []).find(
      (r) =>
        canRollBackTo(deployment, r) && r.revision < deployment.liveRevision,
    ) ?? null;

  const liveRevisionRecord =
    (deployment.revisions || []).find(
      (r) => r.revision === deployment.liveRevision,
    ) ?? null;

  const panels = {
    overview: (
      <DeploymentOverview deployment={deployment} healthProbe={healthProbe}>
        <TestAgentPanel
          deployment={deployment}
          run={testRun}
          healthProbe={healthProbe}
        />
      </DeploymentOverview>
    ),
    logs: <LogsTab deployment={deployment} />,
    revisions: <RevisionsTab deployment={deployment} />,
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
          {!statusInfo.hold &&
            !statusInfo.isWaiting &&
            !mayBeGone(deployment) && (
              <QuietTag testId="deployment-replicas">{replicaSummary}</QuietTag>
            )}
          <QuietTag testId="live-revision">
            {servingRevision === null
              ? "No live revision"
              : `Revision ${servingRevision}`}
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
              {endpointUrl ||
                (servedBefore
                  ? NO_ENDPOINT_URL_NOW_COPY
                  : MISSING_ENDPOINT_URL_COPY)}
            </Typography>
            <Button
              size="small"
              variant="text"
              disabled={!endpointUrl}
              onClick={copyUrl}
              sx={{ minWidth: 0, py: 0, px: 0.5 }}
              data-testid="deployment-copy-url"
            >
              {urlCopy === "copied" ? "Copied" : "Copy"}
            </Button>
            <Typography
              typography="s3"
              color="status.danger.fg"
              role="status"
              data-testid="deployment-copy-error"
            >
              {urlCopy === "failed" ? COPY_URL_FAILED : ""}
            </Typography>
          </Box>
        </>
      }
      action={
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          {offersTest && canManage && (
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!canTest && !testRun.isOpen}
              onClick={() => setTestOpen(true)}
              startIcon={<DeployIcon name="rocket" size={15} />}
              data-testid="deployment-test-endpoint-btn"
            >
              {testRun.isGoing ? "Test running" : "Test"}
            </Button>
          )}
          {canManage && (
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
          )}
          {canManage && previousRevision && (
            <Button
              size="small"
              variant="outlined"
              color="warning"
              onClick={() => setRollbackTarget(previousRevision)}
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
      {(query.error?.signInExpired || healthQuery.error?.signInExpired) && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          data-testid="deployment-detail-sign-in-expired"
          action={
            <Button
              size="small"
              color="inherit"
              onClick={() => window.location.reload()}
            >
              {SIGN_IN_EXPIRED_ACTION}
            </Button>
          }
        >
          {`${SIGN_IN_EXPIRED_TITLE}. ${SIGN_IN_EXPIRED_DESCRIPTION}`}
        </Alert>
      )}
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

      {offersTest && testOpen && (
        <TestAgentDialog
          deployment={deployment}
          run={testRun}
          healthProbe={healthProbe}
          onClose={() => setTestOpen(false)}
        />
      )}

      {redeployOpen && (
        <RedeployDialog
          deployment={deployment}
          onClose={() => setRedeployOpen(false)}
        />
      )}

      {rollbackTarget && (
        <RollbackDialog
          deployment={deployment}
          target={rollbackTarget}
          liveRevisionRecord={liveRevisionRecord}
          onClose={() => setRollbackTarget(null)}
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
