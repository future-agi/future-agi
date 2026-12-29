import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import {
  UPLOADED_RUN_RESULTS_PAGE,
  useUploadedRunErrors,
  useUploadedRunResults,
} from "src/api/develop/uploaded-runs";
import {
  errorText,
  inputColumnsOf,
  rowNumberOf,
  scoreCell,
  scoredMetricsOf,
  valueText,
} from "./uploadedRunResultsModel";

const LONG_CELL = {
  display: "-webkit-box",
  WebkitLineClamp: 3,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
  overflowWrap: "anywhere",
  minWidth: 120,
  maxWidth: 360,
};

const LongText = ({ text, color }) => (
  <Typography variant="s2" color={color} title={text} sx={LONG_CELL}>
    {text || "–"}
  </Typography>
);
LongText.propTypes = { text: PropTypes.string, color: PropTypes.string };

const Score = ({ score }) => {
  const { label, role, reason } = scoreCell(score);
  return role ? (
    <span title={reason || undefined}>
      <StatusBadge role={role} label={label} size="sm" />
    </span>
  ) : (
    <Typography variant="s2" color="text.secondary" title={reason || undefined}>
      {label}
    </Typography>
  );
};
Score.propTypes = { score: PropTypes.object };

/**
 * An uploaded run's results: each row it ran on with the row's inputs, the
 * output that was uploaded (or why there is none) and every evaluation score.
 */
export default function UploadedRunResults({ datasetId, runId }) {
  const [page, setPage] = useState(0);
  const { data, isLoading, isError, isFetching, refetch } =
    useUploadedRunResults(datasetId, runId, page);
  const { data: columns } = useQuery({
    ...getDatasetQueryOptions(datasetId, 0, [], [], ""),
    select: (res) => res?.data?.result?.column_config ?? [],
    meta: { errorHandled: true },
  });

  const { data: errors } = useUploadedRunErrors(
    runId,
    (data?.rows ?? []).some((row) => row.results?.[runId]?.status === "error"),
  );

  if (isLoading) return <Skeleton height={120} aria-label="Loading results" />;
  if (isError && !data)
    return (
      <Box
        role="alert"
        data-testid="uploaded-run-results-error"
        sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1 }}
      >
        <Typography variant="s2" color="error.main">
          Could not load this run&apos;s results.
        </Typography>
        <Button size="small" onClick={() => refetch()}>
          Try again
        </Button>
      </Box>
    );

  const rows = data?.rows ?? [];
  const total = data?.pagination?.total ?? data?.total ?? rows.length;
  if (!rows.length)
    return (
      <Typography variant="s2" color="text.secondary" component="p">
        This run has no uploaded results yet.
      </Typography>
    );
  const inputs = inputColumnsOf(rows, columns);
  const metrics = scoredMetricsOf(data?.summary);
  const first = page * UPLOADED_RUN_RESULTS_PAGE + 1;

  return (
    <Box data-testid="uploaded-run-results" sx={{ mb: 1.5 }}>
      <Box sx={{ overflow: "auto", maxWidth: "100%", maxHeight: 480 }}>
        <Table size="small" stickyHeader aria-label="Run results">
          <TableHead>
            <TableRow>
              <TableCell>Row</TableCell>
              {inputs.map((column) => (
                <TableCell key={column.id}>{column.name}</TableCell>
              ))}
              <TableCell>Output</TableCell>
              {metrics.map((metric) => (
                <TableCell key={metric.key}>{metric.name}</TableCell>
              ))}
              <TableCell>Status</TableCell>
              <TableCell>Time</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row, i) => {
              const cell = row.results?.[runId] ?? {};
              const error = errorText(cell.error ?? errors?.[row.example_id]);
              return (
                <TableRow key={row.example_id} data-testid="uploaded-run-row">
                  <TableCell>{rowNumberOf(row) ?? first + i}</TableCell>
                  {inputs.map((column) => (
                    <TableCell key={column.id}>
                      <LongText
                        text={valueText(row.inputs?.values?.[column.id])}
                      />
                    </TableCell>
                  ))}
                  <TableCell>
                    <LongText
                      text={error || valueText(cell.output)}
                      color={error ? "error.main" : undefined}
                    />
                  </TableCell>
                  {metrics.map((metric) => (
                    <TableCell key={metric.key}>
                      <Score score={cell.scores?.[metric.key]} />
                    </TableCell>
                  ))}
                  <TableCell>
                    <StatusBadge status={cell.status} size="sm" />
                  </TableCell>
                  <TableCell>
                    {cell.latency_ms == null
                      ? "–"
                      : `${Math.round(cell.latency_ms)} ms`}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, mt: 1 }}>
        <Typography variant="s3" color="text.secondary">
          {`Rows ${first}–${first + rows.length - 1} of ${total}`}
        </Typography>
        {page > 0 || data?.pagination?.has_more ? (
          <>
            <Button
              size="small"
              disabled={page === 0 || isFetching}
              onClick={() => setPage(page - 1)}
            >
              Previous rows
            </Button>
            <Button
              size="small"
              disabled={!data?.pagination?.has_more || isFetching}
              onClick={() => setPage(page + 1)}
            >
              Next rows
            </Button>
          </>
        ) : null}
      </Box>
    </Box>
  );
}

UploadedRunResults.propTypes = {
  datasetId: PropTypes.string.isRequired,
  runId: PropTypes.string.isRequired,
};
