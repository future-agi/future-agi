import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";
import { Link as RouterLink, useNavigate } from "react-router-dom";

import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { StatusChip } from "../components/StatusChip";
import ManageMenu from "../detail/manage/ManageMenu";
import {
  lastFailureOf,
  listStatusOf,
  servingRevision,
} from "../lib/deploymentStatus";
import {
  UNDELETED,
  UNDELETED_LABEL,
  displayUrl,
  relativeTime,
} from "../lib/format";
import { deleteFailureOf, holdOf, startWaitOf } from "../lib/holdState";
import { deploymentPath } from "../lib/links";
import { hostOnlyNote, isHostOnly } from "../lib/reach";
import { observeLinkState } from "../lib/runMetrics";
import { useRunSummaries } from "../api/runSummaryApi";
import {
  CardMetrics,
  METRICS_WINDOW,
  LinkStatus,
  MetricValue,
  RUN_METRICS,
  hasNoMetrics,
  metricsState,
} from "./RunMetricCells";

const COLUMNS = [
  { label: "Name", width: "15%" },
  { label: "Status", width: "14%" },
  { label: "Live revision", width: "8%" },
  { label: "URL", width: "12%" },
  { label: "Updated", width: "8%" },
  ...RUN_METRICS.map((metric, index) => ({
    label: metric.label,
    width: ["7%", "7%", "12%", "8%"][index],
  })),
  { label: "", width: "9%" },
];
const EMPTY = "—";
const mono = { fontFamily: "monospace", fontSize: 11 };
const stop = (event) => event.stopPropagation();

function liveText(deployment) {
  const live = servingRevision(deployment);
  return live === null ? EMPTY : `Revision ${live}`;
}

/**
 * The deployment's address. Only this host can reach it today (lib/reach.js),
 * and opened in a browser it is the deployment's own Studio page asking for
 * the access token, so it is text, never a link; a deployment with a network
 * address links to it.
 */
function UrlLink({ deployment }) {
  const { url } = deployment;
  if (!url) return <span>{EMPTY}</span>;
  if (isHostOnly(deployment)) {
    return (
      <Box
        component="span"
        title={hostOnlyNote(deployment)}
        sx={{ ...mono, color: "text.primary" }}
        data-testid="deployment-url"
        data-reach="deployment-host"
      >
        {displayUrl(url)}
      </Box>
    );
  }
  return (
    <Link
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      underline="hover"
      onClick={stop}
      onKeyDown={stop}
      sx={{ ...mono, color: "text.primary" }}
      data-testid="deployment-url"
    >
      {displayUrl(url)}
    </Link>
  );
}

UrlLink.propTypes = { deployment: PropTypes.object.isRequired };

function NameCell({ deployment, tabIndex, wrap = false }) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Link
        component={RouterLink}
        to={deploymentPath(deployment.id)}
        tabIndex={tabIndex}
        onClick={stop}
        onKeyDown={stop}
        underline="hover"
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
        sx={{ display: "block", overflowWrap: "anywhere" }}
        noWrap={!wrap}
      >
        {deployment.name}
      </Link>
      <Typography typography="s3" color="text.secondary" sx={mono} noWrap>
        {deployment.id}
      </Typography>
    </Box>
  );
}

NameCell.propTypes = {
  deployment: PropTypes.object.isRequired,
  tabIndex: PropTypes.number,
  wrap: PropTypes.bool,
};

/**
 * The status. "Not fully deleted", with the reason as its title, when a delete
 * failed and the agent does not run; when it runs on, or is paused or stopped,
 * that comes under its status. An agent that is down and that the server starts
 * again has the server's words as its title. Under Paused also: that the last
 * change failed, which the word hides.
 */
function StatusCell({ deployment }) {
  const failure = deleteFailureOf(deployment);
  const lastFailure = lastFailureOf(deployment);
  if (holdOf(deployment)?.kind === UNDELETED) {
    return (
      <Box title={failure} data-testid="delete-failed">
        <StatusChip status={UNDELETED} />
      </Box>
    );
  }
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
      <Box title={startWaitOf(deployment) ?? undefined}>
        <StatusChip
          status={deployment.status}
          hostOnly={isHostOnly(deployment)}
          stopped={deployment.stopped}
          paused={deployment.suspended}
          wrap
          {...listStatusOf(deployment)}
        />
      </Box>
      {startWaitOf(deployment) && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="starts-again"
        >
          Starts again by itself
        </Typography>
      )}
      {failure && (
        <Typography
          typography="s3"
          color="error.main"
          title={failure}
          data-testid="delete-failed"
        >
          {UNDELETED_LABEL}
        </Typography>
      )}
      {deployment.suspended && !deployment.stopped && lastFailure && (
        <Typography
          typography="s3"
          color="error.main"
          title={`Open ${deployment.name} to see why`}
          data-testid="last-change-failed"
        >
          Last {lastFailure.word} {lastFailure.outcome}
        </Typography>
      )}
    </Box>
  );
}

StatusCell.propTypes = { deployment: PropTypes.object.isRequired };

