import React from "react";
import PropTypes from "prop-types";

import { Box, Stack, TableCell, Typography } from "@mui/material";

import { EMPTY } from "../../utils/formatters";
import EventTime from "../../components/EventTime";
import { eventTimeIso } from "../../utils/eventTime";
import RunLink from "../RunLink";
import CopyReference from "../CopyReference";
import { BILLING_MODES, CREDENTIAL_TYPES, labelOf } from "../explorerLabels";

// Cells for the Agent & billing columns (gatewayColumns.js). A log from before
// log entry v2 has none of these fields and shows a dash in each. A request's
// cost is the built-in Cost column alone.

const present = (value) => value != null && value !== "";

const READERS = {
  billingMode: (log) =>
    present(log.billing_mode) ? labelOf(BILLING_MODES, log.billing_mode) : null,
  credentialType: (log) =>
    present(log.credential_type)
      ? labelOf(CREDENTIAL_TYPES, log.credential_type)
      : null,
  // A pre-v2 row keeps the column's default of 1, which counts nothing; only
  // a v2 row, which always carries a generation id, has a real count.
  attemptCount: (log) =>
    present(log.generation_id) && present(log.attempt_count)
      ? String(log.attempt_count)
      : null,
  agentId: (log) => (present(log.agent_id) ? log.agent_id : null),
  agentStep: (log) => (present(log.agent_step) ? log.agent_step : null),
};

// A request that named its agent before the log kept it (agent_recorded
// false) says so: a dash would read as a request that sent none.
const AGENT_COLUMNS = new Set(["agentId", "agentStep", "agentRunId"]);
export const NOT_RECORDED = "Not recorded";

function runName(run, runId) {
  return [run?.name, run?.label]
    .map((name) => (typeof name === "string" ? name.trim() : ""))
    .find((name) => name && name !== runId.trim());
}

/** An Agent & billing value, bare (the logs grid) or in GatewayCell. */

export const GatewayValue = React.memo(function GatewayValue({
  column,
  log,
  runMetadataById,
  observedRunMetadata,
}) {
  if (AGENT_COLUMNS.has(column) && log.agent_recorded === false) {
    return (
      <Typography variant="body2" color="text.secondary" noWrap>
        {NOT_RECORDED}
      </Typography>
    );
  }
  if (column === "agentRunId") {
    if (!present(log.agent_run_id)) {
      return (
        <Typography variant="body2" lineHeight="inherit">
          {EMPTY}
        </Typography>
      );
    }
    const runId = String(log.agent_run_id);
    const run = runMetadataById?.get(runId);
    // Some metadata uses the id as a fallback name; keep it behind Copy reference.
    const observed = observedRunMetadata?.get(runId);
    const name = runName(run, runId) || observed?.name;
    // Use the run's own start time, never the request's timestamp.
    const startedAt = eventTimeIso(run?.startedAt) || observed?.startedAt;
    const time = startedAt ? <EventTime value={startedAt} /> : null;
    const label = name || (time ? <>Run · {time}</> : "Unnamed run");
    return (
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ "& > .MuiButton-root": { flexShrink: 0 } }}
      >
        <Box sx={{ minWidth: 0, display: "flex", flexDirection: "column" }}>
          <RunLink
            runId={runId}
            label={label}
            title={name}
            aria-label={!name && !time ? "Open run (unnamed)" : undefined}
            color="text.link"
            variant="s1"
            noWrap
            sx={{
              fontFamily: "inherit",
              ...(name && time && { lineHeight: "13px" }),
              "&:focus-visible": {
                outline: (theme) => `2px solid ${theme.palette.border.focus}`,
                outlineOffset: 2,
              },
            }}
          />
          {name && time && (
            <Typography
              component="span"
              variant="s2"
              color="text.secondary"
              noWrap
            >
              {time}
            </Typography>
          )}
        </Box>
        <CopyReference value={runId} noun="run" />
      </Stack>
    );
  }
  const value = READERS[column]?.(log) ?? null;
  return (
    <Typography variant="body2" lineHeight="inherit" noWrap>
      {value ?? EMPTY}
    </Typography>
  );
});

GatewayValue.propTypes = {
  column: PropTypes.string.isRequired,
  log: PropTypes.object.isRequired,

  runMetadataById: PropTypes.instanceOf(Map),
  observedRunMetadata: PropTypes.instanceOf(Map),
};

const GatewayCell = React.memo(function GatewayCell({ column, log }) {
  return (
    <TableCell>
      <GatewayValue column={column} log={log} />
    </TableCell>
  );
});

GatewayCell.propTypes = {
  column: PropTypes.string.isRequired,
  log: PropTypes.object.isRequired,
};

export default GatewayCell;
