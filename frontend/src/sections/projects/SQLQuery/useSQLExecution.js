import { useCallback, useEffect, useRef, useState } from "react";
import { errorMessage, sqlApi } from "./api";

const isActive = (job) => job && ["queued", "running"].includes(job.state);

const cancelledError = () =>
  new DOMException("Submission cancelled", "AbortError");

function admissionDelay(milliseconds, signal) {
  return new Promise((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      reject(cancelledError());
    };
    if (signal.aborted) {
      reject(cancelledError());
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve();
    }, milliseconds);
    signal.addEventListener("abort", abort, { once: true });
  });
}

const SLOT_BUSY_CODE = "sql_slot_busy";

// One submission per tab holds the user's server slot at a time, in FIFO
// order. This only schedules; the server still decides admission.
// TODO: widen if the server's per-user slot limit is raised
let turnHeld = false;
const turnWaiters = [];

function grantTurn() {
  let released = false;
  return () => {
    if (released) return;
    released = true;
    const next = turnWaiters.shift();
    if (next) next();
    else turnHeld = false;
  };
}

// Synchronous grant when the queue is free, so an uncontended run POSTs
// without yielding first.
function tryTurn() {
  if (turnHeld) return null;
  turnHeld = true;
  return grantTurn();
}

// Queues behind the current holder; call only after tryTurn() returned null.
function takeTurn(signal, onQueued) {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(cancelledError());
      return;
    }
    const waiter = () => {
      signal.removeEventListener("abort", abort);
      resolve(grantTurn());
    };
    const abort = () => {
      turnWaiters.splice(turnWaiters.indexOf(waiter), 1);
      reject(cancelledError());
    };
    turnWaiters.push(waiter);
    signal.addEventListener("abort", abort, { once: true });
    onQueued();
  });
}

