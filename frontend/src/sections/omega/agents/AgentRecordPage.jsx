import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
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
  NOT_READY_TEXT,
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
const NOT_CONNECTED = "Connect an Omega server to see local agents";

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
      <Iconify icon="solar:copy-linear" width={16} />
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

function ActivityTiles({ activity }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "repeat(2, 1fr)", md: "repeat(5, 1fr)" },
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
      <Tile
        testId="activity-spend"
        label="Estimated spend"
        value={estimatedSpend(activity?.costUsd24h)}
      />
      <Tile
        testId="activity-last-run"
        label="Last run"
        value={lastRun(activity?.lastRunAt)}
      />
    </Box>
  );
}

ActivityTiles.propTypes = { activity: PropTypes.object };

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
      return <StudioPanel title={NOT_CONNECTED} />;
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

export default function AgentRecordPage() {
  const { source, id } = useParams();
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
  if (query.isError) {
    return (
      <DeploymentsFrame
        testId="omega-tab-agent-record"
        title="Agent"
        back={BACK}
      >
        <Failure error={query.error} onRetry={() => query.refetch()} />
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
        <Section title="Environments">
          <EnvironmentsTable agent={agent} />
        </Section>
        <Section title="Activity (24 h)">
          <ActivityTiles activity={agent.activity} />
        </Section>
        <Section title="Recent runs">
          {source === "local" ? (
            <LocalRuns id={agent.id} />
          ) : (
            <HostedRuns agent={agent} />
          )}
        </Section>
      </Box>
    </DeploymentsFrame>
  );
}
