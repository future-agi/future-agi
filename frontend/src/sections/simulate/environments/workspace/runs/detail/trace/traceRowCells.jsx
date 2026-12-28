import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Stack, TableCell, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import StatusBadge from "src/components/status-badge/StatusBadge";
import ScenarioResult from "../../ScenarioResult";
import TrialDots from "../../TrialDots";
import {
  SubTasksCell,
  TruncTooltip,
} from "../../../scenarios/ScenarioTableCells";
import {
  CALL_DETAILS_COL_WIDTH,
  EVAL_COL_MIN_WIDTH,
  REQUIRED_EVAL_COPY,
  TEXT_COL_WIDTH,
  bodyCellSx,
  callDetailsWidthSx,
  callRowOutcome,
  formatBackgroundNoise,
  isCallLive,
  isCallNotStarted,
  metricColWidthSx,
  numCellSx,
  subGoalLabel,
  subGoalOutcome,
} from "./traceTable.constants";
import {
  CsatValue,
  Field,
  MetricValue,
  Score,
  UnscoredEval,
} from "./traceCells";
import {
  SUB_GOAL_TOOLTIP_COPY,
  formatSubGoalEvidence,
} from "./subGoalTooltip.constants";
import {
  SUB_GOAL_SUBJECT_KIND,
  SUB_GOAL_VERDICT,
  findMatchingSubGoal,
  resolveSubGoalVerdict,
} from "src/api/simulate-environments/subGoals";
import TraceCheckLines from "./TraceCheckLines";
import TrialChips from "./TrialChips";

// One call's cells, shared by the run's calls table and the run compare table
// so a call reads the same on both.

const textCellSx = (width) => ({
  ...bodyCellSx,
  width,
  minWidth: width,
  maxWidth: width,
  typography: "s2",
  color: "text.secondary",
});
const clampSx = {
  display: "-webkit-box",
  WebkitLineClamp: 4,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
  wordBreak: "break-word",
};

// A persona is worth showing when any field is filled, not only the name: the
// API sends name: null when the persona has no name key.
const hasPersonaDetails = (p) =>
  !!(p && (p.name || p.voice || p.age || p.traits?.length));

// A value with an optional mark after it (the compare table's change arrow).
// Without one the value renders alone, unwrapped.
function WithAdornment({ adornment, children }) {
  if (!adornment) return children;
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="flex-end"
      spacing={0.75}
    >
      {children}
      {adornment}
    </Stack>
  );
}
WithAdornment.propTypes = {
  adornment: PropTypes.node,
  children: PropTypes.node,
};

// A call's sub-goals, each with its verdict: met, missed or inconclusive.
export function SubGoalVerdicts({ goals, sx }) {
  return (
    <Stack spacing={0.5} sx={sx}>
      {goals.map((goal, goalIndex) => {
        const verdict = subGoalOutcome(goal);
        const resolvedVerdict = resolveSubGoalVerdict({
          verdict: goal.verdict,
          passed: goal.passed,
        });
        const evidenceText = formatSubGoalEvidence({
          evidence: goal.evidence,
          citedTurn: goal.cited_turn,
        });
        const detail =
          resolvedVerdict === SUB_GOAL_VERDICT.PENDING
            ? SUB_GOAL_TOOLTIP_COPY.grading
            : (goal.reason || "").trim();
        return (
          <Stack key={`${goal.name}-${goalIndex}`} spacing={0.25}>
            <Stack direction="row" alignItems="center" spacing={0.75}>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {subGoalLabel(goal)}
              </Typography>
              {evidenceText && (
                <Typography sx={{ typography: "s3", color: "text.disabled" }}>
                  {evidenceText}
                </Typography>
              )}
              {goal.result === "unmeasured" && detail ? (
                <Typography sx={{ typography: "s3", color: verdict.color }}>
                  {detail}
                </Typography>
              ) : resolvedVerdict === SUB_GOAL_VERDICT.PENDING ? (
                <Typography sx={{ typography: "s3", color: "status.info.fg" }}>
                  {SUB_GOAL_TOOLTIP_COPY.grading}
                </Typography>
              ) : goal.passed == null ? (
                <Typography sx={{ typography: "s3", color: verdict.color }}>
                  {verdict.label}
                </Typography>
              ) : (
                <Box
                  role="img"
                  aria-label={verdict.label}
                  title={verdict.label}
                  sx={{ display: "flex", color: verdict.color }}
                >
                  <Iconify
                    icon={
                      goal.passed ? "solar:check-linear" : "solar:close-linear"
                    }
                    width={14}
                    aria-hidden="true"
                  />
                </Box>
              )}
            </Stack>
            {detail &&
              goal.result !== "unmeasured" &&
              resolvedVerdict !== SUB_GOAL_VERDICT.PENDING && (
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    wordBreak: "break-word",
                  }}
                >
                  {detail}
                </Typography>
              )}
          </Stack>
        );
      })}
    </Stack>
  );
}
SubGoalVerdicts.propTypes = {
  goals: PropTypes.array.isRequired,
  sx: PropTypes.object,
};

