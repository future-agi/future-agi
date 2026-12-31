import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import Tab from "@mui/material/Tab";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useParams,
} from "react-router-dom";

import Iconify from "src/components/iconify";
import { OMEGA_STATE } from "src/sections/omega/shared";
import { buildObserveLink } from "src/sections/omega/shared/observeLinks";
import { errorToShow } from "src/sections/omega/shared/omegaStates";
import OmegaReauth from "src/sections/omega/shared/reauth/OmegaReauth";
import ReauthNotice from "src/sections/omega/shared/reauth/ReauthNotice";
import { refusalOf } from "src/sections/omega/shared/refusal";
import DeploymentErrorState from "src/sections/omega/deployments/components/DeploymentErrorState";
import DeploymentsFrame from "src/sections/omega/deployments/components/DeploymentsFrame";
import { LoadingRows } from "src/sections/omega/deployments/components/SessionGate";
import StatePanel from "src/sections/omega/deployments/components/StatePanel";

import {
  useAgentRecord,
  useDeploymentObserve,
  useLocalAgentsFrame,
  useLocalRuns,
} from "./api/queries";
import { LOCAL_PROBLEM, LocalRegistryError } from "./api/localRegistry";
import { SourceChip } from "./components/AgentChips";
import {
  NOT_CONNECTED_TEXT,
  NOT_READY_TEXT,
  NOT_SHARED_TEXT,
  UNAVAILABLE_TEXT,
  originRefusedSentence,
} from "./list/SourceStatus";
import {
  count,
  environmentSourceLabel,
  environmentsOf,
  estimatedSpend,
  failureRate,
  lastRun,
  ownerLabel,
  relativeTime,
  reportsSpend,
  statusLabel,
  typeLabel,
} from "./lib/format";
import {
  agentsPath,
  hostedDeploymentPath,
  isAgentSource,
  observeProjectPath,
  studioConnectPath,
} from "./lib/links";
import { DataTable, HeaderItem, Section, Tile } from "./record/parts";

const NONE = "—";

const NEEDS_STUDIO = "Local agents need the server connected in Studio";

const cell = {
  typography: "s1",
  color: "text.primary",
  overflowWrap: "anywhere",
};

function StudioLink() {
  return (
    <Link component={RouterLink} to={studioConnectPath()} typography="s1">
      Open Studio
    </Link>
  );
}

function CopyId({ id }) {
  return (
    <IconButton
      size="small"
      aria-label="Copy agent id"
      onClick={() => navigator.clipboard?.writeText(id)}
    >
      <Iconify icon="solar:copy-linear" width={14} />
    </IconButton>
  );
}

CopyId.propTypes = { id: PropTypes.string.isRequired };

function DeploymentCell({ env }) {
  if (env.source === "observe") {
    const href = observeProjectPath(env.observeProjectId);
    return href ? (
      <Link component={RouterLink} to={href} typography="s1">
        Observe project
      </Link>
    ) : (
      NONE
    );
  }
  if (!env.deployment) return NONE;
  if (env.source === "local-docker") {
    return (
      <Box
        sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}
      >
        <span>{env.deployment}</span>
        <Link component={RouterLink} to={studioConnectPath()} typography="s1">
          Open in Studio
        </Link>
      </Box>
    );
  }
  const href =
    env.source === "hosted" ? hostedDeploymentPath(env.deployment) : null;
  return href ? (
    <Link component={RouterLink} to={href} typography="s1">
      {env.deployment}
    </Link>
  ) : (
    env.deployment
  );
}

DeploymentCell.propTypes = { env: PropTypes.object.isRequired };

function EnvironmentsTable({ agent }) {
  return (
    <DataTable
      label="Environments"
      columns={["Environment", "Status", "Deployment", "Source"]}
    >
      {environmentsOf(agent).map((env) => (
        <TableRow key={env.name} data-testid={`env-row-${env.name}`}>
          <TableCell sx={cell}>{env.name}</TableCell>
          <TableCell sx={cell}>{statusLabel(env.status)}</TableCell>
          <TableCell sx={cell}>
            <DeploymentCell env={env} />
          </TableCell>
          <TableCell sx={cell}>{environmentSourceLabel(env.source)}</TableCell>
        </TableRow>
      ))}
    </DataTable>
  );
}

