import React, { forwardRef, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  ButtonBase,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { creditWords } from "src/sections/projects/LLMTracing/InstantEval/page/askFilter";
import { creditsAsUnitUsd } from "src/sections/topics/explore/live/creditUnit";
import { LiveTaskUnchecked } from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";
import { createSessionTask, findSessionTask } from "./sessionTasks";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { isUUID } from "src/utils/utils";
import { categoryResolution, topicsOverview } from "../topicsFromInsights";
import ConfirmStepDrawer from "./ConfirmStepDrawer";
import {
  evalPlan,
  evalQuestion,
  evalScope,
  evalStepKey,
  readEvalStep,
  startEvalRun,
  useEvalEstimate,
  useEvalStep,
} from "./closeLoopApi";

// The fix plan on a topic page: "61% → goal 72%" and four steps, done in any
// order. Each step shows what it creates before anything is created, and is
// done when the object it creates exists. Viewers, and organizations without
// Instant eval, see the numbers but no steps.

// The card's anchor, which the topic pages scroll to.
// eslint-disable-next-line react-refresh/only-export-components
export const CLOSE_LOOP_ID = "close-the-loop";
const STEP_COUNT = 4;
const PLAN_TIP =
  "Four steps, in any order. Each shows what it creates before you confirm.";
const GOAL_TIP = "Goal: this project's average resolution in the sample.";
const NOT_YET = "Not available yet.";

const taskPath = (id) => `/dashboard/tasks/${id}`;

/** One step: its number (a check once done), title and a short status. */
export const StepTile = forwardRef(function StepTile(
  { n, title, meta, done = false, tip, onClick, unavailable = false },
  ref,
) {
  return (
    <Tooltip arrow describeChild title={tip}>
      <ButtonBase
        ref={ref}
        focusRipple
        aria-disabled={unavailable || undefined}
        onClick={unavailable ? undefined : onClick}
        sx={{
          justifyContent: "flex-start",
          alignItems: "center",
          width: "100%",
          height: "100%",
          minWidth: 0,
          minHeight: 64,
          gap: 1.25,
          p: 1.5,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          textAlign: "left",
          cursor: unavailable ? "default" : "pointer",
          "&:hover": unavailable ? undefined : { bgcolor: "action.hover" },
          "&.Mui-focusVisible, &:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 1,
          },
        }}
      >
        <Box
          sx={{
            width: 24,
            height: 24,
            flexShrink: 0,
            borderRadius: "50%",
            border: "1px solid",
            borderColor: done ? "status.success.fg" : "divider",
            color: done ? "status.success.fg" : "text.secondary",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            typography: "s3",
          }}
        >
          {done ? (
            <Iconify icon="solar:check-read-linear" width={13} />
          ) : (
            String(n)
          )}
        </Box>
        <Stack sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            variant="s1"
            fontWeight="fontWeightMedium"
            color={unavailable ? "text.secondary" : "text.primary"}
            sx={{ whiteSpace: "normal", overflowWrap: "anywhere" }}
          >
            {title}
          </Typography>
          <Typography
            variant="s3"
            color="text.secondary"
            sx={{ whiteSpace: "normal", overflowWrap: "anywhere" }}
          >
            {meta}
          </Typography>
        </Stack>
        {!unavailable && (
          <Iconify
            icon="solar:alt-arrow-right-linear"
            width={13}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        )}
      </ButtonBase>
    </Tooltip>
  );
});

StepTile.propTypes = {
  n: PropTypes.number.isRequired,
  title: PropTypes.string.isRequired,
  meta: PropTypes.string.isRequired,
  done: PropTypes.bool,
  tip: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  unavailable: PropTypes.bool,
};

const ASK_ERRORS = new Set([
  "AskNeedsConfirm",
  "AskNoCredits",
  "AskKeyMissing",
  "AskBusy",
  "AskSampleTooLarge",
  "AskRefused",
]);
const UNCONFIRMED =
  "Creation unconfirmed. Check Tasks before creating another.";
