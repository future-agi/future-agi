import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import {
  PAIRWISE_RESULTS_PAGE_SIZE,
  extractErrorMessage,
  usePairwiseResults,
} from "src/api/annotation-queues/annotation-queues";
import { paths } from "src/routes/paths";
import ItemStatusBadge from "../items/item-status-badge";
import { pairSourceLabel } from "../items/pair-sources";
import { WORKSPACE_MODES } from "../annotate/annotation-view-mode";

const percent = new Intl.NumberFormat(undefined, {
  style: "percent",
  maximumFractionDigits: 1,
});

const CHOICES = [
  { value: "A", label: "A" },
  { value: "B", label: "B" },
  { value: "tie", label: "Tie" },
];

/** What the annotators of a pairwise queue chose, in all and for each pair. */
export default function PairwiseResultsSummary({
  queueId,
  canViewSubmissions = false,
}) {
  const navigate = useNavigate();
  const [page, setPage] = useState(1);
  const { data, isLoading, isError, error, refetch } = usePairwiseResults(
    queueId,
    { page },
  );

  if (isLoading) {
    return <Typography role="status">Loading pairwise results...</Typography>;
  }
  if (isError || !data?.overall) {
    return (
      <Alert
        severity="error"
        action={
          <Button color="inherit" size="small" onClick={() => refetch()}>
            Try again
          </Button>
        }
      >
        {extractErrorMessage(error, "Couldn't load pairwise results.")}
      </Alert>
    );
  }

  const { total_votes, tallies, win_rates } = data.overall;
  const pairs = data.pairs || [];
  const pageCount = Math.max(
    1,
    Math.ceil((data.count || 0) / PAIRWISE_RESULTS_PAGE_SIZE),
  );
  const openPair = (itemId) =>
    navigate(
      `${paths.dashboard.annotations.annotate(queueId)}?itemId=${itemId}&mode=${WORKSPACE_MODES.REVIEW}`,
    );

  return (
    <Box sx={{ p: 3, pb: 0 }}>
      <Typography variant="subtitle1">Pairwise results</Typography>
      <Typography variant="body2" sx={{ mb: 1 }}>
        Total votes: {total_votes}
      </Typography>
      <Table size="small" aria-label="Pairwise results" sx={{ maxWidth: 480 }}>
        <TableHead>
          <TableRow>
            <TableCell>Choice</TableCell>
            <TableCell align="right">Votes</TableCell>
            <TableCell align="right">Win rate</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {CHOICES.map(({ value, label }) => (
            <TableRow key={value}>
              <TableCell component="th" scope="row">
                {label}
              </TableCell>
              <TableCell align="right">{tallies[value]}</TableCell>
              <TableCell align="right">
                {/* No vote is no result, not a win rate of zero. */}
                {total_votes > 0 ? percent.format(win_rates[value]) : "N/A"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Typography variant="caption" color="text.secondary">
        Win rates are shares of all votes, including ties.
      </Typography>

      {pairs.length > 0 && (
        <TableContainer sx={{ mt: 3 }}>
          <Table size="small" aria-label="Results by pair">
            <TableHead>
              <TableRow>
                <TableCell>Source A</TableCell>
                <TableCell>Source B</TableCell>
                {CHOICES.map(({ value, label }) => (
                  <TableCell key={value} align="right">
                    {label}
                  </TableCell>
                ))}
                <TableCell>Status</TableCell>
                {canViewSubmissions && <TableCell>Votes</TableCell>}
              </TableRow>
            </TableHead>
            <TableBody>
              {pairs.map((pair) => (
                <TableRow key={pair.id}>
                  <TableCell title={pair.source_a?.source_id}>
                    {pairSourceLabel(pair.source_a)}
                  </TableCell>
                  <TableCell title={pair.source_b?.source_id}>
                    {pairSourceLabel(pair.source_b)}
                  </TableCell>
                  {CHOICES.map(({ value }) => (
                    <TableCell key={value} align="right">
                      {pair.tallies[value]}
                    </TableCell>
                  ))}
                  <TableCell>
                    <ItemStatusBadge status={pair.status} />
                  </TableCell>
                  {canViewSubmissions && (
                    <TableCell>
                      <Link
                        component="button"
                        variant="body2"
                        onClick={() => openPair(pair.id)}
                      >
                        Open
                      </Link>
                    </TableCell>
                  )}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      {/* Also after pairs were removed and the open page is gone. */}
      {(pageCount > 1 || page > 1) && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          spacing={1}
          sx={{ mt: 1 }}
        >
          <Button
            size="small"
            disabled={page <= 1}
            onClick={() => setPage(page - 1)}
          >
            Previous pairs
          </Button>
          <Typography variant="caption" color="text.secondary">
            {page} / {pageCount}
          </Typography>
          <Button
            size="small"
            disabled={page >= pageCount}
            onClick={() => setPage(page + 1)}
          >
            Next pairs
          </Button>
        </Stack>
      )}
    </Box>
  );
}

PairwiseResultsSummary.propTypes = {
  queueId: PropTypes.string.isRequired,
  canViewSubmissions: PropTypes.bool,
};