EnvironmentsTable.propTypes = { agent: PropTypes.object.isRequired };

function ActivityTiles({ activity, showSpend }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, 1fr)",
          md: `repeat(${showSpend ? 5 : 4}, 1fr)`,
        },
        gap: 1.5,
      }}
    >
      <Tile
        testId="activity-runs"
        label="Runs"
        value={count(activity?.runs24h)}
      />
      <Tile
        testId="activity-failed"
        label="Failed"
        value={count(activity?.failed24h)}
      />
      <Tile
        testId="activity-failure-rate"
        label="Failure rate"
        value={failureRate(activity)}
      />
      {showSpend && (
        <Tile
          testId="activity-spend"
          label="Estimated spend"
          value={estimatedSpend(activity?.costUsd24h)}
        />
      )}
      <Tile
        testId="activity-last-run"
        label="Last run"
        value={lastRun(activity?.lastRunAt)}
      />
    </Box>
  );
}

ActivityTiles.propTypes = {
  activity: PropTypes.object,
  showSpend: PropTypes.bool,
};

function TracesLink({ name, href }) {
  return (
    <Link
      component={RouterLink}
      to={href}
      typography="s1"
      aria-label={`Open traces for ${name}`}
    >
      Open traces
    </Link>
  );
}

TracesLink.propTypes = {
  name: PropTypes.string.isRequired,
  href: PropTypes.string.isRequired,
};

function HostedTraces({ env, returnTo }) {
  const observe = env.source === "observe";
  const query = useDeploymentObserve(observe ? null : env.deployment);
  let body;
  if (observe) {
    const href = observeProjectPath(env.observeProjectId);
    body = href ? (
      <TracesLink name={env.name} href={href} />
    ) : (
      "No Observe project is linked to this environment."
    );
  } else if (query.isLoading) {
    body = "Checking traces…";
  } else {
    const detail = query.data;
    const href =
      detail?.observe?.link === "linked" && detail.observe.projectId
        ? buildObserveLink({
            projectId: detail.observe.projectId,
            deploymentId: env.deployment,
            deploymentName: detail.name,
            returnTo,
            window: "7d",
          })
        : null;
    body = href ? (
      <TracesLink name={env.name} href={href} />
    ) : (
      "No Observe project is linked to this environment."
    );
  }
  return (
    <TableRow data-testid={`traces-${env.name}`}>
      <TableCell sx={cell}>{env.name}</TableCell>
      <TableCell sx={cell}>{body}</TableCell>
    </TableRow>
  );
}

HostedTraces.propTypes = {
  env: PropTypes.object.isRequired,
  returnTo: PropTypes.string.isRequired,
};

const sendsTraces = (env) =>
  env.source === "observe" ||
  (env.source === "hosted" && hostedDeploymentPath(env.deployment) !== null);

function HostedRuns({ agent }) {
  const location = useLocation();
  const returnTo = `${location.pathname}${location.search}`;
  const envs = environmentsOf(agent).filter(sendsTraces);
  if (!envs.length) {
    return (
      <Typography typography="s1" color="text.secondary">
        No environment sends traces yet.
      </Typography>
    );
  }
  return (
    <DataTable
      label="Traces by environment"
      columns={["Environment", "Traces"]}
    >
      {envs.map((env) => (
        <HostedTraces key={env.name} env={env} returnTo={returnTo} />
      ))}
    </DataTable>
  );
}

HostedRuns.propTypes = { agent: PropTypes.object.isRequired };