// A call the usage gate refused; a scenario row carries its first trial's
// call, and a refused first trial means the gate stopped the rest too.
const isRowNotStarted = (t) =>
  isCallNotStarted(t) &&
  (!t.scenarioResult || t.scenarioResult === "not_scored");

// A call's outcome reason; a raw usage-gate code is not shown.
const callReason = (t) =>
  t.outcomeReason && !t.outcomeReason.includes("usage_exhausted")
    ? t.outcomeReason
    : null;

// A scenario row's result across its trials, its dots and how many passed;
// a call row's own outcome otherwise. Trial chips, when given, stand in for
// the dots: same dots, and each picks its trial's sub-goals.
function OutcomeLine({ task: t, chips = null }) {
  if (!t.scenarioResult || isRowNotStarted(t)) {
    const outcome = callRowOutcome(t);
    return (
      <StatusBadge
        status={outcome.status}
        label={outcome.label}
        role={outcome.role}
        variant="dot"
      />
    );
  }
  return (
    <>
      <ScenarioResult result={t.scenarioResult} domain={t.failureDomain} />
      {/* A scenario row stands for every trial, so none is "this call". */}
      {chips ?? <TrialDots trials={t.trials} />}
      {t.trialsRun > 1 && (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {`${t.trialsPassed ?? 0} of ${t.trialsRun} trials passed`}
        </Typography>
      )}
    </>
  );
}
OutcomeLine.propTypes = {
  task: PropTypes.object.isRequired,
  chips: PropTypes.node,
};

// 360px cell minus pl: 5 (40px), pr (12px) and the 1px left divider.
const CALL_DETAILS_INNER_WIDTH = CALL_DETAILS_COL_WIDTH - 53;

function CallDetailsBody({ task: t, durationAdornment }) {
  const notStarted = isRowNotStarted(t);
  // A scenario row with 2+ trials and sub-goals: chips switch the sub-goals
  // between all trials and one trial's own.
  const [pickedTrial, setPickedTrial] = useState(null);
  const pickable =
    Boolean(t.scenarioResult) &&
    !notStarted &&
    t.trials?.length > 1 &&
    t.subGoalResults?.length > 0;
  // A scenario row's cause stands where a call shows its outcome reason.
  const reasonLine = notStarted
    ? "Not charged"
    : t.scenarioResult
      ? t.cause
      : callReason(t);
  return (
    <Box sx={{ minWidth: 0, maxWidth: CALL_DETAILS_INNER_WIDTH }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ mb: 0.125, minWidth: 0 }}
      >
        <OverflowTooltip title={t.scenario || ""}>
          <Typography
            noWrap
            sx={{
              typography: "s2",
              fontWeight: "fontWeightSemiBold",
              minWidth: 0,
            }}
          >
            {t.scenario}
          </Typography>
        </OverflowTooltip>
        {t.critical && (
          <CustomTooltip
            show
            arrow
            title="Critical: a failure here is a release blocker"
          >
            <Box sx={{ display: "flex", flexShrink: 0 }}>
              <Iconify
                icon="solar:danger-triangle-bold"
                width={11}
                sx={{ color: "status.danger.solid" }}
              />
            </Box>
          </CustomTooltip>
        )}
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        useFlexGap
        columnGap={0.75}
        rowGap={0.25}
      >
        <OutcomeLine
          task={t}
          chips={
            pickable ? (
              <TrialChips
                trials={t.trials}
                picked={pickedTrial}
                onPick={setPickedTrial}
              />
            ) : null
          }
        />
        {!notStarted && t.durationMs != null && (
          <>
            <Box
              sx={{
                width: 3,
                height: 3,
                borderRadius: "50%",
                bgcolor: "text.disabled",
                flexShrink: 0,
              }}
            />
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {(t.durationMs / 1000).toFixed(1)}s
            </Typography>
            {durationAdornment}
          </>
        )}
      </Stack>
      {reasonLine && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.subtitle",
            wordBreak: "break-word",
          }}
        >
          {reasonLine}
        </Typography>
      )}
      {t.requiredEvalsFailed?.length > 0 && (
        <CustomTooltip
          show
          arrow
          title={`${t.requiredEvalsFailed.join(", ")}. ${REQUIRED_EVAL_COPY.tip}`}
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ minWidth: 0 }}
          >
            <Iconify
              icon="solar:danger-circle-linear"
              width={11}
              sx={{ color: "status.warning.fg", flexShrink: 0 }}
            />
            <Typography
              sx={{
                typography: "s3",
                color: "status.warning.fg",
                minWidth: 0,
                wordBreak: "break-word",
              }}
            >
              {REQUIRED_EVAL_COPY.flag(t.requiredEvalsFailed)}
            </Typography>
          </Stack>
        </CustomTooltip>
      )}
      <TraceCheckLines
        notEvaluated={t.scoringStatus === "not_applicable"}
        finished={!isCallLive(t) && t.scenarioResult !== "running"}
        subGoals={t.subGoalResults}
        trials={t.trials}
        pickedTrialIndex={pickable ? pickedTrial : null}
        requiredEvals={(t.evalResults || []).filter(
          (result) => result.required,
        )}
      />
    </Box>
  );
}
CallDetailsBody.propTypes = {
  task: PropTypes.object.isRequired,
  durationAdornment: PropTypes.node,
};

