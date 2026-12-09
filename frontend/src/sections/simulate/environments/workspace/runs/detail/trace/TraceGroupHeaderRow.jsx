import PropTypes from "prop-types";
import {
  Box,
  Checkbox,
  Stack,
  Typography,
  TableCell,
  TableRow,
} from "@mui/material";

import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { interpolateColorBasedOnScore } from "src/utils/utils";
import {
  CALL_DETAILS_COL_WIDTH,
  CHECKBOX_COL_WIDTH,
  GROUP_METRIC_COLUMNS,
  HEAD_ROW_PX,
  TRACE_HEAD_WIDTH,
  callDetailsWidthSx,
  evalGrading,
  isBad,
  neutralCheckboxSx,
  pinnedEdgeSx,
  pinnedLeftSx,
} from "./traceTable.constants";
import { CellSkeleton } from "./traceCells";
import ScenarioCounts from "../../ScenarioCounts";
import { humanizeCategoryLabel } from "../../../../benchmarks/benchmarkCopy";

const DESC_KEYS = [
  "callDetails",
  "persona",
  "scenario",
  "situation",
  "subGoals",
  "idealOutcome",
  "conversationBranch",
];
const rowHover = (t) =>
  `linear-gradient(${t.palette.action.hover}, ${t.palette.action.hover})`;

// A group's figure for one column: the value, red with a warning when bad,
// over how it was aggregated. A dash when there is none.
export function GroupMetricValue({
  value,
  suffix = "",
  metric,
  aggregation = "Avg",
  chatRun = false,
  isBenchmark = false,
}) {
  if (value == null) {
    return (
      <Typography sx={{ typography: "s3", color: "text.disabled" }}>
        -
      </Typography>
    );
  }
  const bad = metric
    ? isBad(metric, typeof value === "number" ? value : Number(value), {
        chatRun,
        isBenchmark,
      })
    : false;
  return (
    <Stack alignItems="flex-start" spacing={0.25}>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        {bad && (
          <Iconify
            icon="solar:danger-triangle-bold"
            width={13}
            sx={{ color: "status.danger.solid", flexShrink: 0 }}
          />
        )}
        <Typography
          sx={{
            typography: "s2",
            fontWeight: "fontWeightSemiBold",
            fontVariantNumeric: "tabular-nums",
            color: bad ? "status.danger.fg" : "text.primary",
          }}
        >
          {typeof value === "number"
            ? value.toLocaleString(undefined, {
                maximumFractionDigits: 1,
              })
            : value}
          {suffix}
        </Typography>
      </Stack>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        {aggregation}
      </Typography>
    </Stack>
  );
}
GroupMetricValue.propTypes = {
  value: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  suffix: PropTypes.string,
  metric: PropTypes.string,
  aggregation: PropTypes.string,
  chatRun: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};

// A group's mean score for one eval, heat-tinted, over how many calls it
// averages; a skeleton while grading and a dash when nothing is scored.
export function GroupEvalMean({ aggregate, grading = false, sx }) {
  if (!aggregate?.scored)
    return grading ? (
      <CellSkeleton />
    ) : (
      <Typography sx={{ typography: "s3", color: "text.disabled" }}>
        -
      </Typography>
    );
  const meanScore = aggregate.scoreSum / aggregate.scored;
  return (
    <Box
      sx={{
        bgcolor: interpolateColorBasedOnScore(meanScore, 1),
        color: "text.primary",
        ...sx,
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          fontWeight: "fontWeightSemiBold",
          fontVariantNumeric: "tabular-nums",
          color: "text.primary",
        }}
      >
        {Math.round(meanScore * 100)}%
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        Avg · {aggregate.scored} scored
      </Typography>
    </Box>
  );
}
GroupEvalMean.propTypes = {
  aggregate: PropTypes.shape({
    scored: PropTypes.number,
    scoreSum: PropTypes.number,
  }),
  grading: PropTypes.bool,
  sx: PropTypes.object,
};

// Fills the whole eval cell with the tint.
const evalFillSx = {
  position: "absolute",
  inset: 0,
  display: "flex",
  flexDirection: "column",
  justifyContent: "center",
  alignItems: "flex-start",
  px: 2,
  py: 1.5,
};

