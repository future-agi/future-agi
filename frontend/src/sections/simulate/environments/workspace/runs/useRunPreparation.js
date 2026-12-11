import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";

// Before an execution exists, the existing run detail reads its adaptation job.
// It replaces this durable URL with the real run URL when dispatch completes.
export default function useRunPreparation(input) {
  const navigate = useNavigate();
  const { jobId, job, error, onRefresh } = input || {};
  const result = job?.job?.metadata?.adaptation_result;
  const state = job?.status?.state || job?.status?.stage;
  const run = result?.run;
  const environmentId = result?.composition_id;
  const executionPath =
    environmentId && run?.run_test_id && run?.test_execution_id
      ? paths.dashboard.simulate.environments.execution(
          environmentId,
          run.run_test_id,
          run.test_execution_id,
        )
      : null;
  const canceled = state === "canceled";
  const failure =
    state === "failed"
      ? job?.status?.failure?.message || "Preparing your run failed."
      : result?.compose
        ? result.compose.message ||
          "No environment could be made for this agent."
        : result?.run_failure
          ? result.run_failure.message ||
            result.run_failure.code ||
            "The run could not start."
          : null;
  const active = !canceled && !failure && !executionPath;
  const stopping =
    Boolean(job?.status?.cancel_requested_at) &&
    active &&
    state !== "completed";
  const waitingForRun = state === "completed" && active;
  const [waitExpired, setWaitExpired] = useState(false);
  useEffect(() => {
    if (executionPath) navigate(executionPath, { replace: true });
  }, [executionPath, navigate]);
  useEffect(() => {
    setWaitExpired(false);
    if (!waitingForRun) return undefined;
    const timer = setTimeout(() => setWaitExpired(true), 30000);
    return () => clearTimeout(timer);
  }, [waitingForRun, jobId]);
  if (!input) return null;
  return {
    jobId,
    environmentId,
    error,
    onRefresh,
    failure,
    canceled,
    active,
    canCancel: active && !stopping && state !== "completed",
    status: canceled
      ? "cancelled"
      : failure
        ? "failed"
        : stopping
          ? "cancelling"
          : "queued",
    label: canceled
      ? "Cancelled"
      : failure
        ? "Failed"
        : stopping
          ? "Cancelling"
          : waitingForRun
            ? "Starting"
            : "Adapting",
    message: canceled
      ? "Run preparation was cancelled. No scenarios were started."
      : stopping
        ? "Cancelling preparation…"
        : waitingForRun
          ? waitExpired
            ? "Run status is not confirmed yet. Still checking the original run."
            : "Adaptation is complete. Starting your scenarios…"
          : state === "running"
            ? "Adapting your agent and checking the tool mappings. Your scenarios will start automatically."
            : "Reading your agent to prepare this run. Your scenarios will start automatically.",
  };
}
