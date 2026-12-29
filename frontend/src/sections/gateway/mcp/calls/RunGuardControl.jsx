import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import ConfirmDialog from "../../components/ConfirmDialog";
import DisabledReason from "../../components/DisabledReason";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { GatewayStatusChip } from "../../components/frame";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { apiErrorMessage, getRunGuard, resumeRun, stopRun } from "../api";
import { RUN_GUARD_ADMIN_ONLY, RUN_GUARD_QUERY_KEY, isRunId } from "./runGuard";

// The stop reasons the gateway records (anything else is a 400).
const REASON_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
const REASON_HINT =
  "Shown to the run's callers with the refusal. Up to 64 letters, digits and _ . : -.";
const REASON_INVALID =
  "Use up to 64 letters, digits and _ . : - with no spaces.";

const hasLimit = (guard) =>
  typeof guard?.max_calls === "number" && Number.isFinite(guard.max_calls);

function stateOf(guard) {
  if (guard.stopped) return { tone: "error", label: "Stopped" };
  if (guard.paused) return { tone: "warning", label: "Paused" };
  return { tone: "healthy", label: "Running" };
}

function usageOf(guard) {
  const calls = Number(guard.calls) || 0;
  if (hasLimit(guard)) return `${calls} of ${guard.max_calls} tool calls used`;
  return `${calls} tool ${calls === 1 ? "call" : "calls"}, no envelope limit`;
}

// src/utils/axios rejects with the response body spread over the error and
// the HTTP status as statusCode (no `response`); a bare Axios error keeps
// `response`. Read both, so the status and the body's code are never lost.
const statusOf = (error) => error?.response?.status ?? error?.statusCode;
const bodyOf = (error) =>
  error?.response ? error.response.data : error || undefined;

// The API's own string message, if it sent one worth showing.
function apiMessage(error) {
  const data = bodyOf(error);
  const message =
    (typeof data?.result === "string" && data.result) ||
    (typeof data?.message === "string" && data.message) ||
    (typeof data?.detail === "string" && data.detail) ||
    (typeof data?.error === "string" && data.error) ||
    (typeof data?.error?.message === "string" && data.error.message);
  return message || "";
}

// A Stop or Resume is only known not to have happened when the answer is a
// refusal (a 4xx other than a timeout). A 5xx, a timeout or no answer at all
// may follow a change the gateway applied: Django's 502 covers a gateway that
// applied it and then failed to answer, and its 503 audit_unavailable comes
// after the gateway applied it.
const isDefiniteRefusal = (error) => {
  const status = statusOf(error);
  return status >= 400 && status < 500 && status !== 408;
};

// A write whose outcome is not known, as readable text.
function unknownOutcome(error, outcome) {
  if (bodyOf(error)?.code === "audit_unavailable")
    return `The gateway ${outcome} the run, but the record of the change could not be saved. Check its state below before trying again.`;
  return `It is not known whether the run was ${outcome}: no answer arrived. Check its state below before trying again.`;
}

// A failed read or a refused write as readable text: a refused role, a run
// this organization has no call for, or a gateway that did not answer. Never
// a status code or a stack.
function runGuardError(error, runId, outcome) {
  const status = statusOf(error);
  if (status === 403) return apiMessage(error) || RUN_GUARD_ADMIN_ONLY;
  // The API says what is stored of the run, or what did not happen.
  if (["not_found", "query_timeout"].includes(bodyOf(error)?.code))
    return apiMessage(error);
  if (status === 404) return `No call of run ${runId} is stored.`;
  if (outcome) {
    const detail = apiMessage(error);
    const refused = `The run was not ${outcome}.`;
    return detail ? `${refused} ${detail}` : refused;
  }
  const fallback =
    "The gateway did not answer, so the run's guard state is not known. Try again.";
  if (!status || status >= 500) {
    const detail = apiMessage(error);
    return detail ? `${fallback} ${detail}` : fallback;
  }
  return apiErrorMessage(error, fallback);
}

// What a stop reached: the budget scopes of the run, and those that go on.
const reachOf = (state) => ({
  stopped: state?.stopped_scopes || [],
  left: state?.scopes_left || [],
});

