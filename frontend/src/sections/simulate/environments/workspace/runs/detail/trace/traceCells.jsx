import { useState } from "react";
import PropTypes from "prop-types";
import { Box, Skeleton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { withStockDensity } from "src/theme/stock-density";
import { interpolateColorBasedOnScore } from "src/utils/utils";
import { TestRunExecutionStatus } from "src/sections/test-detail/common";

import { SCORING_STATUS } from "../../runs.constants";
import SubGoalTooltip from "./SubGoalTooltip";
import {
  FOCUS_RING_SX,
  SUB_GOAL_TOOLTIP_COPY,
  SUB_GOAL_VERDICT,
  resolveSubGoalVerdict,
  subGoalTooltipAccessibleLabel,
} from "./subGoalTooltip.constants";
import { isBad } from "./traceTable.constants";

// MUI's wave shimmer: one 2s cycle, counted from when each bar mounts.
const SHIMMER_CYCLE_MS = 2000;

// The loading bar a cell shows in place of its value while the call runs: one
// text line tall, the full width of the cell's content, sitting where the
// value's text will land so every loading cell in a row lines up. Bars mount at
// different times (a group opened, a page loaded), so each starts its shimmer
// as far into the cycle as the page clock is, keeping every bar in step.
function CellSkeletonBase() {
  const [phase] = useState(
    () => `-${Math.round(performance.now() % SHIMMER_CYCLE_MS)}ms`,
  );
  return (
    <Skeleton
      variant="rounded"
      width="100%"
      height={12}
      style={{ "--skeleton-phase": phase }}
      sx={{
        my: "4px",
        bgcolor: "background.neutral",
        "&::after": { animationDelay: "var(--skeleton-phase)" },
      }}
    />
  );
}

export const CellSkeleton = withStockDensity(CellSkeletonBase);

// Numeric metric cell with subtle severity tinting: only bad values turn red and
// pick up a warning glyph, so the eye lands on them without the column shifting.
// While the call is still running an empty value shows the loading skeleton,
// matching the eval cells, rather than a dash.
export function MetricValue({
  metric,
  value,
  suffix = "",
  loading = false,
  chatRun = false,
  isBenchmark = false,
}) {
  if (value == null && loading) return <CellSkeleton />;
  if (value == null) {
    return <Typography component="span" sx={{ typography: "s2", color: "text.disabled" }}>-</Typography>;
  }
  const bad = isBad(
    metric,
    typeof value === "number" ? value : Number(value),
    { chatRun, isBenchmark },
  );
  return (
    <Stack direction="row" alignItems="center" spacing={0.625}>
      {bad && (
        <Iconify icon="solar:danger-triangle-bold" width={12} sx={{ color: "status.danger.solid", flexShrink: 0 }} />
      )}
      <Typography
        component="span"
        sx={{
          typography: "s2", fontVariantNumeric: "tabular-nums",
          color: bad ? "status.danger.fg" : "text.secondary",
          fontWeight: bad ? 600 : 400,
        }}
      >
        {typeof value === "number" ? value.toLocaleString() : value}{suffix}
      </Typography>
    </Stack>
  );
}
MetricValue.propTypes = {
  metric: PropTypes.string,
  value: PropTypes.any,
  suffix: PropTypes.string,
  loading: PropTypes.bool,
  chatRun: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};

// A single eval cell — a score heat-tint with the reason on hover. Choice evals
// carry no numeric score, so they render their label plainly instead.
// `adornment` (the compare table's change arrow) sits after the score.
export function Score({ result, adornment = null, isSubGoal = false }) {
  const subGoalCell = isSubGoal || result?.kind === "sub_goal";
  const unscoredResult = result?.unscoredResult ?? result?.result ?? null;
  const citedTurn = result?.citedTurn ?? result?.cited_turn ?? null;
  const subGoalVerdict = subGoalCell
    ? resolveSubGoalVerdict({
        verdict: result?.verdict,
        passed: result?.passed,
        status: result?.status,
      })
    : null;
  const subGoalAccessibleLabel = subGoalCell
    ? subGoalTooltipAccessibleLabel({
        name: result?.name,
        verdict: subGoalVerdict,
        unscoredResult,
        reason: result?.reason,
        evidence: result?.evidence,
        citedTurn,
      })
    : undefined;

  if (result?.score == null) {
    const labelCell = (
      <Box
        tabIndex={subGoalCell ? 0 : undefined}
        aria-label={subGoalAccessibleLabel}
        sx={{
          p: 2,
          typography: "s2",
          color: "text.secondary",
          ...(subGoalCell ? FOCUS_RING_SX : {}),
        }}
      >
        {result?.label || "-"}
      </Box>
    );
    if (!subGoalCell) return labelCell;
    return (
      <SubGoalTooltip
        name={result?.name}
        verdict={subGoalVerdict}
        unscoredResult={unscoredResult}
        reason={result?.reason}
        evidence={result?.evidence}
        citedTurn={citedTurn}
      >
        {labelCell}
      </SubGoalTooltip>
    );
  }
  const bgcolor = interpolateColorBasedOnScore(result.score, 1);
  const scoredBox = (
    <Box
      tabIndex={subGoalCell || result.reason ? 0 : undefined}
      aria-label={subGoalAccessibleLabel}
      sx={{
        position: "absolute",
        inset: 0,
        display: "flex",
        alignItems: "center",
        px: 2,
        py: 1.5,
        bgcolor,
        color: "text.primary",
        ...(subGoalCell || result.reason ? FOCUS_RING_SX : {}),
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          fontWeight: "fontWeightSemiBold",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {Math.round(result.score * 100)}%
      </Typography>
      {adornment && <Box sx={{ ml: 0.75, display: "flex" }}>{adornment}</Box>}
    </Box>
  );
  if (subGoalCell) {
    return (
      <SubGoalTooltip
        name={result.name}
        verdict={subGoalVerdict}
        unscoredResult={unscoredResult}
        reason={result.reason}
        evidence={result.evidence}
        citedTurn={citedTurn}
      >
        {scoredBox}
      </SubGoalTooltip>
    );
  }
  return (
    <CustomTooltip show={!!result.reason} arrow title={result.reason || ""}>
      {scoredBox}
    </CustomTooltip>
  );
}
Score.propTypes = {
  result: PropTypes.object,
  adornment: PropTypes.node,
  isSubGoal: PropTypes.bool,
};

// How a scoring state that ended without a value reads in a cell, and the tip
// to fall back on when the server sent no reason.
const ENDED_UNSCORED = {
  [SCORING_STATUS.FAILED]: {
    text: "Couldn't score",
    color: "status.warning.fg",
  },
  [SCORING_STATUS.TIMED_OUT]: { text: "Timed out", color: "status.warning.fg" },
  [SCORING_STATUS.SKIPPED]: { text: "Not scored", color: "text.disabled" },
};

// A cell for a score that will not come: a word in the state's tone, the reason
// on hover.
export function EndedUnscored({ state, tip, sx }) {
  const { text, color } = ENDED_UNSCORED[state];
  return (
    <CustomTooltip show arrow size="small" title={tip}>
      <Box component="span" sx={{ typography: "s2", color, ...sx }}>
        {text}
      </Box>
    </CustomTooltip>
  );
}
EndedUnscored.propTypes = {
  state: PropTypes.oneOf(Object.keys(ENDED_UNSCORED)).isRequired,
  tip: PropTypes.string.isRequired,
  sx: PropTypes.object,
};

// The CSAT cell. With a CSAT status from the server it says whether CSAT is
// still scoring, failed, timed out or was skipped; without one (an older
// payload) it loads while the call is live, as the other metric cells do.
export function CsatValue({ value, status, reason, callLive }) {
  if (status === SCORING_STATUS.PENDING) return <CellSkeleton />;
  if (status === SCORING_STATUS.FAILED)
    return <EndedUnscored state={status} tip={reason || "CSAT could not be scored."} />;
  if (status === SCORING_STATUS.TIMED_OUT)
    return <EndedUnscored state={status} tip={reason || "CSAT timed out."} />;
  if (status === SCORING_STATUS.SKIPPED)
    return <EndedUnscored state={status} tip={reason || "CSAT was not scored."} />;
  return <MetricValue metric="csat" value={value} loading={!status && callLive} />;
}
CsatValue.propTypes = {
  value: PropTypes.number,
  status: PropTypes.string,
  reason: PropTypes.string,
  callLive: PropTypes.bool,
};

// An eval cell with no score, and why. A call still running, or an eval the
// backend marks pending, shows the loading bar. A failed, timed-out or skipped
// eval says so, with the reason on hover. A cancelled or failed call that was
// never scored, or an eval with no entry on a finished call (it doesn't apply
// to this scenario), shows a dash with why.
export function UnscoredEval({
  result,
  callLive,
  callStatus,
  isSubGoal = false,
  columnName = null,
}) {
  const subGoalCell = isSubGoal || result?.kind === "sub_goal";
  const subGoalName = result?.name || columnName || "Sub-goal";
  const isPending =
    (!result && callLive) ||
    result?.status === SCORING_STATUS.PENDING ||
    result?.verdict === SUB_GOAL_VERDICT.PENDING;
  if (isPending) {
    // The metric cells' top padding, so the row's loading bars line up.
    const skeletonBox = (
      <Box
        tabIndex={0}
        aria-label={
          subGoalCell
            ? subGoalTooltipAccessibleLabel({
                name: subGoalName,
                verdict: SUB_GOAL_VERDICT.PENDING,
              })
            : SUB_GOAL_TOOLTIP_COPY.grading
        }
        sx={{ px: 2, py: 1.5, ...FOCUS_RING_SX }}
      >
        <CellSkeleton />
      </Box>
    );
    if (subGoalCell) {
      return (
        <SubGoalTooltip name={subGoalName} verdict={SUB_GOAL_VERDICT.PENDING}>
          {skeletonBox}
        </SubGoalTooltip>
      );
    }
    return (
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
  const status = result?.status;
  const reason = result?.reason;
  if (subGoalCell) {
    const unscoredResult = result?.unscoredResult ?? result?.result ?? null;
    const subGoalVerdict = resolveSubGoalVerdict({
      verdict: result?.verdict,
      passed: result?.passed,
      status,
    });
    const endedState =
      subGoalVerdict === SUB_GOAL_VERDICT.SCORING_FAILED
        ? SCORING_STATUS.FAILED
        : subGoalVerdict === SUB_GOAL_VERDICT.TIMED_OUT
          ? SCORING_STATUS.TIMED_OUT
          : subGoalVerdict === SUB_GOAL_VERDICT.SKIPPED &&
              status === SCORING_STATUS.SKIPPED
            ? SCORING_STATUS.SKIPPED
            : null;
    const { text, color } = endedState
      ? ENDED_UNSCORED[endedState]
      : { text: "-", color: "text.disabled" };
    let subGoalReason = reason || "";
    if (!subGoalReason && !result) {
      if (callStatus === TestRunExecutionStatus.CANCELLED) {
        subGoalReason = "Not evaluated: the call was cancelled";
      } else if (callStatus === TestRunExecutionStatus.FAILED) {
        subGoalReason = "Not evaluated: the call failed";
      } else {
        subGoalReason = "Not applicable to this scenario";
      }
    }
    const citedTurn = result?.citedTurn ?? result?.cited_turn ?? null;
    return (
      <SubGoalTooltip
        name={subGoalName}
        verdict={subGoalVerdict}
        unscoredResult={unscoredResult}
        reason={subGoalReason}
        evidence={result?.evidence}
        citedTurn={citedTurn}
      >
        <Box
          tabIndex={0}
          aria-label={subGoalTooltipAccessibleLabel({
            name: subGoalName,
            verdict: subGoalVerdict,
            unscoredResult,
            reason: subGoalReason,
            evidence: result?.evidence,
            citedTurn,
          })}
          sx={{
            display: "block",
            p: 2,
            typography: "s2",
            color,
            ...FOCUS_RING_SX,
          }}
        >
          {text}
        </Box>
      </SubGoalTooltip>
    );
  }
  if (status === SCORING_STATUS.FAILED || status === SCORING_STATUS.ERROR) {
    const tip = reason
      ? /^evaluation failed\b/i.test(reason)
        ? reason
        : `Evaluation failed: ${reason}`
      : "Evaluation failed";
    return (
      <EndedUnscored
        state={SCORING_STATUS.FAILED}
        tip={tip}
        sx={{ display: "block", p: 2 }}
      />
    );
  }
  if (status === SCORING_STATUS.TIMED_OUT || status === SCORING_STATUS.SKIPPED) {
    const tip =
      reason ||
      (status === SCORING_STATUS.SKIPPED ? "Not scored" : "Scoring timed out");
    return <EndedUnscored state={status} tip={tip} sx={{ display: "block", p: 2 }} />;
  }
  let tip = "Not applicable to this scenario";
  if (result) tip = "Scored, but no value came back";
  else if (callStatus === TestRunExecutionStatus.CANCELLED)
    tip = "Not evaluated: the call was cancelled";
  else if (callStatus === TestRunExecutionStatus.FAILED)
    tip = "Not evaluated: the call failed";
  return (
    <CustomTooltip show arrow size="small" title={tip}>
      <Box sx={{ p: 2, typography: "s2", color: "text.disabled" }}>-</Box>
    </CustomTooltip>
  );
}
UnscoredEval.propTypes = {
  result: PropTypes.object,
  callLive: PropTypes.bool,
  // The call's execution_status — a cancelled or failed call was never scored.
  callStatus: PropTypes.string,
  isSubGoal: PropTypes.bool,
  columnName: PropTypes.string,
};

// A labelled attribute chip used inside the persona cell.
export function Field({ icon, label, value }) {
  if (value == null || value === "") return null;
  return (
    // The value wraps rather than truncating, so a long persona (traits) reads
    // in full; the icon and label stay pinned to its first line.
    <Stack
      direction="row" alignItems="flex-start" spacing={0.75}
      sx={{ px: 1, py: 0.5, borderRadius: "4px", bgcolor: "background.neutral" }}
    >
      <Iconify icon={icon} width={12} sx={{ color: "text.subtitle", flexShrink: 0, mt: "3px" }} />
      <Typography noWrap sx={{ typography: "s3", color: "text.subtitle", flexShrink: 0 }}>{label}:</Typography>
      <Typography
        sx={{
          typography: "s3", color: "text.primary", fontWeight: "fontWeightMedium",
          minWidth: 0, overflowWrap: "anywhere",
        }}
      >
        {value}
      </Typography>
    </Stack>
  );
}
Field.propTypes = { icon: PropTypes.string, label: PropTypes.string, value: PropTypes.any };