const CREATED = { text: "Eval created", variant: "success" };

// The create hands back { id, matchedStatus }. matchedStatus is set when the
// server returned a matching live task instead of saving a new one; a paused
// match answers nothing until it is resumed (as in KeepAnswering).
// Shared with the live topic page's Create eval (loop/EvalStep).
// eslint-disable-next-line react-refresh/only-export-components
export function createdNotice(matchedStatus) {
  if (matchedStatus === undefined) return CREATED;
  if (matchedStatus === "paused")
    return {
      text: "A matching eval is saved but paused. Resume it to keep answering.",
      variant: "warning",
    };
  return { text: "A matching eval is already saved.", variant: "info" };
}

/** Why a Create eval confirm failed, by how far it got. */
// eslint-disable-next-line react-refresh/only-export-components
export function stepError(error, phase) {
  if (phase === "check")
    return "Couldn't check for an existing task. Nothing was created.";
  if (phase === "start")
    return ASK_ERRORS.has(error?.name)
      ? error.message
      : actionErrorMessage(error, {
          fallback: "The eval couldn't be created. Try again.",
          retry: "Couldn't start right now. Try again in a moment.",
        });
  if (error instanceof LiveTaskUnchecked) return error.message;
  if (phase === "find")
    return "The run started, but its live task wasn't saved. Try again to save it.";
  return getSafeActionErrorMessage(error, UNCONFIRMED);
}

// eslint-disable-next-line react-refresh/only-export-components
export const sessionsText = (plan) =>
  plan.size != null && plan.population > plan.rows
    ? `${formatCount(plan.rows)} of ${formatCount(plan.population)} sessions`
    : `${formatCount(plan.rows)} ${plan.rows === 1 ? "session" : "sessions"}`;

function planNotice(plan) {
  if (!plan) return null;
  if (!plan.population) return "No sessions in this report's scope yet.";
  if (plan.creditLimited) return "Not enough credits left for this run.";
  if (!plan.allowed) return "This scope is larger than one run can read.";
  return null;
}

// ---- Step 1: Create eval -------------------------------------------------

/**
 * Asks "Did this session involve “<topic>”?" of the report's sessions, then
 * keeps asking it of every new session through a live eval task.
 */
