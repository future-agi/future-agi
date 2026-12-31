import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import { useNavigate } from "react-router-dom";

import FormSearchField from "src/components/FormSearchField/FormSearchField";
import ListToolbar from "src/components/list-toolbar";
import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared";
import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import { useOmegaReauth } from "src/sections/omega/shared/reauth/reauthContext";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { projectWords } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import CodeButton from "../code/CodeButton";
import DeployFromTerminal from "../code/DeployFromTerminal";
import { deploymentListRequests } from "../code/deploymentRequests";
import {
  useCredentials,
  useDeployment,
  useDeploymentList,
  useRowsAfterDelete,
} from "./api/queries";
import AccessTokenNotice from "./components/AccessTokenNotice";
import DeployIcon from "./components/DeployIcon";
import DeployInstrumentStrip from "./components/DeployInstrumentStrip";
import DeploymentErrorState from "./components/DeploymentErrorState";
import DeploymentPreviewNotice from "./components/DeploymentPreviewNotice";
import DeploymentsFrame from "./components/DeploymentsFrame";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import StatePanel from "./components/StatePanel";
import ManageDialog from "./detail/manage/ManageDialog";
import { usableToken } from "./lib/accessTokens";
import {
  WAITING_LABEL,
  deriveDeploymentStatus,
  lastFailureOf,
} from "./lib/deploymentStatus";
import { UNDELETED, UNDELETED_LABEL, absoluteTime, isBusy } from "./lib/format";
import { deleteFailureOf, holdOf } from "./lib/holdState";
import { newDeploymentPath, secretsPath } from "./lib/links";
import { useAccessTokenEntry } from "./lib/useAccessToken";
import { useNamedChanges } from "./lib/useNamedChanges";
import { isDeploymentsOff } from "./lib/engineHint";
import { errorWithoutData } from "./lib/queryState";
import DeploymentsTable from "./list/DeploymentsTable";

const STATUS_OPTIONS = [
  { value: "", label: "All statuses" },
  { value: "live", label: "Live" },
  { value: "building", label: "Building" },
  { value: "deploying", label: "Deploying" },
  { value: "queued", label: "Queued" },
  { value: "waiting", label: WAITING_LABEL },
  { value: "paused", label: "Paused" },
  { value: "stopped", label: "Stopped" },
  { value: "failed", label: "Failed" },
  { value: "cancelled", label: "Cancelled" },
  { value: UNDELETED, label: UNDELETED_LABEL },
];

const NONE = [];

/**
 * "Failed" lists what the strip counts as "Last change failed": the last
 * change says nothing about what serves, so such a deployment is also live,
 * paused or stopped. So can one be whose delete failed.
 */
function matchesStatus(deployment, wanted) {
  if (wanted === UNDELETED) return Boolean(deleteFailureOf(deployment));
  // The server's status is "failed" for both.
  if (wanted === "failed" || wanted === "cancelled")
    return lastFailureOf(deployment)?.outcome === wanted;
  // While it is being paused or started again it counts as that change.
  const hold = holdOf(deployment)?.kind;
  if (hold === "stopped" || (hold && !isBusy(deployment.status)))
    return wanted === hold;
  const { isLive, isWaiting } = deriveDeploymentStatus(deployment);
  if (wanted === "live") return isLive;
  if (wanted === "waiting") return isWaiting;
  return deployment.status === wanted;
}

/** What Deployments can deploy, in the words the P23 switch decides. */
function useProjectWords() {
  return projectWords(useOmegaPart(OMEGA_PART.DEPLOY_LANGGRAPH_JS));
}

const description = (words) =>
  `${words.kind} served from this workspace, each at its own URL.`;

function NewButton({ variant = "contained" }) {
  const navigate = useNavigate();
  return (
    <Button
      variant={variant}
      color="primary"
      size="small"
      onClick={() => navigate(newDeploymentPath())}
      startIcon={<DeployIcon name="plus" size={16} />}
      data-testid="new-deployment"
    >
      New deployment
    </Button>
  );
}

