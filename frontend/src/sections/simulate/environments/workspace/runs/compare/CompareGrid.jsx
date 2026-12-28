import PropTypes from "prop-types";
import React, { memo, useState } from "react";
import {
  Box,
  ButtonBase,
  Chip,
  Fade,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
  tableCellClasses,
  tableRowClasses,
  useMediaQuery,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  TRACE_COLUMNS,
  bodyCellSx,
  headCellSx,
  runOutcome,
} from "../detail/trace/traceTable.constants";
import { EvalCell, TraceCell } from "../detail/trace/traceRowCells";
import { COMPARE_COPY } from "../../workspace.constants";
import { wordDiff } from "./compareDiff";
import { scenarioFigures } from "./scenarioFigures";
import {
  CompareStatusCell,
  DiffArrow,
  RunDot,
  compareRunName,
} from "./compareCells";
import ScenarioResult from "../ScenarioResult";

// The figures a line shows for the picked run, in order, with the measure its
// change arrow reads.
const MEASURES = [
  ["csat", "csat"],
  ["turns", "turns"],
  ["latency", "latency"],
  ["stopLatency", "stopLatency"],
  ["aiInterruptions", "aiInterruptions"],
  ["tokens", "tokens"],
];

const RUN_COL_WIDTH = 168;
// Hairline rows only, as the design draws it: no line between columns.
const tableSx = {
  minWidth: 960,
  tableLayout: "auto",
  // The card draws the table's bottom edge; the last row adds no second line.
  "& tbody tr:last-of-type > td": { borderBottom: 0 },
  [`&& .${tableCellClasses.root}`]: { borderLeft: 0 },
};
// The scenario column takes the room the run and figure columns leave.
const leadSx = { ...bodyCellSx, minWidth: 280, width: "40%" };
// Figures read right-aligned, on one line, as the design has them.
const FIGURE_SX = {
  width: "auto",
  maxWidth: "none",
  px: 1.5,
  textAlign: "right",
  whiteSpace: "nowrap",
  "& .MuiStack-root": { justifyContent: "flex-end" },
};
// A trial's name lines up with its scenario's name, past the chevron.
const TRIAL_INDENT = "38px";
// A trial's line: one short line under its scenario.
const trialCellSx = { ...bodyCellSx, py: 0.75 };
const groupSx = { ...bodyCellSx, py: 1.25, cursor: "pointer" };
const chevronSx = (open) => ({
  color: "text.subtitle",
  flexShrink: 0,
  transform: open ? "rotate(90deg)" : "none",
  transition: (theme) => theme.transitions.create("transform"),
  "@media (prefers-reduced-motion: reduce)": { transition: "none" },
});
const focusRingSx = {
  borderRadius: 0.5,
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "primary.main",
    outlineOffset: 2,
  },
};
const ownClick = (fn) => (e) => {
  e.stopPropagation();
  fn();
};
const muted = (text) => (
  <Typography noWrap sx={{ typography: "s2", color: "text.disabled" }}>
    {text}
  </Typography>
);

// The non-baseline runs among `ids`, named by number; null when there are none.
const namedRuns = (ids, runs, words) => {
  const ordinals = runs
    .filter(
      (run) => !run.isBaseline && run.ordinal != null && ids.includes(run.id),
    )
    .map((run) => run.ordinal);
  return ordinals.length ? words(ordinals) : null;
};

/**
 * Compare, runs as columns: each scenario on one line with every run's result
 * side by side, then the picked run's figures with their change against the
 * baseline. A scenario with several trials opens into one line per trial.
 */
