import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import { GatewayStatusChip } from "../../components/frame";
import { formatMs } from "../../logs/logStatus";
import StackedRowCards from "../../components/StackedRowCards";
import { CardSort, CardTime } from "../components/CardParts";
import { refuserLabel } from "../../logs/enforcement";
import {
  callOutcomeOf,
  HELD_CALL_LABEL,
  isHeldForApproval,
  toolLabel,
} from "./toolCalls";
import ReviewApprovalLink from "./ReviewApprovalLink";

const SORTS = [
  { value: "newest", label: "Newest first" },
  { value: "oldest", label: "Oldest first" },
  { value: "slowest", label: "Slowest first" },
];

const startedAt = (row) => new Date(row?.started_at || 0).getTime() || 0;

function sortRows(rows, sort) {
  // Server order is not trusted: newest and oldest both sort by start time.
  if (sort === "oldest")
    return [...rows].sort((a, b) => startedAt(a) - startedAt(b));
  if (sort === "slowest")
    return [...rows].sort(
      (a, b) => Number(b?.latency_ms || 0) - Number(a?.latency_ms || 0),
    );
  return [...rows].sort((a, b) => startedAt(b) - startedAt(a));
}

// Below 640px the tool-calls grid gives way to stacked cards (shell contract
// 5): the tool first, the outcome top right, then server, time and duration,
// and for a denied call the layer that refused it.
// A card opens the same call detail as a grid row.
export default function ToolCallCards({ rows, formatTime, onOpen }) {
  const [sort, setSort] = useState("newest");
  const sorted = useMemo(() => sortRows(rows || [], sort), [rows, sort]);
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <CardSort value={sort} onChange={setSort} options={SORTS} />
      <StackedRowCards
        aria-label="Tool calls"
        rows={sorted}
        getId={(row) => row.id}
        onOpen={(row) => onOpen(row.id)}
        renderTitle={(row) => toolLabel(row) || "—"}
        renderMeta={(row) => [
          row.server_id || "—",
          <CardTime
            key="time"
            value={row.started_at}
            text={formatTime(row.started_at)}
          />,
          `Duration ${formatMs(row.latency_ms)}`,
          row.outcome === "denied" &&
          refuserLabel(row.error_code, row.denied_by)
            ? `Refused by ${refuserLabel(row.error_code, row.denied_by)}`
            : null,
        ]}
        renderStatus={(row) => {
          const outcome = callOutcomeOf(row);
          if (isHeldForApproval(row)) {
            return (
              <Box sx={{ display: "grid", justifyItems: "end", gap: 0.5 }}>
                <GatewayStatusChip
                  tone={outcome.tone}
                  label={HELD_CALL_LABEL}
                />
                <ReviewApprovalLink call={row} />
              </Box>
            );
          }
          return (
            <GatewayStatusChip tone={outcome.tone} label={outcome.label} />
          );
        }}
      />
    </Box>
  );
}

ToolCallCards.propTypes = {
  rows: PropTypes.array,
  formatTime: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
};
