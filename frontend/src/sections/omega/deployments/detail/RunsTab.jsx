import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";
import { useSearchParams } from "react-router-dom";

import { RouterLink } from "src/routes/components";
import { dsRadius, dsTypography } from "src/theme/ds-tokens";
import { buildObserveLink } from "src/sections/omega/shared/observeLinks";

import {
  RUN_METRICS_ERROR,
  RUN_WINDOWS,
  useRunSummary,
} from "../api/runSummaryApi";
import DeployIcon from "../components/DeployIcon";
import StatePanel from "../components/StatePanel";
import { absoluteTime, relativeTime } from "../lib/format";
import { deploymentPath } from "../lib/links";
import {
  NO_VALUE,
  formatErrorRate,
  formatEstimatedSpend,
  formatLatency,
  formatRuns,
  OBSERVE_FAILING,
  OBSERVE_NOT_LINKED,
  OBSERVE_PENDING,
  observeLinkState,
  windowLabel,
  windowPhrase,
} from "../lib/runMetrics";
import AgentCrossLink from "./AgentCrossLink";
import RunTraces from "./runs/RunTraces";

const DEFAULT_WINDOW = "24h";

function Tile({ title, value, note, valueTitle }) {
  return (
    <Box
      role="group"
      aria-label={title}
      sx={{
        px: 2,
        py: 1.5,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 0.25,
        borderColor: "divider",
        "&:not(:first-of-type)": {
          borderLeft: { xs: 0, md: "1px solid" },
          borderTop: { xs: "1px solid", md: 0 },
          borderColor: "divider",
        },
      }}
    >
      <Typography typography="s2" color="text.tertiary">
        {title}
      </Typography>
      <Typography
        sx={{
          ...dsTypography.metric_lg,
          fontSize: 20,
          lineHeight: "28px",
          fontWeight: 600,
          color: "text.primary",
          fontVariantNumeric: "tabular-nums",
          overflowWrap: "anywhere",
        }}
        title={valueTitle}
      >
        {value}
      </Typography>
      {note ? (
        <Typography typography="s2" color="text.tertiary">
          {note}
        </Typography>
      ) : null}
    </Box>
  );
}

Tile.propTypes = {
  title: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
  note: PropTypes.node,
  valueTitle: PropTypes.string,
};

const TILE_GRID = {
  display: "grid",
  gridTemplateColumns: {
    xs: "1fr",
    md: "repeat(5, minmax(0, 1fr))",
  },
  border: "1px solid",
  borderColor: "divider",
  borderRadius: `${dsRadius.lg}px`,
  bgcolor: "background.paper",
  overflow: "hidden",
};

function TileSkeletons() {
  return (
    <Box
      data-testid="run-tiles-loading"
      sx={{
        display: "grid",
        gap: 1.5,
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: "repeat(5, minmax(0, 1fr))",
        },
      }}
    >
      {Array.from({ length: 5 }, (_, index) => (
        <Skeleton key={index} variant="rounded" height={76} />
      ))}
    </Box>
  );
}

function Tiles({ summary }) {
  const latency = summary.latency_ms;
  return (
    <Box sx={TILE_GRID}>
      <Tile title="Runs" value={formatRuns(summary.runs)} />
      <Tile
        title="Errors"
        value={formatRuns(summary.errors)}
        note={
          summary.error_rate == null
            ? null
            : `${formatErrorRate(summary.error_rate)} error rate`
        }
      />
      <Tile
        title="p50 / p95 latency"
        value={
          latency
            ? `${formatLatency(latency.p50)} / ${formatLatency(latency.p95)}`
            : NO_VALUE
        }
      />
      <Tile
        title="Estimated spend"
        value={formatEstimatedSpend(summary.cost)}
      />
      <Tile
        title="Last run"
        value={
          summary.last_run_at
            ? relativeTime(summary.last_run_at) || NO_VALUE
            : NO_VALUE
        }
        valueTitle={
          summary.last_run_at ? absoluteTime(summary.last_run_at) : undefined
        }
      />
    </Box>
  );
}

Tiles.propTypes = { summary: PropTypes.object.isRequired };