export default function useSQLExecution(
  projectId,
  {
    retryAdmission = false,
    cancelOnUnmount = false,
    admissionTimeoutMs = 90_000,
  } = {},
) {
  const [job, setJob] = useState(null);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [waitingForAdmission, setWaitingForAdmission] = useState(false);
  const generation = useRef(0);
  const submission = useRef(null);
  const activeJob = useRef(null);
  const turn = useRef(null);
  const active = isActive(job);
  // Frees only the given acquisition, so a late cleanup never frees a newer
  // run's turn.
  const releaseTurn = useCallback((held = turn.current) => {
    held?.();
    if (turn.current === held) turn.current = null;
  }, []);
  const updateJob = useCallback(
    (value) => {
      activeJob.current = isActive(value) ? { projectId, id: value.id } : null;
      if (!isActive(value)) releaseTurn();
      setJob(value);
    },
    [projectId, releaseTurn],
  );

  useEffect(() => {
    generation.current += 1;
    activeJob.current = null;
    setJob(null);
    setError("");
    setSubmitting(false);
    setWaitingForAdmission(false);
    return () => {
      generation.current += 1;
      submission.current?.abort("unmounted");
      const current = activeJob.current;
      if (cancelOnUnmount && current) {
        void sqlApi.cancel(current.projectId, current.id).catch(() => {});
      }
      releaseTurn();
    };
  }, [projectId, cancelOnUnmount, releaseTurn]);

  useEffect(() => {
    if (!active) return undefined;
    const controller = new AbortController();
    const current = generation.current;
    const deadline = Date.now() + 120_000;
    let timer;
    const poll = async () => {
      try {
        const next = await sqlApi.result(projectId, job.id, controller.signal);
        if (!controller.signal.aborted && generation.current === current) {
          updateJob(next);
          setError("");
          if (isActive(next)) timer = setTimeout(poll, 1000);
        }
      } catch (e) {
        if (!controller.signal.aborted && generation.current === current) {
          const inaccessible = [403, 404].includes(e?.statusCode);
          if (inaccessible || Date.now() >= deadline) {
            // Local status only: losing contact does not cancel the server job.
            // Retain its id for diagnostics, but release Run/Retry.
            activeJob.current = null;
            releaseTurn();
            setJob((value) => ({ ...value, state: "unavailable" }));
            setError(
              inaccessible
                ? "This query is no longer accessible. Check your project access, then run again."
                : "Query status unavailable. Polling stopped; the server query was not cancelled. Run again to retry.",
            );
          } else {
            setError(errorMessage(e));
            timer = setTimeout(poll, 3000);
          }
        }
      }
    };
    timer = setTimeout(poll, 500);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [active, job?.id, projectId, updateJob, releaseTurn]);

  const run = useCallback(
    async (body, saved = false) => {
      submission.current?.abort("superseded");
      const current = ++generation.current;
      const controller = new AbortController();
      submission.current = controller;
      const previous = activeJob.current;
      const heldBefore = turn.current;
      activeJob.current = null;
      setSubmitting(true);
      setWaitingForAdmission(false);
      setJob(null);
      setError("");
      let release = null;
      let holdsSlot = false;
      try {
        try {
          if (previous) await sqlApi.cancel(previous.projectId, previous.id);
        } finally {
          releaseTurn(heldBefore);
        }
        if (retryAdmission) {
          release =
            tryTurn() ||
            (await takeTurn(controller.signal, () =>
              setWaitingForAdmission(true),
            ));
          turn.current = release;
        }
        // The budget times the server wait, not the wait behind siblings.
        const deadline =
          Date.now() + Math.min(90_000, Math.max(1, admissionTimeoutMs));
        for (let attempt = 0; ; attempt += 1) {
          if (controller.signal.aborted) return;
          setWaitingForAdmission(false);
          try {
            const result = await (saved ? sqlApi.runSaved : sqlApi.run)(
              { ...body, project_id: projectId },
              { signal: controller.signal },
            );
            if (generation.current === current && !controller.signal.aborted) {
              holdsSlot = isActive(result);
              updateJob(result);
            } else if (
              isActive(result) &&
              (cancelOnUnmount || controller.signal.reason !== "unmounted")
            ) {
              // A POST can be accepted just before the client cancels its wait.
              void sqlApi.cancel(projectId, result.id).catch(() => {});
            }
            return;
          } catch (e) {
            const remaining = deadline - Date.now();
            if (
              !retryAdmission ||
              e?.statusCode !== 429 ||
              e?.code !== SLOT_BUSY_CODE ||
              remaining <= 0 ||
              controller.signal.aborted
            )
              throw e;
            setWaitingForAdmission(true);
            const wait = Math.min(
              1000 * 2 ** Math.min(attempt, 3),
              5000,
              remaining,
            );
            await admissionDelay(wait, controller.signal);
            // A wait that used the rest of the budget ends the retries, even
            // if the timer fired a millisecond before Date.now() reached the
            // deadline.
            if (wait >= remaining || Date.now() >= deadline) throw e;
          }
        }
      } catch (e) {
        if (!controller.signal.aborted && generation.current === current)
          setError(errorMessage(e));
      } finally {
        if (!holdsSlot && release) releaseTurn(release);
        if (generation.current === current) {
          setSubmitting(false);
          setWaitingForAdmission(false);
        }
      }
    },
    [
      projectId,
      updateJob,
      releaseTurn,
      retryAdmission,
      cancelOnUnmount,
      admissionTimeoutMs,
    ],
  );

  const cancel = useCallback(async () => {
    submission.current?.abort("cancelled");
    setSubmitting(false);
    setWaitingForAdmission(false);
    const target = activeJob.current;
    if (!target) {
      // Invalidate a submission that has not produced a cancellable job yet.
      generation.current += 1;
      releaseTurn();
      return;
    }
    const current = generation.current;
    const held = turn.current;
    try {
      const result = await sqlApi.cancel(target.projectId, target.id);
      if (generation.current === current) updateJob(result);
    } catch (e) {
      // Keep the polling generation alive when cancellation fails transiently.
      // The job may still complete, and its result must not leave the UI busy.
      if (generation.current === current) setError(errorMessage(e));
    } finally {
      releaseTurn(held);
    }
  }, [updateJob, releaseTurn]);

  return {
    job,
    error,
    waitingForAdmission,
    busy: submitting || active,
    run,
    cancel,
  };
}