function CompareGrid({
  runs,
  rows,
  groups = null,
  columns,
  evals,
  numbersFor,
  baselineId = null,
  showDiff = false,
  matchResults = null,
  onOpenRow,
}) {
  const [collapsed, setCollapsed] = useState(() => new Set());
  const [openTrials, setOpenTrials] = useState(() => new Set());
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const measures = MEASURES.filter(([key]) => columns.has(key));
  const width = 1 + runs.length + measures.length + evals.length;
  // With result chips picked, a row shows when one run matches; the runs that
  // don't match fade so the match stands out.
  const runCellSx = (row, run) => {
    const result = row.results?.[run.id]?.result ?? "not_run";
    const faded = matchResults?.length > 0 && !matchResults.includes(result);
    return {
      "& > *": {
        opacity: faded ? 0.35 : 1,
        transition: (t) => t.transitions.create("opacity"),
        "@media (prefers-reduced-motion: reduce)": { transition: "none" },
      },
    };
  };

  const toggle = (setter, key) =>
    setter((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  // The picked run's figures, each with its change against the baseline.
  const figures = (task, trialLine = false) => {
    const diff = task ? wordDiff(task.diff) : null;
    const emptySx = trialLine ? trialCellSx : bodyCellSx;
    return [
      ...measures.map(([key, measure]) =>
        task ? (
          <TraceCell
            key={key}
            columnKey={key}
            task={task}
            numSx={FIGURE_SX}
            adornment={
              diff?.measures[measure] ? (
                <DiffArrow change={diff.measures[measure]} />
              ) : null
            }
          />
        ) : (
          <TableCell key={key} sx={{ ...emptySx, ...FIGURE_SX }} />
        ),
      ),
      ...evals.map((e) =>
        task ? (
          <EvalCell
            key={e.id}
            column={e}
            task={task}
            adornment={
              diff?.evals[e.id] ? <DiffArrow change={diff.evals[e.id]} /> : null
            }
          />
        ) : (
          <TableCell key={e.id} sx={emptySx} />
        ),
      ),
    ];
  };

  const scenarioCell = (row, run) => {
    const result = row.results?.[run.id];
    const task = row.calls[run.id]?.[0];
    const was = showDiff && task?.diff?.was ? wordDiff(task.diff).was : null;
    let content;
    if (result && result.result !== "not_run")
      content = (
        <ScenarioResult
          result={result.result}
          trialsPassed={result.trialsPassed}
          trialsRun={result.trialsRun}
          cause={result.cause}
          showCause
        />
      );
    else if (!result && task)
      return (
        <CompareStatusCell
          key={run.id}
          task={task}
          diff={showDiff ? wordDiff(task.diff) : null}
        />
      );
    else content = muted(COMPARE_COPY.notRun);
    return (
      <TableCell
        key={run.id}
        sx={{ ...bodyCellSx, width: RUN_COL_WIDTH, ...runCellSx(row, run) }}
      >
        {content}
        {was && (
          <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
            {COMPARE_COPY.was(was)}
          </Typography>
        )}
      </TableCell>
    );
  };

  // A trial line is one compact line: each run's outcome as a coloured word
  // (or why a failed call failed), as the design reads it.
  const trialCell = (row, trial, run) => {
    const task = trial.calls[run.id]?.[0];
    const ran = row.results?.[run.id];
    let content;
    if (task) {
      const outcome = runOutcome(task.status);
      const text =
        outcome.role === "danger" && task.outcomeReason
          ? task.outcomeReason
          : outcome.label;
      content = (
        <Typography
          noWrap
          title={text}
          sx={{
            typography: "s2",
            fontWeight: "fontWeightSemiBold",
            color: outcome.color,
          }}
        >
          {text}
        </Typography>
      );
    } else
      content =
        ran?.trialsRun && ran.result !== "not_run"
          ? muted(COMPARE_COPY.ranTrials(ran.trialsRun))
          : muted(COMPARE_COPY.notRun);
    return (
      <TableCell
        key={run.id}
        sx={{ ...trialCellSx, width: RUN_COL_WIDTH, ...runCellSx(row, run) }}
      >
        {content}
      </TableCell>
    );
  };

  // A folded group's rows fade out; the first load shows them without a fade.
  const renderRow = (row, shown = true) => {
    let name =
      row.calls[runs[0]?.id]?.[0]?.sourceScenario ||
      runs.map((run) => row.calls[run.id]?.[0]?.sourceScenario).find(Boolean) ||
      row.scenario ||
      row.scenarioKey;
    const persona =
      row.persona ||
      runs.map((run) => row.calls[run.id]?.[0]?.persona).find(Boolean);
    // A row per trial (a server without scenario rows) names its trial.
    if (row.trialIndex != null && !row.results)
      name = `${name} · ${COMPARE_COPY.trial(row.trialIndex)}`;
    const hasTrials = row.trials?.length > 1;
    const open = openTrials.has(row.rowId);
    const lines = [
      <Fade
        key={row.rowId}
        in={shown}
        appear={false}
        timeout={reduceMotion ? 0 : undefined}
        unmountOnExit
      >
        <TableRow
          hover
          onClick={() => onOpenRow?.(row)}
          sx={{
            cursor: "pointer",
            // An open scenario sits on its grey trial block with no line between.
            ...(open && {
              [`& > .${tableCellClasses.root}`]: { borderBottom: 0 },
            }),
          }}
        >
          <TableCell className="compare-lead" sx={leadSx}>
            <Stack direction="row" alignItems="flex-start" spacing={1}>
              {hasTrials ? (
                <CustomTooltip
                  show
                  arrow
                  size="small"
                  title={
                    open ? COMPARE_COPY.hideTrials : COMPARE_COPY.showTrials
                  }
                >
                  <ButtonBase
                    disableRipple
                    aria-expanded={open}
                    aria-label={`${
                      open ? COMPARE_COPY.hideTrials : COMPARE_COPY.showTrials
                    }: ${name}`}
                    onClick={ownClick(() => toggle(setOpenTrials, row.rowId))}
                    sx={{ mt: 0.25, ...focusRingSx }}
                  >
                    <Iconify
                      icon="solar:alt-arrow-right-linear"
                      width={13}
                      sx={chevronSx(open)}
                    />
                  </ButtonBase>
                </CustomTooltip>
              ) : (
                <Stack sx={{ width: 14, flexShrink: 0 }} />
              )}
              <Stack sx={{ minWidth: 0 }}>
                <ButtonBase
                  disableRipple
                  aria-label={COMPARE_COPY.openRow(name)}
                  onClick={ownClick(() => onOpenRow?.(row))}
                  sx={{ justifyContent: "flex-start", ...focusRingSx }}
                >
                  <Typography
                    noWrap
                    title={name}
                    sx={{
                      typography: "s1",
                      fontWeight: "fontWeightSemiBold",
                      color: "text.primary",
                    }}
                  >
                    {name}
                  </Typography>
                </ButtonBase>
                {persona && (
                  <Typography
                    noWrap
                    sx={{ typography: "s2", color: "text.secondary" }}
                  >
                    {persona}
                  </Typography>
                )}
                {row.editedRunIds?.length > 0 && (
                  <CustomTooltip
                    show
                    describeChild
                    title={
                      namedRuns(
                        row.editedRunIds,
                        runs,
                        COMPARE_COPY.playedEdited,
                      ) || COMPARE_COPY.editedHint
                    }
                  >
                    <Chip
                      size="small"
                      label={COMPARE_COPY.edited}
                      color="warning"
                      tabIndex={0}
                      sx={{ mt: 0.5, alignSelf: "flex-start" }}
                    />
                  </CustomTooltip>
                )}
                {namedRuns(
                  row.editedRunIds ?? [],
                  runs,
                  COMPARE_COPY.playedEdited,
                ) && (
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {namedRuns(
                      row.editedRunIds,
                      runs,
                      COMPARE_COPY.playedEdited,
                    )}
                  </Typography>
                )}
                {row.unverifiedRunIds?.length > 0 && (
                  <CustomTooltip
                    show
                    describeChild
                    title={COMPARE_COPY.cantVerifyHint}
                  >
                    <Chip
                      size="small"
                      label={COMPARE_COPY.cantVerify}
                      tabIndex={0}
                      sx={{ mt: 0.5, alignSelf: "flex-start" }}
                    />
                  </CustomTooltip>
                )}
                {namedRuns(
                  row.unverifiedRunIds ?? [],
                  runs,
                  COMPARE_COPY.notPinned,
                ) && (
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {namedRuns(
                      row.unverifiedRunIds,
                      runs,
                      COMPARE_COPY.notPinned,
                    )}
                  </Typography>
                )}
              </Stack>
            </Stack>
          </TableCell>
          {runs.map((run) => scenarioCell(row, run))}
          {figures(
            hasTrials
              ? scenarioFigures(
                  row,
                  numbersFor,
                  baselineId,
                  runs.find((run) => run.id === numbersFor)?.comparable !==
                    false,
                )
              : row.calls[numbersFor]?.[0],
          )}
        </TableRow>
      </Fade>,
    ];
    if (!hasTrials) return lines;
    return [
      ...lines,
      ...row.trials.map((trial, trialPos) => (
        <Fade
          key={`${row.rowId}:t${trial.trialIndex}`}
          in={open && shown}
          timeout={reduceMotion ? 0 : undefined}
          unmountOnExit
        >
          <TableRow
            hover
            onClick={() => onOpenRow?.(row, trial.trialIndex)}
            sx={{
              cursor: "pointer",
              bgcolor: "action.hover",
              // Trial lines already sit on the hover grey; a step darker shows the pointer.
              [`&.${tableRowClasses.hover}:hover`]: {
                bgcolor: "action.selected",
              },
              [`& > .${tableCellClasses.root}`]: {
                ...(trialPos < row.trials.length - 1 && { borderBottom: 0 }),
              },
              [`& > .${tableCellClasses.root}:not(.eval-cell)`]: { py: 0.75 },
              // An eval cell pads its own score; on a trial line, as tight.
              "& > .eval-cell > *": { py: "6px !important" },
            }}
          >
            <TableCell sx={{ ...trialCellSx, pl: TRIAL_INDENT }}>
              <ButtonBase
                disableRipple
                aria-label={COMPARE_COPY.openRow(
                  `${name}, ${COMPARE_COPY.trial(trial.trialIndex)}`,
                )}
                onClick={ownClick(() => onOpenRow?.(row, trial.trialIndex))}
                sx={{ justifyContent: "flex-start", ...focusRingSx }}
              >
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {COMPARE_COPY.trial(trial.trialIndex)}
                </Typography>
              </ButtonBase>
            </TableCell>
            {runs.map((run) => trialCell(row, trial, run))}
            {figures(trial.calls[numbersFor]?.[0], true)}
          </TableRow>
        </Fade>
      )),
    ];
  };

  const byId = new Map(rows.map((row) => [row.rowId, row]));
  const groupRows = (g) => g.rowIds.map((id) => byId.get(id)).filter(Boolean);
  const label = (key) => TRACE_COLUMNS.find((c) => c.key === key)?.label;

  return (
    <Table size="small" stickyHeader sx={tableSx}>
      <TableHead>
        <TableRow>
          <TableCell sx={headCellSx}>{COMPARE_COPY.scenarioColumn}</TableCell>
          {runs.map((run) => (
            <TableCell
              key={run.id}
              sx={{ ...headCellSx, width: RUN_COL_WIDTH }}
            >
              <Stack direction="row" alignItems="center" spacing={0.75}>
                <RunDot
                  ordinal={run.ordinal}
                  colorIndex={run.colorIndex}
                  label={compareRunName(run)}
                />
                <span>{compareRunName(run)}</span>
              </Stack>
            </TableCell>
          ))}
          {measures.map(([key]) => (
            <TableCell
              key={key}
              align="right"
              sx={{ ...headCellSx, px: 1.5 }}
            >
              {label(key)}
            </TableCell>
          ))}
          {evals.map((e) => (
            <TableCell
              key={e.id}
              title={e.name}
              sx={{
                ...headCellSx,
                maxWidth: 140,
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {e.name}
            </TableCell>
          ))}
        </TableRow>
      </TableHead>
      <TableBody>
        {groups
          ? groups.map((g) => (
              <React.Fragment key={g.key}>
                <TableRow onClick={() => toggle(setCollapsed, g.key)}>
                  <TableCell sx={{ ...groupSx, maxWidth: 360 }}>
                    <ButtonBase
                      disableRipple
                      aria-expanded={!collapsed.has(g.key)}
                      onClick={ownClick(() => toggle(setCollapsed, g.key))}
                      sx={{
                        gap: 1,
                        maxWidth: "100%",
                        justifyContent: "flex-start",
                        ...focusRingSx,
                      }}
                    >
                      <Iconify
                        icon="solar:alt-arrow-right-linear"
                        width={12}
                        sx={chevronSx(!collapsed.has(g.key))}
                      />
                      <Typography
                        component="span"
                        noWrap
                        title={g.label}
                        sx={{
                          typography: "m3",
                          fontWeight: "fontWeightMedium",
                          minWidth: 0,
                        }}
                      >
                        {g.label}
                      </Typography>
                      <Typography
                        component="span"
                        sx={{ typography: "s2", color: "text.subtitle" }}
                      >
                        {g.rowCount}
                      </Typography>
                    </ButtonBase>
                  </TableCell>
                  {runs.map((run) => {
                    const rate = g.runs?.[run.id]?.passRate;
                    return (
                      <TableCell key={run.id} sx={groupSx}>
                        <Typography
                          sx={{
                            typography: "s2",
                            fontWeight: "fontWeightMedium",
                            color:
                              rate == null ? "text.disabled" : "text.secondary",
                          }}
                        >
                          {rate == null ? "-" : `${Math.round(rate)}%`}
                        </Typography>
                      </TableCell>
                    );
                  })}
                  {width - 1 - runs.length > 0 && (
                    <TableCell colSpan={width - 1 - runs.length} sx={groupSx} />
                  )}
                </TableRow>
                {groupRows(g).map((row) =>
                  renderRow(row, !collapsed.has(g.key)),
                )}
              </React.Fragment>
            ))
          : rows.map((row) => renderRow(row))}
      </TableBody>
    </Table>
  );
}
CompareGrid.propTypes = {
  runs: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      ordinal: PropTypes.number,
      checkLabel: PropTypes.string,
      colorIndex: PropTypes.number,
      isBaseline: PropTypes.bool,
    }),
  ).isRequired,
  rows: PropTypes.array.isRequired,
  groups: PropTypes.array,
  columns: PropTypes.instanceOf(Set).isRequired,
  evals: PropTypes.array.isRequired,
  // The run whose figures fill the metric columns.
  numbersFor: PropTypes.string,
  // The run each figure's change is measured against.
  baselineId: PropTypes.string,
  // The scenario results the chips picked: other runs' cells fade.
  matchResults: PropTypes.arrayOf(PropTypes.string),
  showDiff: PropTypes.bool,
  onOpenRow: PropTypes.func,
};

// Bars sit in the divider colour so they show in dark too.
const skeletonBar = (sx) => (
  <Skeleton
    variant="rounded"
    animation="wave"
    sx={{ bgcolor: "divider", ...sx }}
  />
);

/** The table loading: its head, then scenario lines with a bar per run. */
export function CompareGridSkeleton({ runCount, rowCount = 6 }) {
  const runCols = Array.from({ length: runCount }, (_, i) => i);
  return (
    <Box sx={{ minHeight: 0, overflow: "auto" }}>
      <Table
        size="small"
        stickyHeader
        sx={tableSx}
        aria-label={COMPARE_COPY.loading}
      >
        <TableHead>
          <TableRow>
            <TableCell sx={headCellSx}>{COMPARE_COPY.scenarioColumn}</TableCell>
            {runCols.map((i) => (
              <TableCell key={i} sx={{ ...headCellSx, width: RUN_COL_WIDTH }}>
                {skeletonBar({ width: 56, height: 12 })}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {Array.from({ length: rowCount }, (_, row) => (
            <TableRow key={row}>
              <TableCell sx={leadSx}>
                {skeletonBar({ width: row % 2 ? "45%" : "60%", height: 14 })}
              </TableCell>
              {runCols.map((i) => (
                <TableCell key={i} sx={{ ...bodyCellSx, width: RUN_COL_WIDTH }}>
                  {skeletonBar({ width: 72, height: 12 })}
                </TableCell>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
CompareGridSkeleton.propTypes = {
  runCount: PropTypes.number.isRequired,
  rowCount: PropTypes.number,
};

// Polls hand the page new run objects; the table redraws only on its own props.
export default memo(CompareGrid);
