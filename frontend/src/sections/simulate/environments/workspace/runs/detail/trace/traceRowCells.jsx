import { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Collapse,
  Stack,
  TableCell,
  Typography,
  useMediaQuery,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import StatusBadge from "src/components/status-badge/StatusBadge";
import ScenarioResult from "../../ScenarioResult";
import TrialDots from "../../TrialDots";
import {
  SubTasksCell,
  TruncTooltip,
} from "../../../scenarios/ScenarioTableCells";
import {
  TEXT_COL_WIDTH,
  bodyCellSx,
  isCallLive,
  numCellSx,
  runOutcome,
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

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

// One sub-goal: its verdict icon, its name, and "critical" when a miss on it
// blocks a release.
function SubGoalLine({ goal }) {
  const verdict = subGoalOutcome(goal);
  let icon = "solar:question-circle-linear";
  if (goal.passed === true) icon = "solar:check-linear";
  else if (goal.passed === false) icon = "solar:close-linear";
  return (
    <Stack direction="row" alignItems="center" spacing={1} sx={{ minWidth: 0 }}>
      <Box
        role="img"
        aria-label={verdict.label}
        title={goal.reason || verdict.label}
        sx={{ display: "flex", color: verdict.color, flexShrink: 0 }}
      >
        <Iconify icon={icon} width={16} aria-hidden="true" />
      </Box>
      <Typography
        noWrap
        title={subGoalLabel(goal)}
        sx={{
          typography: "s2",
          minWidth: 0,
          color: goal.passed === false ? "text.primary" : "text.secondary",
        }}
      >
        {subGoalLabel(goal)}
      </Typography>
      {goal.evidence?.length > 0 && (
        <Typography
          sx={{ typography: "s3", color: "text.disabled", flexShrink: 0 }}
        >
          {evidenceLabel(goal.evidence)}
        </Typography>
      )}
      {goal.passed == null &&
        (goal.reason || verdict.label !== "Inconclusive") && (
          <CustomTooltip
            show={!!goal.reason && goal.result !== "unmeasured"}
            size="small"
            arrow
            title={goal.reason}
          >
            <Typography
              sx={{ typography: "s3", color: verdict.color, flexShrink: 0 }}
            >
              {goal.result === "unmeasured" && goal.reason
                ? goal.reason
                : verdict.label}
            </Typography>
          </CustomTooltip>
        )}
      {goal.critical && (
        <Typography
          sx={{ typography: "s2", color: "text.disabled", flexShrink: 0 }}
        >
          critical
        </Typography>
      )}
    </Stack>
  );
}
SubGoalLine.propTypes = { goal: PropTypes.object.isRequired };

// A call's sub-goals as the design reads them: what failed (critical first),
// how many were met, the ones that didn't pass, and every one behind Show all.
function SubGoalSummary({ goals }) {
  const [open, setOpen] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const met = goals.filter((g) => g.passed === true).length;
  const failed = goals.filter((g) => g.passed === false);
  const unsure = goals.filter((g) => g.passed == null);
  const critical = goals.some((g) => g.critical);
  const kind = (list) =>
    list.some((g) => g.critical) ? "critical sub-goal" : "sub-goal";
  let lead = critical ? "Every critical sub-goal held" : "Every sub-goal met";
  if (failed.length) lead = `${plural(failed.length, kind(failed))} failed`;
  else if (unsure.length)
    lead = `${plural(unsure.length, kind(unsure))} unsure`;
  return (
    <Box sx={{ mt: 1 }}>
      <Stack direction="row" alignItems="baseline" spacing={0.75}>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`${lead} · ${met}/${goals.length} sub-goals met`}
        </Typography>
        <ButtonBase
          disableRipple
          aria-expanded={open}
          onClick={(e) => {
            // The row opens the call; this only opens the list.
            e.stopPropagation();
            setOpen((v) => !v);
          }}
          sx={{
            typography: "s2",
            color: "primary.main",
            textDecoration: open ? "underline" : "none",
            borderRadius: 0.5,
            "&:hover": { textDecoration: "underline" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
            },
          }}
        >
          {open ? "Hide" : "Show all"}
        </ButtonBase>
      </Stack>
      {goals.map((goal, index) => (
        <Collapse
          key={`${goal.name}-${index}`}
          in={open || goal.passed !== true}
          timeout={reduceMotion ? 0 : "auto"}
          unmountOnExit
        >
          <Box sx={{ pt: 0.75 }}>
            <SubGoalLine goal={goal} />
          </Box>
        </Collapse>
      ))}
    </Box>
  );
}
SubGoalSummary.propTypes = { goals: PropTypes.array.isRequired };

// A scenario row's result across its trials, its dots and how many passed;
// a call row's own outcome otherwise.
function OutcomeLine({ task: t }) {
  if (!t.scenarioResult) {
    const outcome = runOutcome(t.status);
    return (
      <StatusBadge
        status={t.status}
        label={outcome.label}
        role={outcome.role}
        variant="dot"
      />
    );
  }
  return (
    <>
      <ScenarioResult result={t.scenarioResult} domain={t.failureDomain} />
      <TrialDots trials={t.trials} currentId={t.id} />
      {t.trialsRun > 1 && (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {`${t.trialsPassed ?? 0} of ${t.trialsRun} trials passed`}
        </Typography>
      )}
    </>
  );
}
OutcomeLine.propTypes = { task: PropTypes.object.isRequired };

function CallDetailsBody({ task: t, durationAdornment }) {
  // A scenario row's cause stands where a call shows its outcome reason.
  const reason = t.scenarioResult ? t.cause : t.outcomeReason;
  return (
    <Box minWidth={0}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ mb: 0.125 }}
      >
        <Typography
          noWrap
          sx={{
            typography: "s2",
            fontWeight: "fontWeightSemiBold",
            maxWidth: 300,
          }}
        >
          {t.scenario}
        </Typography>
        {t.critical && (
          <CustomTooltip
            show
            arrow
            title="Critical: a failure here is a release blocker"
          >
            <Box sx={{ display: "flex" }}>
              <Iconify
                icon="solar:danger-triangle-bold"
                width={12}
                sx={{ color: "status.danger.solid" }}
              />
            </Box>
          </CustomTooltip>
        )}
      </Stack>
      <Stack direction="row" alignItems="center" spacing={0.75}>
        <OutcomeLine task={t} />
        {t.durationMs != null && (
          <>
            <Box
              sx={{
                width: 3,
                height: 3,
                borderRadius: "50%",
                bgcolor: "text.disabled",
              }}
            />
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {(t.durationMs / 1000).toFixed(1)}s
            </Typography>
            {durationAdornment}
          </>
        )}
      </Stack>
      {reason && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.subtitle",
            wordBreak: "break-word",
          }}
        >
          {reason}
        </Typography>
      )}
      {t.subGoalResults?.length > 0 && (
        <SubGoalSummary goals={t.subGoalResults} />
      )}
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
 * change, or the duration's on Run details); `rowSpan` spans a cell the compare
 * table shares across a scenario's lines.
 */
