import PropTypes from "prop-types";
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
  REQUIRED_EVAL_COPY,
  TEXT_COL_WIDTH,
  bodyCellSx,
  callDetailsWidthSx,
  callRowOutcome,
  isCallLive,
  isCallNotStarted,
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
import TraceCheckLines from "./TraceCheckLines";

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

const EVIDENCE_WORDS = {
  world_state: "the world",
  tool_calls: "the agent's calls",
  transcript: "the transcript",
  recording: "the recording",
};
const evidenceLabel = (evidence) =>
  `from ${evidence.map((one) => EVIDENCE_WORDS[one] || one).join(", ")}`;

// A persona is worth showing when any field is filled, not only the name: the
// API sends name: null when the persona has no name key.
const hasPersonaDetails = (p) =>
  !!(p && (p.name || p.voice || p.age || p.traits?.length));

// A value with an optional mark after it (the compare table's change arrow).
// Without one the value renders alone, unwrapped.
function WithAdornment({ adornment, children }) {
  if (!adornment) return children;
  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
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
        return (
          <Stack
            key={`${goal.name}-${goalIndex}`}
            direction="row"
            alignItems="center"
            spacing={0.75}
          >
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {subGoalLabel(goal)}
            </Typography>
            {goal.evidence?.length > 0 && (
              <Typography sx={{ typography: "s3", color: "text.disabled" }}>
                {evidenceLabel(goal.evidence)}
              </Typography>
            )}
            {goal.result === "unmeasured" && goal.reason ? (
              <Typography sx={{ typography: "s3", color: verdict.color }}>
                {goal.reason}
              </Typography>
            ) : goal.passed == null ? (
              <CustomTooltip
                show={!!goal.reason}
                size="small"
                arrow
                title={goal.reason}
              >
                <Typography sx={{ typography: "s3", color: verdict.color }}>
                  {verdict.label}
                </Typography>
              </CustomTooltip>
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
                  width={16}
                  aria-hidden="true"
                />
              </Box>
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

// A scenario row's result across its trials, its dots and how many passed;
// a call row's own outcome otherwise.
function OutcomeLine({ task: t }) {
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
      <TrialDots trials={t.trials} />
      {t.trialsRun > 1 && (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {`${t.trialsPassed ?? 0} of ${t.trialsRun} trials passed`}
        </Typography>
      )}
    </>
  );
}
OutcomeLine.propTypes = { task: PropTypes.object.isRequired };

// 360px cell minus pl: 5 (40px), pr (12px) and the 1px left divider.
const CALL_DETAILS_INNER_WIDTH = CALL_DETAILS_COL_WIDTH - 53;

function CallDetailsBody({ task: t, durationAdornment }) {
  const notStarted = isRowNotStarted(t);
  // A scenario row's cause stands where a call shows its outcome reason.
  const reasonLine = notStarted
    ? "Not charged"
    : t.scenarioResult
      ? t.cause
      : t.outcomeReason && !t.outcomeReason.includes("usage_exhausted")
        ? t.outcomeReason
        : null;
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
                width={12}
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
        <OutcomeLine task={t} />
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
              width={12}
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
  cellSx = null,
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
          <TruncTooltip title={t.scenario}>
            <Box sx={clampSx}>{t.scenario || "-"}</Box>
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
    case "csat":
      return (
        <TableCell sx={figureSx} onClick={open}>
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
        <TableCell sx={figureSx} onClick={open}>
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

// One scored column (an evaluation or a sub-goal result) of a call row.
export function EvalCell({ column, task: t, onOpen, adornment = null }) {
  const r = t.evalResults?.find((x) => x.id === column.id);
  return (
    <TableCell
      className="eval-cell"
      sx={{ ...bodyCellSx, p: 0, position: "relative" }}
      onClick={onOpen ? () => onOpen(t) : undefined}
    >
      {r?.score != null || r?.label ? (
        <Score result={r} adornment={adornment} />
      ) : (
        <UnscoredEval
          result={r}
          callLive={isCallLive(t)}
          callStatus={t.executionStatus}
        />
      )}
    </TableCell>
  );
}
EvalCell.propTypes = {
  column: PropTypes.shape({ id: PropTypes.string }).isRequired,
  task: PropTypes.object.isRequired,
  onOpen: PropTypes.func,
  adornment: PropTypes.node,
};
