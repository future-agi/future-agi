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

// A call's sub-goals in one line (what failed, then how many were met), the
// ones that didn't pass under it, and the ones that passed behind Show all.
function SubGoalSummary({ goals }) {
  const [open, setOpen] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const met = goals.filter((g) => g.passed === true).length;
  const failed = goals.filter((g) => g.passed === false);
  const unsure = goals.filter((g) => g.passed == null);
  let lead = "Every sub-goal met";
  if (failed.length) lead = `${plural(failed.length, "sub-goal")} failed`;
  else if (unsure.length) lead = `${plural(unsure.length, "sub-goal")} unsure`;
  const notPassed = [...failed, ...unsure];
  return (
    <Box sx={{ mt: 1 }}>
      <Stack direction="row" alignItems="center" spacing={0.75}>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {`${lead} · ${met}/${goals.length} sub-goals met`}
        </Typography>
        {notPassed.length < goals.length && (
          <ButtonBase
            disableRipple
            aria-expanded={open}
            onClick={(e) => {
              // The row opens the call; this only opens the list.
              e.stopPropagation();
              setOpen((v) => !v);
            }}
            sx={{
              typography: "s3",
              color: "primary.main",
              borderRadius: 0.5,
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "primary.main",
              },
            }}
          >
            {open ? "Hide" : "Show all"}
          </ButtonBase>
        )}
      </Stack>
      {notPassed.length > 0 && (
        <SubGoalVerdicts goals={notPassed} sx={{ mt: 0.5 }} />
      )}
      <Collapse in={open} timeout={reduceMotion ? 0 : "auto"} unmountOnExit>
        <SubGoalVerdicts
          goals={goals.filter((g) => g.passed === true)}
          sx={{ mt: 0.5 }}
        />
      </Collapse>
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
      <ScenarioResult result={t.scenarioResult} />
      {t.failureDomain && t.scenarioResult !== "passed" && (
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`· ${t.failureDomain}`}
        </Typography>
      )}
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
}) {
  const open = onOpen ? () => onOpen(t) : undefined;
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
        <TableCell sx={numCellSx} onClick={open} {...span}>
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
        <TableCell sx={numCellSx} onClick={open} {...span}>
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
};

// One scored column (an evaluation or a sub-goal result) of a call row.
export function EvalCell({ column, task: t, onOpen, adornment = null }) {
  const r = t.evalResults?.find((x) => x.id === column.id);
  return (
    <TableCell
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