export function CreateEvalStep({
  n,
  projectId,
  topic,
  run,
  sample,
  step,
  title = "Create eval",
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { user } = useSafeAuthContext();
  const question = evalQuestion(topic.name);
  const scope = useMemo(() => evalScope(run), [run]);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  // A run this drawer started whose live task wasn't saved: trying again
  // only saves the live task, so the sessions aren't read twice.
  const [started, setStarted] = useState(null);
  const estimate = useEvalEstimate({ projectId, scope, enabled: open });
  const plan = evalPlan(estimate.data);
  const task = step.data;
  const stepKey = evalStepKey(projectId, question, scope?.filters, user?.id);

  const confirm = async () => {
    setBusy(true);
    setError(null);
    let phase = "check";
    try {
      // A task saved since the page read it: nothing new is started.
      const existing = await queryClient.fetchQuery({
        queryKey: stepKey,
        queryFn: ({ signal }) =>
          readEvalStep({
            projectId,
            question,
            signal,
            scopeFilters: scope.filters,
            userId: user?.id,
          }),
        staleTime: 0,
        meta: { errorHandled: true },
      });
      if (existing) {
        setOpen(false);
        return;
      }
      phase = "start";
      let ran = started;
      if (!ran) {
        ran = await startEvalRun({ projectId, question, scope, plan });
        setStarted(ran);
      }
      phase = "find";
      const sessionTask = {
        projectId,
        items: ran.questions,
        scopeFilters: scope.filters,
        userId: user?.id,
      };
      const found = await findSessionTask(sessionTask);
      let taskId = found?.id;
      let notice = createdNotice(found?.status);
      if (!found) {
        phase = "create";
        const created = await createSessionTask(sessionTask);
        taskId = created?.id;
        if (typeof taskId !== "string" || !isUUID(taskId)) {
          setError(UNCONFIRMED);
          return;
        }
        notice = createdNotice(created.matchedStatus);
      }
      setOpen(false);
      setStarted(null);
      enqueueSnackbar(notice.text, {
        variant: notice.variant,
        action: () => (
          <Button
            color="inherit"
            size="small"
            onClick={() => navigate(taskPath(taskId))}
          >
            View task
          </Button>
        ),
      });
    } catch (failure) {
      if (failure?.name === "AskNeedsConfirm") estimate.refetch();
      setError(stepError(failure, phase));
    } finally {
      setBusy(false);
      // Done or not is whatever the task list now says.
      queryClient.invalidateQueries({ queryKey: stepKey });
    }
  };

  let meta = "Every new session";
  let tip = `${question} Asked of the report's sessions, then of each new one.`;
  let onClick = () => {
    setError(null);
    setOpen(true);
  };
  let unavailable = false;
  if (step.isLoading) {
    meta = "Checking…";
    unavailable = true;
  } else if (step.isError) {
    meta = "Couldn't check";
    tip = "Click to check again.";
    onClick = () => step.refetch();
  } else if (task) {
    meta = "Done";
    tip = "Done. Click to view its task.";
    onClick = () => navigate(taskPath(task.id));
  } else if (!scope) {
    tip = "Needs a report over a date range.";
    unavailable = true;
  }

  const rows = [
    { label: "Question", value: question },
    {
      label: "Answers now",
      value: started ? "Started" : plan ? sessionsText(plan) : "–",
    },
    {
      label: "Credits",
      value: started
        ? "Started"
        : !plan
          ? "–"
          : plan.credits == null
            ? "Not billed"
            : creditWords(plan.credits),
    },
    {
      label: "Then",
      value:
        plan?.perAnswer != null
          ? `Every new session · ${creditsAsUnitUsd(plan.perAnswer)} each`
          : "Every new session",
    },
  ];

  return (
    <>
      <StepTile
        n={n}
        title={title}
        meta={meta}
        done={Boolean(task)}
        tip={tip}
        onClick={onClick}
        unavailable={unavailable}
      />
      {open && (
        <ConfirmStepDrawer
          open
          onClose={() => setOpen(false)}
          title={title}
          subtitle={topic.name}
          projectId={projectId}
          sample={sample}
          rows={rows}
          loading={estimate.isLoading}
          loadError={
            estimate.isError ? "The count and credits couldn't be read." : null
          }
          onRetry={() => estimate.refetch()}
          notice={started ? null : planNotice(plan)}
          error={error}
          busy={busy}
          confirmLabel="Create eval"
          confirmDisabled={!plan || (!started && !plan.allowed)}
          onConfirm={confirm}
        />
      )}
    </>
  );
}

CreateEvalStep.propTypes = {
  title: PropTypes.string,
  n: PropTypes.number.isRequired,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  sample: PropTypes.object.isRequired,
  step: PropTypes.object.isRequired,
};

// ---- Steps 2-4 -------------------------------------------------------------

/** A step this plan names but can't create yet. */
const UpcomingStep = forwardRef(function UpcomingStep({ n, title }, ref) {
  return (
    <StepTile
      ref={ref}
      n={n}
      title={title}
      meta="Soon"
      tip={NOT_YET}
      unavailable
    />
  );
});

UpcomingStep.propTypes = {
  n: PropTypes.number.isRequired,
  title: PropTypes.string.isRequired,
};

// ---- The card --------------------------------------------------------------

/** "61% → goal 72%": the topic's resolution and the project's average. */
function GoalLine({ value, goal, onGoal }) {
  if (value == null) return null;
  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      <Typography variant="s1" sx={{ fontVariantNumeric: "tabular-nums" }}>
        {formatPercent(value)}
        {goal != null && " → "}
      </Typography>
      {goal != null && (
        <>
          {onGoal ? (
            <Link
              component="button"
              type="button"
              variant="s1"
              fontWeight="fontWeightMedium"
              underline="hover"
              onClick={onGoal}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              goal {formatPercent(goal)}
            </Link>
          ) : (
            <Typography
              variant="s1"
              fontWeight="fontWeightMedium"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              goal {formatPercent(goal)}
            </Typography>
          )}
          <Tooltip arrow describeChild title={GOAL_TIP}>
            <Box
              component="span"
              role="img"
              tabIndex={0}
              aria-label="Why this goal"
              sx={{ display: "inline-flex", color: "text.secondary" }}
            >
              <Iconify icon="solar:info-circle-linear" width={13} />
            </Box>
          </Tooltip>
        </>
      )}
    </Stack>
  );
}

