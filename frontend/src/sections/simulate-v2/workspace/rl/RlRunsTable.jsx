import PropTypes from "prop-types";
import { useState } from "react";
import DataTablePagination from "src/components/data-table/DataTablePagination";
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
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { clickable, focusRing } from "../../components/clickable";
import { RL_WAYS, STARTING_POINT } from "../../_mock/rlRuns";
import { Sparkline } from "./RlParts";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  dateText,
  dateTimeText,
  deltaColor,
  pctText,
  ptsText,
} from "./rlFormat";

/* Why a run has no test score yet, in a hover. */
const SHORTCUT =
  "Practice rose but test didn't. The model may have found a shortcut. Read a few passing attempts.";
const NO_TEST = {
  training: "Still training",
  cancelled: "Cancelled before it finished",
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
  const { run, result, prev, prevResult, delta, verdict, endsAt, shortcut } =
    test;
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
    ? `${result.passed}/${result.total} · vs ${prev.name} ${pctText(prevResult.rate)}${verdict === "worse" ? " · keep the last one" : ""}`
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
            color:
              verdict === "close"
                ? "text.secondary"
                : delta != null
                  ? deltaColor(delta)
                  : "text.tertiary",
            fontWeight: verdict === "better" || verdict === "worse" ? 600 : 400,
          }}
        >
          {verdict === "first"
            ? "first"
            : verdict === "same"
              ? "no change"
              : verdict === "close"
                ? "Too close to call"
                : ptsText(delta)}
        </Box>
        {shortcut && (
          <Tooltip arrow title={SHORTCUT}>
            <Box
              component="span"
              sx={{ ml: 0.75, display: "inline-flex", verticalAlign: "middle" }}
            >
              <Iconify
                icon="solar:danger-triangle-linear"
                width={14}
                sx={{ color: "status.warning.fg" }}
              />
            </Box>
          </Tooltip>
        )}
      </Box>
    </Tooltip>
  );
}
TestCell.propTypes = {
  test: PropTypes.object.isRequired,
  now: PropTypes.number.isRequired,
  onScore: PropTypes.func,
  /* Attempts sent with no run name: a first row, no curve. */
  untagged: PropTypes.object,
  /* The starting score on test (baselineOf): a last row, before training. */
  baseline: PropTypes.object,
};

/* The training runs that came back: one row each, newest first. With
   `tests` (testResultsOf rows) a last column scores each on the test split. */
export default function RlRunsTable({
  runs,
  onOpen,
  tests,
  now,
  onScore,
  untagged,
  baseline,
}) {
  const testOf = (id) => (tests || []).find((t) => t.run.id === id) || null;
  /* Ten runs a page, newest first: the page never grows as runs keep coming.
     Untagged attempts sit on the first page; the starting point on the last. */
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(10);
  const pages = Math.max(1, Math.ceil(runs.length / pageSize));
  const at = Math.min(page, pages - 1);
  const shown = runs.slice(at * pageSize, (at + 1) * pageSize);
  const first = at === 0;
  const last = at === pages - 1;
  return (
    /* The table scrolls inside its own frame when the builder leaves too
       little room, so the page itself never scrolls sideways. */
    <Box sx={{ overflowX: "auto" }}>
      <Table
        size="small"
        sx={{
          ...TABLE_SX,
          /* Tight cells so all ten columns fit a 1440px window with the chat open. */
          "& th, & td": { px: 1 },
          "& th:first-of-type, & td:first-of-type": { pl: 1.5 },
          "& th:last-of-type, & td:last-of-type": { pr: 1.5 },
        }}
      >
        <TableHead>
          <TableRow>
            <TableCell>Run</TableCell>
            <TableCell>Started</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Attempts</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Pass rate</TableCell>
            <TableCell>Trend</TableCell>
            <Tooltip arrow title="Attempts with no grade">
              <TableCell sx={{ textAlign: "right" }}>Unscored</TableCell>
            </Tooltip>
            <TableCell sx={{ textAlign: "right" }}>Credits</TableCell>
            <TableCell>Status</TableCell>
            {tests && (
              <Tooltip
                arrow
                title="A normal run of the test split. Use a version only if it beats the last one."
              >
                <TableCell>Test</TableCell>
              </Tooltip>
            )}
          </TableRow>
        </TableHead>
        <TableBody>
          {untagged && first && (
            <TableRow
              hover
              {...clickable(() => onOpen(untagged.id), {
                label: "Open untagged attempts",
              })}
              sx={{ cursor: "pointer", ...focusRing }}
            >
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.primary",
                  }}
                >
                  {untagged.name}
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  Add run and round to see a curve
                </Typography>
              </TableCell>
              <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                {dateText(untagged.startedAt)}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {untagged.attemptCount.toLocaleString()}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                <Box component="span" sx={{ color: "text.primary" }}>
                  {pctText(untagged.passRate)}
                </Box>
                <Typography
                  component="span"
                  sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
                >
                  {`${untagged.passed}/${untagged.scored}`}
                </Typography>
              </TableCell>
              <TableCell sx={{ color: "text.tertiary" }}>—</TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {untagged.notScored}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {untagged.credits.toLocaleString()}
              </TableCell>
              <TableCell>
                <StatusBadge status="Done" label="Done" />
              </TableCell>
              {tests && (
                <TableCell sx={{ color: "text.tertiary" }}>—</TableCell>
              )}
            </TableRow>
          )}
          {shown.map((r) => (
            <TableRow
              key={r.id}
              hover
              {...clickable(() => onOpen(r.id), {
                label: `Open ${r.name}`,
              })}
              sx={{ cursor: "pointer", ...focusRing }}
            >
              <TableCell sx={{ whiteSpace: "nowrap", maxWidth: 170 }}>
                <Typography
                  noWrap
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.primary",
                  }}
                >
                  {r.name}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  {RL_WAYS[r.way]}
                </Typography>
              </TableCell>
              <Tooltip arrow title={dateTimeText(r.startedAt)}>
                <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                  {dateText(r.startedAt)}
                </TableCell>
              </Tooltip>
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
          {tests && baseline && last && (
            <TableRow>
              <TableCell
                sx={{
                  typography: "s2",
                  fontWeight: 500,
                  color: "text.primary",
                  whiteSpace: "nowrap",
                }}
              >
                {STARTING_POINT}
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  Before training
                </Typography>
              </TableCell>
              <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                {dateText(baseline.at)}
              </TableCell>
              {[0, 1, 2, 3, 4, 5].map((i) => (
                <TableCell key={i} sx={{ color: "text.tertiary" }}>
                  —
                </TableCell>
              ))}
              <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                <Box component="span" sx={{ color: "text.primary" }}>
                  {pctText(baseline.rate)}
                </Box>
                <Box component="span" sx={{ ml: 0.75, color: "text.tertiary" }}>
                  {`${baseline.passed}/${baseline.total}`}
                </Box>
              </TableCell>
            </TableRow>
          )}
        </TableBody>
      </Table>
      {runs.length > 10 && (
        <DataTablePagination
          page={at}
          pageSize={pageSize}
          total={runs.length}
          onPageChange={setPage}
          onPageSizeChange={(n) => {
            setPageSize(n);
            setPage(0);
          }}
        />
      )}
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
  /* Attempts sent with no run name: a first row, no curve. */
  untagged: PropTypes.object,
  /* The starting score on test (baselineOf): a last row, before training. */
  baseline: PropTypes.object,
};
