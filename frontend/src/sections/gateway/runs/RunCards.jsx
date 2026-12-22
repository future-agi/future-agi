import React from "react";
import PropTypes from "prop-types";

import StackedRowCards from "../components/StackedRowCards";
import { GatewayStatusChip } from "../components/frame";
import EventTime from "../components/EventTime";
import { Box, Stack } from "@mui/material";
import RunLink from "../logs/RunLink";
import CopyReference from "../logs/CopyReference";
import { EMPTY, formatDuration } from "../utils/formatters";
import RunAgentReference from "./RunAgentReference";
import { runAgentLabel, runCost } from "./runModel";

const count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

/**
 * Runs below 640px (shell contract section 5): one stacked card per run
 * instead of the grid. The agent leads, so runs read apart; the error pill
 * sits top right, and the meta lines read requests with cost and duration,
 * then the last call. The card itself is not a button: its Open run link
 * opens the run and Copy run reference copies the id (a raw id is not
 * content, 1122 ruling A6), so a tap that misses the copy button does
 * nothing.
 */
export default function RunCards({ rows }) {
  return (
    <StackedRowCards
      aria-label="Runs"
      rows={rows || []}
      getId={(run) => run.runId}
      renderTitle={(run) => runAgentLabel(run) || EMPTY}
      renderMeta={(run) => [
        [
          count(run.requests, "request"),
          runCost(run, { cell: true }).text,
          formatDuration(run.durationMs),
        ]
          .filter(Boolean)
          .join(" · "),
        <span key="last">
          Last call <EventTime value={run.lastAt} />
        </span>,
        <Stack
          key="actions"
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          columnGap={1}
          sx={{ typography: "s2" }}
        >
          <RunLink
            runId={run.runId}
            label="Open run"
            variant="inherit"
            underline="hover"
            sx={{ fontFamily: "inherit", fontWeight: 500 }}
          />
          <Box component="span" sx={{ whiteSpace: "nowrap", flexShrink: 0 }}>
            <CopyReference value={run.runId} noun="run" />
          </Box>
          {run.agentId && runAgentLabel(run) !== run.agentId && (
            <RunAgentReference value={run.agentId} />
          )}
        </Stack>,
      ]}
      renderStatus={(run) =>
        run.errors > 0 ? (
          <GatewayStatusChip
            tone="error"
            label={count(run.errors, "error")}
            showIcon={false}
          />
        ) : null
      }
    />
  );
}

RunCards.propTypes = {
  rows: PropTypes.array,
};