NewButton.propTypes = { variant: PropTypes.string };

/** The workspace's secrets; offered once the vault answers, so it never opens on a dead end. */
function SecretsButton() {
  const navigate = useNavigate();
  const credentials = useCredentials();
  if (!credentials.data && !credentials.error) return null;
  return (
    <>
      {/* The strip above the page says it already. */}
      {errorWithoutData(credentials) && !isReauthNeeded(credentials.error) && (
        <DeploymentErrorState
          compact
          error={credentials.error}
          onRetry={() => credentials.refetch()}
        />
      )}
      {credentials.data && (
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          onClick={() => navigate(secretsPath())}
          startIcon={<DeployIcon name="key" size={16} />}
          data-testid="open-secrets"
        >
          Secrets
        </Button>
      )}
    </>
  );
}

function ListBody() {
  const words = useProjectWords();
  const { needed } = useOmegaReauth();
  const list = useNamedChanges(useDeploymentList());
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  // The dialog of a row's action, kept here: its row leaves the list when the
  // action changes the status that is filtered on, or deletes the deployment.
  const [managing, setManaging] = useState(null);
  const deployments = useRowsAfterDelete(list.data ?? NONE);

  const filtered = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return deployments.filter((item) => {
      if (statusFilter && !matchesStatus(item, statusFilter)) return false;
      if (!needle) return true;
      return (
        item.name?.toLowerCase().includes(needle) ||
        item.id?.toLowerCase().includes(needle) ||
        item.url?.toLowerCase().includes(needle)
      );
    });
  }, [deployments, search, statusFilter]);

  const hasFilter = Boolean(search.trim() || statusFilter);
  const clearFilters = () => {
    setSearch("");
    setStatusFilter("");
  };

  let content;
  if (list.isLoading) content = <LoadingRows />;
  else if (errorWithoutData(list))
    content = (
      <DeploymentErrorState error={list.error} onRetry={() => list.refetch()} />
    );
  else if (deployments.length === 0)
    content = (
      <StatePanel
        testId="deployments-empty"
        title="No deployments yet"
        description={`Deploy ${words.one} (${words.folder}) and it gets a URL, an access token, and revisions you can roll back to.`}
        action={<NewButton />}
      />
    );
  else
    content = (
      <>
        {/* No server answer lists the frameworks this install can deploy yet,
            so the strip shows no framework tile (OME-1489). */}
        <DeployInstrumentStrip deployments={deployments} />
        <ListToolbar sx={{ pt: 0.5, pb: 1.5, flexWrap: "wrap" }}>
          <FormSearchField
            searchQuery={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search deployments"
            inputProps={{
              "aria-label": "Search deployments",
              "data-testid": "deployments-search",
            }}
            sx={{
              minWidth: { xs: "100%", sm: 240 },
              flex: { xs: "1 1 100%", sm: "0 0 auto" },
            }}
          />
          <TextField
            select
            size="small"
            value={statusFilter}
            onChange={(event) => setStatusFilter(event.target.value)}
            SelectProps={{
              displayEmpty: true,
              inputProps: {
                "aria-label": "Filter by status",
                "data-testid": "deployments-status-filter",
              },
            }}
            sx={{ minWidth: 150 }}
          >
            {STATUS_OPTIONS.map((option) => (
              <MenuItem key={option.value || "all"} value={option.value}>
                {option.label}
              </MenuItem>
            ))}
          </TextField>
          {hasFilter && (
            <Button
              size="small"
              variant="text"
              color="inherit"
              onClick={clearFilters}
              data-testid="deployments-clear-filters"
            >
              Clear filters
            </Button>
          )}
          <Box sx={{ flex: 1 }} />
        </ListToolbar>
        {filtered.length === 0 ? (
          <StatePanel
            compact
            testId="deployments-no-results"
            title="No deployments match these filters"
            description="Try a different search term or clear the status filter."
            action={
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={clearFilters}
              >
                Clear filters
              </Button>
            }
          />
        ) : (
          <DeploymentsTable
            deployments={filtered}
            onManage={(kind, deployment) => setManaging({ kind, deployment })}
          />
        )}
      </>
    );

  const showHeaderCreate =
    deployments.length > 0 || (list.error && list.data != null);

  const needsEngineSetup =
    errorWithoutData(list) && isDeploymentsOff(list.error);
  const frameBadge = needsEngineSetup
    ? "Set up"
    : deployments.length > 0
      ? deployments.length
      : null;

  return (
    <DeploymentsFrame
      testId="omega-tab-deployments"
      title="Deployments"
      badge={frameBadge}
      description={description(words)}
      action={
        <>
          {list.data && (
            <CodeButton
              requests={deploymentListRequests()}
              subject="Deployments"
              lead={<DeployFromTerminal />}
            />
          )}
          <SecretsButton />
          {showHeaderCreate && <NewButton />}
        </>
      }
    >
      <DeploymentPreviewNotice />
      {list.error && !errorWithoutData(list) && (
        <Alert
          severity="warning"
          sx={{ mb: 1.5 }}
          data-testid="deployments-stale"
          action={
            list.error?.signInExpired ? (
              <Button
                size="small"
                color="inherit"
                onClick={() => window.location.reload()}
              >
                {SIGN_IN_EXPIRED_ACTION}
              </Button>
            ) : needed && isReauthNeeded(list.error) ? null : (
              <Button
                size="small"
                color="inherit"
                // Never disabled: that would take the keyboard's place on the page away.
                onClick={() => {
                  if (!list.isFetching) list.refetch();
                }}
                data-testid="deployments-stale-retry"
              >
                Try again
              </Button>
            )
          }
        >
          {list.error?.signInExpired ? (
            `${SIGN_IN_EXPIRED_TITLE}. ${SIGN_IN_EXPIRED_DESCRIPTION}`
          ) : (
            <>
              Could not refresh the deployments. This is the list as it was at{" "}
              {absoluteTime(new Date(list.dataUpdatedAt).toISOString())}.
            </>
          )}
        </Alert>
      )}
      {/* A token nobody has copied yet: the browser asks before it is lost,
          so the page shows what it asks about. */}
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1,
          mb: 1.5,
          "&:empty": { display: "none" },
        }}
      >
        {deployments.map(({ id, name }) => (
          <HeldToken key={id} id={id} name={name} />
        ))}
      </Box>
      {content}
      {managing && (
        <ManageDialog
          kind={managing.kind}
          deployment={
            deployments.find(({ id }) => id === managing.deployment.id) ??
            managing.deployment
          }
          onClose={() => setManaging(null)}
        />
      )}
    </DeploymentsFrame>
  );
}

/**
 * The token this tab holds for a deployment of the list. That a newer one was
 * made in another tab or by somebody else stands only in the deployment's own
 * detail, so that is read for as long as the token is shown as good.
 */
function HeldToken({ id, name }) {
  const isGood = usableToken(useAccessTokenEntry(id)) !== null;
  useDeployment(id, { enabled: isGood });
  return <AccessTokenNotice id={id} name={name} />;
}

HeldToken.propTypes = {
  id: PropTypes.string.isRequired,
  name: PropTypes.string,
};

export default function DeploymentsListPage() {
  const words = useProjectWords();
  return (
    <SessionGate
      fallbackFrame={(node) => (
        <DeploymentsFrame
          testId="omega-tab-deployments"
          title="Deployments"
          description={description(words)}
        >
          <DeploymentPreviewNotice />
          {node}
        </DeploymentsFrame>
      )}
    >
      <ListBody />
    </SessionGate>
  );
}