function DeploymentCard({ deployment, metrics, onManage, onOpen }) {
  return (
    <Box
      role="link"
      tabIndex={0}
      onClick={onOpen}
      onKeyDown={(event) => {
        if (event.key === "Enter") onOpen();
      }}
      data-testid="deployment-row"
      data-deployment-id={deployment.id}
      sx={{
        cursor: "pointer",
        display: "flex",
        flexDirection: "column",
        gap: 1,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        "&:hover": { borderColor: "text.disabled" },
      }}
    >
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          gap: 1,
          minWidth: 0,
          // The status stays readable while the adjacent name can shrink.
          "& > *:not(:first-of-type), & [data-status]": { flexShrink: 0 },
        }}
      >
        <NameCell deployment={deployment} tabIndex={-1} wrap />
        <Box
          sx={{
            display: "flex",
            alignItems: "flex-start",
            gap: 0.5,
            // A long status goes on in a second line, as a long name does.
            maxWidth: "60%",
          }}
        >
          <StatusCell deployment={deployment} />
          <ManageMenu deployment={deployment} compact onChoose={onManage} />
        </Box>
      </Box>
      <Box
        sx={{
          minWidth: 0,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        <UrlLink deployment={deployment} />
      </Box>
      <Typography typography="s2" color="text.secondary">
        {liveText(deployment)} · updated {relativeTime(deployment.updatedAt)}
      </Typography>
      <CardMetrics deploymentId={deployment.id} state={metrics} />
    </Box>
  );
}

DeploymentCard.propTypes = {
  metrics: PropTypes.object.isRequired,
  deployment: PropTypes.object.isRequired,
  onManage: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
};

function MetricCells({ deploymentId, state }) {
  if (hasNoMetrics(state)) {
    return (
      <TableCell colSpan={RUN_METRICS.length}>
        <LinkStatus deploymentId={deploymentId} state={state} />
      </TableCell>
    );
  }
  return RUN_METRICS.map((metric) => (
    <TableCell
      key={metric.key}
      sx={{ typography: "s1", color: "text.primary", whiteSpace: "nowrap" }}
    >
      <MetricValue metric={metric} state={state} />
    </TableCell>
  ));
}

MetricCells.propTypes = {
  deploymentId: PropTypes.string.isRequired,
  state: PropTypes.object.isRequired,
};

const headCell = {
  typography: "s2",
  fontWeight: 500,
  color: "text.tertiary",
  bgcolor: "background.subtle",
  borderColor: "divider",
  height: TABLE_HEADER_HEIGHT.default,
  py: 0.75,
  whiteSpace: "nowrap",
};

/**
 * The rows. `onManage(kind, deployment)` opens the dialog of an action chosen
 * in a row's menu; the page keeps it, as a row can leave the list meanwhile.
 */
export default function DeploymentsTable({ deployments, onManage }) {
  const theme = useTheme();
  const narrow = useMediaQuery(theme.breakpoints.down("md"));
  const navigate = useNavigate();
  const open = (deployment) => navigate(deploymentPath(deployment.id));
  // One batch call for every linked project on the page, never one per row.
  // Only a linked deployment has a project to read: a pending, failing, off or
  // relay-less one shows its link state and is never asked about.
  const links = new Map(
    deployments.map((deployment) => [
      deployment.id,
      observeLinkState(deployment),
    ]),
  );
  const summaries = useRunSummaries(
    deployments.map((deployment) => {
      const link = links.get(deployment.id);
      return link.kind === "linked" ? link.projectId : null;
    }),
    METRICS_WINDOW,
  );
  const metricsOf = (deployment) =>
    metricsState(links.get(deployment.id), summaries);

  if (narrow) {
    return (
      <Box
        data-testid="deployments-list"
        sx={{ display: "flex", flexDirection: "column", gap: 1 }}
      >
        {deployments.map((deployment) => (
          <DeploymentCard
            key={deployment.id}
            deployment={deployment}
            metrics={metricsOf(deployment)}
            onManage={(kind) => onManage(kind, deployment)}
            onOpen={() => open(deployment)}
          />
        ))}
      </Box>
    );
  }

  return (
    <Box
      data-testid="deployments-list"
      sx={{
        overflowX: "auto",
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Table size="small" sx={{ tableLayout: "fixed" }}>
        <TableHead>
          <TableRow>
            {COLUMNS.map((column) => (
              <TableCell
                key={column.label}
                sx={{ ...headCell, width: column.width }}
              >
                {column.label}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {deployments.map((deployment) => (
            <TableRow
              key={deployment.id}
              hover
              data-testid="deployment-row"
              data-deployment-id={deployment.id}
              onClick={() => open(deployment)}
              sx={{
                cursor: "pointer",
                height: ROW_HEIGHT.twoLine,
                "& td": { borderColor: "divider", py: 1 },
              }}
            >
              <TableCell>
                <NameCell deployment={deployment} />
              </TableCell>
              <TableCell>
                <StatusCell deployment={deployment} />
              </TableCell>
              <TableCell
                sx={{
                  typography: "s1",
                  color: "text.primary",
                  whiteSpace: "nowrap",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {liveText(deployment)}
              </TableCell>
              <TableCell
                sx={{
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                <UrlLink deployment={deployment} />
              </TableCell>
              <TableCell
                sx={{
                  typography: "s1",
                  color: "text.tertiary",
                  whiteSpace: "nowrap",
                  fontVariantNumeric: "tabular-nums",
                }}
                title={deployment.updatedAt}
              >
                {relativeTime(deployment.updatedAt)}
              </TableCell>
              <MetricCells
                deploymentId={deployment.id}
                state={metricsOf(deployment)}
              />
              <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                <Button
                  size="small"
                  variant="text"
                  color="primary"
                  onClick={(e) => {
                    e.stopPropagation();
                    open(deployment);
                  }}
                  data-testid={`deployment-open-${deployment.id}`}
                  sx={{ minWidth: 0, px: 1 }}
                >
                  Open →
                </Button>
                <ManageMenu
                  deployment={deployment}
                  compact
                  onChoose={(kind) => onManage(kind, deployment)}
                />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}

DeploymentsTable.propTypes = {
  deployments: PropTypes.arrayOf(PropTypes.object).isRequired,
  onManage: PropTypes.func.isRequired,
};
