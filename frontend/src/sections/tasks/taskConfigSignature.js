// The task fields getDefaultTaskValues reads. Polls of a running task also
// refresh status and last_run; those alone must not re-hydrate the form,
// because every hydration hands the live preview new evaluation and
// date-window values and it discards its row and pending test results.
export const getTaskConfigSignature = (task) =>
  JSON.stringify([
    task?.name,
    task?.project_id,
    task?.filters_applied ?? null,
    task?.spans_limit,
    task?.sampling_rate,
    task?.sampling_policy ?? null,
    task?.weekly_spend_limit_usd ?? null,
    task?.run_condition ?? null,
    task?.webhook_configured ?? null,
    task?.webhook_condition ?? null,
    task?.evals_applied ?? null,
    task?.run_type,
    task?.row_type,
  ]);