function LocalRuns({ id }) {
  const runs = useLocalRuns(id);
  if (runs.isLoading) return <LoadingRows rows={2} />;
  if (runs.isError) {
    if (
      runs.error instanceof LocalRegistryError &&
      runs.error.kind === LOCAL_PROBLEM.needsStudio
    ) {
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.5,
            flexWrap: "wrap",
          }}
        >
          <Typography typography="s1" color="text.secondary">
            {NEEDS_STUDIO}
          </Typography>
          <StudioLink />
        </Box>
      );
    }
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1.5,
          flexWrap: "wrap",
        }}
      >
        <Typography typography="s1" color="text.secondary">
          Runs couldn&apos;t load.
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => runs.refetch()}
        >
          Retry
        </Button>
      </Box>
    );
  }
  const rows = runs.data || [];
  if (!rows.length) {
    return (
      <Typography typography="s1" color="text.secondary">
        No runs for this agent yet.
      </Typography>
    );
  }
  return (
    <DataTable
      label="Recent runs"
      columns={["Run", "Entry", "Status", "Started"]}
    >
      {rows.map((run) => (
        <TableRow key={run.id} data-testid="run-row">
          <TableCell sx={cell}>{run.id}</TableCell>
          <TableCell sx={cell}>{run.entry || NONE}</TableCell>
          <TableCell sx={cell}>{run.status}</TableCell>
          <TableCell sx={cell}>{relativeTime(run.startedAt) || NONE}</TableCell>
        </TableRow>
      ))}
    </DataTable>
  );
}

LocalRuns.propTypes = { id: PropTypes.string.isRequired };

function NotFound() {
  const navigate = useNavigate();
  return (
    <StatePanel
      testId="agent-not-found"
      title="This agent no longer exists"
      description="It may have been removed, or the link is out of date."
      action={
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => navigate(agentsPath())}
        >
          Back to Agents
        </Button>
      }
    />
  );
}

function StudioPanel({ title }) {
  return <StatePanel icon="cloudOff" title={title} action={<StudioLink />} />;
}

StudioPanel.propTypes = { title: PropTypes.string.isRequired };

const isNotFound = (error) =>
  error?.state === OMEGA_STATE.NOT_FOUND ||
  error?.status === 404 ||
  refusalOf(error)?.code === "not_found" ||
  (error instanceof LocalRegistryError &&
    error.kind === LOCAL_PROBLEM.notFound);

function Failure({ error, onRetry }) {
  if (isNotFound(error)) return <NotFound />;
  if (error instanceof LocalRegistryError) {
    if (error.kind === LOCAL_PROBLEM.notConnected)
      return <StudioPanel title={NOT_CONNECTED_TEXT} />;
    if (error.kind === LOCAL_PROBLEM.notShared)
      return <StudioPanel title={NOT_SHARED_TEXT} />;
    if (error.kind === LOCAL_PROBLEM.needsStudio)
      return <StudioPanel title={NEEDS_STUDIO} />;
    if (error.kind === LOCAL_PROBLEM.originRefused)
      return (
        <StatePanel
          testId="agent-origin-refused"
          icon="cloudOff"
          title={originRefusedSentence()}
        />
      );
    if (
      error.kind === LOCAL_PROBLEM.notReady ||
      error.kind === LOCAL_PROBLEM.unavailable
    )
      return (
        <StatePanel
          testId={`agent-local-${error.kind}`}
          icon="cloudOff"
          title={
            error.kind === LOCAL_PROBLEM.notReady
              ? NOT_READY_TEXT
              : UNAVAILABLE_TEXT
          }
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={onRetry}
            >
              Retry
            </Button>
          }
        />
      );
  }
  return <DeploymentErrorState error={error} onRetry={onRetry} />;
}

Failure.propTypes = { error: PropTypes.object, onRetry: PropTypes.func };

const BACK = { href: agentsPath(), label: "Agents" };

function formatEvalScore(item) {
  const score = item?.score ?? item?.passRate ?? item?.pass_rate;
  if (!Number.isFinite(score)) return NONE;
  if (score >= 0 && score <= 1) return `${Math.round(score * 100)}%`;
  return String(score);
}

// The agent registry contract (omega-embed-1.agents-examples.json) does not
// define evals, memory or waiting approvals yet. These readers return null
// when the record does not carry the field, and the page then shows no tab
// for it, so a missing field never reads as "nothing recorded". An array the
// record does carry, even an empty one, is real data.
function evalRowsOf(agent) {
  if (Array.isArray(agent.evals)) return agent.evals;
  if (Array.isArray(agent.evaluations)) return agent.evaluations;
  return null;
}