const METRIC_CELLS = {
  turns: { field: "turns" },
  latency: { field: "latencyMs", suffix: "ms" },
  stopLatency: { field: "stopLatencyMs", suffix: "ms" },
  aiInterruptions: { field: "aiInterruptions" },
  tokens: { field: "tokens" },
};

/**
 * One fixed column of a call row. `adornment` sits after the value (a metric's
 * change, or the duration's on Run details); `numSx` restyles a figure cell.
 */
export function TraceCell({
  columnKey,
  task: t,
  onOpen,
  adornment = null,
  numSx = null,
  cellSx,
  chatRun = false,
  isBenchmark = false,
}) {
  const open = onOpen ? () => onOpen(t) : undefined;
  // A figure cell can be styled by its table (compare right-aligns them).
  const figureSx = numSx ? { ...numCellSx, ...numSx } : numCellSx;
  switch (columnKey) {
    case "callDetails":
      // Indented past the group row's chevron so a call reads as nested
      // under its group, lined up with the group name.
      return (
        <TableCell
          sx={{
            ...bodyCellSx,
            ...callDetailsWidthSx,
            pl: 5,
            ...cellSx,
          }}
          onClick={open}
        >
          <CallDetailsBody task={t} durationAdornment={adornment} />
        </TableCell>
      );
    case "persona":
      return (
        <TableCell sx={bodyCellSx} onClick={open}>
          {hasPersonaDetails(t.personaDetails) ? (
            <Stack spacing={0.5} sx={{ minWidth: 210 }}>
              <Field
                icon="solar:user-id-linear"
                label="Name"
                value={t.personaDetails.name}
              />
              <Field
                icon="solar:user-linear"
                label="Voice"
                value={t.personaDetails.voice}
              />
              <Field
                icon="solar:users-group-rounded-linear"
                label="Age"
                value={t.personaDetails.age}
              />
              <Field
                icon="solar:tag-linear"
                label="Traits"
                value={t.personaDetails.traits?.join(", ")}
              />
            </Stack>
          ) : (
            <Typography sx={{ typography: "s3", color: "text.disabled" }}>
              -
            </Typography>
          )}
        </TableCell>
      );
    case "scenario":
      return (
        <TableCell sx={textCellSx(TEXT_COL_WIDTH.long)} onClick={open}>
          <TruncTooltip title={t.sourceScenario || t.scenario}>
            <Box sx={clampSx}>{t.sourceScenario || t.scenario || "-"}</Box>
          </TruncTooltip>
        </TableCell>
      );
    case "situation":
      return (
        <TableCell sx={textCellSx(TEXT_COL_WIDTH.long)} onClick={open}>
          <TruncTooltip title={t.scenarioDetails}>
            <Box sx={clampSx}>{t.scenarioDetails || "-"}</Box>
          </TruncTooltip>
        </TableCell>
      );
    case "subGoals":
      return (
        <TableCell sx={textCellSx(TEXT_COL_WIDTH.long)} onClick={open}>
          <SubTasksCell subTasks={(t.subGoalResults || []).map(subGoalLabel)} />
        </TableCell>
      );
    case "idealOutcome":
      return (
        <TableCell sx={textCellSx(TEXT_COL_WIDTH.long)} onClick={open}>
          <TruncTooltip title={t.idealOutcome}>
            <Box sx={clampSx}>{t.idealOutcome || "-"}</Box>
          </TruncTooltip>
        </TableCell>
      );
    case "conversationBranch":
      return (
        <TableCell sx={textCellSx(TEXT_COL_WIDTH.short)} onClick={open}>
          <Box sx={clampSx}>{t.conversationBranch || "-"}</Box>
        </TableCell>
      );
    case "backgroundNoise": {
      const noise = formatBackgroundNoise(t);
      return (
        <TableCell sx={bodyCellSx} onClick={open}>
          {noise ? (
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="center"
              sx={{ minWidth: 0 }}
            >
              <Iconify
                icon={
                  noise.used
                    ? "solar:soundwave-linear"
                    : "solar:volume-cross-linear"
                }
                width={14}
                sx={{
                  flexShrink: 0,
                  color: noise.used ? "status.info.fg" : "text.disabled",
                }}
              />
              <TruncTooltip title={noise.headline}>
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: noise.used ? "text.primary" : "text.secondary",
                  }}
                >
                  {noise.label}
                </Typography>
              </TruncTooltip>
            </Stack>
          ) : (
            <Typography sx={{ typography: "s3", color: "text.disabled" }}>
              -
            </Typography>
          )}
        </TableCell>
      );
    }
    case "csat":
      return (
        <TableCell
          sx={{ ...figureSx, ...metricColWidthSx("csat") }}
          onClick={open}
        >
          <WithAdornment adornment={adornment}>
            <CsatValue
              value={t.csat}
              status={t.csatStatus}
              reason={t.csatReason}
              callLive={isCallLive(t)}
            />
          </WithAdornment>
        </TableCell>
      );
    default: {
      const metric = METRIC_CELLS[columnKey];
      if (!metric) return null;
      const rawValue = t[metric.field];
      const value =
        columnKey === "turns" ? (rawValue > 0 ? rawValue : null) : rawValue;
      return (
        <TableCell
          sx={{ ...figureSx, ...metricColWidthSx(columnKey) }}
          onClick={open}
        >
          <WithAdornment adornment={adornment}>
            <MetricValue
              metric={columnKey}
              value={value}
              suffix={metric.suffix}
              loading={isCallLive(t)}
              chatRun={chatRun}
              isBenchmark={isBenchmark}
            />
          </WithAdornment>
        </TableCell>
      );
    }
  }
}
TraceCell.propTypes = {
  columnKey: PropTypes.string.isRequired,
  task: PropTypes.object.isRequired,
  onOpen: PropTypes.func,
  adornment: PropTypes.node,
  numSx: PropTypes.object,
  cellSx: PropTypes.object,
  chatRun: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};