// A run can have a scope for each call: a sentence names the first few.
const NAMED_SCOPES = 10;
const namesOf = (scopes) =>
  scopes.length > NAMED_SCOPES
    ? `${scopes.slice(0, NAMED_SCOPES).join(", ")} and ${scopes.length - NAMED_SCOPES} more`
    : scopes.join(", ");

function stopFeedback(state, target) {
  const { stopped, left } = reachOf(state);
  if (left.length)
    return {
      tone: "warning",
      text: `The run is not stopped as a whole. Stopped: ${namesOf(stopped)}. Not stopped: ${namesOf(left)}. These calls go on: stop the run again.`,
    };
  if (stopped.length > 1)
    return {
      tone: "success",
      text: `Run stopped. Its model calls and tool calls are refused in each of its budget scopes until that scope is resumed: ${namesOf(stopped)}.`,
    };
  return { tone: "success", text: target.stopped };
}

// A run can have a scope for each call, and each control reads its own state.
const SHOWN_SCOPES = 20;

const isGuard = (value) =>
  Boolean(value) && typeof value === "object" && "stopped" in value;

// The budget scopes of a run whose calls have more than one: a stop holds for one.
const scopesOf = (error) =>
  (bodyOf(error)?.code === "run_scope_ambiguous" &&
    bodyOf(error)?.details?.budget_scopes) ||
  [];

// What a stop is for: the run, or one budget scope of its calls.
function targetOf(runId, scope) {
  if (!scope)
    return {
      id: runId,
      title: `Run ${runId}`,
      label: "Run guard",
      refused: `Run ${runId}'s model calls and tool calls are refused`,
      others:
        " If they have a budget scope, every other run with that scope is stopped too.",
      stopped:
        "Run stopped. Its model calls and tool calls are refused until it is resumed. A call that sends another budget scope goes on.",
    };
  const own = scope === runId;
  const title = own ? "Calls without a budget scope" : `Budget scope ${scope}`;
  return {
    id: `~${scope}`,
    title,
    label: `Run guard: ${title}`,
    refused: own
      ? `The calls of run ${runId} without a budget scope are refused`
      : `Every call with the budget scope ${scope} is refused`,
    others: own ? "" : " This holds for other runs with that scope too.",
    stopped: own
      ? "Stopped. Calls with this run ID and no budget scope are refused until it is resumed. Calls with a budget scope go on: stop that scope by itself."
      : `Stopped. Every call with the budget scope ${scope} is refused until it is resumed. The run's other calls go on.`,
  };
}