function memoryRowsOf(agent) {
  const raw = agent.memory;
  if (Array.isArray(raw?.entries)) return raw.entries;
  if (Array.isArray(raw)) return raw;
  return null;
}

function approvalRowsOf(agent) {
  if (Array.isArray(agent.waitingApprovals)) return agent.waitingApprovals;
  if (Array.isArray(agent.approvals)) return agent.approvals;
  return null;
}

function EvalsPanel({ rows }) {
  if (!rows.length) {
    return (
      <Typography typography="s1" color="text.secondary">
        No evaluations recorded for this agent yet.
      </Typography>
    );
  }
  return (
    <DataTable
      label="Agent evaluations"
      columns={["Evaluation", "Score", "Status", "Updated"]}
    >
      {rows.map((item, idx) => (
        <TableRow
          key={item.id ?? item.name ?? idx}
          data-testid="agent-eval-row"
        >
          <TableCell sx={cell}>{item.name || item.metric || NONE}</TableCell>
          <TableCell sx={cell}>{formatEvalScore(item)}</TableCell>
          <TableCell sx={cell}>{item.status || NONE}</TableCell>
          <TableCell sx={cell}>
            {relativeTime(item.updatedAt || item.createdAt) || NONE}
          </TableCell>
        </TableRow>
      ))}
    </DataTable>
  );
}

EvalsPanel.propTypes = { rows: PropTypes.array.isRequired };

function MemoryPanel({ rows }) {
  if (!rows.length) {
    return (
      <Typography typography="s1" color="text.secondary">
        No memory entries stored for this agent yet.
      </Typography>
    );
  }
  return (
    <DataTable
      label="Agent memory"
      columns={["Namespace / Key", "Scope", "Summary", "Updated"]}
    >
      {rows.map((item, idx) => (
        <TableRow
          key={item.id ?? item.key ?? item.namespace ?? idx}
          data-testid="agent-memory-row"
        >
          <TableCell sx={cell}>
            {item.key || item.namespace || item.name || NONE}
          </TableCell>
          <TableCell sx={cell}>{item.scope || item.kind || NONE}</TableCell>
          <TableCell sx={cell}>
            {item.summary ||
              item.value ||
              (item.count != null ? `${item.count} items` : NONE)}
          </TableCell>
          <TableCell sx={cell}>
            {relativeTime(item.updatedAt || item.createdAt) || NONE}
          </TableCell>
        </TableRow>
      ))}
    </DataTable>
  );
}

MemoryPanel.propTypes = { rows: PropTypes.array.isRequired };

function WaitingApprovalsPanel({ rows }) {
  if (!rows.length) {
    return (
      <Typography typography="s1" color="text.secondary">
        No approvals waiting for this agent.
      </Typography>
    );
  }
  return (
    <DataTable
      label="Waiting approvals"
      columns={["Action", "Run / Requester", "Status", "Requested"]}
    >
      {rows.map((item, idx) => (
        <TableRow key={item.id ?? idx} data-testid="agent-approval-row">
          <TableCell sx={cell}>
            {item.action || item.tool || item.title || NONE}
          </TableCell>
          <TableCell sx={cell}>
            {item.runId || item.requestedBy || NONE}
          </TableCell>
          <TableCell sx={cell}>{item.status || "Pending"}</TableCell>
          <TableCell sx={cell}>
            {relativeTime(item.requestedAt || item.createdAt) || NONE}
          </TableCell>
        </TableRow>
      ))}
    </DataTable>
  );
}

WaitingApprovalsPanel.propTypes = { rows: PropTypes.array.isRequired };

