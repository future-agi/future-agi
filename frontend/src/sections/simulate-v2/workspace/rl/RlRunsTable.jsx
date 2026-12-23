import PropTypes from "prop-types";
import { useState } from "react";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import {
  Box,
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
import StatusBadge from "src/components/status-badge/StatusBadge";
import { clickable, focusRing } from "../../components/clickable";
import { neutralCheckboxSx } from "../../components/primitives";
import { Sparkline } from "./RlParts";
import RlHeldOutCell from "./RlHeldOutCell";
import { dateText, dateTimeText } from "./rlFormat";
import {
  LAST_ROW_OPEN,
  RL_COMPARE_MAX,
  RL_NUM_SX,
  RL_PAGE_SIZE,
  RL_RUNS_COPY,
  RL_TABLE_SX,
  RUN_CELL_SX,
  RUN_NAME_CELL_SX,
  pct,
} from "./rlCopy";

const COLS = RL_RUNS_COPY.columns;
const DASH = (
  <Box component="span" sx={{ color: "text.tertiary" }}>
    —
  </Box>
);

const HEADERS = [
  { label: COLS.run, sx: RUN_CELL_SX },
  { label: COLS.started },
  { label: COLS.attempts, sx: RL_NUM_SX },
  { label: COLS.training, tip: COLS.trainingTip, sx: RL_NUM_SX },
  { label: COLS.heldOut, tip: COLS.heldOutTip },
  { label: COLS.trend },
  { label: COLS.unscored, tip: COLS.unscoredTip, sx: RL_NUM_SX },
  { label: COLS.credits, sx: { ...RL_NUM_SX, minWidth: 80 } },
  { label: COLS.status, sx: { width: 90, minWidth: 90 } },
];

// A run's name, then what it trains (or the untagged hint) on a line below in
// small type; also in Earlier locks.
export function RlRunName({ name, detail }) {
  return (
    <Stack sx={{ minWidth: 0 }}>
      <Typography
        noWrap
        sx={{ typography: "s2", color: "text.primary", fontWeight: 600 }}
      >
        {name}
      </Typography>
      {detail && (
        <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
          {detail}
        </Typography>
      )}
    </Stack>
  );
}
RlRunName.propTypes = {
  name: PropTypes.string.isRequired,
  detail: PropTypes.string,
};

// The training score: the rate, then passed/scored in small type.
export function RlScore({ rate, passed, scored }) {
  if (rate == null) return DASH;
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "baseline" }}
    >
      <Box component="span" sx={{ color: "text.primary" }}>
        {pct(rate)}
      </Box>
      <Box
        component="span"
        sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
      >
        {`${passed.toLocaleString()}/${scored.toLocaleString()}`}
      </Box>
    </Box>
  );
}
RlScore.propTypes = {
  rate: PropTypes.number,
  passed: PropTypes.number,
  scored: PropTypes.number,
};

// A run's state as a badge, here and on the RL training page.
export function RlRunStatus({ status }) {
  if (!status) return DASH;
  return <StatusBadge status={status} label={status} />;
}
RlRunStatus.propTypes = { status: PropTypes.string };

/* Training runs, newest first; untagged attempts are a row of their own,
   first on page 1. Ten a page; the pager shows past ten. */
