import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Collapse,
  Link,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import SubGoalTooltip from "./SubGoalTooltip";
import {
  FOCUS_RING_SX,
  subGoalTooltipAccessibleLabel,
} from "./subGoalTooltip.constants";
import {
  SUB_GOAL_VERDICT,
  resolveSubGoalVerdict,
} from "src/api/simulate-environments/subGoals";
import { CHECK_LINE_COPY as C, subGoalLabel } from "./traceTable.constants";

const SHOWN = 3;

const STATE = {
  failed: { icon: "solar:close-circle-linear", color: "status.danger.fg" },
  flaky: { icon: "solar:danger-circle-linear", color: "status.warning.fg" },
  passed: { icon: "solar:check-circle-linear", color: "status.success.fg" },
  inconclusive: {
    icon: "solar:question-circle-linear",
    color: "text.tertiary",
  },
  unmeasured: { icon: "solar:minus-circle-linear", color: "text.tertiary" },
  not_applicable: { icon: "solar:minus-circle-linear", color: "text.disabled" },
  not_scored: { icon: "solar:minus-circle-linear", color: "text.tertiary" },
  waiting: { icon: "solar:clock-circle-linear", color: "text.disabled" },
};

const ORDER = [
  "failed",
  "flaky",
  "unmeasured",
  "not_scored",
  "inconclusive",
  "waiting",
  "not_applicable",
  "passed",
];

function subGoalItem(goal, index) {
  const verdict = resolveSubGoalVerdict({
    verdict: goal.verdict,
    passed: goal.passed,
  });
  const state =
    verdict === SUB_GOAL_VERDICT.PENDING
      ? "waiting"
      : goal.result === "not_applicable" || goal.result === "unmeasured"
        ? goal.result
        : verdict === SUB_GOAL_VERDICT.PASSED
          ? "passed"
          : verdict === SUB_GOAL_VERDICT.FAILED
            ? "failed"
            : "inconclusive";
  // Over several trials: met in some and failed in others is flaky.
  const trials =
    goal.trials?.total > 1 && goal.trials.met + goal.trials.failed > 0
      ? goal.trials
      : null;
  const flaky = state === "failed" && trials?.met > 0;
  return {
    key: `goal-${goal.name}-${index}`,
    name: subGoalLabel(goal) || goal.name,
    state: flaky ? "flaky" : state,
    verdict,
    trials,
    unscoredResult: goal.result || null,
    reason: goal.reason || "",
    evidence: goal.evidence || null,
    citedTurn: goal.cited_turn ?? null,
    isSubGoal: true,
    critical: goal.critical === true,
  };
}

function evalItem(result) {
  const state =
    result.passed === true
      ? "passed"
      : result.passed === false
        ? "failed"
        : ["failed", "error", "timed_out", "skipped"].includes(result.status)
          ? "not_scored"
          : "waiting";
  return {
    key: `eval-${result.id}`,
    name: result.name,
    state,
    detail: result.reason || "",
  };
}

// Critical ones lead within each state.
const byState = (one, other) =>
  ORDER.indexOf(one.state) - ORDER.indexOf(other.state) ||
  Boolean(other.critical) - Boolean(one.critical);