function AgentRecord() {
  const { source, id } = useParams();
  const [activeTab, setActiveTab] = useState("overview");
  const valid = isAgentSource(source);
  useLocalAgentsFrame(valid && source === "local");
  const query = useAgentRecord(valid ? source : "hosted", id, {
    enabled: valid,
  });

  if (!valid) {
    return (
      <DeploymentsFrame
        testId="omega-tab-agent-record"
        title="Agent"
        back={BACK}
      >
        <NotFound />
      </DeploymentsFrame>
    );
  }
  const error = errorToShow(query);
  if (error) {
    return (
      <DeploymentsFrame
        testId="omega-tab-agent-record"
        title="Agent"
        back={BACK}
      >
        <Failure error={error} onRetry={() => query.refetch()} />
      </DeploymentsFrame>
    );
  }
  const agent = query.data;
  if (!agent) {
    return (
      <DeploymentsFrame
        testId="omega-tab-agent-record"
        title="Agent"
        back={BACK}
      >
        <LoadingRows />
      </DeploymentsFrame>
    );
  }
  const evalRows = evalRowsOf(agent);
  const memoryRows = memoryRowsOf(agent);
  const approvalRows = approvalRowsOf(agent);
  const shownTab =
    (activeTab === "evals" && evalRows) ||
    (activeTab === "memory" && memoryRows) ||
    (activeTab === "approvals" && approvalRows)
      ? activeTab
      : "overview";
  return (
    <DeploymentsFrame
      testId="omega-tab-agent-record"
      title={agent.name || "Agent"}
      documentTitle={`Agent · ${agent.name || agent.id}`}
      back={BACK}
      meta={
        <Box
          data-testid="agent-header"
          sx={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            columnGap: 2.5,
            rowGap: 0.5,
          }}
        >
          <HeaderItem label="ID">
            {agent.id}
            <CopyId id={agent.id} />
          </HeaderItem>
          <HeaderItem label="Owner">{ownerLabel(agent.owner)}</HeaderItem>
          <HeaderItem label="Type">{typeLabel(agent.type)}</HeaderItem>
          <HeaderItem label="Project">{agent.project || NONE}</HeaderItem>
          <HeaderItem label="Source">
            <SourceChip source={source} />
          </HeaderItem>
        </Box>
      }
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 3 }}>
        <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
          <Tabs
            sx={{ boxShadow: "none" }}
            value={shownTab}
            onChange={(_, value) => setActiveTab(value)}
            variant="scrollable"
            scrollButtons={false}
            aria-label="Agent record sections"
          >
            <Tab
              value="overview"
              label="Overview"
              data-testid="agent-tab-overview"
              disableRipple
            />
            {evalRows && (
              <Tab
                value="evals"
                label="Evals"
                data-testid="agent-tab-evals"
                disableRipple
              />
            )}
            {memoryRows && (
              <Tab
                value="memory"
                label="Memory"
                data-testid="agent-tab-memory"
                disableRipple
              />
            )}
            {approvalRows && (
              <Tab
                value="approvals"
                label={
                  approvalRows.length > 0
                    ? `Waiting Approvals (${approvalRows.length})`
                    : "Waiting Approvals"
                }
                data-testid="agent-tab-approvals"
                disableRipple
              />
            )}
          </Tabs>
        </Box>
        {shownTab === "overview" && (
          <>
            <Section title="Environments">
              <EnvironmentsTable agent={agent} />
            </Section>
            <Section title="Activity (24 h)">
              <ActivityTiles
                activity={agent.activity}
                showSpend={reportsSpend(source, agent.activity)}
              />
            </Section>
            <Section title="Recent runs">
              {source === "local" ? (
                <LocalRuns id={agent.id} />
              ) : (
                <HostedRuns agent={agent} />
              )}
            </Section>
          </>
        )}
        {shownTab === "evals" && (
          <Box role="tabpanel" data-testid="agent-panel-evals">
            <Section title="Evals">
              <EvalsPanel rows={evalRows} />
            </Section>
          </Box>
        )}
        {shownTab === "memory" && (
          <Box role="tabpanel" data-testid="agent-panel-memory">
            <Section title="Memory">
              <MemoryPanel rows={memoryRows} />
            </Section>
          </Box>
        )}
        {shownTab === "approvals" && (
          <Box role="tabpanel" data-testid="agent-panel-approvals">
            <Section title="Waiting Approvals">
              <WaitingApprovalsPanel rows={approvalRows} />
            </Section>
          </Box>
        )}
      </Box>
    </DeploymentsFrame>
  );
}

/** This page has no session gate, so it holds the way to confirm itself. */
export default function AgentRecordPage() {
  return (
    <OmegaReauth>
      <ReauthNotice />
      <AgentRecord />
    </OmegaReauth>
  );
}
