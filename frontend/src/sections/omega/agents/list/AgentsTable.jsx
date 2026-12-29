import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { Link as RouterLink } from "react-router-dom";

import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { EnvironmentChips, SourceChip } from "../components/AgentChips";
import {
  count,
  estimatedSpend,
  lastRun,
  ownerLabel,
  reportsSpend,
  typeLabel,
} from "../lib/format";
import { agentPath } from "../lib/links";
import usePhone from "./usePhone";
import { SourceStatusCard, SourceStatusRow } from "./SourceStatus";

const SPEND_COLUMN = "Estimated spend (24 h)";

const COLUMNS = [
  "Name",
  "Source",
  "Type",
  "Owner",
  "Environments",
  "Runs (24 h)",
  "Failed (24 h)",
  SPEND_COLUMN,
  "Last run",
];

const headCell = {
  typography: "s2",
  fontWeight: 500,
  color: "text.tertiary",
  bgcolor: "background.subtle",
  borderColor: "divider",
  height: TABLE_HEADER_HEIGHT.default,
  py: 0.75,
};

function NameLink({ agent }) {
  return (
    <Link
      component={RouterLink}
      to={agentPath(agent._source, agent.id)}
      underline="hover"
      typography="s1"
      fontWeight="fontWeightMedium"
      color="text.primary"
      sx={{ overflowWrap: "anywhere" }}
    >
      {agent.name}
    </Link>
  );
}

NameLink.propTypes = { agent: PropTypes.object.isRequired };

function cells(agent) {
  const activity = agent.activity || {};
  return {
    runs: count(activity.runs24h),
    failed: count(activity.failed24h),
    spend: estimatedSpend(activity.costUsd24h),
    last: lastRun(activity.lastRunAt),
  };
}

function AgentCard({ agent }) {
  const values = cells(agent);
  const fields = [
    ["Owner", ownerLabel(agent.owner)],
    ["Runs (24 h)", values.runs],
    ["Failed (24 h)", values.failed],
    ...(reportsSpend(agent._source, agent.activity) ? [[SPEND_COLUMN, values.spend]] : []),
    ["Last run", values.last],
  ];
  return (
    <Box
      data-testid="agent-card"
      data-source={agent._source}
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <Box sx={{ display: "flex", justifyContent: "space-between", gap: 1 }}>
        <NameLink agent={agent} />
        <SourceChip source={agent._source} />
      </Box>
      <Typography typography="s2" color="text.secondary">
        {typeLabel(agent.type)}
      </Typography>
      <EnvironmentChips agent={agent} />
      {fields.map(([label, value]) => (
        <Box
          key={label}
          sx={{ display: "flex", justifyContent: "space-between", gap: 1 }}
        >
          <Typography typography="s2" color="text.secondary">
            {label}
          </Typography>
          <Typography typography="s2" color="text.primary">
            {value}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

AgentCard.propTypes = { agent: PropTypes.object.isRequired };

const bodyCell = { typography: "s1", color: "text.primary" };

/** Agents (each carrying _source) as a table, or cards on a phone; then the source status rows. */
export default function AgentsTable({ agents, statuses, onRetry }) {
  const phone = usePhone();
  const showSpend = agents.some((a) => reportsSpend(a._source, a.activity));
  const columns = COLUMNS.filter((name) => name !== SPEND_COLUMN || showSpend);

  if (phone) {
    return (
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        {agents.map((agent) => (
          <AgentCard key={`${agent._source}-${agent.id}`} agent={agent} />
        ))}
        {statuses.map((status) => (
          <SourceStatusCard
            key={status.source}
            status={status}
            onRetry={() => onRetry(status.source)}
          />
        ))}
      </Box>
    );
  }

  return (
    <Box
      sx={{
        borderTop: "1px solid",
        borderColor: "divider",
        overflowX: "auto",
      }}
    >
      <Table size="small" aria-label="Agents">
        <TableHead>
          <TableRow>
            {columns.map((column) => (
              <TableCell key={column} sx={headCell}>
                {column}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {agents.map((agent) => {
            const values = cells(agent);
            return (
              <TableRow
                key={`${agent._source}-${agent.id}`}
                hover
                data-testid="agent-row"
                data-source={agent._source}
                sx={{
                  height: ROW_HEIGHT.default,
                  "& td": { borderColor: "divider", py: 1 },
                }}
              >
                <TableCell>
                  <NameLink agent={agent} />
                </TableCell>
                <TableCell>
                  <SourceChip source={agent._source} />
                </TableCell>
                <TableCell sx={bodyCell}>{typeLabel(agent.type)}</TableCell>
                <TableCell sx={bodyCell}>{ownerLabel(agent.owner)}</TableCell>
                <TableCell>
                  <EnvironmentChips agent={agent} />
                </TableCell>
                <TableCell sx={{ ...bodyCell, fontVariantNumeric: "tabular-nums" }}>
                  {values.runs}
                </TableCell>
                <TableCell sx={{ ...bodyCell, fontVariantNumeric: "tabular-nums" }}>
                  {values.failed}
                </TableCell>
                {showSpend && (
                  <TableCell
                    sx={{
                      ...bodyCell,
                      whiteSpace: "nowrap",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {values.spend}
                  </TableCell>
                )}
                <TableCell
                  sx={{
                    ...bodyCell,
                    color: "text.tertiary",
                    whiteSpace: "nowrap",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {values.last}
                </TableCell>
              </TableRow>
            );
          })}
          {statuses.map((status) => (
            <SourceStatusRow
              key={status.source}
              status={status}
              columns={columns.length}
              onRetry={() => onRetry(status.source)}
            />
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}

AgentsTable.propTypes = {
  agents: PropTypes.array.isRequired,
  statuses: PropTypes.array.isRequired,
  onRetry: PropTypes.func.isRequired,
};
