import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Button, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { isUUID } from "src/utils/utils";
import {
  LiveTaskUnchecked,
  OTHERS_ANNOTATIONS,
  createContinuousTask,
  findContinuousTask,
  resumeLiveTask,
} from "../useInstantEval";
import { unitMeta } from "../instantEvalUnits";

// A paused session task answers nothing, so finding one isn't a start: it is
// shown as paused, with Resume, rather than as saved.
const PAUSED = "paused";
const DONE = {
  saved: "Task saved. Check its status on the task page.",
  existed:
    "A matching task is already saved. Check its status on the task page.",
  resumed: "Task resumed. Check its status on the task page.",
};

// Turns a trace (span or session) run's questions into a live task: every new
// row that matches the run's filters is answered as it arrives. `billed` says
// whether each answer costs credits here (on Cloud).
// It offers no "Why?": the explainer reads an answer's share from a finished
// Ask run, and a live task has none (the server refuses it as an Ask
// answer). A live answer series has to exist first; that is separate work.
export default function KeepAnswering({
  projectId,
  run,
  navigate,
  unit = "traces",
  billed = false,
  disabled = false,
  onSaved,
  resumeStopped = false,
  startedBy,
}) {
  const noun = unitMeta(unit);
  const { user } = useSafeAuthContext();
  // "My annotations" in the run's filters means the annotations of whoever
  // started the run, so its live task is looked up as theirs. The server
  // binds a new task's "My annotations" to whoever saves it, so another
  // member can find or resume the starter's task but not save a new one.
  const annotationsOf = startedBy ?? user?.id;
  const othersAnnotations =
    String(annotationsOf ?? "") !== String(user?.id ?? "") &&
    (run.scopeFilters || []).some(
      (item) => item?.column_id === "my_annotations",
    );
  const [state, setState] = useState({ step: "idle" });
  const paused = (status) => unit === "sessions" && status === PAUSED;
  const subject =
    run.items.length > 1
      ? `these ${run.items.length} questions`
      : "this question";
  // Besides new rows, a stopped task resumed answers what came while it was
  // stopped: wherever it can be resumed (its confirm, the paused notice) the
  // page says so, before the line on what answers cost.
  const backlog =
    unit === "sessions"
      ? "sessions that had activity while it was stopped"
      : `${noun.plural} that arrived while it was stopped`;
  const backlogLine = `Besides new ${noun.plural}, it answers the ${backlog} and any it hadn't answered yet.`;
  const billingLine = `${
    billed ? " Every answer is billed as one eval run;" : ""
  } TypeSafe bills its tokens to your own key.`;
  // Where a stopped task is resumed (the hub), the matching task is looked up
  // before the confirm, so the confirm says what Start does: resume that task,
  // and what it will answer, or save a new one. Start looks again and does
  // only what the confirm said; anything else is confirmed afresh, unwritten.
  const start = async () => {
    const confirming = state.step === "confirm";
    // The stopped task the confirm offered to resume, if it offered one.
    const offered = confirming ? state.resume || null : null;
    setState(confirming ? { ...state, step: "working" } : { step: "checking" });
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
        userId: annotationsOf,
        // A task already answering wins over a stopped one, on any page.
        preferActive: true,
      });
      // With no task to point to, Start would save one, bound by the server
      // to this user rather than to the run's starter.
      if (!existing && othersAnnotations)
        throw new LiveTaskUnchecked(OTHERS_ANNOTATIONS);
      const stopped =
        resumeStopped && existing?.status === PAUSED ? existing : null;
      const reconfirm = confirming
        ? stopped
          ? stopped.id !== offered?.id
          : !existing && Boolean(offered)
        : !existing || Boolean(stopped);
      // A stopped task the server handed back, which this lookup may not list
      // (another name, say), is resumed once its confirm is accepted, while
      // no matching task is found answering.
      const handedBack =
        offered?.handedBack &&
        (!existing ||
          (existing.id === offered.id && existing.status === PAUSED))
          ? offered
          : null;
      if (handedBack) {
        resumeAttempted = true;
        await resumeLiveTask(handedBack.id);
        setState({ step: "done", taskId: handedBack.id, outcome: "resumed" });
        onSaved?.(handedBack.id);
        return;
      }
      if (reconfirm) {
        setState({ step: "confirm", resume: stopped });
        return;
      }
      if (existing) {
        // A stopped matching task is started again rather than left stopped.
        if (resumeStopped && existing.status === "paused") {
          resumeAttempted = true;
          await resumeLiveTask(existing.id);
          setState({ step: "done", taskId: existing.id, outcome: "resumed" });
          onSaved?.(existing.id);
          return;
        }
        if (paused(existing.status)) {
          setState({ step: "paused", taskId: existing.id });
          return;
        }
        setState({ step: "done", taskId: existing.id, outcome: "existed" });
        // Where stopped tasks are resumed (the hub), a task already answering
        // is already listed, so it is no news.
        if (!resumeStopped) onSaved?.(existing.id);
        return;
      }
      createAttempted = true;
      const created = await createContinuousTask({
        projectId,
        items: run.items,
        scopeFilters: run.scopeFilters || [],
        unit,
        userId: annotationsOf,
      });
      const taskId = created?.id;
      if (typeof taskId !== "string" || !isUUID(taskId)) {
        setState({ step: "error", error: creationUnconfirmed });
        return;
      }
      // The server handed back a matching task instead of saving one. A
      // stopped one is resumed only from its own confirm, which says what a
      // resume answers and what it costs.
      if (paused(created.matchedStatus)) {
        setState({
          step: "confirm",
          resume: { id: taskId, handedBack: true },
        });
        return;
      }
      setState({
        step: "done",
        taskId,
        outcome: created.matchedStatus === undefined ? "saved" : "existed",
      });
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
  // Only on an explicit click: a paused task is never resumed by Start.
  const resume = async () => {
    const { taskId } = state;
    setState({ step: "resuming", taskId });
    try {
      await axios.post(endpoints.project.resumeEvalTask(taskId), {});
      setState({ step: "done", taskId, outcome: "resumed" });
      onSaved?.(taskId);
    } catch (error) {
      setState({
        step: "error",
        error: getSafeActionErrorMessage(
          error,
          "Could not resume the task. Check it on the task page.",
        ),
      });
    }
  };
  const viewTask = (
    <Button
      size="small"
      onClick={() => navigate(`/dashboard/tasks/${state.taskId}`)}
    >
      View task
    </Button>
  );
  if (state.step === "paused" || state.step === "resuming")
    return (
      <Alert
        severity="warning"
        action={
          <Stack direction="row" spacing={0.5}>
            {viewTask}
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={state.step === "resuming"}
              onClick={resume}
            >
              Resume
            </Button>
          </Stack>
        }
      >
        A matching task is saved but paused. Resume it to keep answering.{" "}
        {backlogLine}
        {billingLine}
      </Alert>
    );
  if (state.step === "done")
    return (
      <Alert severity="success" action={viewTask}>
        {DONE[state.outcome]}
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
              disabled={state.step === "working"}
              onClick={start}
            >
              {state.resume ? "Resume" : "Start"}
            </Button>
          </Stack>
        }
      >
        {state.resume
          ? `Resume the stopped task that matches this view? ${backlogLine}`
          : `Jev will answer ${subject} ${
              unit === "sessions"
                ? "for each session that matches this view's filters the next time it has activity, including sessions that started earlier. Each session is answered once; later turns don't change its answer."
                : `for every new ${noun.noun} that matches this view's filters.`
            }`}
        {billingLine}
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
        onClick={
          resumeStopped ? start : () => setState({ step: "confirm" })
        }
      >
        {state.step === "checking"
          ? "Checking…"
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
  // Told once a live task is saved or a stopped one resumed, or (outside
  // the hub) one was already saved: (taskId).
  onSaved: PropTypes.func,
  // Resume a stopped matching task instead of only pointing to it.
  resumeStopped: PropTypes.bool,
  // The id of the member who started the run, whose annotations "My
  // annotations" in its filters means. Without it, the signed-in user's.
  startedBy: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};