// One run's guard on MCP > Tool calls and on the run's own page: Running, Paused (the calls its
// envelope allows are used) or Stopped (with the reason), and Stop (after a
// confirmation) and Resume, which clears the stop and gives the run a fresh
// call allowance. Owner or Admin only; others see the actions disabled and
// a line saying why. The backend checks the role and the organization too.
export default function RunGuardControl({ runId, scope }) {
  const { canEdit } = useGatewayAdmin();
  const queryClient = useQueryClient();
  const target = targetOf(runId, scope);
  const queryKey = [RUN_GUARD_QUERY_KEY, target.id];
  const [confirming, setConfirming] = useState(false);
  const [reason, setReason] = useState("");
  const [reasonError, setReasonError] = useState(false);
  const [feedback, setFeedback] = useState(null);
  const [showAll, setShowAll] = useState(false);

  // Counts the Stop and Resume answers. A read that was in flight when one
  // arrived may carry the state from before the change, so it never replaces
  // that answer: it is dropped and the state is read again.
  const writes = useRef(0);
  const readGuard = async ({ signal }) => {
    for (;;) {
      const seen = writes.current;
      // eslint-disable-next-line no-await-in-loop
      const next = await getRunGuard(target.id, { signal });
      if (writes.current === seen || signal?.aborted) return next;
    }
  };

  const read = useQuery({
    queryKey,
    queryFn: readGuard,
    enabled: isRunId(scope || runId),
    retry: false,
    staleTime: 10000,
    // The box says itself what is wrong, and a gateway without Redis is no error.
    meta: { errorHandled: true },
  });

  // A failed write: a definite refusal says the run was not changed; any
  // other failure says the outcome is not known and reads the state again.
  const failed = (error, outcome) => {
    if (isDefiniteRefusal(error)) {
      // The write cancelled a first read that had no state yet; read again. So
      // does a run whose calls have got a second budget scope since.
      if (
        !isGuard(queryClient.getQueryData(queryKey)) ||
        scopesOf(error).length
      )
        queryClient.invalidateQueries({ queryKey });
      setFeedback({
        tone: "error",
        text: runGuardError(error, runId, outcome),
      });
      return;
    }
    writes.current += 1;
    queryClient.invalidateQueries({ queryKey });
    setFeedback({
      tone: "warning",
      unknown: true,
      text: unknownOutcome(error, outcome),
    });
  };

  const settle = (next, said) => {
    writes.current += 1;
    const { stopped, left } = reachOf(next);
    if (stopped.length + left.length > 1)
      // Each scope has a control of its own, with its own state.
      queryClient.invalidateQueries({ queryKey: [RUN_GUARD_QUERY_KEY] });
    else if (isGuard(next)) queryClient.setQueryData(queryKey, next);
    else queryClient.invalidateQueries({ queryKey });
    setFeedback(said);
  };

  // A read already in flight when Stop or Resume is sent is cancelled, so
  // its answer from before the change cannot land after the change's.
  const cancelReads = () => queryClient.cancelQueries({ queryKey });

  const stop = useMutation({
    onMutate: cancelReads,
    mutationFn: (stopReason) => stopRun(target.id, stopReason),
    onSuccess: (next) => settle(next, stopFeedback(next, target)),
    onError: (error) => failed(error, "stopped"),
  });

  const resume = useMutation({
    onMutate: cancelReads,
    mutationFn: () => resumeRun(target.id),
    onSuccess: (next) =>
      settle(next, {
        tone: "success",
        text: hasLimit(next)
          ? `Run resumed. It has a fresh allowance of ${next.max_calls} tool calls.`
          : "Run resumed.",
      }),
    onError: (error) => failed(error, "resumed"),
  });

  const scopes = scope ? [] : scopesOf(read.error);
  const guard = isGuard(read.data) && !scopes.length ? read.data : null;
  const notFound = statusOf(read.error) === 404;
  // A gateway without Redis has no run guard: that is how it is set up, not a
  // failure of this page, and Stop and Resume could do nothing.
  const unavailable = bodyOf(read.error)?.code === "run_guard_unavailable";
  const pending = stop.isPending || resume.isPending;
  const known = Boolean(guard);
  const atLimit = known && hasLimit(guard) && guard.calls >= guard.max_calls;
  const canStop = !known || !guard.stopped;
  const canResume = !known || guard.stopped || guard.paused || atLimit;
  let resumeReason = null;
  if (canEdit && !canResume)
    resumeReason = "This run is running, so there is nothing to resume.";
  let stopReason = null;
  if (canEdit && !canStop) stopReason = "This run is already stopped.";

  const closeConfirm = () => {
    setConfirming(false);
    setReason("");
    setReasonError(false);
  };

  const confirmStop = () => {
    const trimmed = reason.trim();
    if (trimmed && !REASON_RE.test(trimmed)) {
      setReasonError(true);
      return;
    }
    setFeedback(null);
    stop.mutate(trimmed || undefined, { onSettled: closeConfirm });
  };

  const state = guard ? stateOf(guard) : null;

  return (
    <Box
      component="section"
      aria-label={target.label}
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
        display: "flex",
        flexDirection: "column",
        gap: 1,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
          flexWrap: "wrap",
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
            minWidth: 0,
          }}
        >
          <Typography typography="s1" sx={{ overflowWrap: "anywhere" }}>
            {target.title}
          </Typography>
          {state && <GatewayStatusChip tone={state.tone} label={state.label} />}
        </Box>
        {!notFound && !unavailable && (
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            {!scopes.length && (
              <GatewayAdminOnly allowed={canEdit}>
                <DisabledReason reason={resumeReason}>
                  <Button
                    variant="outlined"
                    disabled={!canEdit || pending || !canResume}
                    onClick={() => {
                      setFeedback(null);
                      resume.mutate();
                    }}
                  >
                    {resume.isPending ? "Resuming" : "Resume run"}
                  </Button>
                </DisabledReason>
              </GatewayAdminOnly>
            )}
            <GatewayAdminOnly allowed={canEdit}>
              <DisabledReason reason={stopReason}>
                <Button
                  variant="outlined"
                  disabled={!canEdit || pending || !canStop}
                  onClick={() => setConfirming(true)}
                >
                  Stop run
                </Button>
              </DisabledReason>
            </GatewayAdminOnly>
          </Box>
        )}
      </Box>

      {read.isLoading && (
        <Box role="status" aria-label="Reading the run's guard state">
          <Skeleton variant="text" width={240} />
        </Box>
      )}
      {guard && (
        <Typography typography="s2" color="text.secondary">
          {usageOf(guard)}
        </Typography>
      )}
      {guard?.stopped && (
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ overflowWrap: "anywhere" }}
        >
          {`Reason: ${guard.stop_reason || "none given"}`}
        </Typography>
      )}
      {unavailable && (
        <Typography typography="s2" color="text.secondary">
          {apiMessage(read.error)}
        </Typography>
      )}
      {scopes.length > 0 && (
        <>
          <Typography typography="s2" color="text.secondary">
            The calls of this run have more than one budget scope. Stop run
            stops them all. Below, each is stopped and resumed by itself.
          </Typography>
          {(showAll ? scopes : scopes.slice(0, SHOWN_SCOPES)).map((name) => (
            <RunGuardControl key={name} runId={runId} scope={name} />
          ))}
          {!showAll && scopes.length > SHOWN_SCOPES && (
            <Box>
              <Button size="small" onClick={() => setShowAll(true)}>
                {`Show ${scopes.length - SHOWN_SCOPES} more budget scopes`}
              </Button>
            </Box>
          )}
        </>
      )}
      {read.isError && !unavailable && !scopes.length && (
        <Alert
          severity="error"
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={read.isFetching}
              onClick={() => read.refetch()}
            >
              Try again
            </Button>
          }
        >
          {runGuardError(read.error, runId)}
        </Alert>
      )}
      {!canEdit && !notFound && !unavailable && !scope && (
        <Typography typography="s2" color="text.secondary">
          {RUN_GUARD_ADMIN_ONLY}
        </Typography>
      )}
      {feedback && (
        <Alert
          severity={
            ["error", "warning"].includes(feedback.tone)
              ? feedback.tone
              : "success"
          }
          role={feedback.tone === "success" ? "status" : "alert"}
        >
          {feedback.text}
        </Alert>
      )}
      {feedback?.unknown && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            disabled={read.isFetching}
            onClick={() => read.refetch()}
          >
            Refresh run state
          </Button>
        </Box>
      )}

      <ConfirmDialog
        open={confirming}
        onClose={closeConfirm}
        onConfirm={confirmStop}
        title={scope ? "Stop these calls?" : "Stop this run?"}
        message={`${target.refused} with agent_run_stopped until an Owner or Admin resumes it.${target.others}`}
        confirmLabel="Stop run"
        confirmColor="error"
        isLoading={stop.isPending}
      >
        <TextField
          fullWidth
          size="small"
          label="Reason (optional)"
          placeholder="stopped_by_admin"
          value={reason}
          onChange={(event) => {
            setReason(event.target.value);
            setReasonError(false);
          }}
          error={reasonError}
          helperText={reasonError ? REASON_INVALID : REASON_HINT}
          inputProps={{ maxLength: 64 }}
          sx={{ mt: 2 }}
        />
      </ConfirmDialog>
    </Box>
  );
}

RunGuardControl.propTypes = {
  runId: PropTypes.string.isRequired,
  // One budget scope of the run's calls, for a run that has several.
  scope: PropTypes.string,
};