function countLine(kind, items, notEvaluated) {
  const applicable = items.filter((one) => one.state !== "not_applicable");
  const someApply = applicable.length < items.length;
  const count = (state) =>
    applicable.filter((one) => one.state === state).length;
  const failed = count("failed");
  const flaky = count("flaky");
  const passed = count("passed");
  const notScored = count("not_scored");
  const unmeasured = count("unmeasured");
  const extras = [
    notScored ? C.notScored(notScored) : null,
    unmeasured ? C.notMeasured(unmeasured) : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const suffix = extras ? ` · ${extras}` : "";
  if (notEvaluated && !failed && !passed) return C.notEvaluated;
  if (!applicable.length) return C.noneApply(items.length);
  if (unmeasured === applicable.length) return C.notMeasured(unmeasured);
  if (flaky)
    return `${C.flakyOf(failed, flaky, applicable.length, someApply)}${suffix}`;
  if (failed)
    return `${C.failedOf(failed, applicable.length, someApply)}${suffix}`;
  if (count("waiting") === applicable.length)
    return C.waitingAll(applicable.length);
  if (passed === applicable.length)
    return C.allPassed(kind, applicable.length, someApply);
  return `${C.passedOf(kind, passed, applicable.length, someApply)}${suffix}`;
}

function Row({ item }) {
  const look = STATE[item.state];
  if (item.isSubGoal) {
    const trialsLine = item.trials ? C.trialsLine(item.trials) : null;
    const flaky = item.state === "flaky";
    const accessibleLabel = [
      subGoalTooltipAccessibleLabel({
        name: item.name,
        verdict: item.verdict,
        unscoredResult: item.unscoredResult,
        reason: item.reason,
        evidence: item.evidence,
        citedTurn: item.citedTurn,
      }).replace(/^([^:]*): Failed/, flaky ? `$1: ${C.state.flaky}` : "$&"),
      trialsLine,
    ]
      .filter(Boolean)
      .join(". ");
    return (
      <SubGoalTooltip
        name={item.name}
        verdict={item.verdict}
        unscoredResult={item.unscoredResult}
        reason={item.reason}
        evidence={item.evidence}
        citedTurn={item.citedTurn}
        subtitle={trialsLine}
        verdictLabel={flaky ? { text: C.state.flaky, color: look.color } : null}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          tabIndex={0}
          aria-label={accessibleLabel}
          sx={{ minWidth: 0, cursor: "help", ...FOCUS_RING_SX }}
        >
          <Box
            role="img"
            aria-label={C.state[item.state]}
            sx={{ display: "flex", color: look.color, flexShrink: 0 }}
          >
            <Iconify icon={look.icon} width={13} aria-hidden="true" />
          </Box>
          <Typography
            noWrap
            sx={{
              typography: "s3",
              color: "text.secondary",
              minWidth: 0,
              textDecoration: "underline dotted",
              textUnderlineOffset: "3px",
            }}
          >
            {item.name}
          </Typography>
          {item.critical && (
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
            >
              {C.critical}
            </Typography>
          )}
        </Stack>
      </SubGoalTooltip>
    );
  }
  return (
    <CustomTooltip
      show={Boolean(item.detail)}
      size="small"
      arrow
      title={item.detail}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        tabIndex={item.detail ? 0 : undefined}
        sx={{ minWidth: 0, ...(item.detail ? FOCUS_RING_SX : {}) }}
      >
        <Box
          role="img"
          aria-label={C.state[item.state]}
          title={C.state[item.state]}
          sx={{ display: "flex", color: look.color, flexShrink: 0 }}
        >
          <Iconify icon={look.icon} width={13} aria-hidden="true" />
        </Box>
        <Typography
          noWrap
          sx={{
            typography: "s3",
            color: "text.secondary",
            minWidth: 0,
            textDecoration: item.detail ? "underline dotted" : "none",
            textUnderlineOffset: "3px",
          }}
        >
          {item.name}
        </Typography>
        {item.critical && (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
          >
            {C.critical}
          </Typography>
        )}
      </Stack>
    </CustomTooltip>
  );
}

Row.propTypes = {
  item: PropTypes.shape({
    name: PropTypes.string.isRequired,
    state: PropTypes.oneOf(Object.keys(STATE)).isRequired,
    detail: PropTypes.string,
    verdict: PropTypes.string,
    unscoredResult: PropTypes.string,
    reason: PropTypes.string,
    evidence: PropTypes.arrayOf(PropTypes.string),
    citedTurn: PropTypes.number,
    isSubGoal: PropTypes.bool,
    critical: PropTypes.bool,
    trials: PropTypes.shape({
      met: PropTypes.number,
      failed: PropTypes.number,
      total: PropTypes.number,
      failedIn: PropTypes.arrayOf(PropTypes.number),
    }),
  }).isRequired,
};

function Group({ kind, items, notEvaluated }) {
  const [open, setOpen] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  if (!items.length) return null;
  const sorted = [...items].sort(byState);
  const allWaiting =
    kind === "evals" && sorted.every((one) => one.state === "waiting");
  const shown = allWaiting ? [] : sorted.slice(0, SHOWN);
  const rest = sorted.slice(shown.length);
  return (
    <Stack spacing={0.5} data-testid={`trace-check-group-${kind}`}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        <Box component="span" sx={{ fontWeight: 600, color: "text.secondary" }}>
          {C.heading[kind]}
        </Box>
        {` · ${countLine(kind, sorted, notEvaluated)}`}
      </Typography>
      {shown.map((item) => (
        <Row key={item.key} item={item} />
      ))}
      <Collapse in={open} timeout={reduceMotion ? 0 : "auto"} unmountOnExit>
        <Stack spacing={0.5}>
          {rest.map((item) => (
            <Row key={item.key} item={item} />
          ))}
        </Stack>
      </Collapse>
      {rest.length > 0 && (
        <Link
          component="button"
          type="button"
          underline="hover"
          onClick={(event) => {
            event.stopPropagation();
            setOpen((value) => !value);
          }}
          sx={{
            typography: "s3",
            color: "text.secondary",
            alignSelf: "flex-start",
          }}
        >
          {open ? C.showLess : C.showMore}
        </Link>
      )}
    </Stack>
  );
}

Group.propTypes = {
  kind: PropTypes.oneOf(["subGoals", "evals"]).isRequired,
  items: PropTypes.array.isRequired,
  notEvaluated: PropTypes.bool,
};

const hasFailure = (group) =>
  group.items.some((item) => item.state === "failed");

export default function TraceCheckLines({
  subGoals: allSubGoals = [],
  trials = [],
  pickedTrialIndex = null,
  requiredEvals = [],
  notEvaluated = false,
  finished = false,
}) {
  // A scenario row's trial chips pick one trial: its own sub-goals show.
  const pickedTrial =
    pickedTrialIndex == null
      ? null
      : trials.find((trial) => trial.trialIndex === pickedTrialIndex);
  const subGoals = pickedTrial ? pickedTrial.subGoalResults ?? [] : allSubGoals;
  // A finished call without sub-goals says so; an empty space read as "nothing to see".
  const noSubGoals = finished && !subGoals.length && (
    <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
      {C.noSubGoals}
    </Typography>
  );
  if (!subGoals.length && !requiredEvals.length)
    return noSubGoals ? (
      <Box sx={{ mt: 1 }} data-testid="trace-check-lines">
        {noSubGoals}
      </Box>
    ) : null;
  const groups = [
    { kind: "subGoals", items: subGoals.map(subGoalItem) },
    { kind: "evals", items: requiredEvals.map(evalItem) },
  ].sort((one, other) => hasFailure(other) - hasFailure(one));
  return (
    <Stack spacing={1} sx={{ mt: 1 }} data-testid="trace-check-lines">
      {groups.map((group) => (
        <Group
          key={group.kind}
          kind={group.kind}
          items={group.items}
          notEvaluated={notEvaluated}
        />
      ))}
      {noSubGoals}
    </Stack>
  );
}

TraceCheckLines.propTypes = {
  subGoals: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string,
      verdict: PropTypes.string,
      result: PropTypes.string,
      passed: PropTypes.bool,
      critical: PropTypes.bool,
      reason: PropTypes.string,
      evidence: PropTypes.arrayOf(PropTypes.string),
      cited_turn: PropTypes.number,
    }),
  ),
  requiredEvals: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      passed: PropTypes.bool,
      status: PropTypes.string,
      reason: PropTypes.string,
    }),
  ),
  // A scenario row's trials, each with its own sub-goals, and the one picked.
  pickedTrialIndex: PropTypes.number,
  trials: PropTypes.arrayOf(
    PropTypes.shape({
      trialIndex: PropTypes.number,
      outcome: PropTypes.string,
      subGoalResults: PropTypes.array,
    }),
  ),
  notEvaluated: PropTypes.bool,
  // The call is done, so no sub-goals means it had none.
  finished: PropTypes.bool,
};
