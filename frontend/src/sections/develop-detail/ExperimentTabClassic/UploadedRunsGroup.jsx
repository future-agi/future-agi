import React, { useId } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Link,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import { format } from "date-fns";
import StatusBadge from "src/components/status-badge/StatusBadge";

const nameOf = (run) =>
  [run.label, run.name].filter(Boolean).join(" ") || run.id;

const resultsOf = ({ item_counts: counts = {}, plan_size: planned }) => {
  const done = (counts.completed ?? 0) + (counts.failed ?? 0);
  return [
    `${done} of ${Math.max(planned ?? 0, done)} rows`,
    counts.failed ? `${counts.failed} failed` : null,
  ]
    .filter(Boolean)
    .join(" · ");
};

/**
 * The dataset's uploaded runs on the Experiments tab. Each opens at its own
 * page (`?tab=experiments&run=<id>`, the link the upload's reply gives), which
 * shows the run's rows, outputs and scores. Nothing without one.
 * @param {{uploaded: object, search?: string}} props  useUploadedRuns' answer
 */
export default function UploadedRunsGroup({ uploaded, search = "" }) {
  const headingId = useId();
  const [params] = useSearchParams();
  const openRun = params.get("run");
  const wanted = search.trim().toLowerCase();
  const runs = uploaded.runs.filter((run) =>
    nameOf(run).toLowerCase().includes(wanted),
  );
  const hrefOf = (run) => {
    const next = new URLSearchParams(params);
    next.set("tab", "experiments");
    next.set("run", run.id);
    return { search: `?${next}` };
  };

  if (uploaded.isError && !uploaded.runs.length)
    return (
      <Box
        role="alert"
        sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1.5 }}
      >
        <Typography variant="s2" color="error.main">
          Could not load this dataset&apos;s uploaded runs.
        </Typography>
        <Button size="small" onClick={() => uploaded.refetch()}>
          Try again
        </Button>
      </Box>
    );
  if (!runs.length) return null;

  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      data-testid="uploaded-runs"
      sx={{ mb: 2, flexShrink: 0 }}
    >
      <Typography
        id={headingId}
        component="h3"
        typography="s1"
        fontWeight="fontWeightSemiBold"
      >
        Uploaded runs
      </Typography>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 1 }}>
        Results sent from your own code with the SDK, the CLI or a file.
      </Typography>
      <Box sx={{ overflow: "auto", maxHeight: 280 }}>
        <Table size="small" stickyHeader>
          <TableHead>
            <TableRow>
              <TableCell>Run</TableCell>
              <TableCell>Status</TableCell>
              <TableCell>Results</TableCell>
              <TableCell>Uploaded</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {runs.map((run) => (
              <TableRow
                key={run.id}
                hover
                selected={run.id === openRun}
                data-testid="uploaded-run"
              >
                <TableCell>
                  <Link component={RouterLink} to={hrefOf(run)}>
                    {nameOf(run)}
                  </Link>
                </TableCell>
                <TableCell>
                  <StatusBadge status={run.status} size="sm" />
                </TableCell>
                <TableCell>{resultsOf(run)}</TableCell>
                <TableCell>
                  {run.created_at
                    ? format(new Date(run.created_at), "MMM d, yyyy, h:mm a")
                    : "–"}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      {uploaded.hasNextPage ? (
        <Button
          size="small"
          disabled={uploaded.isFetchingNextPage}
          onClick={() => uploaded.fetchNextPage()}
        >
          Show older runs
        </Button>
      ) : null}
    </Box>
  );
}

UploadedRunsGroup.propTypes = {
  uploaded: PropTypes.object.isRequired,
  search: PropTypes.string,
};