GoalLine.propTypes = {
  value: PropTypes.number,
  goal: PropTypes.number,
  onGoal: PropTypes.func,
};

export default function CloseLoop({
  projectId,
  lensId,
  topic,
  config,
  run,
  sample,
  askDenied = false,
}) {
  const canRun = useCanStartRuns();
  const showSteps = canRun && !askDenied;
  const watchRef = useRef(null);
  const value = categoryResolution(topic);
  const average = useMemo(
    () => topicsOverview(lensId, config, run).totals.measure.value,
    [lensId, config, run],
  );
  // The project average is a goal only for a topic below it.
  const goal =
    value != null && average != null && average > value ? average : null;
  const evalStep = useEvalStep({
    projectId,
    question: evalQuestion(topic.name),
    run,
    enabled: showSteps,
  });
  // One entry per step whose state is read back from what it created.
  const done = [evalStep.data].filter(Boolean).length;

  return (
    <Box
      id={CLOSE_LOOP_ID}
      component="section"
      tabIndex={-1}
      aria-labelledby={`${CLOSE_LOOP_ID}-title`}
      sx={{
        mx: 2,
        mt: 1.5,
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        outline: "none",
        // The page's Fix plan button brings the focus here.
        "&:focus": { borderColor: "primary.main" },
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={1}
        rowGap={0.5}
      >
        <Typography
          id={`${CLOSE_LOOP_ID}-title`}
          variant="m3"
          component="h2"
          fontWeight={600}
        >
          Close the loop
        </Typography>
        <Tooltip arrow describeChild title={PLAN_TIP}>
          <Box
            component="span"
            role="img"
            tabIndex={0}
            aria-label="About the fix plan"
            sx={{ display: "inline-flex", color: "text.secondary" }}
          >
            <Iconify icon="solar:info-circle-linear" width={13} />
          </Box>
        </Tooltip>
        {showSteps && (
          <Typography variant="s3" color="text.secondary">
            {`${done}/${STEP_COUNT} done`}
          </Typography>
        )}
        <Box sx={{ flex: 1 }} />
        <GoalLine
          value={value}
          goal={goal}
          onGoal={showSteps ? () => watchRef.current?.focus() : undefined}
        />
      </Stack>
      {showSteps && (
        <Box
          sx={{
            mt: 1.5,
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))",
            gap: 1,
          }}
        >
          <CreateEvalStep
            n={1}
            projectId={projectId}
            topic={topic}
            run={run}
            sample={sample}
            step={evalStep}
          />
          <UpcomingStep n={2} title="Build dataset" />
          <UpcomingStep n={3} title="Simulate fix" />
          <UpcomingStep ref={watchRef} n={4} title="Watch after release" />
        </Box>
      )}
    </Box>
  );
}

CloseLoop.propTypes = {
  projectId: PropTypes.string.isRequired,
  lensId: PropTypes.string,
  topic: PropTypes.object.isRequired,
  config: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  sample: PropTypes.object.isRequired,
  askDenied: PropTypes.bool,
};