function matchingSubGoal(task, column, result) {
  return findMatchingSubGoal(task.subGoalResults, [result?.name, column.name], {
    subjectKind:
      result?.subjectKind ??
      result?.subject_kind ??
      column.subjectKind ??
      column.subject_kind ??
      SUB_GOAL_SUBJECT_KIND.TASK,
    subject: result?.subject ?? column.subject ?? null,
    workerId:
      result?.workerId ??
      result?.worker_id ??
      column.workerId ??
      column.worker_id ??
      null,
  });
}

// One scored column (an evaluation or a sub-goal result) of a call row.
export function EvalCell({ column, task: t, onOpen, adornment = null }) {
  const r = t.evalResults?.find((x) => x.id === column.id);
  const isSubGoal = column.kind === "sub_goal" || r?.kind === "sub_goal";
  const subGoal = isSubGoal ? matchingSubGoal(t, column, r) : null;
  const cellResult =
    isSubGoal && (r || subGoal)
      ? {
          ...(r || {}),
          id: r?.id || column.id,
          kind: "sub_goal",
          name:
            r?.name ||
            subGoal?.display_name ||
            subGoal?.name ||
            column.name ||
            column.id,
          passed: r?.passed ?? subGoal?.passed ?? null,
          verdict: r?.verdict ?? subGoal?.verdict ?? null,
          unscoredResult:
            r?.unscoredResult ?? r?.result ?? subGoal?.result ?? null,
          reason: r?.reason || subGoal?.reason || "",
          evidence: r?.evidence ?? subGoal?.evidence ?? null,
          citedTurn:
            r?.citedTurn ?? r?.cited_turn ?? subGoal?.cited_turn ?? null,
        }
      : r;
  return (
    <TableCell
      className="eval-cell"
      sx={{
        ...bodyCellSx,
        minWidth: EVAL_COL_MIN_WIDTH,
        p: 0,
        position: "relative",
      }}
      onClick={onOpen ? () => onOpen(t) : undefined}
    >
      {cellResult?.score != null || cellResult?.label ? (
        <Score
          result={cellResult}
          adornment={adornment}
          isSubGoal={isSubGoal}
        />
      ) : (
        <UnscoredEval
          result={cellResult}
          callLive={isCallLive(t)}
          callOutcome={callRowOutcome(t)}
          callReason={callReason(t)}
          isSubGoal={isSubGoal}
          columnName={column.name || column.id}
        />
      )}
    </TableCell>
  );
}
EvalCell.propTypes = {
  column: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    kind: PropTypes.string,
    subjectKind: PropTypes.string,
    subject_kind: PropTypes.string,
    subject: PropTypes.string,
    workerId: PropTypes.string,
    worker_id: PropTypes.string,
  }).isRequired,
  task: PropTypes.object.isRequired,
  onOpen: PropTypes.func,
  adornment: PropTypes.node,
};
