import PropTypes from "prop-types";
import { memo } from "react";
import {
  Box,
  Checkbox,
  Stack,
  Typography,
  TableCell,
  TableRow,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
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
  formatBackgroundNoise,
  isBad,
  metricColWidthSx,
  neutralCheckboxSx,
  pinnedEdgeSx,
  pinnedLeftSx,
  rowFocusSx,
} from "./traceTable.constants";
import { CellSkeleton } from "./traceCells";
import SubGoalTooltip from "./SubGoalTooltip";
import {
  FOCUS_RING_SX,
  SUB_GOAL_TOOLTIP_COPY,
  subGoalTooltipAccessibleLabel,
} from "./subGoalTooltip.constants";
import {
  SUB_GOAL_SUBJECT_KIND,
  SUB_GOAL_VERDICT,
  findMatchingSubGoal,
  resolveSubGoalVerdict,
} from "src/api/simulate-environments/subGoals";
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
  "backgroundNoise",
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
    <Stack alignItems="flex-end" spacing={0.25}>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        {bad && (
          <Iconify
            icon="solar:danger-triangle-bold"
            width={12}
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

function groupEvalSummary(
  rows,
  evalId,
  name,
  isSubGoal,
  { subjectKind = null, subject = null, workerId = null } = {},
) {
  const candidates = [];
  (rows || []).forEach((row) => {
    const evalEntry = evalId
      ? row.evalResults?.find((entry) => entry.id === evalId)
      : null;
    const goalEntry =
      isSubGoal && name
        ? findMatchingSubGoal(row.subGoalResults, [evalEntry?.name, name], {
            subjectKind:
              evalEntry?.subjectKind ??
              evalEntry?.subject_kind ??
              subjectKind ??
              SUB_GOAL_SUBJECT_KIND.TASK,
            subject: evalEntry?.subject ?? subject ?? null,
            workerId:
              evalEntry?.workerId ?? evalEntry?.worker_id ?? workerId ?? null,
          })
        : null;
    if (evalEntry || goalEntry) {
      const passed = evalEntry?.passed ?? goalEntry?.passed ?? null;
      const status = evalEntry?.status ?? null;
      const verdict = resolveSubGoalVerdict({
        verdict: evalEntry?.verdict ?? goalEntry?.verdict ?? null,
        passed,
        status,
      });
      candidates.push({
        passed,
        status,
        verdict,
        reason: evalEntry?.reason || goalEntry?.reason || "",
        evidence: evalEntry?.evidence ?? goalEntry?.evidence ?? null,
        citedTurn:
          evalEntry?.citedTurn ??
          evalEntry?.cited_turn ??
          goalEntry?.cited_turn ??
          null,
        unscoredResult:
          evalEntry?.unscoredResult ??
          evalEntry?.result ??
          goalEntry?.result ??
          null,
      });
    }
  });
  const passedCount = candidates.filter(
    (item) => item.verdict === SUB_GOAL_VERDICT.PASSED,
  ).length;
  const failedCount = candidates.filter(
    (item) => item.verdict === SUB_GOAL_VERDICT.FAILED,
  ).length;
  const judgedCount = passedCount + failedCount;
  const representative = candidates.find(
    (item) => item.verdict === SUB_GOAL_VERDICT.FAILED && item.reason.trim(),
  ) ||
    candidates.find(
      (item) => item.verdict === SUB_GOAL_VERDICT.PASSED && item.reason.trim(),
    ) ||
    candidates.find((item) => item.reason.trim()) ||
    candidates.find(
      (item) =>
        item.verdict === SUB_GOAL_VERDICT.SCORING_FAILED ||
        item.verdict === SUB_GOAL_VERDICT.TIMED_OUT,
    ) ||
    candidates.find((item) => item.verdict === SUB_GOAL_VERDICT.FAILED) ||
    candidates[0] || {
      passed: null,
      status: null,
      verdict: SUB_GOAL_VERDICT.SKIPPED,
      reason: "",
      evidence: null,
      citedTurn: null,
      unscoredResult: null,
    };
  return {
    ...representative,
    passedCount,
    failedCount,
    judgedCount,
  };
}

// A group's mean score for one eval, heat-tinted, over how many calls it
// averages; a skeleton while grading and a dash when nothing is scored.
export function GroupEvalMean({
  name = null,
  isSubGoal = false,
  subjectKind = null,
  subject = null,
  workerId = null,
  aggregate,
  rows = [],
  evalId = null,
  grading = false,
  sx,
}) {
  const summary = groupEvalSummary(rows, evalId, name, isSubGoal, {
    subjectKind,
    subject,
    workerId,
  });
  const label = name || evalId || "Sub-goal";

  if (!aggregate?.scored) {
    if (grading) {
      const skeletonBox = (
        <Box
          tabIndex={0}
          aria-label={
            isSubGoal
              ? subGoalTooltipAccessibleLabel({
                  name: label,
                  verdict: SUB_GOAL_VERDICT.PENDING,
                })
              : SUB_GOAL_TOOLTIP_COPY.grading
          }
          sx={FOCUS_RING_SX}
        >
          <CellSkeleton />
        </Box>
      );
      return isSubGoal ? (
        <SubGoalTooltip name={label} verdict={SUB_GOAL_VERDICT.PENDING}>
          {skeletonBox}
        </SubGoalTooltip>
      ) : (
        <CustomTooltip
          show
          arrow
          size="small"
          title={SUB_GOAL_TOOLTIP_COPY.grading}
        >
          {skeletonBox}
        </CustomTooltip>
      );
    }
    const isUnscoredPartial =
      summary.passedCount > 0 && summary.failedCount > 0;
    const unscoredVerdict = isUnscoredPartial
      ? SUB_GOAL_VERDICT.PARTIAL
      : summary.passedCount > 0
        ? SUB_GOAL_VERDICT.PASSED
        : summary.failedCount > 0
          ? SUB_GOAL_VERDICT.FAILED
          : resolveSubGoalVerdict({
              verdict: summary.verdict,
              passed: summary.passed,
              status: summary.status,
            });
    const unscoredPassCounts = isUnscoredPartial
      ? { passed: summary.passedCount, total: summary.judgedCount }
      : null;
    const unscoredReason = isUnscoredPartial ? "" : summary.reason;
    const unscoredEvidence = isUnscoredPartial ? null : summary.evidence;
    const unscoredCitedTurn = isUnscoredPartial ? null : summary.citedTurn;
    const dash = (
      <Typography
        tabIndex={isSubGoal ? 0 : undefined}
        aria-label={
          isSubGoal
            ? subGoalTooltipAccessibleLabel({
                name: label,
                verdict: unscoredVerdict,
                unscoredResult: summary.unscoredResult,
                reason: unscoredReason,
                evidence: unscoredEvidence,
                citedTurn: unscoredCitedTurn,
                passCounts: unscoredPassCounts,
              })
            : undefined
        }
        sx={{
          typography: "s3",
          color: "text.disabled",
          ...(isSubGoal ? FOCUS_RING_SX : {}),
        }}
      >
        -
      </Typography>
    );
    return isSubGoal ? (
      <SubGoalTooltip
        name={label}
        verdict={unscoredVerdict}
        unscoredResult={summary.unscoredResult}
        reason={unscoredReason}
        evidence={unscoredEvidence}
        citedTurn={unscoredCitedTurn}
        passCounts={unscoredPassCounts}
      >
        {dash}
      </SubGoalTooltip>
    ) : (
      dash
    );
  }
  const meanScore = aggregate.scoreSum / aggregate.scored;
  const percent = Math.round(meanScore * 100);
  const verdict =
    meanScore >= 1
      ? SUB_GOAL_VERDICT.PASSED
      : meanScore <= 0
        ? SUB_GOAL_VERDICT.FAILED
        : SUB_GOAL_VERDICT.PARTIAL;
  const isPartial = verdict === SUB_GOAL_VERDICT.PARTIAL;
  const passCounts = isPartial
    ? { passed: Math.round(aggregate.scoreSum), total: aggregate.scored }
    : null;
  const tooltipReason = isPartial ? "" : summary.reason;
  const tooltipEvidence = isPartial ? null : summary.evidence;
  const tooltipCitedTurn = isPartial ? null : summary.citedTurn;
  const subtitle = `${percent}% avg · ${aggregate.scored} scored`;
  const cellBox = (
    <Box
      tabIndex={isSubGoal ? 0 : undefined}
      aria-label={
        isSubGoal
          ? subGoalTooltipAccessibleLabel({
              name: label,
              verdict,
              reason: tooltipReason,
              evidence: tooltipEvidence,
              citedTurn: tooltipCitedTurn,
              passCounts,
            })
          : undefined
      }
      sx={{
        bgcolor: interpolateColorBasedOnScore(meanScore, 1),
        color: "text.primary",
        ...sx,
        ...(isSubGoal ? FOCUS_RING_SX : {}),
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
        {percent}%
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        Avg · {aggregate.scored} scored
      </Typography>
    </Box>
  );
  if (isSubGoal) {
    return (
      <SubGoalTooltip
        name={label}
        verdict={verdict}
        reason={tooltipReason}
        evidence={tooltipEvidence}
        citedTurn={tooltipCitedTurn}
        subtitle={subtitle}
        passCounts={passCounts}
      >
        {cellBox}
      </SubGoalTooltip>
    );
  }
  return cellBox;
}
GroupEvalMean.propTypes = {
  name: PropTypes.string,
  isSubGoal: PropTypes.bool,
  subjectKind: PropTypes.string,
  subject: PropTypes.string,
  workerId: PropTypes.string,
  aggregate: PropTypes.shape({
    scored: PropTypes.number,
    scoreSum: PropTypes.number,
  }),
  rows: PropTypes.array,
  evalId: PropTypes.string,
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

// Memoised, so ticking a call renders only its own group's row: every prop has
// to keep its identity between renders.
// The collapsible group header: chevron + label on the first descriptive
// column, a per-column aggregate summary on the rest, and a heat-tinted mean
// score per eval column. Clicking anywhere toggles the group.
function TraceGroupHeaderRow({
  group,
  collapsed,
  onToggle,
  show,
  showEvals,
  evals,
  top = HEAD_ROW_PX,
  loading = false,
  leadingCell = false,
  canTick = false,
  ticked = false,
  partlyTicked = false,
  onTick,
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
    if (key === "backgroundNoise") {
      if (group.rows.length < group.count) return "-";
      const entries = group.rows.map(formatBackgroundNoise).filter(Boolean);
      if (entries.length === 0) return "-";
      const used = entries.filter((entry) => entry.used);
      if (used.length === 0) return "Quiet line";
      const labels = [...new Set(used.map((entry) => entry.label))];
      if (used.length === entries.length && labels.length === 1) {
        return labels[0];
      }
      return `${used.length}/${entries.length} with noise`;
    }
    return "-";
  };

  const numCell = (key, value, suffix = "", metric, aggregation = "Avg") => (
    <TableCell key={key} sx={{ ...numCellSx, ...metricColWidthSx(key) }}>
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
        width={12}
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

  const toggle = () => onToggle(group.label);
  const toggleOnKey = (event) => {
    if (event.target !== event.currentTarget) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    // Space would scroll the table.
    event.preventDefault();
    toggle();
  };

  return (
    <TableRow
      onClick={toggle}
      tabIndex={0}
      onKeyDown={toggleOnKey}
      aria-expanded={!collapsed}
      sx={rowFocusSx}
    >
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
          {canTick && (
            <Checkbox
              size="small"
              checked={ticked}
              indeterminate={partlyTicked}
              // Ticks the group's calls; folding is the rest of the row's job.
              onClick={(e) => e.stopPropagation()}
              onChange={() => onTick(group)}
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
                name={e.name}
                isSubGoal={e.kind === "sub_goal"}
                subjectKind={e.subjectKind ?? e.subject_kind ?? null}
                subject={e.subject ?? null}
                workerId={e.workerId ?? e.worker_id ?? null}
                aggregate={ea}
                rows={group.rows}
                evalId={e.id}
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
  // Called with the group's label.
  onToggle: PropTypes.func,
  show: PropTypes.func,
  showEvals: PropTypes.bool,
  evals: PropTypes.array,
  top: PropTypes.number,
  loading: PropTypes.bool,
  leadingCell: PropTypes.bool,
  // The group's tick: whether it has calls to tick, and their state. `onTick`
  // is called with the group.
  canTick: PropTypes.bool,
  ticked: PropTypes.bool,
  partlyTicked: PropTypes.bool,
  onTick: PropTypes.func,
  chatRun: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};

export default memo(TraceGroupHeaderRow);