function WindowSwitch({ window, onChange }) {
  return (
    <ToggleButtonGroup
      exclusive
      size="small"
      value={window}
      aria-label="Window"
      onChange={(_, next) => next && onChange(next)}
    >
      {RUN_WINDOWS.map((key) => (
        <ToggleButton key={key} value={key}>
          {windowLabel(key)}
        </ToggleButton>
      ))}
    </ToggleButtonGroup>
  );
}

WindowSwitch.propTypes = {
  window: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};

function OverviewButton({ deployment }) {
  return (
    <Button
      component={RouterLink}
      href={deploymentPath(deployment.id)}
      variant="outlined"
      color="inherit"
      size="small"
    >
      See Traces on Overview
    </Button>
  );
}

OverviewButton.propTypes = { deployment: PropTypes.object.isRequired };

function NotLinked({ deployment }) {
  return (
    <StatePanel
      compact
      icon="pulse"
      title={OBSERVE_NOT_LINKED}
      action={<OverviewButton deployment={deployment} />}
    />
  );
}

NotLinked.propTypes = { deployment: PropTypes.object.isRequired };

function Failing({ deployment, reason }) {
  return (
    <StatePanel
      compact
      icon="alert"
      title={OBSERVE_FAILING}
      description={reason || undefined}
      action={<OverviewButton deployment={deployment} />}
    />
  );
}

Failing.propTypes = {
  deployment: PropTypes.object.isRequired,
  reason: PropTypes.string,
};

function Linked({ deployment, projectId }) {
  const [params, setParams] = useSearchParams();
  const asked = params.get("window");
  const window = RUN_WINDOWS.includes(asked) ? asked : DEFAULT_WINDOW;
  const query = useRunSummary(projectId, window);
  const summary = query.data;

  const href = buildObserveLink({
    projectId,
    deploymentId: deployment.id,
    deploymentName: deployment.name,
    returnTo: deploymentPath(deployment.id, "runs"),
    location: globalThis.location,
    window,
  });

  const selectWindow = (next) =>
    setParams(
      (prev) => {
        const copy = new URLSearchParams(prev);
        copy.set("window", next);
        return copy;
      },
      { replace: true },
    );

  let body;
  if (query.isError) {
    body = (
      <StatePanel
        compact
        icon="alert"
        title={RUN_METRICS_ERROR}
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => query.refetch()}
          >
            Retry
          </Button>
        }
      />
    );
  } else if (!summary) {
    body = <TileSkeletons />;
  } else if (summary.runs === 0) {
    body = (
      <StatePanel
        compact
        icon="pulse"
        title={`No runs in ${windowPhrase(window)}`}
      />
    );
  } else {
    body = (
      <>
        <Tiles summary={summary} />
        <RunTraces projectId={projectId} window={window} />
      </>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1.5,
        }}
      >
        <WindowSwitch window={window} onChange={selectWindow} />
        {href ? (
          <Button
            component={RouterLink}
            href={href}
            variant="outlined"
            color="inherit"
            size="small"
            startIcon={<DeployIcon name="external" size={14} />}
          >
            Open in Observe
          </Button>
        ) : null}
      </Box>
      {body}
    </Box>
  );
}

Linked.propTypes = {
  deployment: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
};

/**
 * Run metrics for the deployment's Observe project over 24 h, 7 d or 30 d,
 * with that project's recent traces below. Until the deployment is linked
 * (pending, failing, off, no relay) there is nothing to ask for, so no metrics
 * request is made and no figure is shown.
 */
function RunsBody({ deployment }) {
  const state = observeLinkState(deployment);
  switch (state.kind) {
    case "linked":
      return <Linked deployment={deployment} projectId={state.projectId} />;
    case "pending":
      return <StatePanel compact icon="pulse" title={OBSERVE_PENDING} />;
    case "failing":
      return <Failing deployment={deployment} reason={state.reason} />;
    default:
      return <NotLinked deployment={deployment} />;
  }
}

export default function RunsTab({ deployment }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <AgentCrossLink deploymentId={deployment.id} />
      <RunsBody deployment={deployment} />
    </Box>
  );
}

RunsBody.propTypes = { deployment: PropTypes.object.isRequired };
RunsTab.propTypes = { deployment: PropTypes.object.isRequired };