export default function RlRunsTable({
  runs,
  onOpen,
  tests,
  untagged,
  selected,
  onToggle,
}) {
  const picking = !!onToggle;
  const picked = selected || [];
  const pickedWay = runs.find((x) => picked.includes(x.id))?.way;
  const testOf = (id) => (tests || []).find((t) => t.run.id === id) || null;
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(RL_PAGE_SIZE);
  const total = runs.length + (untagged ? 1 : 0);
  const rows = [...(untagged ? [untagged] : []), ...runs];
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const at = Math.min(page, pages - 1);
  const shown = rows.slice(at * pageSize, (at + 1) * pageSize);
  const paged = total > RL_PAGE_SIZE;

  const pickCell = (run) => {
    if (!picking) return null;
    if (!run) return <TableCell padding="checkbox" />;
    const isPicked = picked.includes(run.id);
    let why = "";
    if (!isPicked && picked.length >= RL_COMPARE_MAX)
      why = RL_RUNS_COPY.compareMax;
    else if (!isPicked && pickedWay && run.way !== pickedWay)
      why = RL_RUNS_COPY.otherKind;
    return (
      <TableCell padding="checkbox" onClick={(e) => e.stopPropagation()}>
        <Tooltip arrow title={why}>
          <span>
            <Checkbox
              size="small"
              checked={isPicked}
              disabled={!!why}
              onChange={() => onToggle(run.id)}
              inputProps={{ "aria-label": RL_RUNS_COPY.selectRun(run.name) }}
              sx={{ p: 0.5, ...neutralCheckboxSx, opacity: why ? 0.35 : 1 }}
            />
          </span>
        </Tooltip>
      </TableCell>
    );
  };

  const row = (run) => {
    const isUntagged = !!run.untagged;
    const name = isUntagged ? RL_RUNS_COPY.untagged : run.name;
    return (
      <TableRow
        key={run.id}
        hover
        {...clickable(() => onOpen(run.id), {
          label: RL_RUNS_COPY.openRun(name),
        })}
        sx={{ cursor: "pointer", ...focusRing }}
      >
        {pickCell(isUntagged ? null : run)}
        <TableCell sx={RUN_NAME_CELL_SX}>
          <RlRunName
            name={name}
            detail={
              isUntagged
                ? RL_RUNS_COPY.untaggedDetail
                : RL_RUNS_COPY.kinds[run.way]
            }
          />
        </TableCell>
        <TableCell>
          {run.startedAt ? (
            <Tooltip arrow title={dateTimeText(run.startedAt)}>
              <Box component="span">{dateText(run.startedAt)}</Box>
            </Tooltip>
          ) : (
            DASH
          )}
        </TableCell>
        <TableCell sx={RL_NUM_SX}>
          {run.attemptCount.toLocaleString()}
        </TableCell>
        <TableCell sx={RL_NUM_SX}>
          <RlScore
            rate={run.passRate}
            passed={run.passed}
            scored={run.scored}
          />
        </TableCell>
        <TableCell>
          <RlHeldOutCell run={run} test={isUntagged ? null : testOf(run.id)} />
        </TableCell>
        <TableCell>
          {isUntagged || (run.series || []).length < 2 ? (
            DASH
          ) : (
            <Sparkline series={run.series} />
          )}
        </TableCell>
        <TableCell sx={RL_NUM_SX}>{run.notScored.toLocaleString()}</TableCell>
        <TableCell sx={RL_NUM_SX}>{run.credits.toLocaleString()}</TableCell>
        <TableCell>
          <RlRunStatus status={isUntagged ? "Done" : run.status} />
        </TableCell>
      </TableRow>
    );
  };

  return (
    <Box>
      {/* Its own scroll frame, so a narrow pane never scrolls the page sideways. */}
      <Box sx={{ overflowX: "auto" }}>
        <Table
          size="small"
          sx={{ ...RL_TABLE_SX, ...(paged && LAST_ROW_OPEN) }}
        >
          <TableHead>
            <TableRow>
              {picking && <TableCell padding="checkbox" sx={{ width: 36 }} />}
              {HEADERS.map(({ label, tip, sx }) => (
                <TableCell key={label} sx={sx}>
                  {tip ? (
                    <Tooltip arrow title={tip}>
                      <Box component="span">{label}</Box>
                    </Tooltip>
                  ) : (
                    label
                  )}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>{shown.map(row)}</TableBody>
        </Table>
      </Box>
      {paged && (
        <DataTablePagination
          page={at}
          pageSize={pageSize}
          total={total}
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
  /* testResultsOf rows: each run's held-out test. */
  tests: PropTypes.array,
  /* Attempts sent with no run name: a first row, no curve. */
  untagged: PropTypes.object,
  /* Runs picked to compare, and the toggle; no checkboxes without it. */
  selected: PropTypes.array,
  onToggle: PropTypes.func,
};