// The collapsible group header: chevron + label on the first descriptive
// column, a per-column aggregate summary on the rest, and a heat-tinted mean
// score per eval column. Clicking anywhere toggles the group.
export default function TraceGroupHeaderRow({
  group,
  collapsed,
  onToggle,
  show,
  showEvals,
  evals,
  top = HEAD_ROW_PX,
  loading = false,
  leadingCell = false,
  checkbox = null,
  chatRun = false,
  isBenchmark = false,
}) {
  // Pinned under the head row while its group's calls scroll past; the next
  // group's row slides over it. Opaque for that, so the hover tint layers over
  // the paper instead of replacing it.
  const cellSx = {
    position: "sticky",
    top,
    zIndex: 2,
    bgcolor: "background.paper",
    borderBottom: "1px solid",
    borderColor: "divider",
    cursor: "pointer",
    py: 1.25,
    px: 2,
    ".MuiTableRow-root:hover &": { backgroundImage: rowHover },
    // The same column dividers as the head and call rows, so the grid runs
    // unbroken through the group row.
    "&:not(:first-of-type)": {
      borderLeft: "1px solid",
      borderColor: "divider",
    },
  };
  const numCellSx = { ...cellSx, textAlign: "left" };

  const descColumns = DESC_KEYS.filter((k) => show(k));
  const pinCallDetails = show("callDetails");
  const labelColKey = descColumns[0] || "callDetails";
  const labelColWidth = TRACE_HEAD_WIDTH[labelColKey] || CALL_DETAILS_COL_WIDTH;
  // px: 2 (32px) plus the 1px left divider when a checkbox cell precedes this one.
  const labelInnerWidth = labelColWidth - (leadingCell ? 33 : 32);
  const a = group.agg || {};
  const uniqueBy = (fn) => new Set(group.rows.map(fn).filter(Boolean)).size;
  const personaCount = uniqueBy((t) => t.persona);

  const descSummary = (key) => {
    if (key === "persona")
      return personaCount
        ? `${personaCount} persona${personaCount === 1 ? "" : "s"}`
        : "-";
    // Left empty: a scenario count would repeat the task count (one call per
    // scenario trial).
    if (key === "scenario") return null;
    if (key === "situation")
      return `${group.count} situation${group.count === 1 ? "" : "s"}`;
    if (key === "subGoals") {
      // Counted from the rows here, so only once every call in the group is
      // on this page: a page's share would read as the whole group's.
      if (group.rows.length < group.count) return "-";
      const subGoalCount = new Set(
        group.rows.flatMap((t) =>
          (t.subGoalResults || []).map((goal) => goal.name),
        ),
      ).size;
      return subGoalCount
        ? `${subGoalCount} sub-goal${subGoalCount === 1 ? "" : "s"}`
        : "-";
    }
    if (key === "idealOutcome")
      return `${group.count} outcome${group.count === 1 ? "" : "s"}`;
    if (key === "conversationBranch")
      return `${group.count} branch${group.count === 1 ? "" : "es"}`;
    return "-";
  };

  const numCell = (key, value, suffix = "", metric, aggregation = "Avg") => (
    <TableCell key={key} sx={numCellSx}>
      {value == null && loading ? (
        <CellSkeleton />
      ) : (
        <GroupMetricValue
          value={value}
          suffix={suffix}
          metric={metric}
          aggregation={aggregation}
          chatRun={chatRun}
          isBenchmark={isBenchmark}
        />
      )}
    </TableCell>
  );

  const displayLabel = humanizeCategoryLabel(group.label);

  const label = (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ minWidth: 0, maxWidth: labelInnerWidth }}
    >
      <Iconify
        icon={
          collapsed
            ? "solar:alt-arrow-right-linear"
            : "solar:alt-arrow-down-linear"
        }
        width={13}
        sx={{ color: "text.subtitle", flexShrink: 0 }}
      />
      <Stack spacing={0.25} sx={{ minWidth: 0, flex: 1 }}>
        <OverflowTooltip title={displayLabel || ""}>
          <Typography
            noWrap
            data-testid="trace-group-label"
            sx={{
              typography: "s2",
              fontWeight: "fontWeightSemiBold",
              color: "text.primary",
              minWidth: 0,
            }}
          >
            {displayLabel}
          </Typography>
        </OverflowTooltip>
        {group.scenarioOutcomes && (
          <ScenarioCounts
            counts={group.scenarioOutcomes}
            unit={isBenchmark ? "task" : "scenario"}
          />
        )}
      </Stack>
    </Stack>
  );

  return (
    <TableRow onClick={onToggle}>
      {/* Keeps the grid aligned under the call rows' checkbox column. */}
      {leadingCell && (
        <TableCell
          sx={{
            ...cellSx,
            ...pinnedLeftSx,
            ...(!pinCallDetails && pinnedEdgeSx),
            zIndex: 3,
            px: 1,
            width: CHECKBOX_COL_WIDTH,
            minWidth: CHECKBOX_COL_WIDTH,
            maxWidth: CHECKBOX_COL_WIDTH,
            textAlign: "center",
          }}
        >
          {checkbox?.selectable && (
            <Checkbox
              size="small"
              checked={checkbox.checked}
              indeterminate={checkbox.indeterminate}
              // Ticks the group's calls; folding is the rest of the row's job.
              onClick={(e) => e.stopPropagation()}
              onChange={checkbox.onChange}
              inputProps={{ "aria-label": `Select calls in ${displayLabel}` }}
              sx={{ p: 0.25, ...neutralCheckboxSx }}
            />
          )}
        </TableCell>
      )}
      {descColumns.length === 0 ? (
        <TableCell
          data-testid="trace-group-label-cell"
          sx={{
            ...cellSx,
            pl: 2,
            overflow: "hidden",
            width: CALL_DETAILS_COL_WIDTH,
            maxWidth: CALL_DETAILS_COL_WIDTH,
          }}
        >
          {label}
        </TableCell>
      ) : (
        descColumns.map((key, i) => {
          const isPinnedCallDetails = key === "callDetails";
          const colWidth = TRACE_HEAD_WIDTH[key] || CALL_DETAILS_COL_WIDTH;
          return (
            <TableCell
              key={key}
              data-testid={i === 0 ? "trace-group-label-cell" : undefined}
              sx={{
                ...cellSx,
                overflow: "hidden",
                ...(i === 0 && {
                  width: colWidth,
                  maxWidth: colWidth,
                }),
                ...(isPinnedCallDetails && {
                  ...callDetailsWidthSx,
                  ...pinnedLeftSx,
                  ...pinnedEdgeSx,
                  left: leadingCell ? CHECKBOX_COL_WIDTH : 0,
                  zIndex: 3,
                }),
              }}
            >
              {i === 0 ? (
                label
              ) : (
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.subtitle" }}
                >
                  {descSummary(key)}
                </Typography>
              )}
            </TableCell>
          );
        })
      )}
      {GROUP_METRIC_COLUMNS.map(
        (c) =>
          show(c.key) &&
          numCell(
            c.key,
            c.key === "turns"
              ? a[c.field] > 0
                ? a[c.field]
                : null
              : a[c.field],
            c.suffix,
            c.metric,
            c.aggregation,
          ),
      )}
      {showEvals &&
        evals.map((e) => {
          const ea = a.evals?.[e.id];
          return (
            <TableCell
              key={`eval-${e.id}`}
              sx={ea?.scored ? { ...numCellSx, p: 0 } : numCellSx}
            >
              <GroupEvalMean
                aggregate={ea}
                // A finished call can still be waiting on this eval's grade.
                grading={loading || evalGrading(group.rows, e.id)}
                sx={evalFillSx}
              />
            </TableCell>
          );
        })}
    </TableRow>
  );
}
TraceGroupHeaderRow.propTypes = {
  group: PropTypes.object,
  collapsed: PropTypes.bool,
  onToggle: PropTypes.func,
  show: PropTypes.func,
  showEvals: PropTypes.bool,
  evals: PropTypes.array,
  top: PropTypes.number,
  loading: PropTypes.bool,
  leadingCell: PropTypes.bool,
  // The group's tick: whether it has calls to tick, and their state.
  checkbox: PropTypes.shape({
    selectable: PropTypes.bool,
    checked: PropTypes.bool,
    indeterminate: PropTypes.bool,
    onChange: PropTypes.func,
  }),
  chatRun: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};
