import PropTypes from "prop-types";
import {
  Box,
  Button,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { clickable, focusRing } from "../../components/clickable";
import { RL_WAYS } from "../../_mock/rlRuns";
import { Sparkline } from "./RlParts";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  dateTimeText,
  deltaColor,
  pctText,
  ptsText,
} from "./rlFormat";

/* Why a run has no test score yet, in a hover. */
const NO_TEST = {
  training: "Still training",
  cancelled: "Cancelled before it finished",
  unscored: "A model checkpoint: score it on test through the endpoint",
};

/* A test run going on in its cell: Testing, and the seconds left. */
function Testing({ endsAt, now }) {
  const left = Math.max(1, Math.ceil((endsAt - now) / 1000));
  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
      <Box
        sx={{
          width: 10,
          height: 10,
          borderRadius: "50%",
          border: 1.5,
          borderColor: "divider",
          borderTopColor: "text.secondary",
          "@keyframes rl-test-spin": { to: { transform: "rotate(360deg)" } },
          animation: "rl-test-spin 0.9s linear infinite",
        }}
      />
      <Box component="span" sx={{ color: "text.primary" }}>
        Testing
      </Box>
      <Box
        component="span"
        sx={{ color: "text.tertiary", fontVariantNumeric: "tabular-nums" }}
      >
        {`${left}s`}
      </Box>
    </Stack>
  );
}
Testing.propTypes = {
  endsAt: PropTypes.number.isRequired,
  now: PropTypes.number.isRequired,
};

/* The run's score on the test split: a button until it has one, Testing
   while it runs, then the score and the change against the last scored run
   of the same way in. Started and read in the same cell. */
function TestCell({ test, now, onScore }) {
  const { run, result, prev, prevResult, delta, verdict, endsAt } = test;
  if (verdict === "testing") return <Testing endsAt={endsAt} now={now} />;
  if (verdict === "pending")
    return onScore ? (
      <Button
        size="small"
        variant="outlined"
        onClick={(e) => {
          e.stopPropagation();
          onScore(run);
        }}
        sx={{ color: "text.primary", borderColor: "divider", py: 0 }}
      >
        Score on test
      </Button>
    ) : (
      <Box component="span" sx={{ color: "text.tertiary" }}>
        Not scored
      </Box>
    );
  if (!result)
    return (
      <Tooltip arrow title={NO_TEST[verdict] || ""}>
        <Box component="span" sx={{ color: "text.tertiary" }}>
          —
        </Box>
      </Tooltip>
    );
  const hint = prevResult
    ? `${result.passed}/${result.total} · vs ${prev.name} ${pctText(prevResult.rate)}`
    : `${result.passed}/${result.total} · first score`;
  return (
    <Tooltip arrow title={hint}>
      <Box component="span" sx={{ whiteSpace: "nowrap" }}>
        <Box component="span" sx={{ color: "text.primary" }}>
          {pctText(result.rate)}
        </Box>
        <Box
          component="span"
          sx={{
            ml: 0.75,
            color: delta != null ? deltaColor(delta) : "text.tertiary",
            fontWeight: verdict === "better" || verdict === "worse" ? 600 : 400,
          }}
        >
          {verdict === "first"
            ? "first"
            : verdict === "same"
              ? "no change"
              : `${ptsText(delta)}${verdict === "worse" ? " · keep the last" : ""}`}
        </Box>
      </Box>
    </Tooltip>
  );
}
TestCell.propTypes = {
  test: PropTypes.object.isRequired,
  now: PropTypes.number.isRequired,
  onScore: PropTypes.func,
};

/* The training runs that came back: one row each, newest first. With
   `tests` (testResultsOf rows) a last column scores each on the test split. */
export default function RlRunsTable({ runs, onOpen, tests, now, onScore }) {
  const testOf = (id) => (tests || []).find((t) => t.run.id === id) || null;
  return (
    /* The table scrolls inside its own frame when the builder leaves too
       little room, so the page itself never scrolls sideways. */
    <Box sx={{ overflowX: "auto" }}>
      <Table size="small" sx={TABLE_SX}>
        <TableHead>
          <TableRow>
            <TableCell>Run</TableCell>
            <TableCell>Way in</TableCell>
            <TableCell>Started</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Attempts</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Pass rate</TableCell>
            <TableCell>Trend</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Not scored</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Credits</TableCell>
            <TableCell>Status</TableCell>
            {tests && (
              <Tooltip
                arrow
                title="A normal run of the test split. Use a version only if it beats the last one."
              >
                <TableCell>Test score</TableCell>
              </Tooltip>
            )}
          </TableRow>
        </TableHead>
        <TableBody>
          {runs.map((r) => (
            <TableRow
              key={r.id}
              hover
              {...clickable(() => onOpen(r.id), {
                label: `Open ${r.name}`,
              })}
              sx={{ cursor: "pointer", ...focusRing }}
            >
              <TableCell
                sx={{
                  typography: "s2",
                  fontWeight: 500,
                  color: "text.primary",
                  whiteSpace: "nowrap",
                }}
              >
                {r.name}
              </TableCell>
              <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                {RL_WAYS[r.way]}
              </TableCell>
              <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                {dateTimeText(r.startedAt)}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {r.attemptCount.toLocaleString()}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                <Box component="span" sx={{ color: "text.primary" }}>
                  {pctText(r.passRate)}
                </Box>
                <Typography
                  component="span"
                  sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
                >
                  {`${r.passed}/${r.scored}`}
                </Typography>
              </TableCell>
              <TableCell>
                <Sparkline series={r.series} />
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {r.notScored}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {r.credits.toLocaleString()}
              </TableCell>
              <TableCell>
                <StatusBadge status={r.status} label={r.status} />
              </TableCell>
              {tests && (
                <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                  {testOf(r.id) && (
                    <TestCell
                      test={testOf(r.id)}
                      now={now || Date.now()}
                      onScore={onScore}
                    />
                  )}
                </TableCell>
              )}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
RlRunsTable.propTypes = {
  runs: PropTypes.array.isRequired,
  onOpen: PropTypes.func.isRequired,
  tests: PropTypes.array,
  now: PropTypes.number,
  /* Starts a test run for a finished run; null for a read-only viewer. */
  onScore: PropTypes.func,
};
