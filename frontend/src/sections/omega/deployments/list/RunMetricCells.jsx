import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Skeleton from "@mui/material/Skeleton";
import Tooltip from "@mui/material/Tooltip";
import { Link as RouterLink } from "react-router-dom";

import { RUN_METRICS_ERROR } from "../api/runSummaryApi";
import { relativeTime } from "../lib/format";
import { deploymentPath } from "../lib/links";
import {
  NO_VALUE,
  OBSERVE_FAILING,
  OBSERVE_PENDING,
  formatErrors,
  formatEstimatedSpend,
  formatRuns,
  windowLabel,
} from "../lib/runMetrics";

export const METRICS_WINDOW = "24h";

const win = windowLabel(METRICS_WINDOW);

export const NOT_LINKED_NOTE =
  "No traces have reached Observe. The Traces card on Overview says why.";

const stop = (event) => event.stopPropagation();

/** The four metrics: heading/label, and how each reads for a summary. */
export const RUN_METRICS = [
  { key: "runs", label: `Runs (${win})`, read: (s) => formatRuns(s.runs) },
  {
    key: "errors",
    label: `Errors (${win})`,
    read: (s) => formatErrors(s.errors, s.error_rate),
  },
  {
    key: "spend",
    label: `Estimated spend (${win})`,
    read: (s) => formatEstimatedSpend(s.cost),
  },
  {
    key: "last",
    label: "Last run",
    read: (s) => (s.last_run_at && relativeTime(s.last_run_at)) || NO_VALUE,
    title: (s) => s.last_run_at || undefined,
  },
];

/**
 * How one deployment's metrics stand, from its Observe link
 * (observeLinkState): "unlinked", "pending" or "failing" (with the safe
 * `reason`, or null) are not read at all; a linked one is "loading", "error"
 * (the batch failed or left this project out) or "ready".
 */
export function metricsState(link, query) {
  if (link.kind === "pending") return { kind: "pending" };
  if (link.kind === "failing") {
    return { kind: "failing", reason: link.reason || null };
  }
  if (link.kind !== "linked") return { kind: "unlinked" };
  const { projectId } = link;
  if (query.isLoading) return { kind: "loading" };
  const summary = query.data?.byProject?.[projectId];
  if (summary) return { kind: "ready", summary };
  return { kind: "error" };
}

/** One metric's value (or its loading / failure stand-in). */
export function MetricValue({ metric, state }) {
  if (state.kind === "loading") {
    return (
      <Skeleton
        data-testid="run-metrics-loading"
        variant="text"
        width={56}
        sx={{ maxWidth: "100%" }}
      />
    );
  }
  if (state.kind === "error") {
    return (
      <Tooltip title={RUN_METRICS_ERROR}>
        <Box
          component="span"
          tabIndex={0}
          aria-label={RUN_METRICS_ERROR}
          onClick={stop}
          onKeyDown={stop}
          sx={{ color: "text.secondary", cursor: "help" }}
        >
          {NO_VALUE}
        </Box>
      </Tooltip>
    );
  }
  const { summary } = state;
  return (
    <span title={metric.title ? metric.title(summary) : undefined}>
      {metric.read(summary)}
    </span>
  );
}

MetricValue.propTypes = {
  metric: PropTypes.object.isRequired,
  state: PropTypes.object.isRequired,
};

/** "Not linked": there is no Observe project to read runs from. */
export function NotLinked({ deploymentId, tabIndex }) {
  return (
    <Link
      component={RouterLink}
      to={deploymentPath(deploymentId)}
      title={NOT_LINKED_NOTE}
      tabIndex={tabIndex}
      onClick={stop}
      onKeyDown={stop}
      underline="hover"
      typography="s1"
      color="text.secondary"
    >
      Not linked
    </Link>
  );
}

NotLinked.propTypes = {
  deploymentId: PropTypes.string.isRequired,
  tabIndex: PropTypes.number,
};

/** "Linking to Observe…": the link is being set up; there is nothing to read. */
export function LinkPending() {
  return (
    <Box component="span" sx={{ typography: "s1", color: "text.secondary" }}>
      {OBSERVE_PENDING}
    </Box>
  );
}

/**
 * "Traces aren't reaching Observe", the server's reason when it is safe to
 * show, and a link to the deployment's Overview (the Observe card says more).
 */
export function LinkFailing({ deploymentId, reason, tabIndex }) {
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 0.25, minWidth: 0 }}
    >
      <Box component="span" sx={{ typography: "s1", color: "error.main" }}>
        {OBSERVE_FAILING}
      </Box>
      {reason && (
        <Box
          component="span"
          sx={{ typography: "s2", color: "text.secondary" }}
        >
          {reason}
        </Box>
      )}
      <Link
        component={RouterLink}
        to={deploymentPath(deploymentId)}
        tabIndex={tabIndex}
        onClick={stop}
        onKeyDown={stop}
        underline="hover"
        typography="s2"
        color="text.secondary"
      >
        View on Overview
      </Link>
    </Box>
  );
}

LinkFailing.propTypes = {
  deploymentId: PropTypes.string.isRequired,
  reason: PropTypes.string,
  tabIndex: PropTypes.number,
};

/** The metric cells' stand-in when the link is not "linked", else null. */
export function LinkStatus({ deploymentId, state, tabIndex }) {
  if (state.kind === "pending") return <LinkPending />;
  if (state.kind === "failing") {
    return (
      <LinkFailing
        deploymentId={deploymentId}
        reason={state.reason}
        tabIndex={tabIndex}
      />
    );
  }
  if (state.kind === "unlinked") {
    return <NotLinked deploymentId={deploymentId} tabIndex={tabIndex} />;
  }
  return null;
}

LinkStatus.propTypes = {
  deploymentId: PropTypes.string.isRequired,
  state: PropTypes.object.isRequired,
  tabIndex: PropTypes.number,
};

/** True when the link is not "linked", so there are no metrics to show. */
export const hasNoMetrics = (state) =>
  state.kind === "unlinked" ||
  state.kind === "pending" ||
  state.kind === "failing";

/** The phone card's labelled metrics. */
export function CardMetrics({ deploymentId, state }) {
  if (hasNoMetrics(state)) {
    return (
      <Box sx={{ display: "flex", gap: 1, typography: "s2" }}>
        <Box component="span" sx={{ color: "text.secondary" }}>
          Runs
        </Box>
        <LinkStatus deploymentId={deploymentId} state={state} tabIndex={-1} />
      </Box>
    );
  }
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
        gap: 1,
      }}
    >
      {RUN_METRICS.map((metric) => (
        <Box key={metric.key} sx={{ minWidth: 0 }}>
          <Box typography="s3" color="text.secondary">
            {metric.label}
          </Box>
          <Box typography="s1" color="text.primary">
            <MetricValue metric={metric} state={state} />
          </Box>
        </Box>
      ))}
    </Box>
  );
}

CardMetrics.propTypes = {
  deploymentId: PropTypes.string.isRequired,
  state: PropTypes.object.isRequired,
};
