import PropTypes from "prop-types";
import { useState } from "react";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import {
  Box,
  Button,
  Checkbox,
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
import { neutralCheckboxSx } from "../../components/primitives";
import { alpha } from "@mui/material/styles";
import { textTone } from "../../components/textTone";
import { RL_WAYS, STARTING_POINT } from "../../_mock/rlRuns";
import { NoModelAddress, Sparkline } from "./RlParts";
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
export function TestCell({ test, now, onScore }) {
  const { run, result, prev, prevResult, delta, verdict, endsAt, shortcut } =
    test;
  if (verdict === "testing") return <Testing endsAt={endsAt} now={now} />;
  if (verdict === "pending" && run.way === "model") return <NoModelAddress />;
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
        Run held-out test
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
            ? "first score"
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

/* A run's name the way the simulation runs list writes it: one line, its
   number badge, the name, then a muted detail. Rows without a number keep
   the badge's slot, so every name starts in the same place. */
function RunName({ badge, name, detail }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ minWidth: 0 }}
    >
      <Box
        sx={{
          minWidth: 26,
          height: 22,
          px: 0.75,
          borderRadius: "4px",
          flexShrink: 0,
          display: "grid",
          placeItems: "center",
          typography: "s3",
          fontWeight: 600,
          fontVariantNumeric: "tabular-nums",
          ...(badge && {
            color: textTone(badge.color),
            bgcolor: (t) =>
              alpha(badge.color, t.palette.mode === "dark" ? 0.22 : 0.14),
          }),
        }}
      >
        {badge?.letter}
      </Box>
      <Stack
        direction="row"
        alignItems="baseline"
        spacing={0.75}
        sx={{ minWidth: 0, overflow: "hidden" }}
      >
        <Typography
          noWrap
          sx={{ typography: "s2", fontWeight: 600, flexShrink: 0 }}
        >
          {name}
        </Typography>
        {detail && (
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
          >
            {detail}
          </Typography>
        )}
      </Stack>
    </Stack>
  );
}
RunName.propTypes = {
  badge: PropTypes.shape({ letter: PropTypes.string, color: PropTypes.string }),
  name: PropTypes.string.isRequired,
  detail: PropTypes.string,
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
  selected,
  onToggle,
  identity,
}) {
  /* Checkboxes pick runs to compare, like the simulation runs list. */
  const picking = !!onToggle;
  /* Compare takes one kind: once a run is picked, the other kind's rows
     can't be ticked (models with models, agents with agents). */
  const pickedWay = runs.find((x) => (selected || []).includes(x.id))?.way;
  const pickCell = (r) => {
    if (!picking) return null;
    const off = !!r && !!pickedWay && r.way !== pickedWay;
    return (
      <Tooltip
        arrow
        title={off ? "Compare models with models, agents with agents" : ""}
      >
        <TableCell
          padding="checkbox"
          onClick={(e) => {
            e.stopPropagation();
            if (r && !off) onToggle(r.id);
          }}
          sx={{ width: 36, cursor: off ? "not-allowed" : undefined }}
        >
          {r && (
            <Checkbox
              size="small"
              disabled={off}
              checked={(selected || []).includes(r.id)}
              inputProps={{ "aria-label": `Select ${r.name}` }}
              sx={{
                p: 0.5,
                pointerEvents: "none",
                ...neutralCheckboxSx,
                opacity: off ? 0.35 : 1,
              }}
            />
          )}
        </TableCell>
      </Tooltip>
    );
  };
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
            {picking && <TableCell padding="checkbox" sx={{ width: 36 }} />}
            <TableCell>Run</TableCell>
            <TableCell>Started</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Attempts</TableCell>
            <Tooltip arrow title="On scenarios the trainer practises on. Can rise from memorising.">
              <TableCell sx={{ textAlign: "right" }}>Training score</TableCell>
            </Tooltip>
            {tests && (
              <Tooltip arrow title="On scenarios the trainer never sees. The real measure of progress.">
                <TableCell>Held-out score</TableCell>
              </Tooltip>
            )}
            <TableCell>Trend</TableCell>
            <Tooltip arrow title="Attempts with no grade">
              <TableCell sx={{ textAlign: "right" }}>Unscored</TableCell>
            </Tooltip>
            <TableCell sx={{ textAlign: "right" }}>Credits</TableCell>
            <TableCell>Status</TableCell>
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
              {pickCell(null)}
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <RunName
                  name={untagged.name}
                  detail="add run and round to see a curve"
                />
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
              {tests && (
                <TableCell sx={{ color: "text.tertiary" }}>—</TableCell>
              )}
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
              {pickCell(r)}
              <TableCell sx={{ whiteSpace: "nowrap", maxWidth: 260 }}>
                <RunName
                  badge={identity?.get(r.id)}
                  name={r.name}
                  detail={RL_WAYS[r.way]}
                />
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
            </TableRow>
          ))}
          {tests && baseline && last && (
            <TableRow>
              {pickCell(null)}
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <RunName name={STARTING_POINT} detail="before training" />
              </TableCell>
              <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                {dateText(baseline.at)}
              </TableCell>
              {[0, 1].map((i) => (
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
              {[2, 3, 4, 5].map((i) => (
                <TableCell key={i} sx={{ color: "text.tertiary" }}>
                  —
                </TableCell>
              ))}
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
  /* Runs picked to compare, and the toggle; no checkboxes without it. */
  selected: PropTypes.array,
  onToggle: PropTypes.func,
  /* Each run's badge: Map id → { letter, color } (rlRunIdentityOf). */
  identity: PropTypes.instanceOf(Map),
};
