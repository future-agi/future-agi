import React, { useMemo } from "react";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";

import { paths } from "src/routes/paths";

import { GatewayEmptyState, GatewayGrid } from "../components/frame";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import { catalogEntry } from "./catalog";
import { useGuardrailFeedbackSummary } from "./hooks/useGuardrailFeedback";
import { EMPTY } from "../utils/formatters";

const n = (value) => Number(value || 0);

function toRow(item) {
  const name = item.check_name ?? item.checkName ?? "";
  const total = n(item.total_feedback ?? item.total);
  const correct = n(item.correct_count ?? item.correctCount);
  return {
    id: name,
    label: catalogEntry(name)?.label || name,
    total,
    correct,
    falsePositive: n(item.false_positive_count ?? item.falsePositiveCount),
    falseNegative: n(item.false_negative_count ?? item.falseNegativeCount),
    unsure: n(item.unsure_count ?? item.unsureCount),
    accuracy: total > 0 ? (correct / total) * 100 : null,
  };
}

// The summary as a list of checks: a bare list, or a paged `{ results }`
// body. Anything else (an empty object, nothing) holds no feedback, so it
// reads as the empty state rather than an empty grid.
function summaryList(data) {
  if (Array.isArray(data)) return data;
  if (Array.isArray(data?.results)) return data.results;
  return [];
}

const NUMBER = { flex: 0, width: 130, minWidth: 110, type: "rightAligned" };

const COLUMNS = [
  { field: "label", headerName: "Check", minWidth: 200, flex: 2 },
  { field: "total", headerName: "Reviews", ...NUMBER },
  { field: "correct", headerName: "Correct", ...NUMBER },
  {
    field: "falsePositive",
    headerName: "False positive",
    ...NUMBER,
    width: 170,
  },
  {
    field: "falseNegative",
    headerName: "False negative",
    ...NUMBER,
    width: 170,
  },
  { field: "unsure", headerName: "Unsure", ...NUMBER },
  {
    field: "accuracy",
    headerName: "Accuracy",
    headerTooltip: "Reviews marked correct, out of all reviews of this check",
    valueFormatter: ({ value }) =>
      value === null || value === undefined ? EMPTY : `${Math.round(value)}%`,
    ...NUMBER,
  },
];

/**
 * How reviewers judged each check's matches. A review is given on a matched
 * request's detail in the request logs.
 */
const FeedbackSummaryCard = () => {
  const navigate = useNavigate();
  const summary = useGuardrailFeedbackSummary();
  const stacked = useCardLayout();
  const rows = useMemo(
    () =>
      summary.isLoading ? undefined : summaryList(summary.data).map(toRow),
    [summary.isLoading, summary.data],
  );

  if (summary.isError) {
    return (
      <GatewayEmptyState
        icon="guardrails"
        title="Feedback could not be loaded"
        description="The feedback service did not answer. Reviews already given are kept."
        actionLabel="Try again"
        onAction={() => summary.refetch()}
      />
    );
  }

  if (rows && rows.length === 0) {
    return (
      <GatewayEmptyState
        icon="guardrails"
        title="No feedback recorded"
        description="Open a matched request in Logs and mark whether the rule was right. Accuracy per check appears here."
        actionLabel="Open logs"
        onAction={() => navigate(paths.dashboard.gateway.logs)}
      />
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Typography typography="s2" color="text.secondary">
        Reviewers mark each match as correct, a false positive, a false negative
        or unsure from the request&apos;s detail in Logs. Each reviewer has one
        answer per check on each request: an edited answer counts once.
      </Typography>
      {stacked && !rows ? (
        <StackedCardsSkeleton />
      ) : stacked ? (
        <StackedRowCards
          aria-label="Feedback by check"
          rows={rows}
          getId={(row) => row.id}
          renderTitle={(row) => row.label}
          renderMeta={(row) => [
            `Reviews ${row.total} · Correct ${row.correct}`,
            `False positive ${row.falsePositive} · False negative ${row.falseNegative}`,
            `Unsure ${row.unsure} · Accuracy ${
              row.accuracy === null ? EMPTY : `${Math.round(row.accuracy)}%`
            }`,
          ]}
        />
      ) : (
        <GatewayGrid
          rowData={rows}
          loading={!rows}
          columnDefs={COLUMNS}
          getRowId={(p) => p.data.id}
          stateKey="gateway-guardrail-feedback"
          height="auto"
          domLayout="autoHeight"
        />
      )}
    </Box>
  );
};

export default FeedbackSummaryCard;