export function TraceCell({
  columnKey,
  task: t,
  onOpen,
  adornment = null,
  rowSpan,
  numSx = null,
}) {
  const open = onOpen ? () => onOpen(t) : undefined;
  // A figure cell can be styled by its table (compare right-aligns them).
  const figureSx = numSx ? { ...numCellSx, ...numSx } : numCellSx;
  const span = rowSpan > 1 ? { rowSpan } : {};
  switch (columnKey) {
    case "callDetails":
      // Indented past the group row's chevron so a call reads as nested
      // under its group, lined up with the group name.
      return (
        <TableCell sx={{ ...bodyCellSx, pl: 5 }} onClick={open} {...span}>
          <CallDetailsBody task={t} durationAdornment={adornment} />
        </TableCell>
      );
    case "persona":
      return (
        <TableCell sx={bodyCellSx} onClick={open} {...span}>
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
        <TableCell
          sx={textCellSx(TEXT_COL_WIDTH.long)}
          onClick={open}
          {...span}
        >
          <Box sx={clampSx}>{t.scenario || "-"}</Box>
        </TableCell>
      );
    case "situation":
      return (
        <TableCell
          sx={textCellSx(TEXT_COL_WIDTH.long)}
          onClick={open}
          {...span}
        >
          <TruncTooltip title={t.scenarioDetails}>
            <Box sx={clampSx}>{t.scenarioDetails || "-"}</Box>
          </TruncTooltip>
        </TableCell>
      );
    case "subGoals":
      return (
        <TableCell
          sx={textCellSx(TEXT_COL_WIDTH.long)}
          onClick={open}
          {...span}
        >
          <SubTasksCell subTasks={(t.subGoalResults || []).map(subGoalLabel)} />
        </TableCell>
      );
    case "idealOutcome":
      return (
        <TableCell
          sx={textCellSx(TEXT_COL_WIDTH.long)}
          onClick={open}
          {...span}
        >
          <TruncTooltip title={t.idealOutcome}>
            <Box sx={clampSx}>{t.idealOutcome || "-"}</Box>
          </TruncTooltip>
        </TableCell>
      );
    case "conversationBranch":
      return (
        <TableCell
          sx={textCellSx(TEXT_COL_WIDTH.short)}
          onClick={open}
          {...span}
        >
          <Box sx={clampSx}>{t.conversationBranch || "-"}</Box>
        </TableCell>
      );
    case "csat":
      return (
        <TableCell sx={figureSx} onClick={open} {...span}>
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
      return (
        <TableCell sx={figureSx} onClick={open} {...span}>
          <WithAdornment adornment={adornment}>
            <MetricValue
              metric={columnKey}
              value={t[metric.field]}
              suffix={metric.suffix}
              loading={isCallLive(t)}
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
  rowSpan: PropTypes.number,
  numSx: PropTypes.object,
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
