import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Button, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { isUUID } from "src/utils/utils";
import {
  LiveTaskUnchecked,
  createContinuousTask,
  findContinuousTask,
  resumeLiveTask,
} from "../useInstantEval";
import { unitMeta } from "../instantEvalUnits";

// Turns a trace (span or session) run's questions into a live task: every new
// row that matches the run's filters is answered as it arrives. `billed` says
// whether each answer costs credits here (on Cloud).
export default function KeepAnswering({
  projectId,
  run,
  navigate,
  unit = "traces",
  billed = false,
  disabled = false,
  onSaved,
  resumeStopped = false,
}) {
  const noun = unitMeta(unit);
  const { user } = useSafeAuthContext();
  const [state, setState] = useState({ step: "idle" });
  const subject = run.items.length > 1 ? `these ${run.items.length} questions` : "this question";
  const start = async (review = false) => {
    if (disabled) return;
    setState({ ...state, step: review ? "checking" : "working" });
    let createAttempted = false;
    let resumeAttempted = false;
    const creationUnconfirmed =
      "Creation unconfirmed. Check Tasks before creating another.";
    try {
      const existing = await findContinuousTask({
        projectId,
        items: run.items,
        scopeFilters: run.scopeFilters || [],
        unit,
        userId: user?.id,
        resumeStopped,
      });
      if (resumeStopped && (!existing || existing.status === "paused")) {
        const resumeId = existing?.id;
        if (review || resumeId !== state.resumeId) {
          setState({ step: "confirm", resumeId });
          return;
        }
      }
      if (existing) {
        // A stopped matching task is started again rather than left stopped.
        if (resumeStopped && existing.status === "paused") {
          resumeAttempted = true;
          await resumeLiveTask(existing.id);
          setState({ step: "done", taskId: existing.id, resumed: true });
          onSaved?.(existing.id);
          return;
        }
        setState({ step: "done", taskId: existing.id, existed: true });
        return;
      }
      createAttempted = true;
      const taskId = await createContinuousTask({
        projectId,
        items: run.items,
        scopeFilters: run.scopeFilters || [],
        unit,
      });
      if (typeof taskId !== "string" || !isUUID(taskId)) {
        setState({ step: "error", error: creationUnconfirmed });
        return;
      }
      setState({ step: "done", taskId });
      onSaved?.(taskId);
    } catch (error) {
      setState({
        step: "error",
        // Lookup failures precede create; after a create attempt an unreadable
        // acknowledgement cannot tell us whether a task was saved.
        error:
          error instanceof LiveTaskUnchecked
            ? error.message
            : getSafeActionErrorMessage(
                error,
                resumeAttempted
                  ? "The saved task couldn't be resumed. Try again."
                  : createAttempted
                    ? creationUnconfirmed
                    : "Could not check for an existing task. No new task was created.",
              ),
      });
    }
  };
  if (state.step === "done")
    return (
      <Alert
        severity="success"
        action={
          <Button
            size="small"
            onClick={() => navigate(`/dashboard/tasks/${state.taskId}`)}
          >
            View task
          </Button>
        }
      >
        {state.resumed
          ? "Task resumed. Check its status on the task page."
          : state.existed
            ? "A matching task is already saved. Check its status on the task page."
            : "Task saved. Check its status on the task page."}
      </Alert>
    );
  if (state.step === "confirm" || state.step === "working")
    return (
      <Alert
        severity="info"
        action={
          <Stack direction="row" spacing={0.5}>
            <Button
              size="small"
              disabled={state.step === "working"}
              onClick={() => setState({ step: "idle" })}
            >
              Cancel
            </Button>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={disabled || state.step === "working"}
              onClick={() => start()}
            >
              {state.resumeId ? "Resume" : "Start"}
            </Button>
          </Stack>
        }
      >
        {state.resumeId
          ? `Jev will finish pending work and answer matching ${noun.plural} that arrived while paused, as well as new arrivals.`
          : `Jev will answer ${subject} for every new ${noun.noun} that matches this view's filters.`}
        {!state.resumeId && unit === "sessions"
          ? " Each session is answered once, soon after it starts."
          : ""}
        {billed ? " Every answer is billed as one eval run;" : ""} TypeSafe
        bills its tokens to your own key.
      </Alert>
    );
  return (
    <>
      {state.step === "error" && (
        <Alert
          severity="error"
          onClose={() => setState({ step: "idle" })}
          sx={{ mb: 1 }}
        >
          {state.error}
        </Alert>
      )}
      <Button
        variant="outlined"
        size="small"
        startIcon={<Iconify icon="solar:refresh-circle-linear" width={16} />}
        disabled={disabled || state.step === "checking"}
        onClick={() => {
          if (resumeStopped) start(true);
          else setState({ step: "confirm" });
        }}
      >
        {state.step === "checking"
          ? "Checking saved tasks…"
          : `Keep answering new ${noun.plural}`}
      </Button>
    </>
  );
}

KeepAnswering.propTypes = {
  projectId: PropTypes.string.isRequired,
  run: PropTypes.object.isRequired,
  navigate: PropTypes.func.isRequired,
  unit: PropTypes.oneOf(["traces", "spans", "sessions"]),
  billed: PropTypes.bool,
  // A Viewer reads the run; the server refuses them a live task.
  disabled: PropTypes.bool,
  // A new live task was saved, or a stopped one resumed: (taskId).
  onSaved: PropTypes.func,
  // Resume a stopped matching task instead of only pointing to it.
  resumeStopped: PropTypes.bool,
};
