import React, { useMemo } from "react";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import { useNavigate, useSearchParams } from "react-router-dom";

import OmegaReauth from "src/sections/omega/shared/reauth/OmegaReauth";
import ReauthNotice from "src/sections/omega/shared/reauth/ReauthNotice";
import { useOmegaReauth } from "src/sections/omega/shared/reauth/reauthContext";

import { useCanManageDeployments } from "../code/manageRole";
import DeploymentsFrame from "../deployments/components/DeploymentsFrame";
import { LoadingRows } from "../deployments/components/SessionGate";
import StatePanel from "../deployments/components/StatePanel";
import {
  useHostedAgents,
  useLocalAgents,
  useLocalAgentsFrame,
} from "./api/queries";
import { NO_OWNER, newestFirst, ownerLabel } from "./lib/format";
import { newDeploymentPath } from "./lib/links";

import AgentFilters from "./list/AgentFilters";
import AgentsTable from "./list/AgentsTable";
import {
  SourceStatusCard,
  hostedStatus,
  localStatus,
} from "./list/SourceStatus";

const FILTER_KEYS = ["owner", "type", "status"];

function AgentsList() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const owner = params.get("owner") || undefined;
  const type = params.get("type") || undefined;
  const status = params.get("status") || undefined;
  const filters = useMemo(
    () => ({ owner, type, status }),
    [owner, type, status],
  );
  const filtered = Boolean(owner || type || status);

  useLocalAgentsFrame();
  const hosted = useHostedAgents(filters);
  const local = useLocalAgents(filters);

  const agents = useMemo(
    () =>
      [
        ...(hosted.data ?? []).map((agent) => ({
          ...agent,
          _source: "hosted",
        })),
        ...(local.data ?? []).map((agent) => ({ ...agent, _source: "local" })),
      ].sort(newestFirst),
    [hosted.data, local.data],
  );

  const owners = useMemo(() => {
    const byDisplay = new Map();
    agents.forEach((agent) => {
      const display = agent.owner?.display;
      if (display && display !== NO_OWNER && !byDisplay.has(display))
        byDisplay.set(display, ownerLabel(agent.owner));
    });
    return [...byDisplay].map(([value, label]) => ({ value, label }));
  }, [agents]);

  const canManage = useCanManageDeployments();
  const { needed } = useOmegaReauth();
  const statuses = [
    hostedStatus(hosted, { canManage, needed }),
    localStatus(local),
  ].filter(Boolean);
  const retry = (source) => (source === "hosted" ? hosted : local).refetch();
  // The hosted list failing, for any reason, or a local list that can be
  // retried: either way the page can't say there are no agents yet.
  const failed = hosted.isError || statuses.some((entry) => entry.retry);
  const loading = hosted.isLoading || local.isLoading;

  const setFilter = (key, value) => {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next);
  };
  const clearFilters = () => {
    const next = new URLSearchParams(params);
    FILTER_KEYS.forEach((key) => next.delete(key));
    setParams(next);
  };

  const statusCards = (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {statuses.map((entry) => (
        <SourceStatusCard
          key={entry.source}
          status={entry}
          onRetry={() => retry(entry.source)}
        />
      ))}
    </Box>
  );

  let content;
  if (agents.length === 0 && loading) content = <LoadingRows />;
  else if (agents.length === 0 && filtered)
    content = (
      <>
        <StatePanel
          testId="agents-filtered-empty"
          title="No agents match these filters."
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
        {statusCards}
      </>
    );
  else if (agents.length === 0 && !failed && !loading)
    content = (
      <>
        <StatePanel
          testId="agents-empty"
          title="No agents yet."
          description="Agents appear here when you deploy a project."
          action={
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => navigate(newDeploymentPath())}
            >
              New deployment
            </Button>
          }
        />
        {statusCards}
      </>
    );
  else
    content = (
      <AgentsTable agents={agents} statuses={statuses} onRetry={retry} />
    );

  return (
    <DeploymentsFrame
      testId="omega-tab-agents"
      title="Agents"
      badge={agents.length > 0 ? agents.length : null}
      description="The agents of this workspace, with their environments and the last day of runs."
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
        <AgentFilters
          filters={{ owner, type, status }}
          owners={owners}
          onChange={setFilter}
        />
        {content}
      </Box>
    </DeploymentsFrame>
  );
}

/** This page has no session gate, so it holds the way to confirm itself. */
export default function AgentsListPage() {
  return (
    <OmegaReauth>
      <ReauthNotice />
      <AgentsList />
    </OmegaReauth>
  );
}
